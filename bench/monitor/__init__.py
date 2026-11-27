"""Profiling a copy finely enough to find its bottleneck without running it again.

On each VM (standard library only, shipped in the code tarball):
  sampler.py    kernel counters every 0.1 s: CPU (with steal), disk (with queue and latency), memory, pressure
                stalls, network by peer, TCP, and per process and thread CPU, I/O and context switches
  pgpoll.py     PostgreSQL every 0.5 s: pg_basebackup's phase, wait events, WAL, checkpoints, commits
  facts.py      the machine and its settings, Google's machine type and CPU platform, clock offset, versions
  calibrate.py  the session's ceilings: disk (fio), link (iperf3), round trip, hashing, pgdelta's pipeline
  collapse.py   perf and bpftrace output to folded stacks; the off-CPU bpftrace program
  pagediff.py   the true number of changed pages, counted independently of pgdelta

On the controller:
  session.py     the shell commands that start, stop and fetch all of the above, used by bench/gcp.py
  limits.py      Google's documented disk and network limits for a machine type and disk
  gcp_metrics.py Google's per-minute view of the VMs (Cloud Monitoring), after the run
  analyze.py     per copy: phases, resources against ceilings, bottleneck by second, best possible time
"""
