"""Cloud runs with a real workload: HammerDB TPROC-C on a third VM while each copy runs.

The design (agreed November 27, 2026; bench/monitor for the profiling):
  - Three VMs: the source and the destination (database machines, n2-highmem-16 in the agreed setup) and a
    HammerDB driver in the source's zone. Cases (AlloyDB Omni's pg_basebackup paths):
      failover  the destination is in another zone of the same region (the standby rebuilt after a failover)
      dr        the destination is in another region (the disaster-recovery copy re-seeded)
      upgrade   the source is upgraded to PostgreSQL 18 after the old copy is taken; the old copy stays 17
  - The source is a HammerDB TPROC-C database (3,200 warehouses, about 400 GB with its WAL, in the agreed
    setup), vacuumed and frozen after the build, so later page changes come from the workload, not from first
    reads of a fresh load. The destination's old copy B is taken with pg_basebackup; the source's state then is
    kept (S0).
  - Disks: each database VM has its working disk at /data (the copies run there) and a spare disk at /spare
    that only holds the pristine copies, S0 on the source and B on the destination, idle while a copy runs. With
    both on /data, the source's disk held S0 and S (two full databases) and filled during the first full-size run.
  - Each copy (lane) starts from the same place: the source reset from S0 and, for pgdelta in place, a fresh
    copy of B (both full copies, no reflinks). Caches are dropped, the server starts, and HammerDB runs for the gap
    (the old copy falling behind), then `before` minutes more, then the copy runs with HammerDB still running,
    then `after` minutes. The slowdown compares commits per second during the copy with the `before` window;
    new orders per minute are polled from the database too (Google publishes that number for this setup).
  - Safety: a watchdog checks both VMs' free space on /data every 30 s during a copy and stops the copy below
    10%, so a filling disk fails the run in minutes with the reason. Any failure keeps the evidence before the
    VMs go: the copy's own output, the profiling so far, PostgreSQL's logs, free space and the kernel log.
  - Methods: pg_basebackup (-X stream, fast checkpoint) and pgdelta reading the running server (live mode,
    fast checkpoint), in place and optionally as a new copy.
  - Correctness: each copy is started (recovering from its WAL) and must pass TPC-C's consistency conditions
    (warehouse and district year-to-date totals; next order ids against the orders and new-order tables; order
    line counts), and optionally pg_amcheck.

`hammerdb` options (RunConfig.hammerdb): see DEFAULTS.
"""
from __future__ import annotations

import json
import re
import secrets
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import cost, engine
from bench.config import RunConfig
from bench.monitor.session import Monitor, write_json
from bench.steps import no_steps

SPARE = '/spare'      # the spare disk: the pristine copies S0 (source) and B (destination), idle during copies
S0, B = f'{SPARE}/S0', f'{SPARE}/B'
FREE_FLOOR = 0.10     # the watchdog stops a copy when /data has less free than this share of the disk
WATCH_EVERY = 30.0    # seconds between its checks
PG17 = '/usr/lib/postgresql/17/bin'
PG18 = '/usr/lib/postgresql/18/bin'
CASES = ('failover', 'dr', 'upgrade')
DEFAULTS = {
    'case': 'failover',
    'warehouses': 3200, 'build_vus': 64, 'vus': 256,
    'gap_minutes': 10.0, 'before_minutes': 5.0, 'after_minutes': 5.0,
    'driver_machine': 'n2-standard-16',
    'image': 'tpcorg/hammerdb:latest',
    'checks': ['consistency'],                      # and/or 'amcheck'
    'pg': {'max_connections': 400, 'shared_buffers': '32GB', 'effective_cache_size': '96GB',
           'max_wal_size': '64GB', 'checkpoint_timeout': '15min'},
    'pgdelta_jobs': 8,
    'snapshots': None,        # {'s0': name, 'b': name}: start from a saved database instead of building it
    'save_snapshots': False,  # after the old copy, save the spare disks (S0, B) as snapshots for later runs
}
SNAPSHOT = re.compile(r'^[a-z]([-a-z0-9]{0,61}[a-z0-9])?$')
PASSWORD = 'pgd-hammer'  # the throwaway cluster's superuser password; HammerDB's scripts refuse an empty one
CONSISTENCY = """SELECT json_build_object(
 'warehouse_ytd', (SELECT count(*) FROM warehouse w WHERE w.w_ytd <> (SELECT sum(d.d_ytd) FROM district d
     WHERE d.d_w_id = w.w_id)),
 'next_order_id', (SELECT count(*) FROM district d WHERE d.d_next_o_id - 1 <> (SELECT max(o.o_id) FROM orders o
     WHERE o.o_w_id = d.d_w_id AND o.o_d_id = d.d_id)),
 'new_order_span', (SELECT count(*) FROM (SELECT max(no_o_id) - min(no_o_id) + 1 AS span, count(*) AS n
     FROM new_order GROUP BY no_w_id, no_d_id) x WHERE span <> n),
 'order_lines', (SELECT count(*) FROM (SELECT o_w_id, o_d_id, sum(o_ol_cnt) AS s FROM orders GROUP BY 1, 2) a
     JOIN (SELECT ol_w_id, ol_d_id, count(*) AS n FROM order_line GROUP BY 1, 2) b
     ON a.o_w_id = b.ol_w_id AND a.o_d_id = b.ol_d_id WHERE a.s <> b.n),
 'districts', (SELECT count(*) FROM district))"""


def options(given: dict | None) -> dict:
    given = dict(given or {})
    unknown = set(given) - set(DEFAULTS)
    if unknown:
        raise ValueError(f'hammerdb: unknown options {", ".join(sorted(unknown))}; known: {", ".join(DEFAULTS)}')
    out = {**DEFAULTS, **given, 'pg': {**DEFAULTS['pg'], **given.get('pg', {})}}
    if out['case'] not in CASES:
        raise ValueError(f'hammerdb: case must be one of {CASES}')
    for key in ('warehouses', 'build_vus', 'vus', 'pgdelta_jobs'):
        if not isinstance(out[key], int) or out[key] < 1:
            raise ValueError(f'hammerdb: {key} must be a positive whole number')
    for key in ('gap_minutes', 'before_minutes', 'after_minutes'):
        if not isinstance(out[key], (int, float)) or out[key] < 0:
            raise ValueError(f'hammerdb: {key} must be zero or more minutes')
    if out['before_minutes'] > out['gap_minutes']:
        raise ValueError('hammerdb: the before window is part of the gap, so it cannot be longer')
    if any(c not in ('consistency', 'amcheck') for c in out['checks']):
        raise ValueError("hammerdb: checks are 'consistency' and 'amcheck'")
    if any(not re.match(r'^[a-z_]+$', k) or not re.match(r'^[A-Za-z0-9.]+$', str(v)) for k, v in out['pg'].items()):
        raise ValueError('hammerdb: pg settings are name = value, letters, digits and dots')
    snaps = out['snapshots']
    if snaps is not None and (not isinstance(snaps, dict) or set(snaps) != {'s0', 'b'}
                              or not all(isinstance(v, str) and SNAPSHOT.match(v) for v in snaps.values())):
        raise ValueError("hammerdb: snapshots is {'s0': name, 'b': name}, Google snapshot names")
    if not isinstance(out['save_snapshots'], bool):
        raise ValueError('hammerdb: save_snapshots is true or false')
    return out


# ---- the HammerDB driver ---------------------------------------------------------------------------------------

class Driver:
    """HammerDB in its official container on the driver VM (cloud) or this computer (the laptop test). Each
    script from benchmarks/workloads/hammerdb is copied into its container, so nothing is bind-mounted."""

    def __init__(self, run, script_dir, network='host', sudo=True):
        self.run, self.script_dir, self.network = run, script_dir, network
        self.docker = 'sudo docker' if sudo else 'docker'

    def start(self, name, script, env, image):
        envs = ' '.join(f'-e {k}={v}' for k, v in env.items())
        self.run(f'{self.docker} rm -f {name} > /dev/null 2>&1; '
                 f'{self.docker} create --name {name} --network {self.network} {envs} {image} '
                 f'./hammerdbcli auto /tmp/{script} > /dev/null && '
                 f'{self.docker} cp {self.script_dir}/{script} {name}:/tmp/{script} && {self.docker} start {name} > /dev/null')

    def wait(self, name, timeout):
        """Until the container exits; its log and whether it said COMPLETED."""
        out = self.run(f'timeout {int(timeout)} {self.docker} wait {name}; {self.docker} logs -t {name} 2>&1')
        return out

    def logs(self, name):
        return self.run(f'{self.docker} logs -t {name} 2>&1')

    def stop(self, name):
        self.run(f'{self.docker} rm -f {name} > /dev/null 2>&1 || true')


# ---- one session (VMs given) ------------------------------------------------------------------------------------

def _psql(pgbin, port=5432, db='postgres'):
    return f'{pgbin}/psql -h /tmp -p {port} -U postgres -qAt {db}'


def _start(vm, pgbin, datadir, port=5432, extra=''):
    vm.ssh(f"{pgbin}/pg_ctl -D {datadir} -l {datadir}.log -w -t 3600 start "
           f"-o '-p {port} -c unix_socket_directories=/tmp {extra}' > /dev/null")


def _stop(vm, pgbin, datadir, check=True):
    vm.ssh(f'{pgbin}/pg_ctl -D {datadir} -m fast -w -t 600 stop > /dev/null', check=check)


def _room(vm, path):
    """(free bytes, filesystem size) for `path` on `vm`, or None if it can't be read."""
    try:
        out = vm.ssh(f'df -B1 --output=avail,size {path} | tail -1', check=False, timeout=120).split()
        return int(out[0]), int(out[1])
    except (ValueError, IndexError, OSError, subprocess.SubprocessError):
        return None


def _need_room(vm, path, need, what):
    room = _room(vm, path)
    if room and room[0] < need:
        raise RuntimeError(f'{vm.name}: {path} has {room[0] / 1e9:.0f} GB free, {what} needs about {need / 1e9:.0f} GB')


class Watchdog:
    """While a copy runs: every `every` seconds each VM's free space on /data. Below `floor` of the disk it stops
    the copy (`kill`) and keeps the reason, so a filling disk fails the run in minutes with that reason."""

    def __init__(self, vms, kill, floor=None, every=None, path='/data'):
        self.vms, self.kill, self.path = vms, kill, path
        self.floor = FREE_FLOOR if floor is None else floor
        self.every = WATCH_EVERY if every is None else every
        self.reason, self.lowest = None, {}
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._done.set()
        self._thread.join(timeout=self.every + 300)

    def _watch(self):
        while not self._done.wait(self.every):
            for vm in self.vms:
                room = _room(vm, self.path)
                if not room:
                    continue
                free, size = room
                self.lowest[vm.name] = min(free, self.lowest.get(vm.name, free))
                if size and free < self.floor * size:
                    self.reason = (f'{vm.name}: {self.path} down to {free / 1e9:.0f} GB free of {size / 1e9:.0f} GB '
                                   f'(the floor is {self.floor:.0%})')
                    self.kill()
                    return


def _kill_copy(src, dst):
    """Stop whichever copy is running (py-spy, which launched pgdelta, is left to write its profile)."""
    dst.ssh("pkill -x pg_basebackup; pkill -f '^python3 -m pgdelta receive'", check=False, timeout=120)
    src.ssh("pkill -f '^python3 -m pgdelta send'", check=False, timeout=120)


SALVAGE = {
    'disk': 'df -B1 /data /spare 2>&1; echo; ls -la /data /spare 2>&1; echo; du -sb /data/* /spare/* 2>/dev/null',
    'dmesg': 'sudo dmesg -T 2>&1 | tail -200',
    'postgres-logs': 'for f in /data/*.log; do echo "== $f"; tail -c 200000 "$f"; done 2>&1',
    'processes': 'ps -eo pid,stat,etime,pcpu,rss,args --sort=-pcpu 2>&1 | head -40',
}


def salvage(vms, run_dir: Path, log=print) -> None:
    """After a failure, before the VMs are deleted: each VM's free space and folders, kernel log, PostgreSQL's
    logs and busiest processes, into run_dir/failure/. Best effort: a VM that doesn't answer is skipped."""
    out = run_dir / 'failure'
    out.mkdir(parents=True, exist_ok=True)
    for role, vm in vms.items():
        for name, command in SALVAGE.items():
            try:
                (out / f'{role}-{name}.txt').write_text(vm.ssh(command, check=False, timeout=300))
            except Exception as exc:  # keep going: every piece saved is evidence
                (out / f'{role}-{name}.txt').write_text(f'not saved: {exc}')
    log(f'failure evidence saved in {out}')


# ---- the saved database (snapshots) -----------------------------------------------------------------------------

def snapshot_names(warehouses, tag):
    return {'s0': f'pgd-hdb{warehouses}-s0-{tag}', 'b': f'pgd-hdb{warehouses}-b-{tag}'}


def save_snapshots(cfg, src, dst, run_dir: Path, log=print, gcloud=None) -> dict:
    """Save the spare disks, S0 on the source and B on the destination, as Google snapshots, so later runs start
    from them instead of building the database and taking the old copy (`snapshots` option). Both copies are
    written once and only read afterwards (the disks are mounted noatime), so after a sync each snapshot is a
    clean copy even while the run goes on. Names, the warehouse count and PostgreSQL's version go in the labels;
    run_dir/snapshots.json keeps the record."""
    from bench import gcp
    gcloud = gcloud or gcp.gcloud
    h = cfg.hammerdb
    tag = src.name.split('-')[2] if src.name.count('-') >= 3 else re.sub(r'[^a-z0-9]', '', cfg.name.lower())[-12:]
    names = snapshot_names(h['warehouses'], tag)
    for vm in (src, dst):
        vm.ssh('sync', timeout=1800)
    size = int(src.ssh(f'du -sb {S0} | cut -f1', timeout=1800).split()[0])
    labels = f'{gcp.BASE_LABELS},pgd-warehouses={h["warehouses"]},pgd-pg=17,pgd-run={tag}'

    def snap(vm, name, what):
        log(f'saving {what} as snapshot {name} …')
        gcloud('compute', 'snapshots', 'create', name, '--source-disk', f'{vm.name}-spare',
               '--source-disk-zone', vm.zone, '--storage-location', cfg.region, '--labels', labels,
               '--description', f'pgdelta benchmark: HammerDB {h["warehouses"]} warehouses, {what}', timeout=6 * 3600)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda args: snap(*args), ((src, names['s0'], 'S0 (the source, PostgreSQL 17)'),
                                                 (dst, names['b'], 'B (the old copy)'))))
    record = {**names, 'warehouses': h['warehouses'], 'pg': 17, 'database_bytes': size, 'run': cfg.name,
              'created': time.time(), 'spare_disk_gb': cfg.spare_disk_gb, 'region': cfg.region}
    write_json(run_dir / 'snapshots.json', record)
    log(f"snapshots saved: {names['s0']}, {names['b']}")
    return record


def check_snapshots(cfg, gcloud=None) -> None:
    """Before creating VMs: each snapshot exists, is ready, holds this many warehouses and fits the spare disk."""
    from bench import gcp
    gcloud = gcloud or gcp.gcloud
    h = cfg.hammerdb
    for role, name in h['snapshots'].items():
        out = gcloud('compute', 'snapshots', 'describe', name, '--format=json(status,labels,diskSizeGb)', check=False)
        if out.returncode:
            raise RuntimeError(f'snapshot {name} ({role}) not found: {out.stderr.strip()[-200:]}')
        info = json.loads(out.stdout)
        if info.get('status') != 'READY':
            raise RuntimeError(f"snapshot {name} is {info.get('status')}, not ready")
        if str((info.get('labels') or {}).get('pgd-warehouses')) != str(h['warehouses']):
            raise RuntimeError(f"snapshot {name} holds {(info.get('labels') or {}).get('pgd-warehouses')} warehouses, "
                               f"the config asks for {h['warehouses']}")
        if int(info.get('diskSizeGb', 0)) > cfg.spare_disk_gb:
            raise RuntimeError(f"snapshot {name} came from a {info['diskSizeGb']} GB disk: spare_disk_gb must be at least that")


def session(cfg: RunConfig, src, dst, driver: Driver, run_dir: Path, log=print, steps=None,
            mon: Monitor | None = None, gcp=None, trusted=None, facts: dict | None = None) -> dict:
    """Everything after the VMs exist and PostgreSQL is installed: calibration, the HammerDB database, the old
    copy, then each lane. `gcp` is bench.gcp (its lane and profiling helpers). `trusted`: the addresses (CIDR)
    the throwaway server lets in without a password: the destination and the driver. `facts`, if given, is
    filled as the session goes, so a caller still has the lanes' end times after a failure. On a failure the
    evidence is saved (salvage) before the exception goes on."""
    from bench import gcp as gcp_module
    gcp = gcp or gcp_module
    step = steps.step if steps else no_steps
    h = cfg.hammerdb
    mon = mon or Monitor(cfg.monitor, psql=f'{PG17}/psql')
    upgrade = h['case'] == 'upgrade'
    src_bin = PG18 if upgrade else PG17
    facts = facts if facts is not None else {}
    facts.update({'case': h['case'], 'hammerdb': {k: v for k, v in h.items() if k != 'pg'}, 'pg': h['pg'],
                  'lanes': {}})
    lane_ends = facts.setdefault('lane_ends', [])
    try:
        _session(cfg, h, src, dst, driver, run_dir, log, step, mon, gcp, trusted, upgrade, src_bin, facts, lane_ends)
    except Exception:
        salvage({'source': src, 'dest': dst}, run_dir, log)
        raise
    return facts


def _session(cfg, h, src, dst, driver, run_dir, log, step, mon, gcp, trusted, upgrade, src_bin, facts, lane_ends):
    if mon.on:
        log('profiling: tools and ceilings …')
        with step('calibrate'):
            gcp._monitor_session(mon, cfg, src, dst, run_dir)
    settings = '\n'.join(f'{k} = {v}' for k, v in h['pg'].items())
    hba = ''.join(f'host all all {a} trust\\nhost replication all {a} trust\\n'
                  for a in (trusted or [f'{dst.ip}/32']))
    log(f"building the HammerDB database ({h['warehouses']} warehouses, {h['build_vus']} users) …")
    with step('build'):
        started = time.time()
        src.ssh(f"""set -e
{PG17}/initdb -D /data/S -U postgres --data-checksums -A trust -E UTF8 --locale=C.UTF-8 > /dev/null
printf "listen_addresses = '*'\\n{settings}\\n" >> /data/S/postgresql.conf
printf '{hba}' >> /data/S/pg_hba.conf""")
        _start(src, PG17, '/data/S')
        src.ssh(f"{_psql(PG17)} -c \"ALTER USER postgres PASSWORD '{PASSWORD}'\"")
        env = {'PGBENCH_HOST': src.ip, 'PGBENCH_PASS': PASSWORD, 'TPCC_WAREHOUSES': h['warehouses'],
               'TPCC_BUILD_VU': h['build_vus']}
        driver.start('pgd-build', 'build_schema.tcl', env, h['image'])
        out = driver.wait('pgd-build', timeout=24 * 3600)
        (run_dir / 'hammerdb-build.log').write_text(out)
        driver.stop('pgd-build')
        if 'SCHEMA BUILD COMPLETED' not in out:
            raise RuntimeError(f'the HammerDB build did not complete: {out[-600:]}')
        facts['build_s'] = round(time.time() - started, 1)
        src.ssh(f'{_psql(PG17, db="tpcc")} -c "VACUUM (FREEZE, ANALYZE)" && {_psql(PG17)} -c CHECKPOINT')
        facts['database_bytes'] = int(src.ssh('du -sb /data/S | cut -f1').split()[0])
        if mon.on:
            src.ssh(mon.facts('source', PG17, gcp._commit(), conn='host=/tmp user=postgres dbname=postgres'))
            src.scp_from('/data/mon/facts-source.json', run_dir / 'facts-source.json')
    log(f"database {facts['database_bytes'] / 1e9:.1f} GB built in {facts['build_s'] / 60:.0f} min; taking the old copy …")
    with step('copy'):
        started = time.time()
        _need_room(dst, SPARE, facts['database_bytes'] * 1.05, 'the old copy B')
        dst.ssh(f'rm -rf {B} && {PG17}/pg_basebackup -h {src.ip} -U postgres -D {B} -X stream -c fast',
                timeout=24 * 3600)
        facts['old_copy_s'] = round(time.time() - started, 1)
        _stop(src, PG17, '/data/S')
        if upgrade:
            log('upgrading the source to PostgreSQL 18 (the old copy stays 17) …')
            src.ssh(f"""set -e
{PG18}/initdb -D /data/S18 -U postgres --data-checksums -A trust -E UTF8 --locale=C.UTF-8 > /dev/null
cp /data/S/postgresql.conf /data/S/pg_hba.conf /data/S18/
cd /data && {PG18}/pg_upgrade -b {PG17} -B {PG18} -d /data/S -D /data/S18 -U postgres --copy > /data/upgrade.log
rm -rf /data/S && mv /data/S18 /data/S""")
        src.ssh(f'rm -rf {S0}')
        _need_room(src, SPARE, facts['database_bytes'] * 1.05, 'the source snapshot S0')
        src.ssh(f'cp -a /data/S {S0}', timeout=24 * 3600)
        facts['snapshot_s'] = round(time.time() - started - facts['old_copy_s'], 1)
    for lane in cfg.lanes():
        lane_id = lane['id']
        with step('lane:' + lane_id):
            log(f'lane {lane_id} …')
            try:
                result = _lane(cfg, h, src, dst, driver, lane, run_dir, mon, gcp, src_bin, log)
            except Exception:
                lane_ends.append(time.time())  # Google's metrics and the analysis still cover the failed copy
                raise
            facts['lanes'][lane_id] = result
            lane_ends.append(result['t1'])


def _lane(cfg, h, src, dst, driver, lane, run_dir, mon, gcp, src_bin, log):
    lane_id, method = lane['id'], lane['method']
    path = run_dir / f'events-{lane_id}.jsonl'
    timing, marks = {}, {}

    def timed(name, fn):
        started = time.time()
        fn()
        timing[name] = round(time.time() - started, 1)

    target = {'pg_basebackup': '/data/full', 'pgdelta': '/data/O', 'pgdelta-inplace': '/data/Bw'}[method]
    # Reset: the source to S0, the destination's target cleared (a fresh copy of B for in place); in parallel.
    reset_dst = f'rm -rf /data/full /data/O /data/Bw' + (f' && cp -a {B} /data/Bw' if method == 'pgdelta-inplace' else '')
    timed('reset', lambda: list(ThreadPoolExecutor(2).map(lambda pair: pair[0].ssh(pair[1], timeout=24 * 3600), (
        (src, f'rm -rf /data/S && cp -a {S0} /data/S'), (dst, reset_dst)))))
    for vm in (src, dst):
        vm.ssh('sync; echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null')
    _start(src, src_bin, '/data/S')
    gap, before, after = (60 * h[k] for k in ('gap_minutes', 'before_minutes', 'after_minutes'))
    env = {'PGBENCH_HOST': src.ip, 'PGBENCH_PASS': PASSWORD, 'TPCC_VU': h['vus'],
           'TPCC_RAMPUP': int(h['gap_minutes']), 'TPCC_DURATION': 600}
    name = f'pgd-load-{lane_id}'
    driver.start(name, 'run_timed.tcl', env, h['image'])
    marks['load_start'] = time.time()
    time.sleep(max(0.0, gap - before))
    if mon.on:
        for vm, role, peer in ((src, 'source', dst.ip), (dst, 'dest', src.ip)):
            vm.ssh(mon.start(role, lane_id, peers=[peer]))
        src.ssh(mon.start_pgpoll(lane_id, orders_conn='host=/tmp user=postgres dbname=tpcc'))
    marks['window_start'] = time.time()
    time.sleep(max(0.0, marks['load_start'] + gap - time.time()))
    marks['copy_start'] = time.time()
    try:
        with Watchdog([src, dst], lambda: _kill_copy(src, dst)) as dog:
            try:
                if method == 'pg_basebackup':
                    times, result = gcp._lane_pg_basebackup(src, dst, path, lane_id, pgbin=src_bin)
                else:
                    times, result = _pgdelta_live(cfg, h, src, dst, path, lane, mon, src_bin)
            except Exception as exc:
                if dog.reason:
                    raise RuntimeError(f'the copy was stopped by the free-space watchdog: {dog.reason}') from exc
                raise
    except Exception:
        _lane_failed(cfg, src, dst, driver, name, lane, path, run_dir, mon, marks)
        raise
    timing['min_free_bytes'] = dict(dog.lowest)
    time.sleep(after)
    marks['window_end'] = time.time()
    load_log = driver.logs(name)
    driver.stop(name)
    if mon.on:
        gcp._monitor_lane_end(mon, cfg, src, dst, lane, times, path, run_dir, inplace_target=target)
    lane_dir = run_dir / 'lanes' / lane_id
    lane_dir.mkdir(parents=True, exist_ok=True)
    (lane_dir / 'hammerdb.log').write_text(load_log)
    _stop(src, src_bin, '/data/S')
    if mon.on and method == 'pgdelta-inplace' and mon.opts['pagediff']:  # before starting it changes pages
        dst.ssh(f'python3 ~/pgd/bench/monitor/pagediff.py --old {B} --new {target} --out /data/pagediff.json '
                f'> /dev/null', timeout=24 * 3600)
        dst.scp_from('/data/pagediff.json', lane_dir / 'pagediff.json')
    started = time.time()
    result['check'] = check_copy(dst, target, h['checks'], src_bin)
    timing['check'] = round(time.time() - started, 1)
    dst.ssh(f'rm -rf {target}')
    meta_path = lane_dir / 'meta.json'
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {**times, 'method': method, 'arm': lane_id}
    meta.update(window=[marks['window_start'], marks['window_end']], load_start=marks['load_start'], timing=timing,
                check=result['check'])
    write_json(meta_path, meta)
    ok = result['check'].get('ok')
    log(f"  copy {result['elapsed']:.1f} s; check {'passed' if ok else 'FAILED'}; reset {timing['reset']:.0f} s, "
        f"check {timing['check']:.0f} s")
    return {**result, **times, 'timing': timing}


def _lane_failed(cfg, src, dst, driver, name, lane, path, run_dir, mon, marks):
    """A copy failed: keep what it leaves (HammerDB's log, the profiling so far, the copy's progress events and
    a meta.json the analysis can read) before the exception goes on. Best effort, piece by piece."""
    lane_id = lane['id']
    lane_dir = run_dir / 'lanes' / lane_id
    lane_dir.mkdir(parents=True, exist_ok=True)
    failed_at = time.time()
    try:
        (lane_dir / 'hammerdb.log').write_text(driver.logs(name))
    except Exception:
        pass
    try:
        driver.stop(name)
    except Exception:
        pass
    if mon.on:
        for vm, role in ((src, 'source'), (dst, 'dest')):
            try:
                vm.ssh(mon.stop(role, lane_id), check=False, timeout=1800)
                mon.fetch(vm, role, lane_id, run_dir)
            except Exception:
                pass
    if path.exists():
        (lane_dir / 'events.jsonl').write_text(path.read_text())
    # Times on this computer's clock (the VMs' are a few milliseconds off), enough to place the failed copy.
    write_json(lane_dir / 'meta.json', {'t0': marks['copy_start'], 't1': failed_at, 'method': lane['method'],
                                        'arm': lane_id, 'failed': True, 'load_start': marks['load_start'],
                                        'window': [marks['window_start'], failed_at]})


def _pgdelta_live(cfg, h, src, dst, path, lane, mon, src_bin):
    """pgdelta reading the running server (live mode), timed on the source VM like every lane."""
    from bench.lanes import copy_events
    lane_id, method = lane['id'], lane['method']
    inplace = method == 'pgdelta-inplace'
    target = '/data/Bw' if inplace else '/data/O'
    upgrade = h['case'] == 'upgrade'
    basis_control = f'{PG17}/pg_controldata'
    receive = [f'--basis {target if inplace else B}', '' if inplace else f'--output {target}',
               f'--listen 0.0.0.0:{engine.PORT}', f'--basis-pg-controldata {basis_control}', f'--jobs {h["pgdelta_jobs"]}',
               '--fsync worker', '--prefetch-basis off'] + (['--in-place', '--verify-scope as-written'] if inplace else []) \
        + (['--reuse-any-basis'] if upgrade else [])
    receiver = dst.popen(f"cd ~/pgd && {mon.pyspy('dest', lane_id)}python3 -m pgdelta receive {' '.join(receive)} "
                         f"{mon.receiver_events(lane_id)}", stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(120):
        if f':{engine.PORT} ' in dst.ssh(f"ss -ltn | grep ':{engine.PORT} ' || true"):
            break
        time.sleep(0.5)
    else:
        receiver.kill()
        said = receiver.communicate(timeout=60)[1].decode(errors='replace')
        path.with_suffix('.receiver.stderr').write_text(said)
        raise RuntimeError(f'the pgdelta receiver never started listening: {said.strip()[-400:]}')
    send = ['--source /data/S', '--source-kind live', "--pg-conn 'host=/tmp user=postgres dbname=postgres'",
            f'--psql {src_bin}/psql', '--checkpoint fast', f'--pg-controldata {src_bin}/pg_controldata',
            f'--connect {dst.ip}:{engine.PORT}', f'--jobs {h["pgdelta_jobs"]}', '--hash blake2b', '--hash-ahead 64G',
            '--read-ahead 8', '--events -', '--stats-json /data/send.json']
    command = (f"cd ~/pgd && echo T0 $(date +%s.%N) >&2; {mon.pyspy('source', lane_id)}python3 -m pgdelta send "
               f"{' '.join(send)}; rc=$?; echo T1 $(date +%s.%N) >&2; exit $rc")
    sender = src.popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err = []
    reader = threading.Thread(target=lambda: err.append(sender.stderr.read().decode(errors='replace')), daemon=True)
    reader.start()
    copy_events(sender.stdout, path, lane_id)
    rc = sender.wait()
    reader.join()
    try:
        receiver_err = receiver.communicate(timeout=3600)[1].decode(errors='replace')
    except subprocess.TimeoutExpired:
        receiver.kill()
        receiver_err = '(the receiver did not exit within an hour of the sender; killed)'
    text = ''.join(err)
    path.with_suffix('.stderr').write_text(text)  # the sender's own output: its errors, and T0/T1
    path.with_suffix('.receiver.stderr').write_text(receiver_err)
    if rc or receiver.returncode:
        raise RuntimeError(f'pgdelta failed: {text.strip()[-400:]} {receiver_err.strip()[-400:]}')
    found = dict(re.findall(r'^(T[01]) ([\d.]+)$', text, re.M))
    times = {'t0': float(found['T0']), 't1': float(found['T1'])}
    stats = json.loads(src.ssh('cat /data/send.json'))
    sent = (stats.get('bytes_source_to_dest') or {}).get('total', 0)
    pages = stats.get('pages') or {}
    return times, {'elapsed': round(times['t1'] - times['t0'], 3), 'bytes_sent': sent, 'pages_sent': pages.get('sent'),
                   'pages_reused': pages.get('reused'), 'ok': True}


def check_copy(vm, target, checks, pgbin):
    """Start the copy (it recovers from its own WAL), then TPC-C's consistency conditions and, if asked,
    pg_amcheck. Every condition counts its violations; all must be zero."""
    result = {'checks': checks}
    started = time.time()
    _start(vm, pgbin, target, port=5434, extra='-c listen_addresses= -c max_connections=50 -c shared_buffers=1GB')
    result['start_s'] = round(time.time() - started, 1)
    try:
        if 'consistency' in checks:
            out = vm.ssh(f'{_psql(pgbin, 5434, "tpcc")} -c "{" ".join(CONSISTENCY.split())}"', timeout=24 * 3600)
            result['consistency'] = json.loads(out.strip().splitlines()[-1])
        if 'amcheck' in checks:
            # --install-missing: the copy gets the amcheck extension it needs (the copy is thrown away after).
            out = vm.ssh(f'{pgbin}/pg_amcheck -h /tmp -p 5434 -U postgres --all --install-missing --jobs 8 2>&1 '
                         f'&& echo AMCHECK_OK', check=False, timeout=24 * 3600)
            result['amcheck'] = 'ok' if 'AMCHECK_OK' in out else out[-600:]
    finally:
        _stop(vm, pgbin, target, check=False)
    c = result.get('consistency', {})
    result['ok'] = (('consistency' not in checks or (c.get('districts', 0) > 0 and all(
        v == 0 for k, v in c.items() if k != 'districts'))) and result.get('amcheck', 'ok') == 'ok')
    return result


# ---- the cloud run --------------------------------------------------------------------------------------------

def run(cfg: RunConfig, run_dir: Path, log=print, keep: bool = False, steps=None) -> dict:
    """Create the three VMs, install, run the session, always delete them, then the analysis."""
    from bench import gcp
    step = steps.step if steps else no_steps
    h = cfg.hammerdb
    tag = (re.sub(r'[^a-z0-9]', '', cfg.name.lower())[-10:] or 'run') + secrets.token_hex(2)
    expires = int(time.time() + cfg.ttl_minutes * 60)
    labels = f'{gcp.BASE_LABELS},pgd-bench={tag},pgd-expires={expires}'
    src = gcp.VM(f'pgd-hdb-{tag}-src', cfg.zones[0])
    dst = gcp.VM(f'pgd-hdb-{tag}-dst', cfg.zones[1])
    drv = gcp.VM(f'pgd-hdb-{tag}-drv', cfg.zones[0])
    created, lock = [], threading.Lock()
    mon = Monitor(cfg.monitor, psql=f'{PG17}/psql')
    facts = {}

    def create(vm, machine, data_disk):
        disk = ([f'--create-disk=name={vm.name}-data,size={cfg.disk_gb},type={cfg.disk_type},device-name=data,'
                 'auto-delete=yes',
                 f'--create-disk=name={vm.name}-spare,size={cfg.spare_disk_gb},type={cfg.spare_disk_type},'
                 'device-name=spare,auto-delete=yes'] if data_disk else [])
        out = gcp.gcloud('compute', 'instances', 'create', vm.name, '--zone', vm.zone, '--machine-type', machine,
                         '--image-family', gcp.IMAGE[0], '--image-project', gcp.IMAGE[1],
                         '--boot-disk-size', f'{cost.BOOT_GB if data_disk else 50}GB', '--boot-disk-type', 'pd-balanced',
                         *disk, *(['--min-cpu-platform', cfg.cpu_platform] if cfg.cpu_platform else []),
                         '--labels', labels, '--format=json')
        with lock:
            created.append(vm)
        vm.ip = json.loads(out.stdout)[0]['networkInterfaces'][0]['networkIP']

    try:
        log(f'creating {src.name}, {dst.name} ({cfg.machine}) and {drv.name} ({h["driver_machine"]}) …')
        with step('vms'):
            with ThreadPoolExecutor(3) as pool:
                list(pool.map(lambda args: create(*args), ((src, cfg.machine, True), (dst, cfg.machine, True),
                                                           (drv, h['driver_machine'], False))))
            for vm in (src, dst, drv):
                for _ in range(40):
                    if subprocess.run(vm.ssh_argv('true'), capture_output=True).returncode == 0:
                        break
                    time.sleep(5)
                else:
                    raise RuntimeError(f'{vm.name}: ssh never became ready')
        log('installing PostgreSQL, the code and HammerDB …')
        with step('install'):
            tarball = run_dir / 'code.tgz'
            gcp._code_tarball(tarball)
            pg18 = h['case'] == 'upgrade'

            def install(vm):
                vm.scp_to(tarball, 'code.tgz')
                if vm is drv:
                    vm.ssh(INSTALL_DRIVER.format(image=h['image']), timeout=1800)
                else:
                    vm.ssh(gcp.PROVISION, timeout=1800)
                    if pg18:
                        vm.ssh(INSTALL_PG18, timeout=1800)

            with ThreadPoolExecutor(3) as pool:
                list(pool.map(install, (src, dst, drv)))
            tarball.unlink()
            facts['image_digest'] = drv.ssh(f"sudo docker image inspect {h['image']} --format '{{{{index .RepoDigests 0}}}}'",
                                            check=False).strip()
        driver = Driver(drv.ssh, '$HOME/pgd/benchmarks/workloads/hammerdb')
        session(cfg, src, dst, driver, run_dir, log, steps, mon, gcp, trusted=[f'{dst.ip}/32', f'{drv.ip}/32'],
                facts=facts)
        facts['vms'] = {'source': src.name, 'destination': dst.name, 'driver': drv.name, 'zones': cfg.zones}
        return facts
    finally:
        if created and not keep:
            log('deleting the VMs …')
            with step('delete'), ThreadPoolExecutor(3) as pool:
                list(pool.map(lambda vm: gcp.gcloud('compute', 'instances', 'delete', vm.name, '--zone', vm.zone,
                                                    '--quiet', check=False), created))
        elif steps:
            steps.skip('delete')
        if mon.on and facts.get('lane_ends'):
            with step('analyze'):
                gcp._monitor_finish(mon, cfg, [vm.name for vm in created], facts['lane_ends'], run_dir, log)


INSTALL_DRIVER = """set -e
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq update > /dev/null
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y docker.io > /dev/null
mkdir -p ~/pgd && tar -xzf ~/code.tgz -C ~/pgd
sudo docker pull -q {image} > /dev/null
"""
INSTALL_PG18 = """set -e
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y postgresql-common > /dev/null
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y > /dev/null 2>&1
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y postgresql-18 > /dev/null
sudo systemctl stop postgresql > /dev/null 2>&1 || true
"""
