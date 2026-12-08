"""What a benchmark run is: where it runs, on what, and which methods it compares.

A config is a JSON object (or command-line flags); anything left out takes the preset's value.
Presets:
- quick: cheap and fast. Two n2-standard-4 VMs (16 GB) with 50 GB balanced disks, a 750 MB database.
- baseline: the first phase's EXP-90 to EXP-92 setup. Two n2d-highcpu-8 VMs (8 GB) with 150 GB balanced
  disks, an 18 GB database (bigger than memory), so its numbers compare with that phase's.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field, fields

METHODS = ('pg_basebackup', 'pgdelta', 'pgdelta-inplace')  # pgdelta's two arms: bench/engine.py
DEFAULT_METHODS = ('pg_basebackup', 'pgdelta', 'pgdelta-inplace')
CHANGES = ('hot', 'uniform')
LINK = re.compile(r'^(full|\d+(mbit|gbit))$')
LOCAL_SSD_GIB = 375  # one local NVMe SSD (Google's Local SSD page)
LOCAL_SSD_COUNTS = (0, 2, 4, 8, 16, 24)  # what an N2 with 12–40 vCPUs accepts (one disk can't be striped)

PRESETS = {
    'quick': {'machine': 'n2-standard-4', 'disk_type': 'pd-balanced', 'disk_gb': 50, 'scale': 50},
    'baseline': {'machine': 'n2d-highcpu-8', 'disk_type': 'pd-balanced', 'disk_gb': 150, 'scale': 600},
}


def _bytes(setting) -> int:
    """A PostgreSQL size setting ('64GB', '512MB') in bytes."""
    found = re.match(r'^(\d+)\s*(kB|MB|GB|TB)?$', str(setting))
    if not found:
        return 0
    return int(found.group(1)) * {'kB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3, 'TB': 1024 ** 4, None: 1}[found.group(2)]


@dataclass
class RunConfig:
    name: str = ''
    where: str = 'laptop'                       # 'laptop' or 'gcp'
    methods: list = field(default_factory=lambda: list(DEFAULT_METHODS))
    scale: int = 50                             # pgbench scale: about 15 MB each
    change: str = 'hot'                         # 1% of rows: 'hot' (one range) or 'uniform' (every 100th)
    repeats: int = 1
    chunk_size: int = 8192
    link: str = 'full'                          # gcp: 'full' or a cap like '1gbit', '500mbit'
    machine: str = 'n2-standard-4'              # gcp
    disk_type: str = 'pd-balanced'              # gcp: the data disk at /data
    disk_gb: int = 50                           # gcp
    spare_disk_type: str = 'pd-standard'        # gcp, hammerdb: the spare disk at /spare (pristine copies only)
    spare_disk_gb: int = 0                      # gcp, hammerdb: its size (required there; 0 elsewhere)
    local_ssds: int = 0                         # gcp, hammerdb snapshot runs: local NVMe SSDs (375 GiB each), striped
                                                # at /data; the snapshot restores onto the data disk (at /snap) and
                                                # is copied onto them before the run
    region: str = 'us-central1'                 # gcp
    zones: list = field(default_factory=lambda: ['us-central1-a', 'us-central1-b'])  # gcp: source, destination
    ttl_minutes: int = 120                      # gcp: VMs are labelled to expire after this
    cpu_platform: str = ''                      # gcp: pin the CPU generation, e.g. 'Intel Ice Lake' ('' for any)
    monitor: dict = field(default_factory=dict)  # gcp: profiling options (bench/monitor/session.py OPTIONS)
    workload: str = 'pgbench'                   # 'pgbench' (1% of rows changed) or 'hammerdb' (bench/hammer.py)
    hammerdb: dict = field(default_factory=dict)  # workload hammerdb: its options (bench/hammer.py DEFAULTS)
    notes: str = ''

    def validate(self) -> 'RunConfig':
        if not self.name:
            self.name = time.strftime(f'{self.where}-%Y%m%d-%H%M%S')
        if not re.match(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$', self.name):
            raise ValueError('name: letters, digits, dot, dash and underscore, at most 61 characters')
        if self.where not in ('laptop', 'gcp'):
            raise ValueError("where must be 'laptop' or 'gcp'")
        if not self.methods or any(m not in METHODS for m in self.methods):
            raise ValueError(f'methods must be a non-empty list from {METHODS}')
        if self.change not in CHANGES:
            raise ValueError(f'change must be one of {CHANGES}')
        if not 1 <= self.scale <= 20000:
            raise ValueError('scale must be between 1 and 20000')
        if not 1 <= self.repeats <= 10:
            raise ValueError('repeats must be between 1 and 10')
        if not LINK.match(self.link):
            raise ValueError("link must be 'full' or a rate like '1gbit' or '500mbit'")
        if self.where == 'laptop' and self.link != 'full':
            raise ValueError('a laptop run has no network to cap: use link full')
        if self.workload not in ('pgbench', 'hammerdb'):
            raise ValueError("workload must be 'pgbench' or 'hammerdb'")
        if self.workload == 'hammerdb':
            from bench.hammer import options as hammer_options
            self.hammerdb = hammer_options(self.hammerdb)
            if self.where != 'gcp':
                raise ValueError('the hammerdb workload runs on gcp (its laptop test: python -m bench.monitor.selftest.run)')
        dr = self.workload == 'hammerdb' and self.hammerdb['case'] == 'dr'
        if len(self.zones) != 2 or not all(re.match(r'^[a-z]+-[a-z]+\d+-[a-z]$', z) for z in self.zones):
            raise ValueError('zones must be two zone names, the source then the destination, like us-central1-a')
        regions = [z.rsplit('-', 1)[0] for z in self.zones]
        self.region = regions[0]
        if dr and regions[0] == regions[1]:
            raise ValueError('the dr case puts the destination in another region: give zones in two regions')
        if not dr and regions[0] != regions[1]:
            raise ValueError(f'zones must be two zones of one region (only the hammerdb dr case crosses regions)')
        if not 10 <= self.disk_gb <= 2000:
            raise ValueError('disk_gb must be between 10 and 2000')
        if self.cpu_platform and not re.match(r'^[A-Za-z][A-Za-z0-9 ]{2,40}$', self.cpu_platform):
            raise ValueError("cpu_platform: a CPU platform name like 'Intel Ice Lake'")
        from bench.monitor.session import options
        self.monitor = options(self.monitor)
        if self.spare_disk_type not in ('pd-standard', 'pd-balanced', 'pd-ssd'):
            raise ValueError('spare_disk_type must be pd-standard, pd-balanced or pd-ssd')
        if not 0 <= self.spare_disk_gb <= 4000:
            raise ValueError('spare_disk_gb must be between 0 and 4000')
        if self.workload == 'hammerdb':
            # The working disk holds one database and its room to grow: on the source, S plus WAL that waits for
            # a checkpoint (it grew past 120 GB in the first full-size run) and new rows; on the destination,
            # the new copy plus the WAL streamed while it runs. The spare disk holds one pristine copy.
            need_data, need_spare = 1.5 * self.database_bytes, 1.1 * self.database_bytes
            if self.local_ssds:
                # The run works on the local SSDs; the data disk only holds the snapshot to copy from.
                if self.local_ssds * LOCAL_SSD_GIB * 2**30 < need_data:
                    raise ValueError(f'{self.local_ssds} local SSDs are too small for {self.hammerdb["warehouses"]} '
                                     f'warehouses: the database and its room to grow need about {need_data / 1e9:.0f} GB')
            elif self.disk_gb * 1e9 < need_data:
                raise ValueError(f'disk_gb {self.disk_gb} is too small for {self.hammerdb["warehouses"]} warehouses: '
                                 f'the database and its room to grow need about {need_data / 1e9:.0f} GB')
            if self.hammerdb['snapshot']:
                # Both disks start from one saved database; the lanes run one after the other on them.
                if set(self.methods) - {'pg_basebackup', 'pgdelta-inplace'}:
                    raise ValueError('a snapshot run copies with pg_basebackup and pgdelta-inplace only: a new '
                                     'copy beside the old one would not fit')
                if self.repeats != 1:
                    raise ValueError('a snapshot run has one lane per method (each uses up the old copy)')
                from bench.hammer import inplace_lanes
                if inplace_lanes(self.hammerdb) > 1 and (self.methods != ['pgdelta-inplace'] or not self.local_ssds):
                    raise ValueError('several hammerdb.page_masks, receive_jobs or send_buffers stage the saved '
                                     'database afresh for each lane: pgdelta-inplace alone, on local SSDs')
                if self.hammerdb.get('pageclass') and self.methods != ['pgdelta-inplace']:
                    raise ValueError('hammerdb.pageclass classifies the old copy the standby kept: methods must be '
                                     '["pgdelta-inplace"] alone')
                if self.spare_disk_gb:
                    raise ValueError('a snapshot run has no spare disk: set spare_disk_gb to 0')
            elif self.spare_disk_gb * 1e9 < need_spare:
                raise ValueError(f'spare_disk_gb {self.spare_disk_gb} is too small: the pristine copy (S0 on the '
                                 f'source, B on the destination) needs about {need_spare / 1e9:.0f} GB')
        if self.local_ssds not in LOCAL_SSD_COUNTS:
            raise ValueError(f'local_ssds must be one of {LOCAL_SSD_COUNTS} (the counts an N2 accepts, striped)')
        if self.local_ssds and not (self.workload == 'hammerdb' and self.hammerdb.get('snapshot')):
            raise ValueError('local_ssds is for hammerdb snapshot runs: local SSDs start empty, so the run copies a '
                             'snapshot onto them')
        if self.where == 'gcp' and self.workload == 'pgbench' and self.disk_gb * 1e9 < 3 * self.scale * 15e6:
            raise ValueError(f'disk_gb {self.disk_gb} is too small for scale {self.scale}: '
                             f'the source and two copies need about {3 * self.scale * 15e6 / 1e9:.0f} GB')
        return self

    @property
    def database_bytes(self) -> int:
        if self.workload == 'hammerdb':
            # Measured in the first full-size run: 3,200 warehouses were 333 GB of data (pg_basebackup's total)
            # and 396 GB with pg_wal at max_wal_size (64 GB).
            return self.hammerdb['warehouses'] * 105_000_000 + _bytes(self.hammerdb['pg'].get('max_wal_size', '1GB'))
        return self.scale * 15_000_000

    def lanes(self) -> list[dict]:
        """One lane per method and repeat, in run order (pg_basebackup's first: it needs the server running)."""
        from bench.engine import LABELS
        labels = {'pg_basebackup': 'pg_basebackup (copies everything)', **LABELS}
        out = []
        h = (self.hammerdb or {}) if self.workload == 'hammerdb' else {}
        masks, jobs, bufs = h.get('page_masks', ['off']), h.get('receive_jobs'), h.get('send_buffers')
        for method in sorted(self.methods, key=METHODS.index):
            if method == 'pgdelta-inplace' and (masks != ['off'] or jobs or bufs):  # hammerdb.page_masks, ...
                out += [{'id': f'{method}-{m}' + (f'-rj{j}' if j else '') + (f'-sb{b}' if b else ''), 'method': method,
                         'repeat': 1, 'page_mask': m, **({'receive_jobs': j} if j else {}),
                         **({'send_buffers': b} if b else {}),
                         'label': f'{labels[method]} · page mask {m}' + (f' · receiver jobs {j}' if j else '')
                                  + (f' · send buffers {b}' if b else '')}
                        for m in masks for j in (jobs or [None]) for b in (bufs or [None])]
                continue
            for k in range(1, self.repeats + 1):
                suffix = f' · run {k}' if self.repeats > 1 else ''
                out.append({'id': method if self.repeats == 1 else f'{method}-r{k}', 'method': method,
                            'repeat': k, 'label': labels[method] + suffix})
        return out

    def to_json(self) -> dict:
        return asdict(self)


def load(source: dict | None = None, preset: str | None = None, **overrides) -> RunConfig:
    """A config from a preset, then a JSON object, then keyword overrides (None values are ignored)."""
    values = dict(PRESETS.get(preset or 'quick', {}))
    values.update(source or {})
    values.update({k: v for k, v in overrides.items() if v is not None})
    known = {f.name for f in fields(RunConfig)}
    unknown = set(values) - known
    if unknown:
        raise ValueError(f'unknown settings: {", ".join(sorted(unknown))}')
    return RunConfig(**values).validate()


def load_file(path) -> dict:
    with open(path) as f:
        return json.load(f)
