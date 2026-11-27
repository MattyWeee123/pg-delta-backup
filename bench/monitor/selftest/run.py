"""A laptop test of the profiling, through the cloud runner's own code: two containers stand in for the VMs.

    python -m bench.monitor.selftest.run [--warehouses 4] [--keep]
    python -m bench.monitor.selftest.run --hammer [--case failover|upgrade]   (the HammerDB run, bench/hammer.py)

Builds the image (bench/monitor/selftest/Dockerfile), starts a source and a destination container on one Docker
network, each with its own /data volume, and drives them with bench/gcp.py's functions through a `docker exec`
stand-in for its VM class: the profiling session (tools, facts, calibration), a HammerDB TPROC-C database, the
old copy, a stretch of workload, then a pg_basebackup copy while HammerDB runs (with the PostgreSQL poller) and
both pgdelta copies (server stopped, as the bench runs them today), each with the full profiling, and finally
the analysis. Containers share the laptop's kernel, so disk and CPU counters are the laptop VM's as a whole;
this checks that every piece is produced and read, not what the cloud will measure.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bench import config, gcp
from bench.monitor import analyze
from bench.monitor.session import Monitor

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
IMAGE, NET = 'pgdmon-selftest', 'pgdmon'
HDB = 'tpcorg/hammerdb:latest'
PASSWORD = 'selftest'


class DockerVM:
    """bench.gcp.VM's interface over `docker exec` (user bench, login shell so ~ and PATH are as on a VM)."""

    def __init__(self, name):
        self.name, self.zone = name, 'local'
        self.ip = subprocess.run(['docker', 'inspect', '-f', f'{{{{.NetworkSettings.Networks.{NET}.IPAddress}}}}',
                                  name], capture_output=True, text=True, check=True).stdout.strip()

    def ssh_argv(self, command):
        return ['docker', 'exec', '-u', 'bench', '-w', '/home/bench', self.name, 'bash', '-lc', command]

    def ssh(self, command, check=True, timeout=None):
        out = subprocess.run(self.ssh_argv(command), capture_output=True, text=True, timeout=timeout)
        if check and out.returncode:
            raise RuntimeError(f'{self.name}: `{command[:80]}` failed: {out.stderr.strip()[-600:]}')
        return out.stdout

    def popen(self, command, **kw):
        return subprocess.Popen(self.ssh_argv(command), **kw)

    def scp_to(self, local, remote):
        subprocess.run(['docker', 'cp', str(local), f'{self.name}:{remote}'], check=True, capture_output=True)

    def scp_from(self, remote, local):
        subprocess.run(['docker', 'cp', f'{self.name}:{remote}', str(local)], check=True, capture_output=True)


def docker(*args, check=True):
    return subprocess.run(['docker', *args], capture_output=True, text=True, check=check)


def hammerdb(src_ip, script, env, detach=False, name=None):
    """HammerDB's official image running one of the repo's TCL scripts, copied in (no host mount needed)."""
    name = name or f'pgdmon-hdb-{time.time_ns()}'
    docker('rm', '-f', name, check=False)
    docker('create', '--name', name, '--network', NET, '-e', f'PGBENCH_HOST={src_ip}', '-e', f'PGBENCH_PASS={PASSWORD}',
           *[x for k, v in env.items() for x in ('-e', f'{k}={v}')], HDB, './hammerdbcli', 'auto', f'/tmp/{script}')
    docker('cp', str(REPO / 'benchmarks' / 'workloads' / 'hammerdb' / script), f'{name}:/tmp/{script}')
    if detach:
        return docker('start', name)
    try:
        out = docker('start', '-a', name, check=False)
        if out.returncode or 'COMPLETE' not in out.stdout + out.stderr:
            raise RuntimeError(f'HammerDB {script} failed: {(out.stdout + out.stderr)[-800:]}')
        return out
    finally:
        docker('rm', '-f', name, check=False)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--warehouses', type=int, default=4)
    ap.add_argument('--keep', action='store_true', help='leave the containers running')
    ap.add_argument('--out', type=Path, default=None)
    ap.add_argument('--hammer', action='store_true', help="test bench/hammer.py's session instead")
    ap.add_argument('--case', default='failover', choices=('failover', 'upgrade'))
    a = ap.parse_args(argv)
    log = lambda m: print(time.strftime('%H:%M:%S'), m, flush=True)
    run_dir = a.out or Path(tempfile.mkdtemp(prefix='pgdmon-'))
    run_dir.mkdir(parents=True, exist_ok=True)
    log(f'run directory {run_dir}')
    docker('build', '-q', '-t', IMAGE, str(HERE))
    docker('network', 'create', NET, check=False)
    names = ('pgdmon-src', 'pgdmon-dst')
    for name in names:
        docker('rm', '-f', name, check=False)
        docker('volume', 'rm', '-f', f'{name}-data', check=False)
        docker('run', '-d', '--init', '--shm-size=4g', '--name', name, '--network', NET, '--privileged',
               '-v', f'{name}-data:/data',
               IMAGE, 'sleep', 'infinity')  # --init: an init that reaps exited processes, as systemd does on a VM
    src, dst = DockerVM(names[0]), DockerVM(names[1])
    PG = gcp.PGBIN
    try:
        tarball = run_dir / 'code.tgz'
        gcp._code_tarball(tarball)
        for vm in (src, dst):
            vm.scp_to(tarball, '/tmp/code.tgz')
            vm.ssh('sudo chown bench /data && mkdir -p ~/pgd && tar -xzf /tmp/code.tgz -C ~/pgd && '
                   '(mountpoint -q /sys/kernel/tracing || sudo mount -t tracefs nodev /sys/kernel/tracing)')
        tarball.unlink()
        if a.hammer:
            return hammer_session(a, src, dst, run_dir, log)
        cfg = config.load({'where': 'gcp', 'machine': 'n2-standard-4', 'disk_gb': 50, 'scale': 1,
                           'monitor': {'cloud_metrics': False, 'pagediff': True, 'verify_backup': True}})
        mon = Monitor(cfg.monitor, psql=f'{PG}/psql')
        started = time.time()
        log('profiling session: tools, facts, calibration …')
        gcp._monitor_session(mon, cfg, src, dst, run_dir)
        log(f'  took {time.time() - started:.0f} s; calibration: '
            f"{json.dumps(json.loads((run_dir / 'calibration.json').read_text()).get('disk', {}))[:200]}")
        log('source database: initdb, HammerDB schema …')
        src.ssh(f"""set -e
{PG}/initdb -D /data/S -U postgres --data-checksums -A trust -E UTF8 --locale=C.UTF-8 > /dev/null
echo "listen_addresses = '*'" >> /data/S/postgresql.conf
printf 'host all all 0.0.0.0/0 trust\\nhost replication all 0.0.0.0/0 trust\\n' >> /data/S/pg_hba.conf
{PG}/pg_ctl -D /data/S -l /data/S.log -w start -o '-p 5432 -c unix_socket_directories=/tmp' > /dev/null
{PG}/psql -h /tmp -U postgres -qc "ALTER USER postgres PASSWORD '{PASSWORD}'"
{PG}/pgbench -i -s 1 -h /tmp -U postgres postgres > /dev/null 2>&1""")
        t = time.time()
        hammerdb(src.ip, 'build_schema.tcl', {'TPCC_WAREHOUSES': a.warehouses, 'TPCC_BUILD_VU': 4})
        psql = f'{PG}/psql -h /tmp -U postgres -qAt'
        src.ssh(f'{psql} tpcc -c "VACUUM (FREEZE, ANALYZE)" && {psql} postgres -c CHECKPOINT')
        log(f'  HammerDB build of {a.warehouses} warehouses took {time.time() - t:.0f} s; database '
            f"{int(src.ssh('du -sb /data/S | cut -f1').split()[0]) / 1e9:.2f} GB")
        dst.ssh(f'{PG}/pg_basebackup -h {src.ip} -U postgres -D /data/B -X stream -c fast')
        log('old copy taken; one minute of TPROC-C to change it …')
        hammerdb(src.ip, 'run_timed.tcl', {'TPCC_VU': 4, 'TPCC_RAMPUP': 0, 'TPCC_DURATION': 1})
        src.ssh(f'{psql} postgres -c "UPDATE pgbench_accounts SET abalance = abalance + 7 WHERE aid <= 1000"')
        src.ssh(mon.facts('source', PG, gcp._commit(), conn='host=/tmp user=postgres dbname=postgres'))
        src.scp_from('/data/mon/facts-source.json', run_dir / 'facts-source.json')
        total = int(src.ssh('du -sb /data/S | cut -f1').split()[0])
        lanes = [{'id': 'pg_basebackup', 'method': 'pg_basebackup'}, {'id': 'pgdelta', 'method': 'pgdelta'},
                 {'id': 'pgdelta-inplace', 'method': 'pgdelta-inplace'}]
        running, expect, load = True, None, None
        for lane in lanes:
            lane_id, path = lane['id'], run_dir / f"events-{lane['id']}.jsonl"
            if lane['method'] == 'pg_basebackup':
                load = hammerdb(src.ip, 'run_timed.tcl', {'TPCC_VU': 4, 'TPCC_RAMPUP': 0, 'TPCC_DURATION': 3},
                                detach=True, name='pgdmon-load')
                time.sleep(20)
            elif running:
                docker('rm', '-f', 'pgdmon-load', check=False)
                src.ssh(f'{PG}/pg_ctl -D /data/S -m fast -w stop > /dev/null')
                running = False
                # The copies are checked against the stopped source.
                src.ssh(f"{PG}/pg_ctl -D /data/S -l /data/S.log -w start -o '-p 5432 -c unix_socket_directories=/tmp "
                        f"-c listen_addresses=' > /dev/null")
                expect = src.ssh(f'{psql} postgres -c "SELECT count(*), sum(abalance) FROM pgbench_accounts"').strip()
                src.ssh(f'{PG}/pg_ctl -D /data/S -m fast -w stop > /dev/null')
            if lane['method'] == 'pgdelta-inplace':
                dst.ssh('rm -rf /data/Bw && cp -a /data/B /data/Bw')
            log(f'lane {lane_id} …')
            for vm, role, peer in ((src, 'source', dst.ip), (dst, 'dest', src.ip)):
                vm.ssh('sync; echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null')
                vm.ssh(mon.start(role, lane_id, peers=[peer]))
            if running:
                src.ssh(mon.start_pgpoll(lane_id))
            time.sleep(1.0)
            t = time.time()
            if lane['method'] == 'pg_basebackup':
                times, result = gcp._lane_pg_basebackup(src, dst, path, lane_id)
            else:
                times, result = gcp._lane_pgdelta(src, dst, path, lane, run_dir, total, expect, mon)
            log(f"  copy {result['elapsed']} s{'' if 'match' not in result else ', copy matches' if result['match'] else ', COPY MISMATCH'}")
            t = time.time()
            gcp._monitor_lane_end(mon, cfg, src, dst, lane, times, path, run_dir, inplace_target='/data/Bw')
            log(f'  stopping, folding and fetching the profiling took {time.time() - t:.0f} s')
        docker('rm', '-f', 'pgdmon-load', check=False)
        log('analysis …')
        for lane in analyze.analyze(run_dir):
            files = sorted(p.name for p in (run_dir / 'lanes' / lane['lane']).iterdir())
            print(json.dumps({'lane': lane['lane'], 'elapsed_s': lane['elapsed_s'], 'phases': lane['phases'],
                              'best_possible': lane['best_possible'], 'bottleneck': lane['bottleneck_share'],
                              'profiles': {k: v['samples'] for k, v in lane['profiles'].items()},
                              'walsender_waits': lane['postgres']['walsender_waits'],
                              'session_waits': lane['postgres']['session_waits'], 'files': files}, indent=1))
        log(f'report: {run_dir / "profile.html"}')
        return 0
    finally:
        if not a.keep:
            docker('rm', '-f', 'pgdmon-load', *names, check=False)
            for name in names:
                docker('volume', 'rm', '-f', f'{name}-data', check=False)


def hammer_session(a, src, dst, run_dir, log):
    """bench/hammer.py's session, as the cloud runs it, at a laptop size: HammerDB runs here in Docker."""
    from bench import hammer
    cfg = config.load({'where': 'gcp', 'workload': 'hammerdb', 'machine': 'n2-standard-4', 'disk_gb': 10,
                       'methods': ['pg_basebackup', 'pgdelta', 'pgdelta-inplace'],
                       'monitor': {'cloud_metrics': False, 'pagediff': True},
                       'hammerdb': {'case': a.case, 'warehouses': a.warehouses, 'build_vus': 4, 'vus': 4,
                                    'gap_minutes': 1.0, 'before_minutes': 0.5, 'after_minutes': 0.5,
                                    'checks': ['consistency', 'amcheck'], 'pgdelta_jobs': 2,
                                    'pg': {'shared_buffers': '256MB', 'effective_cache_size': '1GB',
                                           'max_wal_size': '1GB', 'max_connections': 100}}})
    local = lambda command: subprocess.run(['bash', '-c', command], capture_output=True, text=True, check=True).stdout
    driver = hammer.Driver(local, str(REPO / 'benchmarks' / 'workloads' / 'hammerdb'), network=NET, sudo=False)
    mon = Monitor(cfg.monitor, psql=f'{gcp.PGBIN}/psql')
    started = time.time()
    facts = hammer.session(cfg, src, dst, driver, run_dir, log, None, mon, gcp, trusted=['172.16.0.0/12'])
    log(f'session took {time.time() - started:.0f} s; analysis …')
    gcp._monitor_finish(mon, cfg, [], facts['lane_ends'], run_dir, log)
    write = {k: facts[k] for k in ('case', 'build_s', 'database_bytes', 'old_copy_s', 'snapshot_s')}
    print(json.dumps(write))
    for lane in json.loads((run_dir / 'profile.json').read_text())['lanes']:
        print(json.dumps({'lane': lane['lane'], 'elapsed_s': lane['elapsed_s'], 'check': lane['check'],
                          'workload': lane['workload'], 'timing': lane['timing'],
                          'phases': [(p['phase'], p['seconds']) for p in lane['phases']],
                          'pagediff': (lane.get('pagediff') or {}).get('changed_share')}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
