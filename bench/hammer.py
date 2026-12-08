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

Snapshot runs (DEFAULTS['snapshot'], agreed November 27-28, 2026; snap_session):
  - The database was built once and saved (bench/hammer_build.py). Both database VMs' disks are created from
    that one snapshot, so the destination's old copy and the source start identical, stopped cleanly. No spare
    disks and no resets: the lanes run one after the other on the same VMs, pgdelta in place first.
  - The link between the two database VMs is capped (RunConfig.link, e.g. 1gbit; infra/gcp/throttle.sh with
    PEER, so only their traffic is shaped, in both directions) and measured with iperf3.
  - Every lane follows the same schedule (agreed November 29, 2026). HammerDB ramps up for rampup_minutes
    (Google's AlloyDB Omni OLTP benchmarking guide uses 10), then runs baseline_minutes more: the slowdown's
    baseline. Meanwhile the destination keeps up with the source, as in production: pgdelta's lane runs its old
    copy as a streaming standby; pg_basebackup's lane, whose old copy pgdelta's lane has used up, runs
    pg_receivewal, so the same WAL crosses the link. Then the cut (_cut): a checkpoint on the source, whose redo
    point R the change is counted from, and the destination brought up to it and stopped. From there the old
    copy falls behind. The meter (meter) starts the copy when just under change_target of the source's pages
    have changed since R, counted from PostgreSQL 17's WAL summaries. Afterwards the share that had changed when
    the copy started is counted exactly, up to the copy's own start checkpoint (its backup_label), and reported
    with how long the destination was behind (the outage). pgdelta's own count of pages sent is reported too.

`hammerdb` options (RunConfig.hammerdb): see DEFAULTS.
"""
from __future__ import annotations

import hashlib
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
from bench.live import Live
from bench.monitor.session import OFFCPU_COMMS_UNDER_LOAD, Monitor, write_json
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
    'pgdelta_hash': 'blake2b',  # pgdelta's --hash: blake2b, blake3 or sha256 (HMAC-SHA256; SHA-NI on Ice Lake)
    'snapshots': None,        # {'s0': name, 'b': name}: start from a saved database instead of building it
    'save_snapshots': False,  # after the old copy, save the spare disks (S0, B) as snapshots for later runs
    'snapshot': None,         # a saved database (bench/hammer_build.py): both database disks start from it
    'change_target': 0.10,    # snapshot runs: each copy starts just under this share of pages changed since the cut
    'change_band': 0.005,     # ... aiming inside [target - band, target); a share outside that is flagged
    'rampup_minutes': 10,     # snapshot runs: HammerDB's ramp-up (Google's AlloyDB Omni OLTP guide: 10 minutes)
    'baseline_minutes': 5.0,  # snapshot runs: steady load after the ramp-up, before the cut: the slowdown's baseline
    'first_reading_s': 3.0,   # snapshot runs: the meter's first reading, this long after the cut
    'catchup_max_s': 300.0,   # snapshot runs: the destination must reach the cut within this long
    'meter_minutes': 2.0,     # snapshot runs: the meter's next reading when the share isn't growing
    'warmup_max_minutes': 120.0,  # the meter gives up this long after the cut: the copy starts, the share is recorded
    'preread': True,          # snapshot runs: read both copies once first (the destination's cache then dropped)
    'wal_link_max': 0.5,      # snapshot runs: stop a lane before its copy if the load writes WAL faster than this
                              # share of the measured link (each copy must also ship the WAL written meanwhile)
    'pageclass': False,       # snapshot runs, pgdelta in place only: when the meter fires, stop the load and classify
                              # every page against the old copy instead of copying (bench/monitor/pageclass.py)
    'page_masks': ['off'],    # pgdelta's --page-mask, one pgdelta-in-place lane each, in this order (the masked
                              # comparison's step 7). More than one: snapshot runs on local SSDs, pgdelta in place
                              # alone; both VMs are staged afresh from the saved database before each later lane
    'receive_jobs': None,     # pgdelta receive's --jobs, one lane each (with each page mask), as page_masks; None:
                              # pgdelta_jobs, one lane. The sender keeps pgdelta_jobs (its workers share the source
                              # with the load)
    'send_buffers': None,     # the sender's PGDELTA_SEND_BUFFERS, one lane each (with each mask and receiver job count),
                              # as page_masks: fresh allocates the native send loop's slots each batch, kept (pgdelta's
                              # default since Dec 7) reuses one slab (runs/_plans/vm-send-buffers.prereg.md); None: one
                              # lane, pgdelta's default
}
SEND_BUFFERS = ('fresh', 'kept')
PAGE_MASKS = ('off', 'm1')  # m2 is refused by pgdelta until its history check exists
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
    if out['pgdelta_hash'] not in ('blake2b', 'blake3', 'sha256'):
        raise ValueError("hammerdb: pgdelta_hash is 'blake2b', 'blake3' or 'sha256'")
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
    if out['snapshot'] is not None:
        if not isinstance(out['snapshot'], str) or not SNAPSHOT.match(out['snapshot']):
            raise ValueError('hammerdb: snapshot is a Google snapshot name')
        if snaps is not None or out['save_snapshots']:
            raise ValueError('hammerdb: snapshot (one saved database) replaces snapshots and save_snapshots')
        if out['case'] == 'upgrade':
            raise ValueError('hammerdb: a snapshot run has no upgrade case (the old copy and the source match)')
    if not isinstance(out['change_target'], (int, float)) or not 0 < out['change_target'] < 1:
        raise ValueError('hammerdb: change_target is a share of pages between 0 and 1')
    for key in ('meter_minutes', 'warmup_max_minutes'):
        if not isinstance(out[key], (int, float)) or out[key] <= 0:
            raise ValueError(f'hammerdb: {key} must be more than zero minutes')
    if out['warmup_max_minutes'] < out['meter_minutes']:
        raise ValueError('hammerdb: warmup_max_minutes must be at least meter_minutes')
    if not isinstance(out['change_band'], (int, float)) or not 0 < out['change_band'] < out['change_target']:
        raise ValueError('hammerdb: change_band is a share of pages above 0 and below change_target')
    if not isinstance(out['rampup_minutes'], int) or isinstance(out['rampup_minutes'], bool) or out['rampup_minutes'] < 1:
        raise ValueError('hammerdb: rampup_minutes is a whole number of minutes, 1 or more (HammerDB counts minutes)')
    for key in ('baseline_minutes', 'first_reading_s', 'catchup_max_s'):
        if not isinstance(out[key], (int, float)) or out[key] <= 0:
            raise ValueError(f'hammerdb: {key} must be more than zero')
    if not isinstance(out['preread'], bool):
        raise ValueError('hammerdb: preread is true or false')
    if not isinstance(out['pageclass'], bool):
        raise ValueError('hammerdb: pageclass is true or false')
    if out['pageclass'] and out['snapshot'] is None:
        raise ValueError('hammerdb: pageclass needs a snapshot run (the old copy is the standby that followed)')
    if not isinstance(out['wal_link_max'], (int, float)) or not 0 < out['wal_link_max'] <= 1:
        raise ValueError('hammerdb: wal_link_max is a share of the link between 0 and 1')
    masks = out['page_masks']
    if (not isinstance(masks, list) or not masks or any(m not in PAGE_MASKS for m in masks)
            or len(set(masks)) != len(masks)):
        raise ValueError(f'hammerdb: page_masks is a list of different masks from {PAGE_MASKS}')
    if masks != ['off'] and (out['snapshot'] is None or out['pageclass']):
        raise ValueError('hammerdb: page_masks other than ["off"] need a snapshot run that copies (not pageclass)')
    jobs = out['receive_jobs']
    if jobs is not None:
        if (not isinstance(jobs, list) or not jobs or len(set(jobs)) != len(jobs)
                or any(not isinstance(j, int) or isinstance(j, bool) or j < 1 for j in jobs)):
            raise ValueError('hammerdb: receive_jobs is null or a list of different positive whole numbers')
        if out['snapshot'] is None or out['pageclass']:
            raise ValueError('hammerdb: receive_jobs needs a snapshot run that copies (not pageclass)')
    bufs = out['send_buffers']
    if bufs is not None:
        if (not isinstance(bufs, list) or not bufs or len(set(bufs)) != len(bufs)
                or any(b not in SEND_BUFFERS for b in bufs)):
            raise ValueError(f'hammerdb: send_buffers is null or a list of different values from {SEND_BUFFERS}')
        if out['snapshot'] is None or out['pageclass']:
            raise ValueError('hammerdb: send_buffers needs a snapshot run that copies (not pageclass)')
    return out


def inplace_lanes(h) -> int:
    """How many pgdelta-in-place lanes a snapshot run has: one per page mask, receiver job count and send buffers."""
    return (len(h.get('page_masks') or ['off']) * len(h.get('receive_jobs') or [None])
            * len(h.get('send_buffers') or [None]))


# ---- the HammerDB driver ---------------------------------------------------------------------------------------

class Driver:
    """HammerDB in its official container on the driver VM (cloud) or this computer (the laptop test). Each
    script from benchmarks/workloads/hammerdb is copied into its container, so nothing is bind-mounted."""

    def __init__(self, run, script_dir, network='host', sudo=True, vm=None):
        self.run, self.script_dir, self.network = run, script_dir, network
        self.docker = 'sudo docker' if sudo else 'docker'
        self.vm = vm  # the driver VM (cloud), for its host sampler; None on this computer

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
    mon = mon or Monitor(cfg.monitor, psql=f'{PG17}/psql', offcpu_comms=OFFCPU_COMMS_UNDER_LOAD)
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
    gap, before = (60 * h[k] for k in ('gap_minutes', 'before_minutes'))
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
    return _copy_phase(cfg, h, src, dst, driver, lane, run_dir, mon, gcp, src_bin, log, name, marks, timing, target,
                       path, stop_source=True, pagediff=True)


def _copy_phase(cfg, h, src, dst, driver, lane, run_dir, mon, gcp, src_bin, log, name, marks, timing, target, path,
                stop_source, pagediff, live=None, on_done=None):
    """From marks['copy_start'] on, for both kinds of run: the copy under the free-space watchdog, the `after`
    window, HammerDB stopped, the profiling fetched, the copy checked and deleted, the lane's meta.json.
    `on_done(result, timing)` runs once HammerDB has stopped, before the check (a snapshot run counts the share
    changed then); `live` (bench/live.py) shows the phase."""
    lane_id, method = lane['id'], lane['method']
    live = live or Live(None)
    try:
        with Watchdog([src, dst], lambda: _kill_copy(src, dst)) as dog:
            try:
                if method == 'pg_basebackup':
                    times, result = gcp._lane_pg_basebackup(src, dst, path, lane_id, pgbin=src_bin)
                else:
                    times, result = _pgdelta_live(cfg, h, src, dst, path, lane, mon, src_bin, target=target)
            except Exception as exc:
                if dog.reason:
                    raise RuntimeError(f'the copy was stopped by the free-space watchdog: {dog.reason}') from exc
                raise
    except Exception:
        _lane_failed(cfg, src, dst, driver, name, lane, path, run_dir, mon, marks)
        raise
    timing['min_free_bytes'] = dict(dog.lowest)
    result['start_wal'] = _start_wal(dst, target)
    live.phase('after the copy', time.time() + 60 * h['after_minutes'])
    time.sleep(60 * h['after_minutes'])
    marks['window_end'] = time.time()
    load_log = driver.logs(name)
    driver.stop(name)
    live.stop_orders()
    live.phase('fetching the profiles' if mon.on else 'checking the copy')
    if mon.on:
        gcp._monitor_lane_end(mon, cfg, src, dst, lane, times, path, run_dir, inplace_target=target, log=log)
        _driver_monitor_end(mon, driver, lane_id, run_dir, log)
    lane_dir = run_dir / 'lanes' / lane_id
    lane_dir.mkdir(parents=True, exist_ok=True)
    (lane_dir / 'hammerdb.log').write_text(load_log)
    if on_done:
        on_done(result, timing)
    live.phase('checking the copy')
    if stop_source:
        _stop(src, src_bin, '/data/S')
    if pagediff and mon.on and method == 'pgdelta-inplace' and mon.opts['pagediff']:  # before starting it changes pages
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
                check=result['check'], start_wal=result.get('start_wal'),
                **{k: marks[k] for k in ('baseline', 'cut') if k in marks})
    write_json(meta_path, meta)
    ok = result['check'].get('ok')
    reset = f"reset {timing['reset']:.0f} s, " if 'reset' in timing else ''
    sent = (f"; {result['pages_sent']:,} pages sent of {result['pages_sent'] + result['pages_reused']:,}"
            if result.get('pages_sent') is not None and result.get('pages_reused') is not None else '')
    log(f"  copy {result['elapsed']:.1f} s{sent}; check {'passed' if ok else 'FAILED'}; {reset}"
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
        _driver_monitor_end(mon, driver, lane_id, run_dir, log=lambda m: None)
    if path.exists():
        (lane_dir / 'events.jsonl').write_text(path.read_text())
    # Times on this computer's clock (the VMs' are a few milliseconds off), enough to place the failed copy.
    write_json(lane_dir / 'meta.json', {'t0': marks['copy_start'], 't1': failed_at, 'method': lane['method'],
                                        'arm': lane_id, 'failed': True, 'load_start': marks['load_start'],
                                        'window': [marks['window_start'], failed_at],
                                        **{k: marks[k] for k in ('baseline', 'cut') if k in marks}})


def _pgdelta_live(cfg, h, src, dst, path, lane, mon, src_bin, target=None):
    """pgdelta reading the running server (live mode), timed on the source VM like every lane. `target`: where
    the copy goes (in place: the old copy itself); by default /data/Bw (in place) or /data/O (a new copy)."""
    from bench.lanes import copy_events
    lane_id, method = lane['id'], lane['method']
    inplace = method == 'pgdelta-inplace'
    target = target or ('/data/Bw' if inplace else '/data/O')
    upgrade = h['case'] == 'upgrade'
    receive = _receive_args(h, target, inplace, upgrade, src.ip, lane)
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
    send = _send_args(h, dst.ip, src_bin, lane)
    command = (f"cd ~/pgd && echo T0 $(date +%s.%N) >&2; {_send_env(lane)}{mon.pyspy('source', lane_id)}"
               f"python3 -m pgdelta send "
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
    raw = src.ssh('cat /data/send.json')
    path.with_name(f'send-{lane["id"]}.json').write_text(raw)  # the sender's whole statistics, kept with the run
    stats = json.loads(raw)
    sent = (stats.get('bytes_source_to_dest') or {}).get('total', 0)
    pages = stats.get('pages') or {}
    return times, {'elapsed': round(times['t1'] - times['t0'], 3), 'bytes_sent': sent, 'pages_sent': pages.get('sent'),
                   'pages_reused': pages.get('reused'), 'ok': True}


def _receive_args(h, target, inplace, upgrade, src_ip, lane) -> list:
    """pgdelta receive's arguments for a live lane; --jobs from the lane's receive_jobs if it has one."""
    return [f'--basis {target if inplace else B}', '' if inplace else f'--output {target}',
            f'--listen 0.0.0.0:{engine.PORT}', f'--basis-pg-controldata {PG17}/pg_controldata',
            f'--jobs {lane.get("receive_jobs") or h["pgdelta_jobs"]}',
            '--fsync worker', '--prefetch-basis off'] + (['--in-place'] if inplace else []) \
        + (['--reuse-any-basis'] if upgrade else []) \
        + [f"--wal-conn 'host={src_ip} user=postgres'", f'--pg-receivewal {PG17}/pg_receivewal']  # WAL streamed


def _send_env(lane) -> str:
    """The sender's environment for a lane with hammerdb.send_buffers (py-spy passes it on), else nothing."""
    return f"PGDELTA_SEND_BUFFERS={lane['send_buffers']} " if lane.get('send_buffers') else ''


def _send_args(h, dst_ip, src_bin, lane) -> list:
    """pgdelta send's arguments for a live lane; --page-mask always given (hammerdb.page_masks; off unless the lane
    names one), so a lane doesn't follow pgdelta's default (m1 for a live source since Dec 7)."""
    return ['--source /data/S', '--source-kind live', "--pg-conn 'host=/tmp user=postgres dbname=postgres'",
            f'--psql {src_bin}/psql', '--checkpoint fast', f'--pg-controldata {src_bin}/pg_controldata',
            f'--connect {dst_ip}:{engine.PORT}', f'--jobs {h["pgdelta_jobs"]}', f'--hash {h["pgdelta_hash"]}',
            '--hash-ahead 64G', '--read-ahead 8', '--events -', '--stats-json /data/send.json'] \
        + [f"--page-mask {lane.get('page_mask', 'off')}"]


def check_copy(vm, target, checks, pgbin):
    """Start the copy (it recovers from its own WAL), then TPC-C's consistency conditions and, if asked,
    pg_amcheck. Every condition counts its violations; all must be zero."""
    result = {'checks': checks}
    # Before it starts (recovery changes its files): PostgreSQL's own check of a copy that carries a
    # backup_manifest (pgdelta's live copies, pgdelta.manifest): every file and size, and its WAL parses.
    has_manifest = vm.ssh(f'test -f {target}/backup_manifest && echo yes || true', check=False).strip() == 'yes'
    if has_manifest:
        out = vm.ssh(f'{pgbin}/pg_verifybackup {target} 2>&1 && echo VERIFY_OK', check=False, timeout=24 * 3600)
        result['verifybackup'] = 'ok' if 'VERIFY_OK' in out else out[-600:]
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
        v == 0 for k, v in c.items() if k != 'districts'))) and result.get('amcheck', 'ok') == 'ok'
        and result.get('verifybackup', 'ok') == 'ok')
    return result


# ---- snapshot runs ---------------------------------------------------------------------------------------------

def cap_link(vm, peer_ip, link):
    """Cap `vm`'s traffic to `peer_ip` at `link` (e.g. 1gbit). Run on both VMs, each naming the other, so both
    directions are capped; HammerDB's traffic to and from the source isn't shaped."""
    return vm.ssh(f'sudo PEER={peer_ip} bash ~/pgd/infra/gcp/throttle.sh {link}')


def measure_link(src, dst, seconds=5):
    """iperf3 between the database VMs, one connection each way (as each copy uses), in Mbit/s."""
    dst.ssh('pkill -x iperf3; iperf3 -s -D > /dev/null 2>&1; sleep 0.5', check=False)
    try:
        out = {}
        for key, flag in (('to_dest', ''), ('from_dest', ' -R')):
            report = json.loads(src.ssh(f'iperf3 -c {dst.ip} -t {seconds} -J{flag}', timeout=120))
            out[key] = round(report['end']['sum_received']['bits_per_second'] / 1e6, 1)
        return out
    finally:
        dst.ssh('pkill -x iperf3', check=False)


# Pages changed since the cut: distinct blocks in PostgreSQL 17's WAL summaries from R (the cut's checkpoint redo
# point) up to `upto`, over all blocks; the WAL written since R; and the summaries' span. Summary files end at
# checkpoint redo points, so one starts at R; a file reaching across R would be counted whole (an overcount),
# and `from` shows it.
CHANGED = ("WITH s AS (SELECT * FROM pg_available_wal_summaries() WHERE end_lsn > '{since}' AND start_lsn < '{upto}') "
           "SELECT (SELECT count(*) FROM (SELECT DISTINCT c.reltablespace, c.reldatabase, c.relfilenode, "
           "c.relforknumber, c.relblocknumber FROM s, pg_wal_summary_contents(s.tli, s.start_lsn, s.end_lsn) c "
           "WHERE NOT c.is_limit_block) x), "
           "(SELECT sum(pg_database_size(oid)) FROM pg_database) / 8192, "
           "pg_wal_lsn_diff(pg_current_wal_lsn(), '{since}'), "
           "(SELECT min(start_lsn) FROM s), (SELECT max(end_lsn) FROM s)")
NO_END = 'FFFFFFFF/FFFFFFFF'


def _summarized(src, pgbin, lsn, wait=120):
    """Until the WAL summarizer has passed `lsn`."""
    psql = _psql(pgbin)
    for _ in range(int(wait)):
        state = src.ssh(f"{psql} -c \"SELECT summarized_lsn >= '{lsn}' FROM pg_get_wal_summarizer_state()\"")
        if state.strip() == 't':
            return
        time.sleep(1)
    raise RuntimeError(f'the WAL summarizer did not reach {lsn} within {wait} s (is summarize_wal on?)')


def _changed(src, pgbin, since, upto=NO_END) -> dict:
    """Pages changed between `since` and `upto` (the WAL summaries written so far), as a share of all pages."""
    sql = CHANGED.format(since=since, upto=upto)
    row = src.ssh(f'{_psql(pgbin)} -c "SET work_mem = \'2GB\'" -c "{sql}"').split()[-1]
    changed, total, wal, first, last = row.split('|')
    return {'share': int(changed) / float(total), 'pages': int(changed), 'total_pages': int(float(total)),
            'wal_bytes': int(float(wal)), 'from': first or None, 'to': last or None}


def _measure_change(src, pgbin, since, wait=120):
    """A forced checkpoint, so the WAL summarizer writes a summary up to it (summaries end only at checkpoints),
    then (share of pages changed, WAL bytes written) since `since`."""
    redo = src.ssh(f'{_psql(pgbin)} -c CHECKPOINT -c "SELECT redo_lsn FROM pg_control_checkpoint()"').split()[-1]
    _summarized(src, pgbin, redo, wait)
    got = _changed(src, pgbin, since)
    return got['share'], got['wal_bytes']


def meter(measure, h, cut_t, log=print, clock=time.time, sleep=time.sleep, live=None) -> dict:
    """After the cut (at `cut_t`), when to start the copy so that just under change_target of the source's
    pages have changed since the cut. `measure()` (a forced checkpoint, then the WAL summaries) gives (share,
    WAL bytes). The first reading comes first_reading_s after the cut; each next one halfway to the time the
    share is predicted to reach the aim, the middle of the band [target - change_band, target), on a straight
    line through the last two readings (the cut counts as 0%). The true curve bends down as busy pages repeat,
    so the line predicts a little early and each reading corrects it. Once that time is closer than another
    reading is worth (twice the last reading's own time, and at least 20 s), the meter stops, so no forced
    checkpoint comes just before the copy, and the copy starts at the predicted time. A reading inside the band
    or over it starts the copy at once, even the first (owner, November 29: start and report rather than fail
    when the load changes pages faster than the meter can read them, as at 50 GB under the full load); the share
    actually changed is counted after the copy. `live(readings, copy_due)` hears each reading."""
    target, band = h['change_target'], h['change_band']
    low, aim = target - band, target - band / 2
    deadline = cut_t + 60 * h['warmup_max_minutes']
    readings, last = [], (cut_t, 0.0)

    def done(reason, go, share):
        if live:
            live(readings, go)
        sleep(max(0.0, go - clock()))
        return {'reason': reason, 'target': target, 'aim': aim, 'band': [low, target], 'readings': readings,
                'copy_s': round(clock() - cut_t, 1), 'predicted_share': round(share, 5)}

    next_t = cut_t + h['first_reading_s']
    while True:
        sleep(max(0.0, next_t - clock()))
        t = clock()
        share, wal = measure()
        took = clock() - t
        readings.append({'s': round(t - cut_t, 1), 'share': round(share, 5), 'wal_bytes': wal, 'measure_s': round(took, 1)})
        log(f'  {share:.2%} of pages changed {t - cut_t:.0f} s after the cut (reading {len(readings)}, '
            f'{took:.0f} s); WAL {wal / 1e9:.1f} GB')
        if share >= low:
            return done('over' if share >= target else 'in band', clock(), share)
        slope = (share - last[1]) / (t - last[0]) if t > last[0] else 0.0
        last = (t, share)
        now = clock()
        if slope <= 0:
            next_t, go = now + 60 * h['meter_minutes'], None
        else:
            go = t + (aim - share) / slope
            if go - now <= max(20.0, 2 * took):
                go = max(go, now)
                return done('predicted', go, share + slope * (go - t))
            next_t = now + (go - now) / 2
        if live:
            live(readings, go)
        if next_t > deadline:
            return done('gave up', clock(), share)


# ---- the destination keeping up until the cut ------------------------------------------------------------------

FOLLOW = 'pgd_follow'  # the destination's application name on the source, and the standby's replication slot


def _follow(src, dst, standby, wait=120):
    """The destination keeps up with the source, as in production until the cut: a streaming standby on the old
    copy (pgdelta's lane), or pg_receivewal keeping the WAL (pg_basebackup's lane, whose old copy is gone: the
    same WAL still crosses the link). The standby's slot keeps the WAL it needs on the source."""
    psql = _psql(PG17)
    conn = f'host={src.ip} user=postgres application_name={FOLLOW}'
    if standby:
        src.ssh(f"{psql} -c \"SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots "
                f"WHERE slot_name = '{FOLLOW}' AND NOT active\" "
                f"-c \"SELECT pg_create_physical_replication_slot('{FOLLOW}', true)\" > /dev/null")
        dst.ssh(f"touch /data/S/standby.signal && {PG17}/pg_ctl -D /data/S -l /data/S.log -w -t 3600 start "
                f"-o \"-p 5432 -c unix_socket_directories=/tmp -c primary_conninfo='{conn}' "
                f"-c primary_slot_name={FOLLOW}\" > /dev/null")
    else:
        dst.ssh(f"rm -rf /data/follow && mkdir -p /data/follow && (nohup {PG17}/pg_receivewal -D /data/follow "
                f"-d '{conn}' -s 1 -n > /data/follow.log 2>&1 < /dev/null & echo $! > /data/follow.pid)")
    for _ in range(int(wait)):
        got = src.ssh(f"{psql} -c \"SELECT count(*) FROM pg_stat_replication WHERE application_name = '{FOLLOW}'\"")
        if got.strip() == '1':
            return
        time.sleep(1)
    said = dst.ssh('tail -c 1500 /data/S.log /data/follow.log 2>/dev/null', check=False)
    _unfollow(src, dst, standby)
    raise RuntimeError(f'the destination never started following the source: {said.strip()[-600:]}')


def _unfollow(src, dst, standby):
    """Stop following: the standby stopped (a fast shutdown, so a restartpoint flushes its pages), its signal
    file and slot gone; or pg_receivewal stopped and its WAL deleted. Safe to repeat."""
    if standby:
        _stop(dst, PG17, '/data/S', check=False)
        dst.ssh('rm -f /data/S/standby.signal', check=False)
        for _ in range(30):  # the walsender lets go of the slot as the standby disconnects
            out = src.ssh(f"{_psql(PG17)} -c \"SELECT count(pg_drop_replication_slot(slot_name)) FROM "
                          f"pg_replication_slots WHERE slot_name = '{FOLLOW}' AND NOT active\" "
                          f"-c \"SELECT count(*) FROM pg_replication_slots WHERE slot_name = '{FOLLOW}'\"", check=False)
            if out.split()[-1:] == ['0']:
                return
            time.sleep(1)
    else:
        dst.ssh('[ -f /data/follow.pid ] && kill $(cat /data/follow.pid) 2>/dev/null; sleep 1; '
                'rm -rf /data/follow /data/follow.pid', check=False)


def _cut(src, dst, standby, h, log, clock=time.time) -> dict:
    """The cut: a checkpoint on the source (its redo point R: the change is counted from there), the destination
    brought up to the end of it (the standby replays it; pg_receivewal writes it), then stopped. Returns the
    cut's time, R, its end, how far behind the destination was then and how long it took to catch up."""
    psql = _psql(PG17)
    t = clock()
    redo, end = src.ssh(f'{psql} -c CHECKPOINT -c "SELECT redo_lsn, pg_current_wal_lsn() FROM '
                        f'pg_control_checkpoint()"').split()[-1].split('|')
    if standby:
        where, ask = dst, f"SELECT pg_wal_lsn_diff('{end}', pg_last_wal_replay_lsn())"
    else:
        where, ask = src, (f"SELECT pg_wal_lsn_diff('{end}', write_lsn) FROM pg_stat_replication "
                           f"WHERE application_name = '{FOLLOW}'")
    lag = None
    while True:
        out = where.ssh(f'{psql} -c "{ask}"', check=False).strip()
        behind = float(out) if re.match(r'^-?[\d.]+$', out) else None
        lag = behind if lag is None else lag
        if behind is not None and behind <= 0:
            break
        if clock() - t > h['catchup_max_s']:
            _unfollow(src, dst, standby)
            raise RuntimeError(f"the destination did not reach the cut within {h['catchup_max_s']:.0f} s "
                               f"({'still ' + format(behind / 1e9, '.1f') + ' GB behind' if behind else 'not connected'})")
        time.sleep(0.5)
    caught = clock()
    _unfollow(src, dst, standby)
    out = {'t': round(t, 3), 'redo': redo, 'end': end, 'lag_bytes': max(0, int(lag or 0)), 'catchup_s': round(caught - t, 1),
           'stopped_s': round(clock() - t, 1)}
    log(f"  cut at {redo}: the destination was {out['lag_bytes'] / 1e6:.0f} MB behind, caught up in "
        f"{out['catchup_s']:.0f} s, stopped {out['stopped_s']:.0f} s after the cut")
    return out


def _start_wal(vm, target):
    """The copy's start checkpoint (its redo point), from the backup_label it left: where its changes end."""
    out = vm.ssh(f"grep -m1 '^START WAL LOCATION' {target}/backup_label 2>/dev/null", check=False)
    found = re.search(r'START WAL LOCATION: ([0-9A-F]+/[0-9A-F]+)', out)
    return found.group(1) if found else None


def _driver_monitor_start(mon, driver, lane_id, src_ip):
    """The host sampler on the HammerDB driver VM too (is the load generator itself the limit?)."""
    if mon.on and driver.vm is not None:
        driver.vm.ssh('sudo mkdir -p /data && sudo chown "$(id -un)" /data\n'
                      + mon.start('driver', lane_id, peers=[src_ip], profilers=False))


def _driver_monitor_end(mon, driver, lane_id, run_dir, log):
    if mon.on and getattr(driver, 'vm', None) is not None:
        try:
            driver.vm.ssh(mon.stop('driver', lane_id), check=False, timeout=600)
            mon.fetch(driver.vm, 'driver', lane_id, run_dir)
        except Exception as exc:
            log(f"  the driver VM's sampler was not fetched: {exc}")


def _wal_guard(src, lsn0, t0, link_mbit_s, h, log, enforce=True):
    """The load's WAL rate since `lsn0` (at `t0`), in MB/s. pg_basebackup streams the WAL written while it runs
    over the same link, so with WAL near the link's rate it can't finish (and the source keeps that WAL until
    it does): with `enforce`, stop the lane before its copy above wal_link_max of the measured link. pgdelta
    ships its WAL after the pages, so it always finishes; and during the meter's warm-up the forced checkpoints
    add full-page images (an overestimate), so its lane only reports the rate."""
    wal = float(src.ssh(f"{_psql(PG17)} -c \"SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), '{lsn0}')\"").strip())
    rate = wal / max(time.time() - t0, 1.0) / 1e6
    link = min(link_mbit_s.values()) / 8 if link_mbit_s else None
    log(f'  the load writes WAL at {rate:.0f} MB/s' + (f'; the link carries {link:.0f} MB/s' if link else ''))
    if enforce and link and rate > h['wal_link_max'] * link:
        raise RuntimeError(f"the load writes WAL at {rate:.0f} MB/s, over {h['wal_link_max']:.0%} of the link's "
                           f"{link:.0f} MB/s: a copy would mostly wait on the WAL (or never finish). Lower vus.")
    return round(rate, 1)


# Read a copy once, as both copies do, and say how fast: bytes, start, end. A disk created from a snapshot may
# be slower until its blocks are first read; this takes that out of the copies' times.
PREREAD = ("set -e; B=$(find /data/S -path /data/S/pg_wal -prune -o -type f -printf '%s\\n' | awk '{s+=$1} END {print s}'); "
           "S=$(date +%s.%N); find /data/S -path /data/S/pg_wal -prune -o -type f -print0 | "
           "xargs -0 -n 64 -P 8 cat > /dev/null; E=$(date +%s.%N); echo $B $S $E")


def snap_session(cfg: RunConfig, src, dst, driver: Driver, run_dir: Path, log=print, steps=None,
                 mon: Monitor | None = None, gcp=None, trusted=None, facts: dict | None = None,
                 live: Live | None = None) -> dict:
    """A snapshot run (h['snapshot']; see the module's docstring) once the VMs exist with PostgreSQL installed and
    both data disks restored from the snapshot (/data/S, stopped cleanly). The lanes run in this order, each on
    the same schedule (_snap_lane): pgdelta in place (on the restored copy itself), then pg_basebackup. The
    source keeps running between them and isn't reset (there is no second pristine copy). `live` (bench/live.py)
    tells the viewer what each lane is doing."""
    from bench import gcp as gcp_module
    gcp = gcp or gcp_module
    step = steps.step if steps else no_steps
    h = cfg.hammerdb
    mon = mon or Monitor(cfg.monitor, psql=f'{PG17}/psql', offcpu_comms=OFFCPU_COMMS_UNDER_LOAD)
    facts = facts if facts is not None else {}
    facts.update({'case': h['case'], 'hammerdb': {k: v for k, v in h.items() if k != 'pg'}, 'pg': h['pg'],
                  'lanes': {}, 'link': cfg.link})
    lane_ends = facts.setdefault('lane_ends', [])
    live = live or Live(run_dir)
    try:
        _snap_session(cfg, h, src, dst, driver, run_dir, log, step, mon, gcp, trusted, facts, lane_ends, live)
    except Exception:
        live.update(phase='failed')
        salvage({'source': src, 'dest': dst}, run_dir, log)
        raise
    finally:
        live.stop_orders()
    live.update(phase='done')
    return facts


def disk_args(cfg, name):
    """gcloud's disk flags for a database VM: the data disk (from the snapshot in a snapshot run), then the spare
    disk (runs that build their database) or the local SSDs (cfg.local_ssds)."""
    snap = cfg.hammerdb['snapshot']
    source = f',source-snapshot={snap}' if snap else ''
    disk = [f'--create-disk=name={name}-data,size={cfg.disk_gb},type={cfg.disk_type},device-name=data,'
            f'auto-delete=yes{source}']
    if not snap:
        disk.append(f'--create-disk=name={name}-spare,size={cfg.spare_disk_gb},type={cfg.spare_disk_type},'
                    'device-name=spare,auto-delete=yes')
    return disk + ['--local-ssd=interface=NVME'] * cfg.local_ssds


# Local SSDs start empty: copy the saved database from the disk restored from the snapshot (/snap) onto them
# (/data), eight files at a time, since a disk fresh from a snapshot reads faster with several reads in flight.
# The directories go first, with their modes, by tar; then the files; then the sizes must match. Prints the
# bytes copied and the start and end times. /snap is unmounted after, so nothing in the run reads it.
STAGE = """set -e
t0=$(date +%s.%N)
mkdir -p /data/S
cd /snap/S
find . -type d -print0 | tar --null --no-recursion -cf - -T - | tar -xf - -C /data/S
find . -type f -print0 | xargs -0 -n 64 -P 8 cp -a --parents -t /data/S
sync
a=$(du -sb /snap/S | cut -f1); b=$(du -sb /data/S | cut -f1)
[ "$a" = "$b" ] || { echo "the copy onto the local SSDs is $b bytes, the saved database $a" >&2; exit 1; }
t1=$(date +%s.%N)
cd /
if mountpoint -q /snap; then sudo umount /snap; fi
echo "$b $t0 $t1"
"""


def _snap_session(cfg, h, src, dst, driver, run_dir, log, step, mon, gcp, trusted, facts, lane_ends, live):
    if cfg.local_ssds:
        log(f'copying the saved database onto the {cfg.local_ssds} local SSDs of both VMs …')
        with step('stage'):
            with ThreadPoolExecutor(2) as pool:
                outs = list(pool.map(lambda vm: vm.ssh(STAGE, timeout=24 * 3600).split(), (src, dst)))
            facts['stage'] = {role: {'bytes': int(o[0]), 's': round(float(o[2]) - float(o[1]), 1)}
                              for role, o in zip(('source', 'dest'), outs)}
            log('  ' + '; '.join(f"{role} {v['bytes'] / 1e9:.1f} GB in {v['s']:.0f} s "
                                 f"({v['bytes'] / max(v['s'], 0.1) / 1e6:.0f} MB/s)" for role, v in facts['stage'].items()))
    with step('prepare'):
        if cfg.link != 'full':
            log(f'capping the link between the database VMs at {cfg.link} …')
            for vm, peer in ((src, dst.ip), (dst, src.ip)):
                cap_link(vm, peer, cfg.link)
        facts['link_mbit_s'] = measure_link(src, dst)
        log(f"  iperf3, one connection: {facts['link_mbit_s']['to_dest']:.0f} Mbit/s to the destination, "
            f"{facts['link_mbit_s']['from_dest']:.0f} back")
        _set_up_source(src, dst, trusted)
        facts['database_bytes'] = int(src.ssh('du -sb --exclude=pg_wal /data/S | cut -f1').split()[0])
    if mon.on:
        log('profiling: tools and ceilings …')
        with step('calibrate'):
            gcp._monitor_session(mon, cfg, src, dst, run_dir)
    if h['preread']:
        log('reading both copies once …')
        with step('preread'):
            facts['preread'] = _preread(src, dst, log)
    _start(src, PG17, '/data/S')
    start_lsn = src.ssh(f'{_psql(PG17)} -c "SELECT redo_lsn FROM pg_control_checkpoint()"').strip()
    facts['start_lsn'] = start_lsn
    try:
        for index, lane in enumerate(sorted(cfg.lanes(), key=lambda lane: lane['method'] != 'pgdelta-inplace')):
            if index and inplace_lanes(h) > 1:  # every lane from the same saved database (config.py checks)
                with step('restage:' + lane['id']):
                    _stop(src, PG17, '/data/S', check=False)
                    facts.setdefault('restage', {})[lane['id']] = _restage(src, dst, trusted, h, log)
                    _start(src, PG17, '/data/S')
            with step('lane:' + lane['id']):
                log(f"lane {lane['id']} …")
                try:
                    result = _snap_lane(cfg, h, src, dst, driver, lane, run_dir, mon, gcp, log,
                                        facts['link_mbit_s'], facts['database_bytes'], live)
                except Exception:
                    lane_ends.append(time.time())
                    raise
                facts['lanes'][lane['id']] = result
                lane_ends.append(result['t1'])
    finally:
        _stop(src, PG17, '/data/S', check=False)


def _set_up_source(src, dst, trusted):
    """The restored source lets the destination (or the `trusted` addresses) in, and summarizes its WAL."""
    hba = ''.join(f'host all all {a} trust\\nhost replication all {a} trust\\n'
                  for a in (trusted or [f'{dst.ip}/32']))
    src.ssh(f"printf '{hba}' >> /data/S/pg_hba.conf && printf 'summarize_wal = on\\n' >> /data/S/postgresql.conf")


def _preread(src, dst, log) -> dict:
    """Both copies read once; then the destination's cache is dropped, so its copy is read from disk."""
    with ThreadPoolExecutor(2) as pool:
        outs = list(pool.map(lambda vm: vm.ssh(PREREAD, timeout=24 * 3600).split(), (src, dst)))
    got = {role: {'bytes': int(o[0]), 's': round(float(o[2]) - float(o[1]), 1)} for role, o in zip(('source', 'dest'), outs)}
    dst.ssh('sync; echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null')
    log('  ' + '; '.join(f"{role} {v['bytes'] / 1e9:.1f} GB in {v['s']:.0f} s "
                         f"({v['bytes'] / max(v['s'], 0.1) / 1e6:.0f} MB/s)" for role, v in got.items()))
    return got


# Before a later lane (hammerdb.page_masks): both PostgreSQL servers stopped, the last lane's files gone, and the
# disk restored from the snapshot mounted again at /snap for STAGE, which copies it onto the local SSDs afresh.
RESTAGE = (f"{PG17}/pg_ctl -D /data/S status > /dev/null 2>&1 && {PG17}/pg_ctl -D /data/S -m fast -w stop > /dev/null; "
           "rm -rf /data/S /data/S.log /data/send.json && "
           "{ mountpoint -q /snap || sudo mount -o noatime,ro /dev/disk/by-id/google-data /snap; }")


def _restage(src, dst, trusted, h, log) -> dict:
    """Both VMs back to the saved database, as at the session's start: staged afresh from the snapshot's disk,
    the source set up again, both copies read once. Returns the staging and preread times."""
    log('staging the saved database afresh on both VMs …')
    with ThreadPoolExecutor(2) as pool:
        outs = list(pool.map(lambda vm: vm.ssh(RESTAGE + ' && ' + STAGE, timeout=24 * 3600).split(), (src, dst)))
    got = {'stage': {role: {'bytes': int(o[-3]), 's': round(float(o[-1]) - float(o[-2]), 1)}
                     for role, o in zip(('source', 'dest'), outs)}}
    log('  ' + '; '.join(f"{role} {v['bytes'] / 1e9:.1f} GB in {v['s']:.0f} s" for role, v in got['stage'].items()))
    _set_up_source(src, dst, trusted)
    if h['preread']:
        got['preread'] = _preread(src, dst, log)
    return got


def _snap_lane(cfg, h, src, dst, driver, lane, run_dir, mon, gcp, log, link_mbit_s, database_bytes, live):
    """One lane of a snapshot run: ramp-up, baseline, the cut, the old copy falling behind until the meter's
    time, then the copy (_copy_phase). HammerDB runs throughout; the destination follows the source until the
    cut (a standby on the old copy for pgdelta in place; pg_receivewal for pg_basebackup)."""
    lane_id, method = lane['id'], lane['method']
    inplace = method == 'pgdelta-inplace'
    path = run_dir / f'events-{lane_id}.jsonl'
    timing, marks = {}, {}
    target = '/data/S' if inplace else '/data/full'
    live.lane(lane_id, lane['label'], target=h['change_target'], band=h['change_band'],
              total_pages=database_bytes // 8192)
    if not inplace:  # pg_basebackup rebuilds: the old copy (pgdelta's, already checked) goes first
        dst.ssh('rm -rf /data/S /data/full')
    if mon.on:  # the samplers and pollers from the start; the profilers from the end of the ramp-up
        for vm, role, peer in ((src, 'source', dst.ip), (dst, 'dest', src.ip)):
            vm.ssh(mon.start(role, lane_id, peers=[peer], profilers=False))
        src.ssh(mon.start_pgpoll(lane_id, orders_conn='host=/tmp user=postgres dbname=tpcc'))
        _driver_monitor_start(mon, driver, lane_id, src.ip)
    lsn0 = src.ssh(f'{_psql(PG17)} -c "SELECT pg_current_wal_lsn()"').strip()
    name = f'pgd-load-{lane_id}'
    marks['load_start'] = time.time()
    try:
        live.phase('the destination starts following')
        _follow(src, dst, standby=inplace)
        driver.start(name, 'run_timed.tcl', {'PGBENCH_HOST': src.ip, 'PGBENCH_PASS': PASSWORD, 'TPCC_VU': h['vus'],
                                             'TPCC_RAMPUP': h['rampup_minutes'], 'TPCC_DURATION': 600}, h['image'])
        marks['load_start'] = t0 = time.time()
        live.watch_orders(src, _psql(PG17, db='tpcc'))
        ramp_end, cut_due = t0 + 60 * h['rampup_minutes'], t0 + 60 * (h['rampup_minutes'] + h['baseline_minutes'])
        live.phase('ramp-up', ramp_end)
        time.sleep(max(0.0, ramp_end - time.time()))
        if mon.on:
            for vm, role in ((src, 'source'), (dst, 'dest')):
                vm.ssh(mon.start_profilers(role, lane_id))
        b0 = time.time()
        live.phase('baseline', cut_due)
        time.sleep(max(0.0, cut_due - time.time()))
        live.phase('the destination catches up to the cut')
        cut = _cut(src, dst, inplace, h, log)
        marks['baseline'], marks['cut'] = [b0, cut['t']], cut['t']
        live.phase('falling behind', cut=cut['t'])
        w = meter(lambda: _measure_change(src, PG17, cut['redo']), h, cut['t'], log, live=live.meter)
        timing['behind'] = {'cut': cut, 'meter': w}
        log(f"  copy starts {w['copy_s']:.0f} s after the cut ({w['reason']}; about {w['predicted_share']:.2%} "
            f"changed by then)")
        timing['wal_mb_s'] = _wal_guard(src, lsn0, marks['load_start'], link_mbit_s, h, log, enforce=not inplace)
    except Exception:
        live.stop_orders()
        _unfollow(src, dst, inplace)
        marks['copy_start'] = marks['window_start'] = time.time()
        _lane_failed(cfg, src, dst, driver, name, lane, path, run_dir, mon, marks)
        raise
    marks['copy_start'] = time.time()
    marks['window_start'] = marks['baseline'][0]
    behind = timing['behind']
    behind['outage_s'] = round(marks['copy_start'] - cut['t'], 1)
    if h['pageclass']:
        return _pageclass_phase(src, dst, driver, name, lane, run_dir, mon, cut, lsn0, timing, marks, live, log)
    live.phase('copying', outage_s=behind['outage_s'])

    def changed_at_copy(result, timing):  # exactly, up to the copy's own start checkpoint
        if not result.get('start_wal'):
            log('  the copy left no backup_label: the share changed at its start is not counted')
            return
        _summarized(src, PG17, result['start_wal'])
        got = _changed(src, PG17, cut['redo'], result['start_wal'])
        low, high = behind['meter']['band']
        got['in_band'] = low <= got['share'] < high
        behind['at_copy'] = got
        log(f"  {got['share']:.2%} of pages had changed when the copy started, {behind['outage_s']:.0f} s after the "
            f"cut{'' if got['in_band'] else f' (outside the {low:.1%}-{high:.0%} band)'}")

    return _copy_phase(cfg, h, src, dst, driver, lane, run_dir, mon, gcp, PG17, log, name, marks, timing, target,
                       path, stop_source=False, pagediff=False, live=live, on_done=changed_at_copy)


# Every block changed between `since` and `upto`, from the WAL summaries (CHANGED counts the same rows).
CHANGED_ROWS = ("WITH s AS (SELECT * FROM pg_available_wal_summaries() WHERE end_lsn > '{since}' AND start_lsn < '{upto}') "
                "SELECT DISTINCT c.reltablespace, c.reldatabase, c.relfilenode, c.relforknumber, c.relblocknumber "
                "FROM s, pg_wal_summary_contents(s.tli, s.start_lsn, s.end_lsn) c WHERE NOT c.is_limit_block")
PAGECLASS_PORT = 7000  # pgdelta's port, open from the source to the destination; nothing else uses it here


def _pageclass_phase(src, dst, driver, name, lane, run_dir, mon, cut, lsn0, timing, marks, live, log) -> dict:
    """In place of the copy (hammerdb.pageclass; owner's yes, December 7, 2026): the load stopped, a checkpoint
    on the source (where a copy would start), the blocks changed since the cut listed from the WAL summaries, the
    source stopped, its base/ and global/ streamed to the destination, and bench/monitor/pageclass.py run there
    against the old copy (the standby stopped at the cut). The lane's result carries the classifier's report."""
    lane_id = lane['id']
    lane_dir = run_dir / 'lanes' / lane_id
    lane_dir.mkdir(parents=True, exist_ok=True)
    live.phase('classifying pages')
    live.stop_orders()
    (lane_dir / 'hammerdb.log').write_text(driver.logs(name))
    driver.stop(name)
    if mon.on:
        for vm, role in ((src, 'source'), (dst, 'dest')):
            vm.ssh(mon.stop(role, lane_id), check=False, timeout=1800)
            mon.fetch(vm, role, lane_id, run_dir)
        _driver_monitor_end(mon, driver, lane_id, run_dir, log)
    psql = _psql(PG17)
    stop_redo = src.ssh(f'{psql} -c CHECKPOINT -c "SELECT redo_lsn FROM pg_control_checkpoint()"').split()[-1]
    _summarized(src, PG17, stop_redo)
    got = _changed(src, PG17, cut['redo'], stop_redo)
    low, high = timing['behind']['meter']['band']
    got['in_band'] = low <= got['share'] < high
    timing['behind']['at_copy'] = got
    log(f"  load stopped: {got['share']:.2%} of pages changed since the cut"
        f"{'' if got['in_band'] else f' (outside the {low:.1%}-{high:.0%} band)'}")
    sql = CHANGED_ROWS.format(since=cut['redo'], upto=stop_redo)
    src.ssh(f'{psql} -F , -c "SET work_mem = \'2GB\'" -c "{sql}" > /data/changed.tsv && '
            f'{_psql(PG17, db="tpcc")} -F , -c "SELECT relfilenode, relname FROM pg_class WHERE relfilenode <> 0" '
            f'> /data/relnames.tsv')
    _stop(src, PG17, '/data/S')
    started = time.time()
    with ThreadPoolExecutor(1) as pool:
        recv = pool.submit(dst.ssh, f'rm -rf /data/pc && mkdir -p /data/pc && '
                                    f'python3 ~/pgd/bench/monitor/pipe.py recv {PAGECLASS_PORT} | tar -C /data/pc -xf -',
                           timeout=3600)
        time.sleep(3)
        src.ssh(f'tar -C /data -cf - S/base S/global changed.tsv relnames.tsv | '
                f'python3 ~/pgd/bench/monitor/pipe.py send {dst.ip} {PAGECLASS_PORT}', timeout=3600)
        recv.result()
    moved_s = round(time.time() - started, 1)
    log(f'  the source\'s files on the destination in {moved_s:.0f} s; classifying …')
    out = dst.ssh(f"python3 ~/pgd/bench/monitor/pageclass.py --src /data/pc/S --old /data/S --redo {cut['redo']} "
                  f"--since {lsn0} --changed /data/pc/changed.tsv --names /data/pc/relnames.tsv "
                  f"--out /data/pageclass.json", timeout=4 * 3600)
    log('  ' + out.strip().splitlines()[-1])
    dst.scp_from('/data/pageclass.json', lane_dir / 'pageclass.json')
    report = json.loads((lane_dir / 'pageclass.json').read_text())
    timing['pageclass'] = {'moved_s': moved_s, 'stop_redo': stop_redo}
    return {'method': lane['method'], 'label': lane['label'], 'pageclass': report, 'timing': timing,
            't0': marks['load_start'], 't1': time.time()}


# ---- the cloud run --------------------------------------------------------------------------------------------

def check_snapshot(name, cfg, gcloud) -> dict:
    """The saved database must be ready, fit the data disk and hold the configured number of warehouses."""
    info = json.loads(gcloud('compute', 'snapshots', 'describe', name, '--format=json').stdout)
    if info.get('status') != 'READY':
        raise RuntimeError(f"snapshot {name} is {info.get('status')}, not READY")
    if int(info['diskSizeGb']) > cfg.disk_gb:
        raise ValueError(f"snapshot {name} is of a {info['diskSizeGb']} GB disk: disk_gb must be at least that")
    warehouses = (info.get('labels') or {}).get('pgd-warehouses')
    if warehouses is None or int(warehouses) != cfg.hammerdb['warehouses']:
        raise ValueError(f"snapshot {name} holds {warehouses} warehouses; the config says "
                         f"{cfg.hammerdb['warehouses']}")
    return {'name': name, 'disk_gb': int(info['diskSizeGb']), 'warehouses': int(warehouses),
            'storage_bytes': int(info.get('storageBytes', 0))}


def created_ip(gcloud, vm, out, log=print, tries=60, wait=10.0, sleep=time.sleep) -> str:
    """The new VM's internal address, from `gcloud compute instances create`'s result `out`. When gcloud failed,
    Google may still have made the VM (seen November 29: the source VM ran, its create said it failed, and the
    run's cleanup didn't know of it): its error is logged, and a VM that is running anyway is used."""
    if out.returncode == 0:
        return json.loads(out.stdout)[0]['networkInterfaces'][0]['networkIP']
    said = (out.stderr or '').strip()
    log(f'  {vm.name}: gcloud said: {said[-800:]}')
    for _ in range(tries):
        got = gcloud('compute', 'instances', 'describe', vm.name, '--zone', vm.zone, '--format=json', check=False)
        if got.returncode:
            break
        info = json.loads(got.stdout)
        if info.get('status') == 'RUNNING':
            log(f'  {vm.name} is running anyway; going on')
            return info['networkInterfaces'][0]['networkIP']
        sleep(wait)
    raise RuntimeError(f'{vm.name}: creating the VM failed: {said[-800:]}')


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
    mon = Monitor(cfg.monitor, psql=f'{PG17}/psql', offcpu_comms=OFFCPU_COMMS_UNDER_LOAD)
    facts = {}

    snap = h['snapshot']

    def create(vm, machine, data_disk):
        disk = disk_args(cfg, vm.name) if data_disk else []
        with lock:  # counted before it exists: a create that fails on this side may still finish on Google's
            created.append(vm)
        out = gcp.gcloud('compute', 'instances', 'create', vm.name, '--zone', vm.zone, '--machine-type', machine,
                         '--image-family', gcp.IMAGE[0], '--image-project', gcp.IMAGE[1],
                         '--boot-disk-size', f'{cost.BOOT_GB if data_disk else 50}GB', '--boot-disk-type', 'pd-balanced',
                         *disk, *(['--min-cpu-platform', cfg.cpu_platform] if cfg.cpu_platform else []),
                         '--labels', labels, '--format=json', check=False)
        vm.ip = created_ip(gcp.gcloud, vm, out, log)

    # The code is packed now, at launch, so an edit to this checkout while the VMs start can't reach them (Dec 7:
    # held-out cell HB's VMs got a --page-mask default edited minutes after its launch, so its off lane ran m1).
    tarball = run_dir / 'code.tgz'
    gcp._code_tarball(tarball)
    facts['code_sha256'] = hashlib.sha256(tarball.read_bytes()).hexdigest()
    log(f"code packed at launch: sha256 {facts['code_sha256'][:12]}")
    try:
        if snap:
            facts['snapshot'] = check_snapshot(snap, cfg, gcp.gcloud)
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
            facts['image_digest'] = drv.ssh(f"sudo docker image inspect {h['image']} --format '{{{{index .RepoDigests 0}}}}'",
                                            check=False).strip()
        driver = Driver(drv.ssh, '$HOME/pgd/benchmarks/workloads/hammerdb', vm=drv)
        (snap_session if snap else session)(cfg, src, dst, driver, run_dir, log, steps, mon, gcp,
                                            trusted=[f'{dst.ip}/32', f'{drv.ip}/32'], facts=facts)
        facts['vms'] = {'source': src.name, 'destination': dst.name, 'driver': drv.name, 'zones': cfg.zones}
        return facts
    finally:
        tarball.unlink(missing_ok=True)
        if created and not keep:
            log('deleting the VMs …')
            with step('delete'):
                facts['vms_left_running'] = gcp.delete_vms(created, log)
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
