"""Turn one run's monitoring files into, per copy, where its time went: phases, resources against their ceilings,
the bottleneck second by second, the best possible time, waits, queues, and the hottest code.

    python -m bench.monitor.analyze RUN_DIR     (writes RUN_DIR/profile.html and RUN_DIR/profile.json)

RUN_DIR holds calibration.json, facts-<role>.json and limits.json from the session, and one directory per copy
(lanes/<lane>/) with meta.json (t0, t1 on the VMs' clocks; method), host-<role>.jsonl (bench/monitor/sampler.py),
pg-source.jsonl (pgpoll.py), events.jsonl and recv-events.jsonl (pgdelta's progress), *.folded profiles
(collapse.py, py-spy) and pagediff.json. Missing pieces are skipped, never guessed.

The bottleneck of a second is the resource closest to its ceiling, if one is at 85% or more of it; a second
with nothing that busy is "waiting" (round trips, a queue, a lock, a checkpoint), and the waits, queue levels
and off-CPU profiles say on what. The best possible time is the slowest of: bytes read on each side over that
disk's measured read speed, bytes written over its write speed, bytes on the wire over one connection's
measured speed, and bytes hashed over the measured hashing speed of all cores. Actual over best is efficiency.
"""
from __future__ import annotations

import html
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from bench.monitor.collapse import read_folded, top

BUSY = 0.85
BIN = 1.0
SECTOR = 512
MIB = 1 << 20


def load_jsonl(path):
    out = []
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _bins(t0, t1, width=BIN):
    n = max(1, int((t1 - t0) / width + 0.999))
    return [t0 + i * width for i in range(n)]


def _put(acc, t0, t, dt, values):
    """Spread one interval's rates into the bin its end falls in (intervals are 0.1-1 s, bins 1 s)."""
    i = int((t - t0) / BIN)
    for key, value in values.items():
        if value is not None:
            acc[key][i].append((value, dt))


def _finish(acc, n):
    series = {}
    for key, rows in acc.items():
        values = []
        for i in range(n):
            pts = rows.get(i, [])
            total = sum(dt for _, dt in pts)
            values.append(round(sum(v * dt for v, dt in pts) / total, 4) if total else None)
        series[key] = values
    return series


def host_series(records, t0, t1, peers=()):
    """Per-second series from a sampler file, within [t0, t1]."""
    header = next((r for r in records if r.get('k') == 'h'), {})
    hz = header.get('hz', 100)
    n = len(_bins(t0, t1))
    acc = defaultdict(lambda: defaultdict(list))
    sys_rows = [r for r in records if r.get('k') == 's']
    totals = Counter()
    for a, b in zip(sys_rows, sys_rows[1:]):
        if b['t'] < t0 or a['t'] > t1:
            continue
        dt = b['t'] - a['t']
        if dt <= 0:
            continue
        values = {}
        if a.get('cpu') and b.get('cpu'):
            d = [y - x for x, y in zip(a['cpu'], b['cpu'])]
            total = sum(d) or 1
            values.update(cpu_busy=100 * (total - d[3] - d[4]) / total, cpu_iowait=100 * d[4] / total,
                          cpu_steal=100 * d[7] / total, cpu_system=100 * (d[2] + d[5] + d[6]) / total)
        if a.get('disk') and b.get('disk'):
            d = [y - x for x, y in zip(a['disk'], b['disk'])]
            ios = d[0] + d[4]
            values.update(disk_read_mib=d[2] * SECTOR / MIB / dt, disk_write_mib=d[6] * SECTOR / MIB / dt,
                          disk_read_iops=d[0] / dt, disk_write_iops=d[4] / dt,
                          disk_req_kib=(d[2] + d[6]) * SECTOR / 1024 / ios if ios else None,
                          disk_await_ms=(d[3] + d[7]) / ios if ios else None,
                          disk_queue=d[10] / (dt * 1000), disk_util=min(100.0, 100 * d[9] / (dt * 1000)))
            if t0 <= b['t'] <= t1:
                totals['disk_read_bytes'] += d[2] * SECTOR
                totals['disk_write_bytes'] += d[6] * SECTOR
        if a.get('net') and b.get('net'):
            values.update(net_tx_mib=(b['net']['tx_bytes'] - a['net']['tx_bytes']) / MIB / dt,
                          net_rx_mib=(b['net']['rx_bytes'] - a['net']['rx_bytes']) / MIB / dt)
        if a.get('tcp') and b.get('tcp') and 'RetransSegs' in a['tcp']:
            values['tcp_retrans_s'] = (b['tcp']['RetransSegs'] - a['tcp']['RetransSegs']) / dt
        for key in ('cpu_some', 'io_some', 'io_full', 'memory_some'):
            if key in a.get('psi', {}) and key in b.get('psi', {}):
                values['psi_' + key] = min(100.0, 100 * (b['psi'][key] - a['psi'][key]) / (dt * 1e6))
        mem = b.get('mem', {})
        if 'Dirty' in mem:
            values.update(mem_dirty_mib=mem['Dirty'] / 1024, mem_writeback_mib=mem.get('Writeback', 0) / 1024,
                          mem_cached_gib=mem.get('Cached', 0) / MIB)
        if t0 <= b['t'] <= t1 + BIN:
            _put(acc, t0, b['t'], dt, values)
    # Processes and threads.
    names = {r['pid']: r['cmd'] for r in records if r.get('k') == 'c'}
    proc_rows = [r for r in records if r.get('k') == 'p']
    groups = Counter()
    io = defaultdict(Counter)
    for a, b in zip(proc_rows, proc_rows[1:]):
        if b['t'] < t0 or a['t'] > t1:
            continue
        dt = b['t'] - a['t']
        before = {row[0]: row for row in a['procs']}
        best, best_name = 0.0, None
        for row in b['procs']:
            old = before.get(row[0])
            if old is None:
                continue
            group = _group(names.get(row[0], ''))
            cpu = ((row[1] + row[2]) - (old[1] + old[2])) / hz
            groups[group] += cpu
            for k, idx in (('rchar', 4), ('read_bytes', 6), ('wchar', 5), ('write_bytes', 7),
                           ('voluntary', 8), ('forced', 9)):
                if row[idx] is not None and old[idx] is not None:
                    io[group][k] += row[idx] - old[idx]
            threads_old = {t[0]: t for t in (old[10] or [])}
            for t in (row[10] or [[row[0], row[1], row[2], group]]):
                prior = threads_old.get(t[0]) if row[10] else old
                if prior is None:
                    continue
                busy = 100 * ((t[1] + t[2]) - (prior[1] + prior[2])) / hz / dt
                if busy > best:
                    best, best_name = busy, f'{group}/{t[3]}'
        if t0 <= b['t'] <= t1 + BIN:
            _put(acc, t0, b['t'], dt, {'max_thread_cpu': best})
            if best_name:
                acc['max_thread_name'][int((b['t'] - t0) / BIN)].append((best_name, 0))
    # Connections: bytes acknowledged to the peers that carry the copy.
    net_rows = [r for r in records if r.get('k') == 'n']
    for a, b in zip(net_rows, net_rows[1:]):
        if b['t'] < t0 or a['t'] > t1:
            continue
        dt = b['t'] - a['t']
        copy = other = 0
        for peer, row in b['peers'].items():
            old = a['peers'].get(peer)
            if old is None:
                continue
            moved = max(0, row[1] - old[1]) + max(0, row[2] - old[2])
            if peer in peers:
                copy += moved
            else:
                other += moved
        if t0 <= b['t'] <= t1 + BIN:
            _put(acc, t0, b['t'], dt, {'copy_net_mib': copy / MIB / dt, 'other_net_mib': other / MIB / dt})
            totals['copy_net_bytes'] += copy
    names_by_bin = acc.pop('max_thread_name', {})
    series = _finish(acc, n)
    series['max_thread_name'] = [Counter(x for x, _ in names_by_bin.get(i, [])).most_common(1)[0][0]
                                 if names_by_bin.get(i) else None for i in range(n)]
    return series, {'totals': dict(totals), 'cpu_seconds': {k: round(v, 2) for k, v in groups.items()},
                    'io': {k: dict(v) for k, v in io.items()}}


def _group(cmd):
    if any(tool in cmd for tool in TOOLS):
        return 'monitoring'  # the profiling's own cost, kept as one number
    if 'pg_basebackup' in cmd:
        return 'pg_basebackup'
    if 'pg_verifybackup' in cmd:
        return 'pg_verifybackup'
    if 'pgdelta' in cmd or 'multiprocessing' in cmd:
        return 'pgdelta'
    if 'walsender' in cmd:
        return 'postgres-walsender'
    if 'postgres' in cmd:
        return 'postgres'
    if 'tclsh' in cmd or 'hammerdb' in cmd:
        return 'hammerdb'
    return cmd.split()[0].rsplit('/', 1)[-1] if cmd else 'other'


def pg_series(records, t0, t1):
    rows = [r for r in records if r.get('k') == 'q' and t0 - 5 <= r['t'] <= t1 + 5]
    n = len(_bins(t0, t1))
    acc = defaultdict(lambda: defaultdict(list))
    phases, last = [], None
    waits, sender_waits = Counter(), Counter()
    for a, b in zip(rows, rows[1:]):
        dt = b['t'] - a['t']
        if dt <= 0:
            continue
        commits = sum(v[0] for v in b.get('db', {}).values()) - sum(v[0] for v in a.get('db', {}).values())
        values = {'commits_s': commits / dt}
        if a.get('wal') and b.get('wal'):
            values['wal_mib_s'] = (b['wal'].get('wal_bytes', 0) - a['wal'].get('wal_bytes', 0)) / MIB / dt
            values['wal_fpi_s'] = (b['wal'].get('wal_fpi', 0) - a['wal'].get('wal_fpi', 0)) / dt
        if a.get('ckpt') and b.get('ckpt'):
            values['ckpt_buffers_s'] = (b['ckpt'].get('buffers_written', 0) - a['ckpt'].get('buffers_written', 0)) / dt
        if t0 <= b['t'] <= t1 + BIN:
            _put(acc, t0, b['t'], dt, values)
    for r in rows:
        if not t0 <= r['t'] <= t1:
            continue
        phase = r['progress'][0]['phase'] if r.get('progress') else None
        if phase != last:
            phases.append([round(r['t'], 3), phase])
            last = phase
        for w in r.get('waits', []):
            if w.get('backend_type') == 'client backend' and w.get('state') == 'active':
                waits[w.get('wait_event') or 'CPU'] += w['n']
        for s in r.get('senders', []):
            if s.get('application_name') == 'pg_basebackup':
                sender_waits[s.get('wait_event') or 'CPU'] += 1
    ssl = sorted({str(s.get('ssl')) for r in rows for s in r.get('senders', [])})
    return _finish(acc, n), {'basebackup_phases': phases, 'session_waits': dict(waits.most_common(12)),
                             'walsender_waits': dict(sender_waits.most_common(8)), 'walsender_ssl': ssl}


def workload(records, window, t0, t1, orders=(), baseline=None):
    """The workload's commits per second before, during and after the copy (pg-source.jsonl), and the slowdown:
    1 - during / before. Each rate is the change in commits over a segment's first and last poll. With the
    new-orders poller's records (orders-source.jsonl), also new orders per minute in each segment, the number
    Google's TPROC-C benchmark publishes. A snapshot run gives its `baseline` [start, cut]: steady load after the
    ramp-up, before the cut (the meter's forced checkpoints come after it); "before" is then that window, and
    "behind" the stretch from the cut to the copy."""
    w0, w1 = window
    b0, b1 = baseline if baseline else (w0, t0)
    rows = [(r['t'], sum(v[0] for v in r.get('db', {}).values())) for r in records if r.get('k') == 'q' and r.get('db')]
    placed = [(r['t'], r['orders']) for r in orders if r.get('k') == 'o' and r.get('orders') is not None]

    def rate(series, a, b, per=1.0):
        seg = [x for x in series if a <= x[0] <= b]
        if len(seg) < 2 or seg[-1][0] <= seg[0][0]:
            return None
        return round((seg[-1][1] - seg[0][1]) / (seg[-1][0] - seg[0][0]) * per, 1)

    before, during, after = rate(rows, b0, b1), rate(rows, t0, t1), rate(rows, t1, w1)
    out = {'before_commits_s': before, 'during_commits_s': during, 'after_commits_s': after,
           'slowdown': round(1 - during / before, 4) if before and during is not None else None}
    if baseline:
        out.update(baseline=[b0, b1], behind_commits_s=rate(rows, b1, t0))
    if placed:
        out.update(before_new_orders_min=rate(placed, b0, b1, 60), during_new_orders_min=rate(placed, t0, t1, 60),
                   after_new_orders_min=rate(placed, t1, w1, 60))
        if baseline:
            out['behind_new_orders_min'] = rate(placed, b1, t0, 60)
    return out


def disk_free(records):
    """The least free space each watched folder had during the profiling (the sampler's df), in bytes, with its
    filesystem's size: a copy that dies with a full disk shows it here."""
    head = next((r for r in records if r.get('k') == 'h'), {})
    least = {}
    for r in records:
        for mount, free in (r.get('df') or {}).items():
            if free is not None and (mount not in least or free < least[mount]):
                least[mount] = free
    return {m: {'min_free_bytes': v, 'size_bytes': (head.get('mounts') or {}).get(m)} for m, v in least.items()}


def event_series(events, t0, t1, wall0):
    """pgdelta's progress, on the VM clock: its 't' counts from its own start, whose wall time it records."""
    n = len(_bins(t0, t1))
    acc = defaultdict(lambda: defaultdict(list))
    rows = [e for e in events if e.get('kind') in ('progress', 'done')]
    for a, b in zip(rows, rows[1:]):
        dt = b['t'] - a['t']
        if dt <= 0:
            continue
        at = wall0 + b['t']
        values = {}
        for key in ('bytes_sent', 'bytes_read', 'bytes_received', 'page_bytes_received'):
            if key in a and key in b:
                values[key + '_mib_s'] = (b[key] - a[key]) / MIB / dt
        pipe = b.get('pipe', {})
        for key in ('plan_ahead_bytes', 'read_inflight_bytes', 'sock_unsent', 'sock_unacked'):
            if key in pipe:
                values[key.replace('_bytes', '') + '_mib'] = pipe[key] / MIB
        for key in ('fsync_queue', 'decompress_tasks'):
            if key in b:
                values[key] = b[key]
        old, new = a.get('pipe', {}).get('waits', {}), pipe.get('waits', {})
        for kind, (count, seconds) in new.items():
            if kind in old:
                values[f'wait_{kind}_share'] = min(1.0, (seconds - old[kind][1]) / dt)
        if 'recv_wait_s' in a and 'recv_wait_s' in b:
            values['recv_wait_share'] = min(1.0, (b['recv_wait_s'] - a['recv_wait_s']) / dt)
        if t0 <= at <= t1 + BIN:
            _put(acc, t0, at, dt, values)
    return _finish(acc, n)


def ceilings(calibration):
    cal = calibration or {}
    disk = cal.get('disk', {})
    net = cal.get('net', {})
    one = net.get('to_peer_1', {}).get('gbit_s')
    return {'disk_read_mib': disk.get('read_seq', {}).get('mib_s'), 'disk_write_mib': disk.get('write_seq', {}).get('mib_s'),
            'net_one_mib': one * 1e9 / 8 / MIB if one else None,
            'hash_mib': (cal.get('hash', {}).get('all_cores_mb_s') or 0) * 1e6 / MIB or None}


def bottleneck(src, dst, ceil, n):
    """Per second: the resource closest to its ceiling (if at BUSY or more), and the share of time each held it."""
    checks = [('source disk read', src.get('disk_read_mib'), ceil['disk_read_mib']),
              ('dest disk read', dst.get('disk_read_mib'), ceil['disk_read_mib']),
              ('dest disk write', dst.get('disk_write_mib'), ceil['disk_write_mib']),
              ('network', src.get('copy_net_mib'), ceil['net_one_mib']),
              ('source one thread', src.get('max_thread_cpu'), 100.0),
              ('dest one thread', dst.get('max_thread_cpu'), 100.0),
              ('source all cores', src.get('cpu_busy'), 100.0),
              ('dest all cores', dst.get('cpu_busy'), 100.0)]
    labels, ratios = [], {name: [] for name, _, _ in checks}
    for i in range(n):
        best, best_ratio = 'waiting', 0.0
        for name, values, limit in checks:
            value = values[i] if values and i < len(values) else None
            ratio = value / limit if value is not None and limit else None
            ratios[name].append(None if ratio is None else round(ratio, 3))
            if ratio is not None and ratio > best_ratio:
                best, best_ratio = name, ratio
        labels.append(best if best_ratio >= BUSY else 'waiting')
    share = Counter(labels)
    return labels, ratios, {k: round(v / n, 3) for k, v in share.most_common()}


def best_time(src_tot, dst_tot, events_done, ceil, method):
    parts = {}
    if ceil['disk_read_mib']:
        parts['source disk read'] = src_tot.get('disk_read_bytes', 0) / MIB / ceil['disk_read_mib']
        parts['dest disk read'] = dst_tot.get('disk_read_bytes', 0) / MIB / ceil['disk_read_mib']
    if ceil['disk_write_mib']:
        parts['dest disk write'] = dst_tot.get('disk_write_bytes', 0) / MIB / ceil['disk_write_mib']
    if ceil['net_one_mib']:
        parts['network'] = src_tot.get('copy_net_bytes', 0) / MIB / ceil['net_one_mib']
    if ceil['hash_mib'] and method.startswith('pgdelta') and events_done:
        parts['hashing'] = events_done.get('bytes_read', 0) / MIB / ceil['hash_mib']  # each side, in parallel
    limit = max(parts, key=parts.get) if parts else None
    return {'seconds': round(parts[limit], 2) if limit else None, 'limited_by': limit,
            'parts': {k: round(v, 2) for k, v in parts.items()}}


def phases(meta, pg_extra, events, recv):
    t0, t1 = meta['t0'], meta['t1']
    if meta.get('method', '').startswith('pgdelta'):
        done = next((e for e in reversed(events) if e.get('kind') == 'done'), {})
        marks = done.get('phases') or []
        points = [[t0, 'launch']] + [[w, name] for name, w in marks if t0 <= w <= t1] + [[t1, 'end']]
    else:
        points = [[t0, 'launch']] + [[t, p or 'finishing'] for t, p in pg_extra['basebackup_phases']] + [[t1, 'end']]
    out = []
    for (a, name), (b, _) in zip(points, points[1:]):
        if b > a:
            out.append({'phase': name, 'start_s': round(a - t0, 2), 'seconds': round(b - a, 2)})
    return out


TOOLS = ('bench/monitor/', 'util_series', 'py-spy', 'perf ', 'bpftrace')  # the profiling and the live gauges
IDLE = re.compile(r'^(swapper|:0)\\b|cpuidle|pv_native_safe_halt|do_idle')
SCHEDULER = re.compile(r'^(__schedule|schedule|schedule_\w+|preempt_schedule\w*|io_schedule\w*|__switch_to)$')


def offcpu_by_process(stacks, host_records):
    """Off-CPU stacks keyed 'comm:pid': the root becomes the process's group (pgdelta, pg_basebackup, the
    walsender, other server processes), the monitoring tools' own sleeps are dropped, and the scheduler's
    frames at the leaf go, so the leaf is the call that blocked (a socket read, a disk wait, a lock)."""
    names = {str(r['pid']): r['cmd'] for r in host_records if r.get('k') == 'c'}
    out = Counter()
    for stack, us in stacks.items():
        root, *frames = stack.split(';')
        pid = root.rsplit(':', 1)[-1]
        cmd = names.get(pid, '')
        if any(tool in cmd for tool in TOOLS):
            continue
        while frames and SCHEDULER.match(frames[-1]):
            frames.pop()
        comm = root.rsplit(':', 1)[0]
        group = _group(cmd) if cmd else comm
        if comm.startswith('pgdelta-'):  # a pgdelta thread the OS knows by name (pgdelta.threadnames)
            group = f'{group}/{comm}'
        out[';'.join([group, *frames])] += us
    return out


def lane_report(lane_dir, session):
    meta = load_json(lane_dir / 'meta.json')
    if not meta or 't0' not in meta:
        return None
    t0, t1 = meta['t0'], meta['t1']
    n = len(_bins(t0, t1))
    roles = session.get('roles', {})
    src_rec, dst_rec = load_jsonl(lane_dir / 'host-source.jsonl'), load_jsonl(lane_dir / 'host-dest.jsonl')
    src, src_x = host_series(src_rec, t0, t1, peers=[roles.get('dest_ip')] if roles.get('dest_ip') else ())
    dst, dst_x = host_series(dst_rec, t0, t1, peers=[roles.get('source_ip')] if roles.get('source_ip') else ())
    pg, pg_x = pg_series(load_jsonl(lane_dir / 'pg-source.jsonl'), t0, t1)
    events, recv = load_jsonl(lane_dir / 'events.jsonl'), load_jsonl(lane_dir / 'recv-events.jsonl')
    start = next((e for e in events if e.get('kind') == 'start'), None)
    ev = event_series(events, t0, t1, start['wall'] - start['t']) if start and 'wall' in start else {}
    rstart = next((e for e in recv if e.get('kind') == 'start'), None)
    rev = event_series(recv, t0, t1, rstart['wall'] - rstart['t']) if rstart and 'wall' in rstart else {}
    ceil = ceilings(session.get('calibration'))
    labels, ratios, shares = bottleneck(src, dst, ceil, n)
    done = next((e for e in reversed(events) if e.get('kind') == 'done'), None)
    best = best_time(src_x['totals'], dst_x['totals'], done, ceil, meta.get('method', ''))
    elapsed = t1 - t0
    profiles = {}
    for path in sorted(lane_dir.glob('*.folded')):
        stacks = read_folded(re.sub(r'process \d+:"([^"]{0,40})[^"]*"', r'process \1', path.read_text()))
        if path.stem.startswith('offcpu-'):
            role = path.stem.split('-', 1)[1]
            stacks = offcpu_by_process(stacks, load_jsonl(lane_dir / f'host-{role}.jsonl'))
        elif path.stem.startswith('oncpu-'):
            idle = sum(n for s, n in stacks.items() if IDLE.search(s))
            stacks = Counter({s: n for s, n in stacks.items() if not IDLE.search(s)})
            if stacks:
                profiles[path.stem + '-idle'] = {'samples': idle, 'top': []}
        if stacks:
            profiles[path.stem] = {'samples': sum(stacks.values()), 'top': top(stacks, 12)}
            if path.stem.startswith('offcpu-'):
                by = Counter()
                for stack, us in stacks.items():
                    by[stack.split(';', 1)[0]] += us
                profiles[path.stem]['seconds_by_process'] = {k: round(v / 1e6, 2) for k, v in by.most_common()}
    pg_rows = load_jsonl(lane_dir / 'pg-source.jsonl')
    load = (workload(pg_rows, meta['window'], t0, t1, load_jsonl(lane_dir / 'orders-source.jsonl'),
                     baseline=meta.get('baseline')) if meta.get('window') else None)
    drv_rec = load_jsonl(lane_dir / 'host-driver.jsonl')
    driver = host_series(drv_rec, t0, t1)[1] if drv_rec else None  # the HammerDB VM: is the load generator the limit?
    return {'lane': meta.get('arm') or lane_dir.name, 'method': meta.get('method'), 'elapsed_s': round(elapsed, 2),
            'workload': load, 'check': meta.get('check'), 'timing': meta.get('timing'),
            'phases': phases(meta, pg_x, events, recv), 'best_possible': best,
            'efficiency': round(best['seconds'] / elapsed, 3) if best['seconds'] else None,
            'bottleneck_share': shares, 'source': src_x, 'dest': dst_x, 'driver': driver, 'postgres': pg_x,
            'pagediff': load_json(lane_dir / 'pagediff.json'), 'profiles': profiles,
            'disk_free': {'source': disk_free(src_rec), 'dest': disk_free(dst_rec)},
            'series': {'source': src, 'dest': dst, 'postgres': pg, 'sender': ev, 'receiver': rev,
                       'ratios': ratios, 'bottleneck': labels}}


# ---- report ---------------------------------------------------------------------------------------------------

COLORS = ['#3b6fd4', '#d4553b', '#2f9e6a', '#9b59b6', '#c49a00', '#17a2b8', '#777777', '#e67e22']


def chart(title, lines, unit='', height=150, width=760, ymax=None):
    pts = [v for _, ys in lines for v in ys if v is not None]
    if not pts:
        return ''
    top_v = ymax or max(pts) * 1.1 or 1
    n = max(len(ys) for _, ys in lines)
    sx = lambda i: 50 + (width - 60) * i / max(1, n - 1)
    sy = lambda v: 10 + (height - 30) * (1 - min(v, top_v) / top_v)
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">',
           f'<text x="50" y="9" class="t">{html.escape(title)} ({html.escape(unit)})</text>',
           f'<line x1="50" y1="{height - 20}" x2="{width - 10}" y2="{height - 20}" class="ax"/>',
           f'<text x="45" y="{sy(top_v) + 4:.0f}" class="y">{top_v:.3g}</text>',
           f'<text x="45" y="{height - 16}" class="y">0</text>',
           f'<text x="{width - 10}" y="{height - 4}" class="x">{n} s</text>']
    for k, (label, ys) in enumerate(lines):
        color = COLORS[k % len(COLORS)]
        segment, segs = [], []
        for i, v in enumerate(ys):
            if v is None:
                if segment:
                    segs.append(segment)
                segment = []
            else:
                segment.append(f'{sx(i):.1f},{sy(v):.1f}')
        if segment:
            segs.append(segment)
        for s in segs:
            out.append(f'<polyline fill="none" stroke="{color}" stroke-width="1.5" points="{" ".join(s)}"/>')
        out.append(f'<text x="{60 + 150 * k}" y="{height - 4}" fill="{color}" class="l">{html.escape(label)}</text>')
    out.append('</svg>')
    return ''.join(out)


def render(run_dir, lanes, session):
    parts = ['<!doctype html><meta charset="utf-8"><title>Profile</title><style>',
             'body{font:14px system-ui,sans-serif;margin:24px;max-width:820px;color:#222;background:#fff}',
             'svg{width:100%;height:auto;margin:6px 0}.t{font-size:12px;font-weight:600}.y{font-size:10px;'
             'text-anchor:end}.x{font-size:10px;text-anchor:end}.l{font-size:11px}.ax{stroke:#999}',
             'table{border-collapse:collapse;font-size:12px}td,th{border-bottom:1px solid #ddd;padding:3px 8px;'
             'text-align:left}</style>', f'<h1>Profile: {html.escape(run_dir.name)}</h1>']
    cal = session.get('calibration') or {}
    parts.append(f'<p>Ceilings: <code>{html.escape(json.dumps(ceilings(cal)))}</code></p>')
    for lane in lanes:
        s = lane['series']
        parts.append(f"<h2>{html.escape(lane['lane'])}: {lane['elapsed_s']} s</h2>")
        best = lane['best_possible']
        if lane.get('workload'):
            parts.append(f"<p>Workload: {html.escape(json.dumps(lane['workload']))}; check: "
                         f"{html.escape(json.dumps((lane.get('check') or {}).get('ok')))}</p>")
        parts.append(f"<p>Best possible {best['seconds']} s ({html.escape(str(best['limited_by']))}); "
                     f"efficiency {lane['efficiency']}. Bottleneck share: "
                     f"{html.escape(json.dumps(lane['bottleneck_share']))}</p>")
        parts.append('<table><tr><th>phase</th><th>start (s)</th><th>seconds</th></tr>' + ''.join(
            f"<tr><td>{html.escape(str(p['phase']))}</td><td>{p['start_s']}</td><td>{p['seconds']}</td></tr>"
            for p in lane['phases']) + '</table>')
        ratio_lines = [(k, v) for k, v in s['ratios'].items() if any(x is not None for x in v)]
        parts.append(chart('Each resource as a share of its ceiling', ratio_lines, '1 = at ceiling', ymax=1.2))
        parts.append(chart('Disk', [('source read', s['source'].get('disk_read_mib', [])),
                                    ('dest read', s['dest'].get('disk_read_mib', [])),
                                    ('dest write', s['dest'].get('disk_write_mib', []))], 'MiB/s'))
        parts.append(chart('Network for the copy', [('source to dest', s['source'].get('copy_net_mib', [])),
                                                    ('other traffic', s['source'].get('other_net_mib', []))], 'MiB/s'))
        parts.append(chart('CPU', [('source all', s['source'].get('cpu_busy', [])),
                                   ('source busiest thread', s['source'].get('max_thread_cpu', [])),
                                   ('dest all', s['dest'].get('cpu_busy', [])),
                                   ('dest busiest thread', s['dest'].get('max_thread_cpu', []))], '%'))
        parts.append(chart('Waiting (Linux pressure stalls)', [('source io', s['source'].get('psi_io_some', [])),
                                                               ('dest io', s['dest'].get('psi_io_some', [])),
                                                               ('source cpu', s['source'].get('psi_cpu_some', []))],
                           '% of time'))
        parts.append(chart('Disk queue', [('source', s['source'].get('disk_queue', [])),
                                          ('dest', s['dest'].get('disk_queue', []))], 'requests'))
        queues = [(k, v) for k, v in {**s['sender'], **s['receiver']}.items() if k.endswith(('_mib', 'queue'))
                  and not k.endswith('_s_mib')]
        parts.append(chart('pgdelta queues', queues, 'MiB or items'))
        waits = [(k, v) for k, v in {**s['sender'], **s['receiver']}.items() if k.endswith('_share')]
        parts.append(chart('pgdelta waiting', waits, 'share of time', ymax=1.0))
        parts.append(chart('Database', [('commits/s', s['postgres'].get('commits_s', [])),
                                        ('WAL MiB/s', s['postgres'].get('wal_mib_s', []))], 'per second'))
        pg = lane['postgres']
        parts.append(f"<p>pg_basebackup's server side waited on: {html.escape(json.dumps(pg['walsender_waits']))}; "
                     f"sessions waited on: {html.escape(json.dumps(pg['session_waits']))}; "
                     f"encrypted: {html.escape(json.dumps(pg['walsender_ssl']))}</p>")
        for name, prof in lane['profiles'].items():
            parts.append(f"<h3>{html.escape(name)} ({prof['samples']})</h3><table><tr><th>frame</th><th>self</th>"
                         f"<th>total</th></tr>" + ''.join(
                             f'<tr><td>{html.escape(f)}</td><td>{own:.1%}</td><td>{inc:.1%}</td></tr>'
                             for f, own, inc in prof['top']) + '</table>')
        if lane.get('pagediff'):
            d = lane['pagediff']
            parts.append(f"<p>True changed pages: {d['changed_pages']} of {d['pages']} ({d['changed_share']:.2%})</p>")
    return '\n'.join(parts)


def analyze(run_dir):
    run_dir = Path(run_dir)
    session = {'calibration': load_json(run_dir / 'calibration.json'), 'limits': load_json(run_dir / 'limits.json'),
               'roles': load_json(run_dir / 'roles.json') or {}}
    lanes = [r for r in (lane_report(d, session) for d in sorted((run_dir / 'lanes').glob('*')) if d.is_dir()) if r]
    summary = [{k: v for k, v in lane.items() if k != 'series'} for lane in lanes]
    (run_dir / 'profile.json').write_text(json.dumps({'session': session, 'lanes': summary}, indent=1))
    (run_dir / 'profile.html').write_text(render(run_dir, lanes, session))
    return summary


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__)
        return 2
    for lane in analyze(argv[0]):
        print(f"{lane['lane']}: {lane['elapsed_s']} s, best {lane['best_possible']['seconds']} s "
              f"({lane['best_possible']['limited_by']}), bottleneck {lane['bottleneck_share']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
