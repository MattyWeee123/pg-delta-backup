"""A run's steps and how long each should take: what the viewer's progress bar and ETA are built from.

Before anything starts, a run writes <run>/steps.json: every step in order, with an expected duration and
where that number came from. Each step is stamped when it starts and when it finishes. The viewer counts
down from those stamps and corrects itself as the run goes (see viz/static/index.html, eta()).

Where the expected durations come from, best first:
1. the latest finished run of the same kind, scaled to this database's size. A laptop run only learns from
   runs on the same computer. A cloud run learns from runs on the same machine type, and a lane also needs
   the same disk, link cap, change and chunk size;
2. with no such run yet, the rules of thumb below, measured on one Apple-silicon laptop (scale 50) and one
   cloud run (two n2-standard-4 VMs in two zones of us-central1, scale 20; 3:26 in all, these sum to 3:20).
   They can be 2x off on other machines.
"""
from __future__ import annotations

import hashlib
import json
import platform
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from bench import cost
from bench.config import RunConfig

# Seconds, as (fixed, per GB of database), measured with the engine restored on Nov 20 (bench/engine.py).
RULES = {
    'laptop': {'build': (1, 5), 'copy': (1, 2), 'lane:pg_basebackup': (0.5, 1.5), 'lane:pgdelta': (3, 2),
               'lane:pgdelta-inplace': (5, 2),
               'check': (2, 0), 'publish': (5, 0)},
    'gcp': {'vms': (40, 0), 'install': (35, 0), 'build': (2, 15), 'copy': (5, 20), 'lane:pg_basebackup': (12, 0),
            'lane:pgdelta': (20, 25), 'lane:pgdelta-inplace': (25, 15),
            'delete': (30, 0), 'publish': (5, 0), 'calibrate': (240, 0), 'analyze': (300, 0)},
}
# Settings that must match for an earlier run's step to predict this one (cloud runs; a laptop run matches
# on the computer instead of machine and disk).
MATCH = {'vms': ('machine',), 'install': ('machine',), 'delete': ('machine',), 'check': (), 'publish': (),
         'calibrate': ('machine', 'disk_type', 'local_ssds'), 'analyze': (),
         'build': ('machine', 'disk_type'), 'copy': ('machine', 'disk_type'),
         'stage': ('machine', 'disk_type', 'local_ssds'),
         'prepare': ('machine',), 'preread': ('machine', 'disk_type', 'local_ssds'),
         'lane': ('machine', 'disk_type', 'local_ssds', 'link', 'change', 'chunk_size')}
GROWS = {'build', 'copy', 'lane', 'preread', 'stage'}  # take longer with a bigger database
LOCAL_SSD_MBPS = 2000  # rough sequential rate of the striped local SSDs (a guess until a run measures it)


def host_id() -> str:
    """This computer, without naming it (steps.json may be published)."""
    return hashlib.sha256(platform.node().encode()).hexdigest()[:10]


def rule(cfg: RunConfig, kind: str) -> float:
    gb = cfg.database_bytes / 1e9
    if cfg.workload == 'hammerdb':
        h = cfg.hammerdb
        if h.get('snapshot'):
            disk = LOCAL_SSD_MBPS if cfg.local_ssds else cost.DISK_MBPS.get(cfg.disk_type, 200)
            if kind == 'stage':  # read from the disk restored from the snapshot
                return 60 + gb * 1000 / cost.DISK_MBPS.get(cfg.disk_type, 200)
            if kind == 'prepare':
                return 60
            if kind == 'preread':
                return gb * 1000 / disk
            # ramp-up, baseline, falling behind to the change target (10 minutes: a guess until a run measures
            # it), the copy, the after window, the check
            fixed = 60 * (h['rampup_minutes'] + h['baseline_minutes'] + 10 + h['after_minutes']) + 4 * gb
            if kind == 'lane:pgdelta-inplace':  # reads both copies
                return fixed + gb * 1000 / disk
            if kind == 'lane:pg_basebackup':
                return fixed + gb * 1000 / min(disk, cost.link_mbps(cfg.link))
        if kind == 'build':
            return 300 + 15 * gb  # a guess until a run measures HammerDB's build here
        spare = cost.spare_mbps(cfg)
        if kind == 'copy':
            return 60 + 2 * gb * 1000 / spare  # the old copy, then the source's snapshot S0, onto the spare disks
        if kind.startswith('lane:'):
            minutes = h['gap_minutes'] + h['after_minutes']
            # reset from the spare disk; the copy under load (rough: ~150 MB/s); the checks; true changed pages
            pagediff = gb * 1000 / spare if kind == 'lane:pgdelta-inplace' and cfg.monitor.get('pagediff') else 0
            return 60 * minutes + gb * 1000 / spare + gb * 1000 / 150 + 4 * gb + pagediff
    fixed, per_gb = RULES[cfg.where][kind]
    seconds = fixed + per_gb * gb
    if kind == 'lane:pg_basebackup' and cfg.where == 'gcp':
        seconds += gb * 1000 / min(cost.DISK_MBPS.get(cfg.disk_type, 200), cost.link_mbps(cfg.link))
    return seconds


def history(root: Path | None) -> list[dict]:
    """Earlier runs' steps.json, newest first."""
    out = []
    for path in Path(root).glob('*/steps.json') if root else ():
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data.get('config'), dict):
            out.append(data)
    return sorted(out, key=lambda d: d.get('created', 0), reverse=True)


def expect(cfg: RunConfig, kind: str, past: list[dict]) -> tuple[float, str]:
    """Expected seconds for a step of `kind`, and where the number came from."""
    base = kind.split(':')[0]
    fields = MATCH[base] if cfg.where == 'gcp' else tuple(f for f in MATCH[base] if f in ('change', 'chunk_size'))
    for run in past:
        old = run['config']
        if old.get('where') != cfg.where or (cfg.where == 'laptop' and run.get('host') != host_id()):
            continue
        if any(old.get(f, getattr(RunConfig, f, None)) != getattr(cfg, f) for f in fields):  # older runs: defaults
            continue
        took = [s['finished'] - s['started'] for s in run.get('steps', [])
                if s.get('kind') == kind and s.get('started') and s.get('finished') and not s.get('failed')]
        if took and old.get('scale'):
            seconds = sum(took) / len(took) * (cfg.scale / old['scale'] if base in GROWS else 1)
            return round(seconds, 1), f"measured in {old.get('name', 'an earlier run')}"
    return round(rule(cfg, kind), 1), 'rule of thumb'


def plan(cfg: RunConfig, publish: bool = False, root: Path | None = None) -> list[dict]:
    """Every step of a run of `cfg`, in order, each with its expected seconds."""
    steps = []

    def add(step_id, label, kind=None, lane=None):
        steps.append({'id': step_id, 'kind': kind or step_id, 'label': label, 'lane': lane})

    snap = cfg.workload == 'hammerdb' and cfg.hammerdb.get('snapshot')
    lanes = cfg.lanes()
    if cfg.where == 'gcp':
        add('vms', 'Create the VMs, both database disks from the snapshot' if snap else 'Create the VMs')
        add('install', 'Install PostgreSQL and the code')
        if snap and cfg.local_ssds:
            add('stage', 'Copy the saved database onto the local SSDs')
        if snap:
            add('prepare', ('Measure the link' if cfg.link == 'full' else 'Cap the link, measure it')
                + ', set up the source')
        if cfg.monitor.get('enabled'):
            add('calibrate', 'Install the profiling tools; measure disk, link and hashing ceilings')
    if snap:
        if cfg.hammerdb.get('preread'):
            add('preread', 'Read both copies once')
        lanes = sorted(lanes, key=lambda lane: lane['method'] != 'pgdelta-inplace')
    else:
        add('build', 'Build the HammerDB database, then vacuum and freeze it' if cfg.workload == 'hammerdb'
            else 'Build the database')
        add('copy', 'Take the old copy, and keep the source as it was then' if cfg.workload == 'hammerdb'
            else 'Take the old copy, then change 1% of rows')
    restage = snap and sum(lane['method'] == 'pgdelta-inplace' for lane in lanes) > 1
    for index, lane in enumerate(lanes):
        if restage and index:
            add('restage:' + lane['id'], 'Stage the saved database afresh, read both copies', kind='stage')
        add('lane:' + lane['id'], lane['label'], kind='lane:' + lane['method'], lane=lane['id'])
    if cfg.where == 'gcp':
        add('delete', 'Delete the VMs')
        if cfg.monitor.get('enabled'):
            add('analyze', "Fetch Google's metrics, then analyze each copy's profile")
    if publish:
        add('publish', 'Commit the run and open a pull request')
    past = history(root)
    for step in steps:
        step['expect'], step['basis'] = expect(cfg, step['kind'], past)
    return steps


class Steps:
    """<run>/steps.json: the plan, stamped as each step starts and finishes."""

    def __init__(self, run_dir: Path, cfg: RunConfig, publish: bool = False, root: Path | None = None):
        self.path = Path(run_dir) / 'steps.json'
        self.data = {'created': time.time(), 'host': host_id(), 'config': cfg.to_json(),
                     'dollars_per_hour': cost.hourly(cfg) if cfg.where == 'gcp' else 0,
                     'steps': plan(cfg, publish, root)}
        self._write()

    @contextmanager
    def step(self, step_id: str):
        found = next((s for s in self.data['steps'] if s['id'] == step_id), None)
        if found is None:
            yield
            return
        found['started'] = time.time()
        self._write()
        try:
            yield
        except BaseException:
            found['failed'] = True
            raise
        finally:
            found['finished'] = time.time()
            self._write()

    def skip(self, step_id: str) -> None:
        for s in self.data['steps']:
            if s['id'] == step_id:
                s['skipped'] = True
        self._write()

    def _write(self) -> None:
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.data, indent=1) + '\n')
        tmp.replace(self.path)


def no_steps(_step_id: str):
    """A stand-in for Steps.step when a backend runs without a plan (tests, old callers)."""
    return nullcontext()
