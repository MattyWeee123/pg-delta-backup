# pgdelta against pg_basebackup, same session (December 7–8, 2026)

**Answer:** in one session per size, under a heavy TPROC-C load on local SSDs, pgdelta (page mask m1, its default
for live sources) refreshed the old copy **1.60× faster than pg_basebackup copied the source at 50 GB, and 1.97×
faster at 500 GB.** Both predictions, written before the sessions, held. Every copy passed the copy check.

## Design
Fixed before the runs (pre-registration kept with the runs, runs/_plans/vm-vs-pgbasebackup.prereg.md):
- **Cases:** the design's main case (November 28): HammerDB TPROC-C, 256 users, 10 min ramp-up, 5 min baseline,
  the cut, the copy when the WAL-summary meter reads 10% of pages changed (or at once if a reading is already past),
  5 min after. Two n2-highmem-16, 16 local SSDs each, no link cap. Saved databases: 480 warehouses (49 GB) and 4,800
  (492 GB).
- **Lanes, in one session per size:** pgdelta in place with --page-mask m1, --hash sha256 and --jobs 8, then
  pg_basebackup (-X stream, fast checkpoint). Before pg_basebackup's lane both VMs are staged afresh from the saved
  database (new in the bench, 224d7e8), so both lanes copy the same database from the same starting state.
- **Time:** measured on the machine doing the work, from just before the command starts to just after it exits.
- **Copy check:** the copy recovers and starts; TPC-C consistency; pg_amcheck; the receiver checks every masked
  page it keeps against its checksum.

## Results
| | pg_basebackup | pgdelta (m1) | pg_basebackup ÷ pgdelta | predicted |
|---|---|---|---|---|
| **50 GB:** copy | 174.4 s | 108.8 s | **1.60** | 1.35–2.0 |
| sent | 64.9 GB | 40.9 GB | | |
| changed at the copy's start | 49.6% | 50.0% | | |
| **500 GB:** copy | 942.4 s | 478.7 s | **1.97** | 1.55–2.3 |
| sent | 510.5 GB | 144.3 GB | | |
| changed at the copy's start | 10.2% | 23.5% | | |

- **Gates:** every copy check passed (consistency over 4,800 and 48,000 districts, pg_amcheck); 0 masked pages
  failed their checksum; no VMs were left running.
- **The 500 GB lanes didn't start at the same share, and this worked against pgdelta.** At the cut pgdelta's standby
  was 56.9 GB of WAL behind and took 176 s to catch up, while pg_receivewal in pg_basebackup's lane was 0 B behind.
  So pgdelta's copy started 296 s after the cut, with 23.5% of pages changed. pg_basebackup's started at 116 s,
  with 10.2% changed. pgdelta had more pages to send and a bigger start checkpoint; pg_basebackup copies everything
  either way.
- **What bounds each copy (profile):** pg_basebackup is bound by the source's cores (0.97 of its copy at both sizes),
  where the load and the copy compete. pgdelta's copy is bound by the source's cores 0.85 of the time at 50 GB. At
  500 GB it's 0.49 source cores, 0.26 waiting and 0.24 the destination's one thread.
- **Not registered, an observation:** pgdelta's copy also recovered and started sooner (50 GB 131 s against 237 s;
  500 GB 527 s against 1,481 s), since a shorter copy leaves less WAL to replay.

## Limits
- One session and one lane per arm at each size. Within a session two runs of a cell differ by about 2% (rule 17),
  far below either effect.
- Local SSDs only; the pd-ssd cases weren't run on this code.
- Under this load the share changed at the copy's start was 50% (50 GB) and 23.5% (500 GB), not the 10% target: the
  load changes pages faster than the meter reads. The ratios hold for those shares.
- These cases were used to tune pgdelta, so the claim covers this case, not held-out ones.
