"""Profiles to folded stacks ("root;caller;...;leaf count" per line), the format flame graphs and the analysis read.

    perf script -i perf.data | python3 collapse.py perf > oncpu.folded      (CPU samples: count = samples)
    python3 collapse.py bpftrace < offcpu.txt > offcpu.folded               (blocked time: count = microseconds)
    python3 collapse.py offcpu-script --comm pg_basebackup --comm python3   (prints the bpftrace program)

py-spy writes folded stacks itself (`--format raw`). The off-CPU program (after Gregg's offcputime) keeps, when a
task named in --comm is switched out, the time and its kernel and user stacks; when that task is switched back
in, the time it was away is charged to those stacks. Other tasks cost one map lookup per switch. It needs
tracefs mounted (Debian mounts it). User stacks resolve only while their process lives, so a copy that has
exited shows addresses there; its kernel stacks (where it blocked: disk, socket, lock) always resolve.
Standard library only.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter

OFFCPU = """tracepoint:sched:sched_switch
{{
  if ({condition}) {{
    @t0[args.prev_pid] = nsecs; @ks[args.prev_pid] = kstack; @us[args.prev_pid] = ustack;
    @cm[args.prev_pid] = args.prev_comm; @tg[args.prev_pid] = pid;
  }}
  $last = @t0[args.next_pid];
  if ($last != 0) {{
    @off[@cm[args.next_pid], @tg[args.next_pid], @ks[args.next_pid], @us[args.next_pid]] =
      sum((nsecs - $last) / 1000);
    delete(@t0[args.next_pid]);
  }}
}}
END {{ clear(@t0); clear(@ks); clear(@us); clear(@cm); clear(@tg); }}
"""


FRAME = re.compile(r'^\s+[0-9a-f]{4,}\s')
HEADER = re.compile(r'^\s*(.+?)\s+\d+(?:/\d+)?\s+\[\d+\]')  # comm (may hold spaces) pid [cpu]


def offcpu_program(comms):
    """The bpftrace program for these thread names; one ending in '*' is a prefix ("pgdelta-*": every thread
    pgdelta names, pgdelta.threadnames)."""
    def match(comm):
        if comm.endswith('*'):
            return f'strncmp(args.prev_comm, "{comm[:-1]}", {len(comm) - 1}) == 0'
        return f'args.prev_comm == "{comm}"'
    condition = ' || '.join(match(c) for c in comms) or '0'
    return OFFCPU.format(condition=condition)


def _frame(line):
    """'ffffffff8100 tcp_sendmsg+0x22 ([kernel.kallsyms])' -> 'tcp_sendmsg'; unknown symbols by their object."""
    parts = line.strip().split(None, 1)
    if len(parts) < 2:
        return None
    rest = parts[1]
    found = re.match(r'(.*?)(?:\+0x[0-9a-f]+)? \((.*)\)$', rest)
    symbol, dso = (found.group(1), found.group(2)) if found else (rest, '')
    if symbol in ('[unknown]', '') or symbol.isdigit():
        symbol = '[' + dso.rsplit('/', 1)[-1] + ']' if dso else '[unknown]'
    return symbol.replace(';', ':')


def perf_folded(lines):
    """`perf script` output: each sample's header line (comm pid [cpu] time: ...) then its frames, leaf first."""
    stacks, comm, frames = Counter(), None, []

    def emit():
        if comm is not None:
            stacks[';'.join([comm, *reversed(frames)])] += 1

    for line in lines:
        if not line.strip():
            emit()
            comm, frames = None, []
        elif FRAME.match(line):
            frame = _frame(line)
            if frame:
                frames.append(frame)
        else:
            emit()
            found = HEADER.match(line)
            comm, frames = (found.group(1).strip() if found else line.split()[0]), []
    emit()
    return stacks


def bpftrace_folded(text):
    """bpftrace's printout of @off[comm, process id, kstack, ustack]: entries '@off[comm, pid, <frames>, <frames>]: N'
    at the start of a line (bpftrace's warnings quote the program indented, so they never match). The root frame
    is 'comm:pid', which the analysis turns into the process's name from the sampler's records."""
    stacks = Counter()
    for entry in re.finditer(r'^@off\[(.*?)\]: (\d+)$', text, re.M | re.S):
        body, value = entry.group(1), int(entry.group(2))
        head, _, rest = body.partition('\n')
        fields = [f.strip() for f in head.split(',') if f.strip()]
        if not fields or fields[0].startswith('@'):
            continue
        root = ':'.join(fields[:2])
        groups, current = [], []
        for line in rest.splitlines():
            line = line.strip()
            if line == ',':
                groups.append(current)
                current = []
            elif line:
                current.append(re.sub(r'\+\d+$', '', line).replace(';', ':'))
        groups.append(current)
        kernel = groups[0] if groups else []
        user = groups[1] if len(groups) > 1 else []
        frames = list(reversed(user)) + list(reversed(kernel))
        stacks[';'.join([root, *frames])] += value
    return stacks


def read_folded(text):
    stacks = Counter()
    for line in text.splitlines():
        stack, _, count = line.rstrip().rpartition(' ')
        if stack and count.isdigit():
            stacks[stack] += int(count)
    return stacks


def top(stacks, n=15):
    """The hottest frames: [(frame, self share, total share)], by total, from folded stacks."""
    total = sum(stacks.values()) or 1
    own, inclusive = Counter(), Counter()
    for stack, count in stacks.items():
        frames = stack.split(';')
        own[frames[-1]] += count
        for frame in set(frames):
            inclusive[frame] += count
    ranked = sorted(inclusive, key=lambda f: (-own[f], -inclusive[f]))[:n]
    return [(f, round(own[f] / total, 4), round(inclusive[f] / total, 4)) for f in ranked]


def write(stacks, out):
    for stack, count in stacks.most_common():
        out.write(f'{stack} {count}\n')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='what', required=True)
    sub.add_parser('perf')
    sub.add_parser('bpftrace')
    s = sub.add_parser('offcpu-script')
    s.add_argument('--comm', action='append', default=[])
    a = ap.parse_args(argv)
    if a.what == 'perf':
        write(perf_folded(sys.stdin), sys.stdout)
    elif a.what == 'bpftrace':
        write(bpftrace_folded(sys.stdin.read()), sys.stdout)
    else:
        sys.stdout.write(offcpu_program(a.comm))
    return 0


if __name__ == '__main__':
    sys.exit(main())
