"""Host facts for profiling: what this machine is and how it's set up, once per run, as one JSON object.

    python3 facts.py --out /data/mon/facts.json [--psql PSQL --conn CONN] [--device sdb] [--commit SHA]

Records the kernel, CPU model and generation, Google's machine type, CPU platform and zone (metadata server),
memory, the data disk and its queue settings (read-ahead, scheduler), the kernel's dirty-page and TCP settings,
the clock's offset from its time source (chrony; lines the machines' timelines up), tool versions, and, given a
server, PostgreSQL's settings and whether its connections are encrypted (ssl). Anything missing is null.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import urllib.request

METADATA = 'http://metadata.google.internal/computeMetadata/v1/instance/'
SYSCTL = ('vm.dirty_ratio', 'vm.dirty_background_ratio', 'vm.dirty_bytes', 'vm.dirty_background_bytes',
          'vm.dirty_expire_centisecs', 'vm.dirty_writeback_centisecs', 'vm.swappiness',
          'net.ipv4.tcp_congestion_control', 'net.ipv4.tcp_rmem', 'net.ipv4.tcp_wmem', 'net.core.rmem_max',
          'net.core.wmem_max', 'kernel.yama.ptrace_scope', 'kernel.perf_event_paranoid')
TOOLS = {'postgres': ['postgres', '--version'], 'pg_basebackup': ['pg_basebackup', '--version'],
         'python3': ['python3', '--version'], 'py-spy': ['py-spy', '--version'], 'perf': ['perf', '--version'],
         'bpftrace': ['bpftrace', '--version'], 'fio': ['fio', '--version'], 'iperf3': ['iperf3', '--version']}


def run(argv, timeout=10):
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def metadata(item):
    request = urllib.request.Request(METADATA + item, headers={'Metadata-Flavor': 'Google'})
    try:
        with urllib.request.urlopen(request, timeout=1) as response:
            return response.read().decode().rsplit('/', 1)[-1]
    except OSError:
        return None


def cpu_model():
    for line in (read('/proc/cpuinfo') or '').splitlines():
        if line.startswith('model name'):
            return line.split(':', 1)[1].strip()
    return platform.processor() or None


def disk(device):
    if not device:
        return None
    base = f'/sys/class/block/{device}'
    queue = base + ('/../queue/' if os.path.exists(base + '/partition') else '/queue/')  # a partition: its disk's
    return {'device': device, 'size_bytes': int(read(f'{base}/size') or 0) * 512,
            **{name: read(queue + name) for name in ('read_ahead_kb', 'scheduler', 'max_sectors_kb',
                                                       'nr_requests', 'rotational', 'logical_block_size')}}


def clock():
    text = run(['chronyc', 'tracking'])
    if not text:
        sync = run(['timedatectl', 'timesync-status'])  # systemd-timesyncd instead of chrony
        found = re.search(r'Offset:\s*([+-]?[\d.]+)(us|ms|s)', sync or '')
        scale = {'us': 1e-6, 'ms': 1e-3, 's': 1}
        return {'offset_s': float(found.group(1)) * scale[found.group(2)], 'source': 'timesyncd'} if found else None
    found = re.search(r'System time\s*:\s*([\d.]+) seconds (fast|slow)', text)
    offset = (float(found.group(1)) * (1 if found.group(2) == 'fast' else -1)) if found else None
    source = re.search(r'Reference ID\s*:\s*\S+ \(([^)]*)\)', text)
    return {'offset_s': offset, 'source': source.group(1) if source else None}


def postgres(psql, conn):
    if not psql:
        return None
    settings = run([psql, '-X', '-Atc', "SELECT json_object_agg(name, setting || coalesce(' ' || unit, '')) "
                    'FROM pg_settings', conn])
    version = run([psql, '-X', '-Atc', 'SELECT version()', conn])
    return {'version': version, 'settings': json.loads(settings) if settings else None}


def collect(device=None, psql=None, conn=None, commit=None, pgbin=None):
    env = dict(os.environ)
    if pgbin:
        env['PATH'] = f"{pgbin}:{env.get('PATH', '')}"
    tools = {}
    for name, argv in TOOLS.items():
        exe = os.path.join(pgbin, argv[0]) if pgbin and name in ('postgres', 'pg_basebackup') else argv[0]
        tools[name] = run([exe, *argv[1:]])
    meminfo = read('/proc/meminfo') or ''
    total = re.search(r'MemTotal:\s+(\d+) kB', meminfo)
    return {
        'host': platform.node(), 'kernel': platform.release(), 'machine': platform.machine(),
        'cpus': os.cpu_count(), 'cpu_model': cpu_model(),
        'memory_bytes': int(total.group(1)) * 1024 if total else None,
        'gcp': {item: metadata(item) for item in ('machine-type', 'cpu-platform', 'zone', 'name')},
        'disk': disk(device), 'sysctl': {key: read('/proc/sys/' + key.replace('.', '/')) for key in SYSCTL},
        'clock': clock(), 'tools': tools, 'postgres': postgres(psql, conn), 'commit': commit,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--out', required=True)
    ap.add_argument('--device')
    ap.add_argument('--psql')
    ap.add_argument('--conn', default='host=/tmp user=postgres dbname=postgres')
    ap.add_argument('--pgbin')
    ap.add_argument('--commit')
    a = ap.parse_args(argv)
    facts = collect(a.device, a.psql, a.conn, a.commit, a.pgbin)
    with open(a.out, 'w') as f:
        json.dump(facts, f, indent=1)
    return 0


if __name__ == '__main__':
    sys.exit(main())
