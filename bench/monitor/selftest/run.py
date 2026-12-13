"""A laptop test of the profiling, through the cloud runner's own code: two containers stand in for the VMs.

    python -m bench.monitor.selftest.run [--warehouses 4] [--keep]
    python -m bench.monitor.selftest.run --hammer [--case failover|upgrade]   (the HammerDB run, bench/hammer.py)
    python -m bench.monitor.selftest.run --hammer --fail walsender|watchdog   (a copy made to fail: is the evidence kept?)
    python -m bench.monitor.selftest.run --hammer --snapshot [--change 0.05]  (a snapshot run: hammer.snap_session)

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

from bench import config, cost, gcp
from bench.monitor import analyze
from bench.monitor.session import OFFCPU_COMMS_UNDER_LOAD, Monitor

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
    ap.add_argument('--fail', choices=('walsender', 'watchdog'),
                    help="make the pg_basebackup copy fail (its server connection cut, or the free-space watchdog's "
                         "floor raised) and check that the evidence is kept")
    ap.add_argument('--snapshot', action='store_true',
                    help='with --hammer: a snapshot run (one saved database on both sides, the link capped)')
    ap.add_argument('--change', type=float, default=0.10, help='the snapshot run\'s change target (share of pages)')
    ap.add_argument('--link', default='1gbit', help="the snapshot run's cap between the containers")
    ap.add_argument('--vus', type=int, default=1, help="the snapshot run's HammerDB users")
    ap.add_argument('--local-ssd', action='store_true',
                    help="the snapshot run's local SSD setup: the saved database starts in /snap and is copied "
                         "onto /data (standing in for the striped local SSDs) before the run")
    ap.add_argument('--pageclass', action='store_true',
                    help="with --snapshot: pgdelta in place only, and hammerdb.pageclass: when the meter fires the "
                         "pages are classified against the old copy instead of copied (bench/monitor/pageclass.py)")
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
        docker('volume', 'rm', '-f', f'{name}-data', f'{name}-spare', check=False)
        docker('run', '-d', '--init', '--shm-size=4g', '--name', name, '--network', NET, '--privileged',
               '-v', f'{name}-data:/data', '-v', f'{name}-spare:/spare',  # the spare disk: its own volume
               IMAGE, 'sleep', 'infinity')  # --init: an init that reaps exited processes, as systemd does on a VM
    src, dst = DockerVM(names[0]), DockerVM(names[1])
    PG = gcp.PGBIN
    try:
        tarball = run_dir / 'code.tgz'
        gcp._code_tarball(tarball)
        for vm in (src, dst):
            vm.scp_to(tarball, '/tmp/code.tgz')
            vm.ssh('sudo chown bench /data /spare && mkdir -p ~/pgd && tar -xzf /tmp/code.tgz -C ~/pgd && '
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
                docker('volume', 'rm', '-f', f'{name}-data', f'{name}-spare', check=False)


def hammer_session(a, src, dst, run_dir, log):
    """bench/hammer.py's session, as the cloud runs it, at a laptop size: HammerDB runs here in Docker."""
    from bench import hammer
    cfg = config.load({'where': 'gcp', 'workload': 'hammerdb', 'machine': 'n2-standard-4', 'disk_gb': 10,
                       'spare_disk_gb': 10,
                       'methods': ['pg_basebackup'] if a.fail else ['pg_basebackup', 'pgdelta', 'pgdelta-inplace'],
                       'monitor': {'cloud_metrics': False, 'pagediff': True},
                       'hammerdb': {'case': a.case, 'warehouses': a.warehouses, 'build_vus': 4, 'vus': 4,
                                    'gap_minutes': 1.0, 'before_minutes': 0.5, 'after_minutes': 0.5,
                                    'checks': ['consistency', 'amcheck'], 'pgdelta_jobs': 2,
                                    'pg': {'shared_buffers': '256MB', 'effective_cache_size': '1GB',
                                           'max_wal_size': '1GB', 'max_connections': 100}}})
    local = lambda command: subprocess.run(['bash', '-c', command], capture_output=True, text=True, check=True).stdout
    driver = hammer.Driver(local, str(REPO / 'benchmarks' / 'workloads' / 'hammerdb'), network=NET, sudo=False)
    mon = Monitor(cfg.monitor, psql=f'{gcp.PGBIN}/psql', offcpu_comms=OFFCPU_COMMS_UNDER_LOAD)
    started = time.time()
    if a.fail:
        return hammer_failure(a, cfg, src, dst, driver, mon, run_dir, log)
    if a.snapshot:
        return hammer_snapshot(a, src, dst, driver, run_dir, log)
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


def hammer_snapshot(a, src, dst, driver, run_dir, log):
    """bench/hammer.py's snapshot run at a laptop size: the database built once on the source (as
    bench/hammer_build.py does) and copied to the destination's /data, as both cloud disks start from one
    snapshot; then hammer.snap_session with the link between them capped (1 Gbit/s by default)."""
    from bench import hammer
    pg = {'shared_buffers': '256MB', 'effective_cache_size': '1GB', 'max_wal_size': '1GB', 'max_connections': 100}
    cfg = config.load({'where': 'gcp', 'workload': 'hammerdb', 'machine': 'n2-standard-4', 'disk_gb': 10,
                       'local_ssds': 2 if a.local_ssd else 0,
                       'link': a.link, 'methods': ['pgdelta-inplace'] if a.pageclass else ['pg_basebackup', 'pgdelta-inplace'],
                       'monitor': {'cloud_metrics': False, **({'enabled': False} if a.pageclass else {})},
                       'hammerdb': {'snapshot': 'pgd-selftest', 'warehouses': a.warehouses, 'build_vus': 4, 'vus': a.vus,
                                    'rampup_minutes': 1, 'baseline_minutes': 0.5, 'after_minutes': 0.5,
                                    'change_target': a.change, 'first_reading_s': 3.0, 'meter_minutes': 0.25,
                                    'warmup_max_minutes': 10.0,
                                    'wal_link_max': 0.9, 'checks': ['consistency', 'amcheck'], 'pgdelta_jobs': 2,
                                    'pageclass': a.pageclass, 'pg': pg}})
    h, PG = cfg.hammerdb, hammer.PG17
    cap = cost.link_mbps(a.link) * 8  # Mbit/s
    settings = '\\n'.join(f'{k} = {v}' for k, v in h['pg'].items())
    log(f"the saved database: {a.warehouses} warehouses, vacuumed and frozen, stopped cleanly …")
    src.ssh(f"""set -e
{PG}/initdb -D /data/S -U postgres --data-checksums -A trust -E UTF8 --locale=C.UTF-8 > /dev/null
printf "listen_addresses = '*'\\n{settings}\\n" >> /data/S/postgresql.conf
printf 'host all all 172.16.0.0/12 trust\\n' >> /data/S/pg_hba.conf""")
    hammer._start(src, PG, '/data/S')
    src.ssh(f"{hammer._psql(PG)} -c \"ALTER USER postgres PASSWORD '{hammer.PASSWORD}'\"")
    driver.start('pgd-build', 'build_schema.tcl', {'PGBENCH_HOST': src.ip, 'PGBENCH_PASS': hammer.PASSWORD,
                                                   'TPCC_WAREHOUSES': a.warehouses, 'TPCC_BUILD_VU': 4}, h['image'])
    out = driver.wait('pgd-build', timeout=3600)
    driver.stop('pgd-build')
    if 'SCHEMA BUILD COMPLETED' not in out:
        raise RuntimeError(f'the HammerDB build did not complete: {out[-600:]}')
    src.ssh(f'{hammer._psql(PG, db="tpcc")} -c "VACUUM (FREEZE, ANALYZE)" && {hammer._psql(PG)} -c CHECKPOINT')
    hammer._stop(src, PG, '/data/S')
    subprocess.run(f'docker exec -u bench {src.name} tar -C /data -cf - S | docker exec -i -u bench {dst.name} '
                   f'tar -C /data -xf -', shell=True, check=True)
    if a.local_ssd:  # as on a VM with local SSDs: the restored disk is /snap, and /data starts empty
        for vm in (src, dst):
            vm.ssh('sudo mkdir -p /snap && sudo chown bench /snap && mv /data/S /snap/S')
    mon = Monitor(cfg.monitor, psql=f'{gcp.PGBIN}/psql', offcpu_comms=OFFCPU_COMMS_UNDER_LOAD)
    started = time.time()
    facts = hammer.snap_session(cfg, src, dst, driver, run_dir, log, None, mon, gcp, trusted=['172.16.0.0/12'])
    log(f'snapshot session took {time.time() - started:.0f} s; analysis …')
    if a.pageclass:
        return pageclass_checks(facts, run_dir, log)
    gcp._monitor_finish(mon, cfg, [], facts['lane_ends'], run_dir, log)
    behind = {k: lane['timing']['behind'] for k, lane in facts['lanes'].items()}
    warm = behind['pgdelta-inplace']['meter']
    inplace = facts['lanes']['pgdelta-inplace']
    sent_share = inplace['pages_sent'] / (inplace['pages_sent'] + inplace['pages_reused'])
    print(json.dumps({'link_mbit_s': facts['link_mbit_s'], 'preread': facts['preread'],
                      'pages_sent_share': round(sent_share, 4),
                      'behind': {k: {'cut': b['cut'], 'outage_s': b['outage_s'], 'at_copy': b.get('at_copy'),
                                     'start_wal': facts['lanes'][k].get('start_wal'),
                                     **{x: b['meter'][x] for x in ('reason', 'copy_s', 'predicted_share', 'readings')}}
                                 for k, b in behind.items()}}))
    live = json.loads((run_dir / 'live.json').read_text())
    lanes = {lane['lane']: lane for lane in json.loads((run_dir / 'profile.json').read_text())['lanes']}
    for lane_id, lane in lanes.items():
        print(json.dumps({'lane': lane_id, 'elapsed_s': lane['elapsed_s'], 'check': lane['check'],
                          'workload': lane['workload'], 'phases': [(p['phase'], p['seconds']) for p in lane['phases']]}))
    checks = {
        f'link capped near {a.link} both ways': all(0.75 * cap < v < 1.05 * cap for v in facts['link_mbit_s'].values()),
        'both copies pass their checks': all(facts['lanes'][k]['check'].get('ok') for k in facts['lanes']),
        'the meter read the WAL summaries': len(warm['readings']) >= 1 and warm['readings'][-1]['share'] > 0,
        'the destination followed until the cut, in both lanes': all(b['cut']['catchup_s'] >= 0 for b in behind.values()),
        'the share at each copy was counted': all(b.get('at_copy', {}).get('pages', 0) > 0 for b in behind.values()),
        'the summaries counted start at the cut and end at the copy': all(
            (b.get('at_copy') or {}).get('from') == b['cut']['redo']
            and (b.get('at_copy') or {}).get('to') == facts['lanes'][k].get('start_wal') for k, b in behind.items()),
        'the viewer got the lanes and new orders': live.get('phase') == 'done' and len(live.get('orders', [])) >= 2,
        'pgdelta sent part of the copy, not all': 0 < sent_share < 1,
        'the slowdown has a baseline': all((lanes[k]['workload'] or {}).get('before_commits_s')
                                           and (lanes[k]['workload'] or {}).get('baseline') for k in lanes),
        'the old copy was used up in order': list(facts['lanes']) == ['pgdelta-inplace', 'pg_basebackup'],
    }
    if a.local_ssd:
        stage = facts.get('stage', {})
        checks['both VMs copied the whole saved database onto /data'] = (
            len(stage) == 2 and stage['source']['bytes'] == stage['dest']['bytes'] > 0)
        print(json.dumps({'stage': stage}))
    for name, ok in checks.items():
        log(f"  {'ok  ' if ok else 'FAIL'} {name}")
    return 0 if all(checks.values()) else 1


def pageclass_checks(facts, run_dir, log):
    """hammerdb.pageclass at a laptop size: the lane classified the pages instead of copying them."""
    lane = facts['lanes']['pgdelta-inplace']
    pc, behind = lane['pageclass'], lane['timing']['behind']
    print(json.dumps({k: pc[k] for k in ('pages', 'identical', 'changed', 'excess', 'new', 'changed_but_identical',
                                         'summary_lsn_disagreements', 'levels_cumulative', 'cut_with_level4_mask')}))
    print(json.dumps({'at_stop': behind.get('at_copy'), 'moved_s': lane['timing']['pageclass']['moved_s']}))
    checks = {
        'the negative control passed on the source\'s own pages': pc['selftest_cases'] == 9,
        'the report was fetched into the lane': (run_dir / 'lanes' / 'pgdelta-inplace' / 'pageclass.json').exists(),
        'every page is counted once': pc['pages'] == pc['identical'] + pc['changed'] + pc['excess'] + pc['new'],
        'some pages changed since the cut': pc['changed'] > 0,
        'the share at the stop was counted from the cut': (behind.get('at_copy') or {}).get('from') == behind['cut']['redo'],
        'relation names were joined': any(r.get('name') for r in pc['by_relation']) if pc['by_relation'] else True,
    }
    for name, ok in checks.items():
        log(f"  {'ok  ' if ok else 'FAIL'} {name}")
    return 0 if all(checks.values()) else 1


def hammer_failure(a, cfg, src, dst, driver, mon, run_dir, log):
    """The pg_basebackup copy made to fail, then a check that the run kept what explains it."""
    import threading
    from bench import hammer
    psql = f'{gcp.PGBIN}/psql -h /tmp -U postgres -qAt postgres'
    stop = threading.Event()
    if a.fail == 'watchdog':  # any real disk is below a 99.9% floor: the watchdog must stop the copy
        hammer.FREE_FLOOR, hammer.WATCH_EVERY = 0.999, 0.5
    else:
        def cut():  # once the timed copy starts (it writes /data/full), the server ends its connection
            while not stop.is_set() and dst.ssh('test -d /data/full && echo yes', check=False).strip() != 'yes':
                time.sleep(0.05)
            while not stop.is_set():
                out = src.ssh(f"{psql} -c \"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                              f"WHERE backend_type = 'walsender'\"", check=False)
                if 't' in out.split():
                    log('  (cut pg_basebackup\'s connection on the source)')
                    return
                time.sleep(0.05)

        threading.Thread(target=cut, daemon=True).start()
    facts, error = {}, None
    try:
        hammer.session(cfg, src, dst, driver, run_dir, log, None, mon, gcp, trusted=['172.16.0.0/12'], facts=facts)
    except Exception as exc:
        error = str(exc)
    finally:
        stop.set()
    log(f'the session raised: {error}')
    lane = run_dir / 'lanes' / 'pg_basebackup'
    expected = {
        'the copy failed': error is not None,
        'the reason names the cause': bool(error) and (('watchdog' in error) if a.fail == 'watchdog'
                                                      else ('pg_basebackup failed' in error and 'printed no error' not in error)),
        'pg_basebackup\'s output kept': (run_dir / 'events-pg_basebackup.stderr').exists(),
        'failure evidence for both VMs': all((run_dir / 'failure' / f'{r}-{k}.txt').exists()
                                             for r in ('source', 'dest') for k in hammer.SALVAGE),
        'free space in the evidence': '/spare' in (run_dir / 'failure' / 'source-disk.txt').read_text()
        if (run_dir / 'failure' / 'source-disk.txt').exists() else False,
        'PostgreSQL log in the evidence': 'S.log' in (run_dir / 'failure' / 'source-postgres-logs.txt').read_text()
        if (run_dir / 'failure' / 'source-postgres-logs.txt').exists() else False,
        'profiling fetched': (lane / 'host-source.jsonl').exists() and (lane / 'host-dest.jsonl').exists(),
        'free space sampled': '"df"' in (lane / 'host-source.jsonl').read_text()
        if (lane / 'host-source.jsonl').exists() else False,
        'PostgreSQL poller fetched': (lane / 'pg-source.jsonl').exists(),
        'new orders polled': '"orders"' in (lane / 'orders-source.jsonl').read_text()
        if (lane / 'orders-source.jsonl').exists() else False,
        'HammerDB log kept': (lane / 'hammerdb.log').exists(),
        'meta marks the lane failed': (lane / 'meta.json').exists() and json.loads((lane / 'meta.json').read_text()).get('failed'),
        'the lane end is recorded': len(facts.get('lane_ends', [])) == 1,
    }
    try:
        lanes = analyze.analyze(run_dir)
        expected['the analysis reads the failed lane'] = bool(lanes)
        if lanes:
            print(json.dumps({'workload': lanes[0]['workload'], 'disk_free': lanes[0]['disk_free']}))
    except Exception as exc:
        expected['the analysis reads the failed lane'] = False
        log(f'analysis failed: {exc}')
    for what, ok in expected.items():
        log(f"  {'ok  ' if ok else 'FAIL'} {what}")
    return 0 if all(expected.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
