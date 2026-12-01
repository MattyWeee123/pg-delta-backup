"""Calibration for profiling: this session's ceilings, measured on the machines themselves, before any copy.

    python3 calibrate.py --out /data/mon/calibration.json disk --dir /data [--seconds 20]
    python3 calibrate.py --out ... net --peer 10.0.0.3 [--seconds 10]     (iperf3 -s must run on the peer)
    python3 calibrate.py --out ... ping --peer 10.0.0.3
    python3 calibrate.py --out ... hash [--seconds 3]
    python3 calibrate.py --out ... pipeline --source S --basis B --pg-controldata PATH

Each subcommand adds its key to the JSON file:

  disk      fio on the data disk: sequential read and write (1 MiB, 16 deep, direct) in MiB/s, and random 8 KiB
            reads (32 deep) in IOPS, with latency percentiles. These are the disk ceilings a copy is held to.
  net       iperf3 to the peer with 1 and 8 connections, both directions, in Gbit/s: the link ceiling for one
            connection (what pg_basebackup and pgdelta each use) and for many.
  ping      round-trip time: what each protocol round trip costs.
  hash      pgdelta's own page hashing (keyed BLAKE2b, 8 KiB pages): MB/s on one core and on all of them.
  pipeline  pgdelta's whole pipeline with no disk or network in the way: `pgdelta local --in-place` between two
            identical copies already in memory (run twice; the second counts). If this is far faster than the
            disk, the language isn't the bottleneck.

Standard library only (plus fio, iperf3 and ping where those run).
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PAGE = 8192


def fio(directory, name, rw, bs, depth, seconds, size_mib=None):
    path = Path(directory) / 'calibrate.fio'
    # 8 GiB, or a quarter of the free space if that's less; reads use only what the write test wrote, since the
    # rest of the file is holes that read back as zeros without touching the disk.
    size = f"{size_mib or min(8 << 10, shutil.disk_usage(directory).free // 4 >> 20)}M"
    out = subprocess.run(['fio', f'--name={name}', f'--filename={path}', f'--rw={rw}', f'--bs={bs}',
                          f'--iodepth={depth}', '--ioengine=libaio', '--direct=1', f'--size={size}',
                          f'--runtime={seconds}', '--time_based', '--group_reporting', '--output-format=json'],
                         capture_output=True, text=True, check=True)
    job = json.loads(out.stdout)['jobs'][0]
    side = job['read'] if 'read' in rw else job['write']
    pct = side.get('clat_ns', {}).get('percentile', {})
    return {'mib_s': round(side['bw'] / 1024, 1), 'iops': round(side['iops']),
            'lat_ms': {p: round(pct[k] / 1e6, 3) for p, k in (('p50', '50.000000'), ('p99', '99.000000'))
                       if k in pct}}


def disk(directory, seconds):
    try:
        size = min(8 << 10, shutil.disk_usage(directory).free // 4 >> 20)
        write = fio(directory, 'write', 'write', '1M', 16, seconds, size)
        # A time-based write wraps around the file, so what was written is at most the file's size.
        written = max(256, min(size, int(write['mib_s'] * seconds * 0.9)))
        result = {'write_seq': write, 'read_seq': fio(directory, 'read', 'read', '1M', 16, seconds, written),
                  'read_rand_8k': fio(directory, 'randread', 'randread', '8k', 32, max(5, seconds // 2), written)}
    finally:
        (Path(directory) / 'calibrate.fio').unlink(missing_ok=True)
    return result


def iperf(peer, seconds, streams, reverse, attempts=4):
    argv = ['iperf3', '-c', peer, '-t', str(seconds), '-P', str(streams), '-J'] + (['-R'] if reverse else [])
    for attempt in range(attempts):  # the server refuses a test while it is still closing the last one
        out = subprocess.run(argv, capture_output=True, text=True)
        if out.returncode == 0:
            break
        time.sleep(2 + 2 * attempt)
    else:
        raise RuntimeError(f'iperf3 {" ".join(argv[1:])} failed: {(out.stdout + out.stderr)[-300:]}')
    end = json.loads(out.stdout)['end']
    return {'gbit_s': round(end['sum_received']['bits_per_second'] / 1e9, 3),
            'retransmits': end.get('sum_sent', {}).get('retransmits')}


def net(peer, seconds):
    return {f'{"from" if reverse else "to"}_peer_{streams}': iperf(peer, seconds, streams, reverse)
            for streams in (1, 8) for reverse in (False, True)}


def ping(peer, count=20):
    text = subprocess.run(['ping', '-c', str(count), '-i', '0.2', '-q', peer], capture_output=True,
                          text=True).stdout
    found = re.search(r'= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms', text)
    return dict(zip(('min_ms', 'avg_ms', 'max_ms', 'mdev_ms'), map(float, found.groups()))) if found else None


def _hash_for(seconds, algorithm='blake2b'):
    sys.path.insert(0, str(REPO))
    from pgdelta.hashing import Hasher, new_key
    hasher, page = Hasher(new_key(), algorithm), os.urandom(PAGE)
    pages, deadline = 0, time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        for _ in range(256):
            hasher.leaf(page)
        pages += 256
    return pages


def hashing(seconds):
    one = _hash_for(seconds) * PAGE / seconds / 1e6
    workers = os.cpu_count() or 1
    with multiprocessing.get_context('spawn').Pool(workers) as pool:
        total = sum(pool.map(_hash_for, [seconds] * workers)) * PAGE / seconds / 1e6
    # One core of each other algorithm pgdelta can use here (--hash): BLAKE2b's figures above stay the reference.
    sys.path.insert(0, str(REPO))
    from pgdelta.hashing import ALGORITHMS, usable
    others = {algorithm: round(_hash_for(seconds, algorithm) * PAGE / seconds / 1e6)
              for algorithm in ALGORITHMS if algorithm != 'blake2b' and usable(algorithm)}
    return {'one_core_mb_s': round(one), 'all_cores_mb_s': round(total), 'cores': workers,
            'one_core_mb_s_by_algorithm': {'blake2b': round(one), **others}}


def pipeline(source, basis, pg_controldata, out_dir):
    runs = []
    for attempt in range(2):
        stats = Path(out_dir) / f'pipeline-{attempt}.json'
        started = time.perf_counter()
        subprocess.run([sys.executable, '-m', 'pgdelta', 'local', '--source', source, '--basis', basis,
                        '--in-place', '--pg-controldata', pg_controldata, '--stats-json', str(stats)],
                       cwd=REPO, check=True, capture_output=True)
        elapsed = time.perf_counter() - started
        data = json.loads(stats.read_text())
        size = sum(f.stat().st_size for f in Path(source).rglob('*') if f.is_file())
        runs.append({'elapsed_s': round(elapsed, 3), 'bytes': size, 'mb_s': round(size / elapsed / 1e6),
                     'pages_sent': data.get('pages', {}).get('sent')})
    return {'cold': runs[0], 'warm': runs[1]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--out', required=True)
    sub = ap.add_subparsers(dest='what', required=True)
    d = sub.add_parser('disk')
    d.add_argument('--dir', default='/data')
    d.add_argument('--seconds', type=int, default=20)
    n = sub.add_parser('net')
    n.add_argument('--peer', required=True)
    n.add_argument('--seconds', type=int, default=10)
    p = sub.add_parser('ping')
    p.add_argument('--peer', required=True)
    h = sub.add_parser('hash')
    h.add_argument('--seconds', type=float, default=3)
    q = sub.add_parser('pipeline')
    q.add_argument('--source', required=True)
    q.add_argument('--basis', required=True)
    q.add_argument('--pg-controldata', required=True)
    a = ap.parse_args(argv)
    out = Path(a.out)
    results = json.loads(out.read_text()) if out.exists() else {}
    if a.what == 'disk':
        results['disk'] = disk(a.dir, a.seconds)
    elif a.what == 'net':
        results['net'] = net(a.peer, a.seconds)
    elif a.what == 'ping':
        results['ping'] = ping(a.peer)
    elif a.what == 'hash':
        results['hash'] = hashing(a.seconds)
    else:
        results['pipeline'] = pipeline(a.source, a.basis, a.pg_controldata, out.parent)
    results.setdefault('measured_at', {})[a.what] = time.time()
    out.write_text(json.dumps(results, indent=1))
    print(json.dumps({a.what: results[a.what]}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
