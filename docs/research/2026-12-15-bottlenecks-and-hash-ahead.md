# Where the December 8 copies spent their time, and a smaller --hash-ahead window (archived)

Dated record (2026-12-15). Two steps, each with its decision rules written before it ran: an analysis of the saved
December 8 profiles ([results](2026-12-08-pgdelta-vs-pg-basebackup.md)), then a local scale model of the one lever
it found. Outcome: the lever (a smaller `--hash-ahead`) is archived; nothing in pgdelta changed.

## 1. The December 8 profiles (500 GB and 50 GB, heavy TPROC-C, 16 local SSDs)

Lanes: pgdelta in place, `--hash sha256 --jobs 8 --hash-ahead 64G --read-ahead 8`, page mask m1.

- **The destination's busy thread was hashing B.** In every second where one destination thread ran flat out, it
  was a hash-pool worker (500 GB: 226 of 226 such seconds; 50 GB: 18 of 18). The 8 workers used 7.15 cores, the
  receiver's main process 0.88. Its pgdelta CPU: SHA-256 46%, kernel file reads 25%, page checksums 7%, Python 7%.
  So a native receive loop would not help. More receiver jobs could save about 6% at 500 GB.
- **At 500 GB, the send side set the pace for 122 s of the 406 s files phase.** In those seconds hashing was full
  64 GB ahead (the planner waited for room 61% of the time), the sender was in its native send loop half the time,
  the receiver waited for data half the time, and the network carried about 100 MiB/s (1,418 otherwise). The send
  loop re-reads every changed page it sends (144 GB, about 18 KB a frame); 136-170 GB of those re-reads came from
  disk, while TPROC-C's own server processes read 324 GB from the same disks. At 50 GB the re-reads came from memory
  and there were no such seconds. Inferred, not shown second by second: hashing ran farther ahead than the page
  cache kept its pages.
- **pgdelta's source CPU is mostly inherent.** In the 500 GB files phase: hash workers 78%, the sender 14%, the
  py-spy profiler 7% (only pgdelta's lane carries it). By stack: kernel file reads 35%, SHA-256 33%, Python 10%,
  other kernel work 16%, mask and checksums 3.5%. Python, the most a C or Rust rewrite could remove, is 10%.
- A note on counting: a process's I/O counters absorb those of children it has reaped, so the sender's and the
  receiver's own totals double-count their workers and pg_receivewal. The host disk totals settle the numbers.

## 2. Local scale model of a smaller window

- **Model:** colima VM (Linux, 8 vCPU, 12 GiB), two containers.
  - Source: PostgreSQL 17, pgbench scale 400 (8.0 GB, page checksums on), 25% of the account table's pages changed
    in one-page runs.
  - Destination: a stopped copy taken before the change, restored before every run; its writes capped at 83 MB/s
    so it is the slower side, as on the VM.
  - Source page cache capped at 2.5 GiB ("capped") or 8 GiB ("ample").
  - Arms: `--hash-ahead 64G` and `1G`, three interleaved pairs per condition. Other flags as on the VM, `--jobs 4`.
- **Correctness:** all 12 copies passed pg_verifybackup and matched the source's row count and balance sum; every
  run sent the same 181,862 pages.

| | 64G | 1G |
|---|---|---|
| Capped, seconds | 19.8, 27.6, 28.4 | 19.9, 20.3, 20.1 |
| Ample, seconds | 19.8, 20.4, 29.4 | 19.5, 20.1, 20.7 |
| Capped, re-reads from disk (share of bytes sent) | 42%, 0.3%, 0.3% | 0.3% each |

- **The registered mechanism was not reproduced.** The rule was that the capped 64G runs re-read at least 50% of
  the bytes sent from disk; they re-read 42% at most. When 64G did re-read from disk it was as fast as 1G: the
  destination's writes set the pace, and nothing competed for the source disk, so a miss cost little.
- **The 1G window never cost anything.** With ample cache, 1G/64G had a median of 0.985.
- **64G showed an unexplained slow mode.** 3 of 10 runs took about 28 s instead of 20, in both conditions, with the
  send loop's readers spending 34-44 s in reads that touched no disk. 1G never showed it. Six diagnostic runs
  (not registered) didn't bring it back.
- **The capped median ratio, 0.735, is not a gain from this lever.** It comes from that slow mode, not from
  re-reads.

## 3. Decision

Archived (owner, December 15). By the rule written before the runs, a model that doesn't reproduce the mechanism
sends nothing to the VMs. The VM data still suggest the lever. What this model left out is a workload competing for
the source disk, which is what made a miss expensive on the VM.

Revisit when:
- a 500 GB VM session with a live workload runs for any reason: add a `--hash-ahead 16G` arm beside 64G; or
- a local model reproduces expensive misses (a competing workload on the source).

Structurally different alternative, not tested: send changed pages from the hash pass's own read, so there is no
re-read at any window.
