"""Host sampler for profiling a copy: raw kernel counters every --interval seconds, as JSON lines.

    sudo python3 sampler.py --out /data/mon/host.jsonl [--interval 0.1] [--procs-every 5] [--sockets-every 10]
                            [--device sdb] [--iface ens4] [--peers 10.0.0.3,10.0.0.4] [--match REGEX]
                            [--mounts /data,/spare]

Each line holds raw, cumulative counters; the analysis (bench/monitor/analyze.py) takes differences. "k" is the
kind of line:

  h  header, once: interval, data device, interface, CPU count, clock ticks per second, page size, host name,
     and each watched folder's filesystem size (--mounts)
  s  system, every interval: /proc/stat (each CPU's user, nice, system, idle, iowait, irq, softirq and steal
     ticks, context switches, runnable and blocked tasks), the data disk's /proc/diskstats (reads, merges,
     sectors, ms; writes, ...; in flight, busy ms, weighted ms: the queue), /proc/meminfo's page cache and dirty
     pages, /proc/vmstat's paging and reclaim counters, /proc/pressure's stall totals (cpu, io, memory; us),
     the interface's bytes, packets and drops, TCP's segments and retransmits (/proc/net/snmp), and the free
     bytes of each watched folder's filesystem ("df", from statvfs: a disk filling up shows here)
  p  processes whose command line matches --match, every --procs-every samples: per process its CPU ticks,
     /proc/<pid>/io (bytes asked for and bytes that reached the disk: the difference is the page cache),
     voluntary and forced context switches, and for a multi-threaded process each thread's CPU ticks and name
  c  a matched process's command line, the first time it is seen
  n  TCP connections, every --sockets-every samples (`ss -tin`): bytes sent, acknowledged and received summed
     by peer address, and for peers in --peers each connection's round trip, congestion window, retransmits,
     delivery rate, send queue and the share of time it was limited by the receiver's window or its own buffer

Nothing here is computed beyond parsing, so a sample costs a handful of small file reads. Run as root to read
other users' /proc/<pid>/io. SIGTERM or SIGINT stops it; lines are flushed every second and at the end.
Standard library only: the VMs run it from the code tarball.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

MATCH = r'postgres|pg_basebackup|pgdelta|pg_verifybackup|multiprocessing|hammerdb|tclsh|py-spy|perf|bpftrace|monitor/|util_series'
MEMINFO = ('MemTotal', 'MemFree', 'MemAvailable', 'Buffers', 'Cached', 'Dirty', 'Writeback', 'Active(file)',
           'Inactive(file)')
VMSTAT = ('pgpgin', 'pgpgout', 'pgfault', 'pgmajfault', 'pgscan_kswapd', 'pgscan_direct', 'pgsteal_kswapd',
          'pgsteal_direct', 'workingset_refault_file', 'nr_dirty', 'nr_writeback', 'nr_dirtied', 'nr_written')
TCP = ('ActiveOpens', 'InSegs', 'OutSegs', 'RetransSegs', 'InErrs', 'OutRsts')
THREADED = re.compile(r'pgdelta|pg_basebackup|python')  # processes whose threads are listed one by one


def read(path, default=None):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def default_interface(proc='/proc'):
    for line in (read(f'{proc}/net/route') or '').splitlines()[1:]:
        fields = line.split()
        if len(fields) > 2 and fields[1] == '00000000':
            return fields[0]
    return None


def data_device(mount='/data'):
    try:
        source = subprocess.run(['findmnt', '-no', 'SOURCE', mount], capture_output=True, text=True).stdout.strip()
    except OSError:
        return None
    source = source.split('[', 1)[0]  # a bind mount or volume: '/dev/vdb1[/var/lib/docker/...]'
    return os.path.basename(os.path.realpath(source)) if source else None


def free_bytes(path):
    """(free bytes an unprivileged process can use, filesystem size) for the filesystem holding `path`."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


def cpu_times(text):
    """/proc/stat: {'cpu': [8 ticks], 'cpu0': [...], ...}, context switches, runnable, blocked."""
    cpus, extra = {}, {}
    for line in text.splitlines():
        name, _, rest = line.partition(' ')
        if name.startswith('cpu'):
            cpus[name] = [int(x) for x in rest.split()[:8]]
        elif name in ('ctxt', 'procs_running', 'procs_blocked'):
            extra[name] = int(rest)
    return cpus, extra


def disk_fields(text, device):
    for line in text.splitlines():
        fields = line.split()
        if len(fields) > 13 and fields[2] == device:
            return [int(x) for x in fields[3:14]]
    return None


def keyed(text, keys, sep=None):
    """Lines 'name value ...' (or 'name: value kB') reduced to the keys asked for."""
    out = {}
    for line in text.splitlines():
        parts = line.replace(':', ' ').split() if sep is None else line.split(sep)
        if len(parts) >= 2 and parts[0] in keys:
            out[parts[0]] = int(parts[1])
    return out


def pressure(proc):
    out = {}
    for what in ('cpu', 'io', 'memory'):
        text = read(f'{proc}/pressure/{what}')
        if text is None:
            continue
        for line in text.splitlines():
            kind, _, rest = line.partition(' ')
            found = re.search(r'total=(\d+)', rest)
            if found:
                out[f'{what}_{kind}'] = int(found.group(1))
    return out


def interface(text, name):
    for line in text.splitlines():
        label, _, rest = line.partition(':')
        if label.strip() == name:
            f = [int(x) for x in rest.split()]
            return {'rx_bytes': f[0], 'rx_packets': f[1], 'rx_drop': f[3], 'tx_bytes': f[8], 'tx_packets': f[9],
                    'tx_drop': f[11]}
    return None


def tcp_counters(text):
    lines = [line.split() for line in text.splitlines() if line.startswith('Tcp:')]
    if len(lines) < 2:
        return {}
    names, values = lines[0][1:], lines[1][1:]
    return {n: int(v) for n, v in zip(names, values) if n in TCP}


def process_sample(proc, pid, threaded):
    """One process: [pid, utime, stime, threads, rchar, wchar, read_bytes, write_bytes, voluntary, forced,
    [[tid, utime, stime, name], ...] or None], or None if it is gone."""
    stat = read(f'{proc}/{pid}/stat')
    if stat is None:
        return None
    fields = stat[stat.rindex(')') + 2:].split()
    utime, stime, threads = int(fields[11]), int(fields[12]), int(fields[17])
    io = keyed(read(f'{proc}/{pid}/io', ''), ('rchar', 'wchar', 'read_bytes', 'write_bytes'))
    status = keyed(read(f'{proc}/{pid}/status', ''), ('voluntary_ctxt_switches', 'nonvoluntary_ctxt_switches'))
    tasks = None
    if threaded and threads > 1:
        tasks = []
        try:
            tids = os.listdir(f'{proc}/{pid}/task')
        except OSError:
            tids = []
        for tid in tids:
            text = read(f'{proc}/{pid}/task/{tid}/stat')
            if text:
                name = text[text.index('(') + 1:text.rindex(')')]
                f = text[text.rindex(')') + 2:].split()
                tasks.append([int(tid), int(f[11]), int(f[12]), name])
    return [int(pid), utime, stime, threads, io.get('rchar'), io.get('wchar'), io.get('read_bytes'),
            io.get('write_bytes'), status.get('voluntary_ctxt_switches'), status.get('nonvoluntary_ctxt_switches'),
            tasks]


def parse_ss(text, peers=()):
    """`ss -tinH` output: (bytes by peer {ip: [sent, acked, received, connections]}, detail rows for `peers`)."""
    by_peer, detail = {}, []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        head = lines[i].split()
        info = lines[i + 1] if i + 1 < len(lines) and lines[i + 1][:1].isspace() else ''
        i += 2 if info else 1
        if len(head) < 5 or head[0] != 'ESTAB':
            continue
        recvq, sendq, local, peer = int(head[1]), int(head[2]), head[3], head[4]
        peer_ip, local_port = peer.rsplit(':', 1)[0].strip('[]'), local.rsplit(':', 1)[1]
        peer_port = peer.rsplit(':', 1)[1]
        if '22' in (local_port, peer_port):
            continue  # the ssh sessions driving the run
        values = dict(re.findall(r'(\w+):([^\s]+)', info))
        num = lambda key: int(values[key]) if key in values and values[key].isdigit() else 0
        sent, acked, received = num('bytes_sent'), num('bytes_acked'), num('bytes_received')
        row = by_peer.setdefault(peer_ip, [0, 0, 0, 0])
        row[0] += sent
        row[1] += acked
        row[2] += received
        row[3] += 1
        if peer_ip in peers:
            rate = re.search(r'delivery_rate (\S+)', info)
            detail.append({'local': local, 'peer': peer, 'recvq': recvq, 'sendq': sendq, 'sent': sent,
                           'acked': acked, 'received': received, 'rtt': values.get('rtt'),
                           'minrtt': values.get('minrtt'), 'cwnd': num('cwnd'), 'retrans': values.get('retrans'),
                           'bytes_retrans': num('bytes_retrans'), 'notsent': num('notsent'),
                           'delivery_rate': rate.group(1) if rate else None, 'busy': values.get('busy'),
                           'rwnd_limited': values.get('rwnd_limited'), 'sndbuf_limited': values.get('sndbuf_limited')})
    return by_peer, detail


class Sampler:
    def __init__(self, out, interval=0.1, procs_every=5, sockets_every=10, device=None, iface=None, peers=(),
                 match=MATCH, proc='/proc', ss=('ss', '-tinH'), mounts=('/data', '/spare')):
        self.out, self.interval, self.proc = out, interval, proc
        self.mounts = [m for m in mounts if free_bytes(m)]
        self.procs_every, self.sockets_every = max(1, procs_every), max(1, sockets_every)
        self.device = device or data_device()
        self.iface = iface or default_interface(proc)
        self.peers, self.match, self.ss = set(peers), re.compile(match), ss
        self.names, self.stopped, self.n = {}, False, 0
        self.lines = []

    def write(self, record):
        self.lines.append(json.dumps(record, separators=(',', ':')))

    def flush(self):
        if self.lines:
            self.out.write('\n'.join(self.lines) + '\n')
            self.out.flush()
            self.lines = []

    def header(self):
        self.write({'k': 'h', 't': time.time(), 'interval': self.interval, 'device': self.device,
                    'iface': self.iface, 'cpus': os.cpu_count(), 'hz': os.sysconf('SC_CLK_TCK'),
                    'page': os.sysconf('SC_PAGE_SIZE'), 'host': socket.gethostname(), 'peers': sorted(self.peers),
                    'procs_every': self.procs_every, 'sockets_every': self.sockets_every,
                    'mounts': {m: free_bytes(m)[1] for m in self.mounts}})

    def system(self, now):
        cpus, extra = cpu_times(read(f'{self.proc}/stat', ''))
        record = {'k': 's', 't': now, 'cpu': cpus.pop('cpu', None), 'cpus': [cpus[k] for k in sorted(
            cpus, key=lambda name: int(name[3:]))], **extra,
                  'mem': keyed(read(f'{self.proc}/meminfo', ''), MEMINFO),
                  'vm': keyed(read(f'{self.proc}/vmstat', ''), VMSTAT), 'psi': pressure(self.proc),
                  'tcp': tcp_counters(read(f'{self.proc}/net/snmp', ''))}
        if self.device:
            record['disk'] = disk_fields(read(f'{self.proc}/diskstats', ''), self.device)
        if self.iface:
            record['net'] = interface(read(f'{self.proc}/net/dev', ''), self.iface)
        if self.mounts:
            record['df'] = {m: (free_bytes(m) or (None,))[0] for m in self.mounts}
        self.write(record)

    def processes(self, now):
        rows = []
        try:
            pids = [p for p in os.listdir(self.proc) if p.isdigit()]
        except OSError:
            return
        for pid in pids:
            name = self.names.get(pid)
            if name is None:
                raw = read(f'{self.proc}/{pid}/cmdline')
                if raw is None:
                    continue
                name = raw.replace('\0', ' ').strip() or (read(f'{self.proc}/{pid}/comm', '') or '').strip()
                self.names[pid] = name
                if self.match.search(name):
                    self.write({'k': 'c', 'pid': int(pid), 'cmd': name[:300]})
            if not self.match.search(name):
                continue
            row = process_sample(self.proc, pid, bool(THREADED.search(name)))
            if row is not None:
                rows.append(row)
        self.write({'k': 'p', 't': now, 'procs': rows})

    def sockets(self, now):
        try:
            text = subprocess.run(self.ss, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            return
        by_peer, detail = parse_ss(text, self.peers)
        self.write({'k': 'n', 't': now, 'peers': by_peer, 'conns': detail})

    def run(self, until=None):
        self.header()
        start = time.monotonic()
        last_flush = start
        while not self.stopped and (until is None or self.n < until):
            now = time.time()
            self.system(now)
            if self.n % self.procs_every == 0:
                self.processes(now)
            if self.n % self.sockets_every == 0:
                self.sockets(now)
            self.n += 1
            if time.monotonic() - last_flush >= 1.0:
                self.flush()
                last_flush = time.monotonic()
            delay = start + self.n * self.interval - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        self.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--out', required=True)
    ap.add_argument('--interval', type=float, default=0.1)
    ap.add_argument('--procs-every', type=int, default=5)
    ap.add_argument('--sockets-every', type=int, default=10)
    ap.add_argument('--device')
    ap.add_argument('--iface')
    ap.add_argument('--peers', default='', help='comma-separated addresses whose connections are listed one by one')
    ap.add_argument('--match', default=MATCH)
    ap.add_argument('--mounts', default='/data,/spare', help='comma-separated folders whose free space is recorded')
    a = ap.parse_args(argv)
    with open(a.out, 'a') as out:
        sampler = Sampler(out, a.interval, a.procs_every, a.sockets_every, a.device, a.iface,
                          [p for p in a.peers.split(',') if p], a.match,
                          mounts=[m for m in a.mounts.split(',') if m])

        def stop(*_):
            sampler.stopped = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        sampler.run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
