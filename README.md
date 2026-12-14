# pg-delta-backup

A CMU student project with Google's AlloyDB team. **pgdelta** brings an old physical copy of a PostgreSQL database up to date by sending only the 8 KiB pages that changed, instead of copying everything again the way `pg_basebackup` does. It needs no history: no WAL archive, no manifest or WAL summaries from an earlier backup, no shared snapshot. It works with any older copy of the same cluster, for example a standby that fell too far behind to catch up.

## Results

pgdelta against `pg_basebackup`, refreshing a stale standby of a primary under a heavy HammerDB TPROC-C load (256 users), on two n2-highmem-16 VMs with 16 local SSDs each, PostgreSQL 17, one session per size (December 7–8, 2026). pgdelta hashed with HMAC-SHA256 in its C core (`--hash sha256`, which the default `auto` now picks where both ends can), with `--jobs 8` and page mask m1:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/charts/copy-time-dark.svg">
  <img alt="Copy time: at 50 GB pgdelta took 108.8 s and pg_basebackup 174.4 s (1.60 times faster); at 500 GB 478.7 s and 942.4 s (1.97 times faster)" src="docs/charts/copy-time.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/charts/data-sent-dark.svg">
  <img alt="Data files sent, WAL excluded: at 50 GB pgdelta sent 63% (40.9 GB), at 500 GB 28% (144.3 GB); pg_basebackup sends every data file" src="docs/charts/data-sent.svg">
</picture>

| | 50 GB | 500 GB |
|---|---|---|
| Copy time, pg_basebackup | 174.4 s | 942.4 s |
| Copy time, pgdelta | **108.8 s (1.60× faster)** | **478.7 s (1.97× faster)** |
| Data files pgdelta sent (WAL excluded) | 40.9 of 65.1 GB (63%) | 144.3 of 509.1 GB (28%) |
| Pages changed when pgdelta's copy started | 50% | 23.5% |
| Copy, then recovery until the copy starts: pg_basebackup / pgdelta | 237 s / 131 s | 1,481 s / 527 s |

- **Both predictions held.** They were written down before the runs (1.35–2.0× at 50 GB, 1.55–2.3× at 500 GB).
- **Every copy passed the copy check.** It recovered and started, met TPC-C's consistency conditions, and passed `pg_amcheck`. Every page pgdelta kept under the page mask also passed its checksum.
- **pgdelta's lead grew with size.** At 500 GB a smaller share of pages had changed, so pgdelta sent a smaller share, while `pg_basebackup` copies everything either way.
- **The 500 GB comparison worked against pgdelta.** Its copy started later after the cut, so it faced 23.5% changed pages where `pg_basebackup`'s run faced 10.2%.

What these numbers do not cover:
- There was one session per size. Within a session, two runs of the same lane differ by about 2%.
- Only local SSDs were measured; the pd-ssd cases were not run on this code.
- These cases were also used to tune pgdelta, so the claim covers this setup, not held-out ones.
- The load changed pages faster than planned, so the copies started at 50% and 23.5% changed rather than the 10% target.

Full write-up: [docs/research/2026-12-08-pgdelta-vs-pg-basebackup.md](docs/research/2026-12-08-pgdelta-vs-pg-basebackup.md). The page mask: [docs/research/2026-12-07-masked-page-comparison.md](docs/research/2026-12-07-masked-page-comparison.md). Charts: `python3 docs/charts/make_charts.py`.

## How it works

![pgdelta's architecture](docs/slides/architecture.png)

1. **Compare pages by position.** Both sides split each file into 8 KiB pages, grouped 128 to a 1 MiB node, and hash them with a keyed hash (HMAC-SHA256 where the C core is built, else BLAKE3 or BLAKE2b) and a fresh key per session. The receiver sends its node digests. The sender asks for page digests only where a node differs, then sends only the pages that differ. Page *i* is compared only with page *i*, so no rolling hash is needed.
2. **Hash both copies at once.** The source and the old copy are hashed at the same time, each on N worker processes, with files hashed ahead of the one being sent. A small C core hashes a whole run of pages per call and releases Python's lock while it does. A native send loop reads, checks page checksums, and sends.
3. **Read a running primary the way pg_basebackup does.** The sender uses `pg_backup_start` with a temporary replication slot. During the copy, `pg_receivewal` streams the WAL to the destination. At the end the copy gets a `backup_label` and a `backup_manifest` that `pg_verifybackup` can check. The copy replays WAL from the backup's start checkpoint, so pages that changed during the copy come out right. This is the same correctness bar as `pg_basebackup`.
4. **Ignore hint-bit noise (page mask m1).** PostgreSQL changes some page fields without logging them, such as hint flags and the prune xid. A page of the old copy that differs from the source only in those fields is kept rather than sent. The page LSN, PD_ALL_VISIBLE, xmin/xmax, commit hints and row data are never masked, and each kept page must pass its checksum. m1 is the default for a live source.
5. **Build the copy safely.** pgdelta either builds a new copy beside the old one and publishes it with one rename, or patches the old copy in place (`--in-place`), writing only the changed pages. The in-place copy cannot start until every file is written.

The trade-off: pgdelta reads and hashes both full copies, so it gains most when few pages changed. Even with half the pages changed, it was 1.60× faster in the 50 GB case.

## How to use it

**You need** Python 3.11 or later and PostgreSQL 17 or 18 binaries (on a Mac: `brew install postgresql@17`). pgdelta uses only the standard library. To build the optional C core, which needs a C compiler and OpenSSL's libcrypto:

```bash
python -m pgdelta.native
```

Build it on both ends: with it, the default hash is HMAC-SHA256 in C, as in the results above. Without it, pgdelta does the same work in Python, more slowly.

### Try it on a laptop

```bash
bash examples/local_demo.sh
```

The demo builds a small database S, copies it as the old copy B, and changes 1% of S's rows. It then copies S with `pg_basebackup` for comparison and refreshes B with pgdelta. Finally it starts the refreshed copy and checks that its rows match S:

```
1. pg_basebackup copied all of S: 341M in 0.58 s
2. pgdelta refreshes B into O:
pgdelta: complete (reuse mode: source and basis identities match): 798 of 43691 pages sent; 6580296 bytes to the destination, 62968 bytes back; 0.541 s
3. O started: rows and balance 2000000|140000, source 2000000|140000
   MATCH
```

A laptop has no real network, so judge the demo by the bytes sent and the copy being right. Timing is what the cloud benchmarks measure.

### Refresh a stale standby from a running primary

The old copy B is on the destination, with its server stopped; `$PGBIN` is PostgreSQL's bin directory. Start the receiver there first:

```bash
python -m pgdelta receive --basis /data/B --in-place --listen 0.0.0.0:7000 \
    --basis-pg-controldata "$PGBIN/pg_controldata" \
    --wal-conn 'host=PRIMARY user=postgres' --pg-receivewal "$PGBIN/pg_receivewal"
```

Then start the sender on the primary, beside its data directory:

```bash
python -m pgdelta send --source /data/S --source-kind live \
    --pg-conn 'host=/tmp user=postgres dbname=postgres' --pg-controldata "$PGBIN/pg_controldata" \
    --connect DESTINATION:7000 --checkpoint fast --stats-json send.json
```

When it finishes, `pg_verifybackup /data/B` checks the copy against its manifest. Starting B with `pg_ctl` replays the WAL to a consistent state.

- **What the source needs:** the `--pg-conn` role must be allowed to run `pg_backup_start` and create a replication slot. The source must accept a replication connection from the destination, as it would for `pg_basebackup`.
- **Use TLS off a trusted network:** add `--tls-cert`, `--tls-key` and `--tls-ca` on both ends for mutual TLS 1.3. Without them, the connection is neither encrypted nor authenticated.
- **Other options:**
  - `--output O` builds a new copy instead of `--in-place`.
  - `--source-kind datadir` reads a cleanly stopped data directory.
  - `--jobs N` sets the number of hashing processes.
  - `--hash` picks the keyed hash. The default, `auto`, uses `sha256` (HMAC-SHA256 in the C core, as in the results above) when both ends have the core built and a CPU with SHA instructions, else `blake3` where both have the package, else `blake2b`.
  - `local` runs both ends on one host.

  Every option is described in [pgdelta/README.md](pgdelta/README.md).

### Watch a run, or run a benchmark

- `python -m viz serve` opens a browser viewer that replays or follows a run lane by lane, and launches new runs ([viz/README.md](viz/README.md)).
- `python -m bench run` runs a benchmark on a laptop or on Google Cloud VMs, records it under `runs/` on your machine, and with `--publish` opens a pull request with its report ([bench/README.md](bench/README.md)).
- The HammerDB TPROC-C case above lives in `bench/hammer.py`: saved database snapshots, a standby that follows the source until the cut, a WAL-summary meter that starts the copy, and the copy check.

### Run the tests

```bash
python -m unittest discover -s tests
```

The cluster tests need PostgreSQL binaries and are skipped without them; set `PGDELTA_TEST_PG_BIN` to point at them. [docs/CORRECTNESS.md](docs/CORRECTNESS.md) describes what is tested, including randomized refreshes, power cuts during an in-place refresh, and negative controls that must fail.

## Repository layout

```text
pgdelta/              the tool: protocol, sender, receiver, hash tree, live source, page mask, C core (native.c)
tests/                unit and cluster tests: python -m unittest discover -s tests
examples/             local_demo.sh, the laptop quick start
bench/                benchmark runner (laptop or Google Cloud), the HammerDB case, reports: python -m bench run
viz/                  watch a run live or replay one in a browser, and launch new runs: python -m viz serve
benchmarks/           the team's earlier measurement harness (pg_basebackup, native incremental, rsync, pgdelta)
infra/gcp/            create and delete benchmark VMs on Google Cloud
experiments/          VM helpers, the 0.1 s sampler of link, disk and CPU, correctness campaigns
docs/                 results, research, correctness notes, charts, the architecture diagram
runs/                 benchmark runs recorded on this machine (not in git; bench --publish opens a PR with a run's report)
```

## Who built what

| Feature | Built by |
|---|---|
| Comparing S and B by keyed digests; the atomically published copy | Matthew Wei |
| Pipelined digest exchange: many pages per question, both sides hashing at once, no per-page round trips | Matthew Wei (phase 1); rebuilt independently by Sam Ethan Mathew (PRs #43, #44) |
| Hash tree (one digest per node of pages) | Matthew Wei |
| Hashing on worker processes; the C core and native send loop | Matthew Wei |
| Stopped and running sources; WAL streamed by pg_receivewal; backup_manifest and pg_basebackup's checks | Matthew Wei |
| In-place refresh, syncs on a worker | Matthew Wei |
| Page mask m1 for hint-bit-only differences | Matthew Wei |
| Finding that the destination's disk limits a pipelined refresh | Matthew Wei (phase 1, EXP-92); confirmed independently by Sam Ethan Mathew (#36) |
| Live progress events, the viewer (`viz/`), the benchmark runner (`bench/`) and its HammerDB case | Matthew Wei |
| Benchmark harness (`benchmarks/`) | Sam Ethan Mathew, Matthew Wei, Etash Jhanji |

## History

- **Phase 1 (to November 13):** 591 commits and 93 experiments. Everything from it is under tag [`v1-research-final`](https://github.com/MattyWeee123/pg-delta-backup/tree/v1-research-final). [docs/PAST-RESULTS.md](docs/PAST-RESULTS.md) summarizes it.
- **November 20:** the phase-1 engine was restored on `main`.
- **December 1:** WAL streaming through `pg_receivewal`, the C core, and `pg_basebackup`'s checks were merged (PR #51). pgdelta's own transfer check was removed, so the correctness bar is now `pg_basebackup`'s.
- **December 7:** page mask m1 became the default for live sources.
- **December 8:** the results above.

Older figures elsewhere in the repository (pgbench on n2-standard-4, phase-1 numbers, slides from before December 8) are superseded by these results. The project is finished; no further optimization is planned.

**This repository is public.** Never commit IP addresses, email addresses, billing IDs, keys or tokens.
