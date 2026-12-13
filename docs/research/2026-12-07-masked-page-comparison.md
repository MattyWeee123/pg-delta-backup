# Masked page comparison: correctness argument and build plan

Dated record (2026-12-07): the plan as written that day, with its steps' results added through December 7. M1 was since built and is the default for live sources; M2 was not built. The current state is in [pgdelta/README.md](../../pgdelta/README.md).

Written 2026-12-07, after the VM classification run `hdb50-lssd-pageclass`. Owner's yes to write it: Dec 7 ("Yes,
write it"). Nothing here is built. Each step below still needs the owner's yes before it is built or run.

## 1. The idea
Today pgdelta reuses a destination page only when its bytes equal the source's. Many pages differ only in fields
PostgreSQL never WAL-logs, or rewrites during replay: hints, command IDs, unused space. The masked comparison hashes
each heap or btree page with those fields set to fixed values, on both sides, so such pages are reused instead of
sent. Nothing changes on the server: no extension, no PostgreSQL 17 feature, no WAL summaries, no earlier pgdelta
run, no particular backup tool. It works from any old copy of the same cluster (the requirement Ben gave on Nov 27:
customers' old copies come from snapshots and third-party tools).

## 2. What the VM run measured
One run: 50 GB (480 warehouses), 16 local SSDs, one HammerDB user, the old copy a standby stopped at the cut, the
load stopped at 6.83% of pages changed. Pages changed during a copy are excluded (no copy ran).

| Rule for reusing a page | Pages sent | Share of pages | Data |
|---|---|---|---|
| Bytes equal (today) | 1,356,762 | 22.3% | 11.1 GB |
| History-free mask (M1, section 4) | 509,725 | 8.4% | 4.2 GB |
| M1 plus outcome hints (M2, section 5) | 381,700 | 6.3% | 3.1 GB |

- 975,307 pages (16.0%) differ with no logged change since the cut: 2.6 times the pages that changed.
- t_cid is in 82% of them; PD_PAGE_FULL with t_cid alone is 58%. The `stock` table holds 76%.
- The classifier counted tuple padding and the btree cycle ID as "other", so M1's measured share is a slight
  underestimate (245 pages are "other" in all).
- Gates: the 9-case negative control passed on the VM's pages; 21 pages had an LSN past the cut that the WAL
  summaries did not list, none the reverse.

## 3. What the copy must guarantee
The same bar as pg_basebackup: after recovery replays the WAL from the copy's start checkpoint to the end of the
backup, the copy is a correct PostgreSQL cluster holding the source's data as of that point.

pg_basebackup meets it with a fuzzy copy. Any page may be read at any moment during the copy, even torn, because
`full_page_writes`, forced on during a backup, logs a full image of each page at its first change after the start
checkpoint's redo point B, and replay overwrites the page with it.

The masked comparison only changes which version of a page the copy holds when the page did not change after B:
- **A page changed after B:** replay replaces it with the full image, whatever pgdelta kept. Nothing to argue.
- **A page not changed after B:** pgdelta keeps the destination's version when the two are equal under the mask.
  Sections 4 to 6 show that this version is as good as the source's.

## 4. M1, the history-free mask (proposed default)
Each field was checked against PostgreSQL's REL_17 source. Every one is masked by PostgreSQL's own
`wal_consistency_checking` (heap_mask, btree_mask), which is PostgreSQL's list of fields in which a standby's page
may differ from its primary's.

| Field | Why it differs with no logged change | Why the destination's value is safe |
|---|---|---|
| PD_PAGE_FULL, PD_HAS_FREE_LINES (pd_flags 0x2, 0x1) | Set and cleared without WAL (bufmask.c: "they are just hints") | They only steer whether pruning or a search for a free line pointer is tried; the page itself is re-read when it is |
| pd_prune_xid | Pruning clears it without WAL (bufmask.c: "it's like a hint-bit") | It only decides when opportunistic pruning is tried; pruning re-checks every tuple |
| t_cid (cmin/cmax), bytes 8-11 of a heap tuple header | Replay writes FirstCommandId (heap_mask) | Read only when the tuple's xmin or xmax is the current transaction (heapam_visibility.c), which is never true on a copy: recovery ends every transaction. Every promoted standby already runs on replayed values |
| Unused space between pd_lower and pd_upper (both must be equal) | Restoring a full-page image zeroes it; the primary leaves old bytes | Never read |
| Padding after a tuple, up to MAXALIGN | Same | Never read |
| btree btpo_cycleid and BTP_SPLIT_END | Replay zeroes them (btree_mask) | Used only by a VACUUM in progress to detect concurrent splits; none survives recovery |

**Why "history-free":** none of these fields records whether a transaction committed or aborted, or whether a row
is dead. Suppose the old copy's history diverged from the source's (an old primary after a failover, or a restored
backup that was started on its own). Even then, a value in these fields cannot assert anything false about the
source's data. So M1 needs nothing about where the old copy came from.

**Everything else is compared byte for byte:** the LSN, the line pointers, every tuple's xmin, xmax, infomask,
ctid and data, and the special space apart from the two btree fields. A kept page holds the same rows, index
entries and transaction IDs as the source's.

**Bit rot in an M1 field** cannot change a query's result, but it would fail the page checksum. So on clusters with
checksums, the destination verifies the checksum of every page it keeps and fetches any that fail (step 4).

## 5. M2, the outcome hints (only when provable)
| Field | Why it differs | What it asserts |
|---|---|---|
| infomask HEAP_XMIN_COMMITTED, XMIN_INVALID, XMAX_COMMITTED, XMAX_INVALID (0x0100-0x0800) | Set by readers without WAL | That a transaction committed or aborted |
| btree leaf LP_DEAD, BTP_HAS_GARBAGE | Set by _bt_killitems without WAL | That an index entry points to a row dead to everyone |

These record facts about transaction outcomes. A fact recorded on the old copy is true on the source only if the
old copy's history is a prefix of the source's.

**Counter-example:** a transaction is in progress when the old copy splits off. The old copy then ends recovery on
its own, treats the transaction as aborted and sets XMIN_INVALID, while on the source it commits. Keeping the old
page hides a committed row. pg_rewind refuses to run without checksums or `wal_log_hints` for this reason
(pg_rewind.c: "to prevent from data corruption that could occur because of hint bits").

So pgdelta uses M2 only when all of these hold:
- The old copy's pg_control state is "shut down in recovery": a stopped standby.
- Its timeline is on the source's timeline history, and the timeline switch point is at or after the old copy's
  end of WAL (the later of its checkpoint record's end and its minRecoveryPoint). This is pg_rewind's own
  "no rewind required" test.
- The cluster has data checksums. A flipped hint bit hides or shows a row, and only the checksum detects it.

Otherwise pgdelta uses M1 alone. Nothing is forced on the user, and no particular source of the old copy is
required.
- **Passes:** the HA rebuild case where the stale copy is the old standby, as in the bench. Also a restored
  backup that was kept as a standby.
- **Falls back to M1:** an old primary after a failover, a crash-consistent snapshot, or a restore that was
  started on its own.
- **Residual risk:** a copy that ran as a primary on the source's timeline and was turned back into a standby
  without a new timeline cannot be told apart. pg_rewind can't tell either: it reports "no rewind required" when
  both are on the same timeline. Such a standby is already unsafe under PostgreSQL's own rules.

## 6. What is not masked, and why
Masking less than PostgreSQL never puts the copy at risk: a page that differs in an unmasked field is sent.
- **The LSN.** Equal LSNs are how a logged change is detected without WAL summaries.
- **PD_ALL_VISIBLE.** PostgreSQL masks it, but it is WAL-logged and must agree with the visibility map. A kept page
  whose flag disagreed with a copied map bit would be inconsistent.
- **The other infomask bits in PostgreSQL's HEAP_XACT_MASK (0xFFF0)**, such as lock bits, HEAP_COMBOCID and
  HEAP_UPDATED. They are WAL-logged or replay-only, so any difference means the page is sent.
- **The speculative-insertion ctid** and **heap LP_DEAD** (pruning logs it). Only btree leaves get M2's LP flags.
- **Every page that is not a recognized heap or btree page:** FSM, VM, init forks, GIN, GiST, hash, BRIN, SP-GiST,
  sequences, other table AMs, and btree metapages (pre-11 metapages keep data in the "unused" space). These are
  compared byte for byte, as today.

## 7. Failure modes
| Risk | Handling |
|---|---|
| The old copy diverged | M1 is history-free; M2 only after the check in section 5 |
| Bit rot in a masked field on the destination | The destination verifies the checksum of each page it keeps and fetches failures. Without checksums, M1 only (rot there cannot change results) |
| Torn read on the source | As pg_basebackup: a page being written either changed after B (its full-page image replaces it) or carries only hint changes |
| Page kind misidentified | The kind comes from the source's catalog (pg_class.relam; pg_relation_filenode for mapped catalogs) and is sent to the destination. Both pages must also pass sanity checks: pd_lower <= pd_upper <= pd_special, layout version 4, heap pd_special = 8192, btree special size 16 with btpo_cycleid <= MAX_BT_CYCLE_ID (0xFF7F, which PostgreSQL keeps below the hash and GiST page IDs so page kinds can be told apart) |
| DDL during the copy (a new relfilenode) | Not in the map, so compared byte for byte |
| AlloyDB Omni's on-disk format | Checked on Omni 17.10.0 (arm64), Dec 7: Omni's own page decoder (pageinspect) agreed with ours on every field the mask uses, across 48,779 pages (2.75M tuple headers, 8,681 btree pages), with a 2-byte-shifted parse as the power check and single-field negative controls; every heap and btree page of 321 relations passed the sanity checks; Omni's pg_checksums found 0 bad blocks (runs/_plans/omni-page-format.md). Other Omni versions and x86 are not checked. A page that fails the sanity checks is compared byte for byte |
| Other PostgreSQL versions | Uses only long-stable heap and btree layouts and pg_control; nothing tied to one version |

## 8. Build plan
Each step lands with its tests before the next starts. Off by default (`--page-mask off|m1|auto`, where auto means
M2 when provable, else M1) until a held-out session (rule 15).

1. **Mask functions.**
   - Implement `pgd_mask_page(page, kind, level)` in pgdelta/native.c. Apply it to a scratch copy of each page inside
     the leaf loop (pgd_hmac_sha256_leaves), and in hashing.py's leaf()/leaves() for BLAKE2b and BLAKE3.
   - Node and file digests are built from leaf digests (tree.py), so they follow unchanged. The source still sends the
     raw page.
   - Unit tests: one synthetic variant per masked field (must still match), and one per unmasked field: PD_ALL_VISIBLE,
     HEAP_COMBOCID, frozen xmin hint bits, heap LP_DEAD, the LSN, the metapage, malformed pages (each must differ).
     The 9-case control in bench/monitor/pageclass.py is the starting point.
2. **Relation kinds.** In live mode the sender already connects to the source. For each database it reads
   relfilenode to heap or btree, puts the map in the session header (protocol.py), and passes a kind per file to
   both sides' leaf hashing. Unknown or new files are compared byte for byte.
   - Built December 7 (owner's yes): pgdelta/relkinds.py reads each database's catalog in its own psql process after
     pg_backup_start; the HELLO's `page_mask` names the masked files; `--page-mask off|m1` (m2/auto wait for step 3).
     Tests: tests/test_pgdelta_page_mask_transfer.py (hint-only pages kept under m1, sent with off; LSN, outcome hints,
     unknown files and FSM forks still sent; the process workers and the live reader mask too) and a real-server
     live refresh with m1 that recovers and passes pg_amcheck --heapallindexed (tests/test_pgdelta_live.py).
3. **History and checksum check (for M2).**
   - The receiver reads the old copy's pg_control: state, timeline, checkpoint, minRecoveryPoint, checksum version.
   - The sender gets the source's timeline history over the replication connection pgdelta already uses for WAL.
   - The decision (M1 or M2, and why) is logged and reported in the run's result.
4. **Destination checksum check.** While hashing, the receiver runs pgd_page_checksum on each page and forces a
   mismatch for any page that fails, so it is fetched. Its CPU cost is measured in step 6.
   - Built December 7 (owner's yes): when the source's pg_control reports data checksums, HELLO's page_mask carries
     the blocks per segment, and the receiver checks every page of B's masked files (a new page passes) in the same
     pass that hashes it (one native call per run; pagemask.page_checksum is the Python reference). A page that
     fails gets its digest with every byte flipped, which cannot equal S's digest of the page the mask would keep,
     so S's page is sent; the receiver's statistics count and name the failures. Without checksums nothing is
     checked, as M1 allows. Tests: synthetic rotted pages (a masked field, a wrong segment offset) sent and the
     copy's checksums valid; a real checksummed cluster where one rotted page of B is sent and the copy passes
     pg_amcheck and pg_checksums (and without the forced send pg_amcheck fails: the power check).
5. **Correctness gates and negative controls.**
   - The bench's TPC-C consistency check and pg_amcheck stay on after every run.
   - New oracle test: after recovery, every page of the copy must equal the source's (stopped at the same point)
     under PostgreSQL's full heap_mask/btree_mask, and pg_checksums must pass.
   - Negative control (a), a diverged old copy: a standby is promoted with a transaction in progress at the split,
     hints are set on it, and the transaction commits on the source. The check must refuse M2, and the copy must
     pass the oracle with M1.
   - Negative control (b): a flipped hint bit on a checksummed copy must be fetched.
   - Built December 7 (owner's yes):
     - **The oracle:** tests/pgdelta_oracle.py is PostgreSQL 17's heap_mask and btree_mask, ported. Its compare()
       checks every heap and btree main-fork page of a copy against its source's.
     - **Oracle unit tests** (tests/test_pgdelta_oracle.py):
       - Each field is masked or not, as in PostgreSQL.
       - Every single-bit flip at every byte of a heap page and a btree leaf page that M1 or M2 calls equal,
         PostgreSQL's masks call equal too. The one exception is btree item padding, which real index tuples never
         have.
       - Mutations caught: masking the whole page, masking too few infomask bits, dropping BTP_SPLIT_END.
     - **Real server** (tests/test_pgdelta_live.py):
       - The source runs quiet: no autovacuum, and a short bank load that ends before the run.
       - A masked refresh keeps a page of B that differs from S's only in PD_PAGE_FULL.
       - The recovered copy equals S page for page under PostgreSQL's masks, and passes check_copy. This also holds
         on a checksummed cluster, where the copy passes pg_checksums.
       - Power checks: B before the run fails the oracle, and so does a mask that calls every heap page equal.
     - **Negative control (a), M1's part:**
       - The setup: B is a standby made with pg_basebackup -R and promoted while a transaction T that inserted 100
         rows was open. On B, T aborted, and a read gave its tuples HEAP_XMIN_INVALID. B then took its own bank load.
         T committed on S.
       - B's page equals S's under M2 and differs under M1. With m1 the page is sent, and the copy shows T's 100 rows
         and passes the oracle.
       - Refusing M2 here waits for step 3.
     - **Found:** this control's power check makes M1 mask the outcome hints, as M2 does.
       - B's page was kept, and the copy lost T's rows.
       - The oracle, pg_amcheck --heapallindexed and the bank judge all passed. Only the direct check of the tuples'
         hint bits and the row count failed.
       - So no page-level gate can vouch for M2. Its safety rests on step 3's history check, and step 3 needs a
         direct check like this one.
6. **Local scale model (rule 13):** the local TPROC-C 7% run (20 warehouses), mask off against on. Measure pages
   sent, hashing CPU, and the gates.
   - Run December 7 (owner's yes). Input: the Dec 6 run's source and old copy, both cloned fresh for each run. Arms
     off and m1, three runs each, sent as the bench's light lane sends (sha256, 8 jobs, hash-ahead, WAL streamed).
     - **Pages sent:** 199,578 with off and 183,877 with m1 (0.921), matching the offline count exactly.
     - **Gates:** all passed on every run (recovery, the oracle, pg_checksums, TPC-C consistency, pg_amcheck).
     - **CPU, sender plus receiver:** +22% with m1, past the registered 15% bar. Wall time: +6.7%.
     - **Inferred, not measured:** the mask is a separate pass that allocates and copies each whole run twice before
       hashing, where step 1 above says to mask a per-page scratch copy inside the leaf loop.
   - Re-run December 7 (owner's yes: "fuse it"). pgd_hmac_sha256_masked_leaves now masks each page in an 8 KiB scratch
     copy inside the native leaf loop (library version 4).
     - **Unchanged:** pages sent are the same and every gate passes on every run.
     - **The extra page faults are gone,** but CPU is still +17% (bar 15%).
     - **The mask's own cost, measured:** 0.38 µs per page on top of 2.37 µs for hashing it, about 15% of the
       measured increase.
     - **The rest is not explained.** It is mostly sys time and cycles, not instructions, on the receiver. The
       inferred cause is contention: both ends and both servers share 5 performance and 10 efficiency cores.
   - Contention test December 7 (owner's yes). jobs 8 and jobs 2 on each side, interleaved in one session.
     - **Result:** m1/off CPU is 1.180 with jobs 8 and 1.176 with jobs 2, so contention is ruled out.
     - **Measured:** m1 sends its pages in 2.1 times as many runs (16,590 PAGE_DATA frames against 7,811), because
       kept pages break up runs of sent ones. Leaf round trips and node plans are unchanged, and the catalog read
       takes 37 ms.
     - **Inferred:** the per-run overhead on both ends is the rest of the cost. Two remedies are open: coalescing
       short gaps, or cheaper runs. A per-run profile would choose.
   - Profile December 7 (owner's yes, then the Dec 7 mandate for data-justified optimization). Each side's own CPU
     and its children's, plus 1 ms stack samples of each main process.
     - **Measured:** 63% of m1's extra CPU is in the two main processes, mostly sys time. The per-run reads and writes
       fell with m1. What rose was the receiver's fsync and the sender's hand-offs between reader threads and the
       writer. Both scale with the number of runs.
     - **Not optimized, by a bound from the VM data.** On the VM light lane (hdb50-lssd-light), the mask off sent
       1,320,992 pages in 742,994 frames: at least 732,673 runs, under 2 pages each. With m1, runs can't exceed
       pages sent, predicted at about 0.50 M (62% fewer). So m1 cuts runs there by at least 32%, where locally it
       doubles them. The local runs average 25 pages, so a kept page splits one; on the VM it mostly removes one.
       The bound fails only if M1 cuts pages sent there by under 44%.
     - **The mask's own cost** (+16% on hashing a page) isn't optimized either. Inferred: on the VM light lane hashing
       is the best-possible bound (8.44 s of a 20.15 s run), but single threads bind the run.
     - Step 7 measures both.
7. **One VM A/B** on the light lane: pgdelta with the mask off and on in one session. Predictions are
   pre-registered from this run's numbers.
   - Run December 7 (owner: "free reign"; bench `hammerdb.page_masks`, commit 8093786). One session on the same
     VMs, light-lane schedule and flags: mask off, then m1, each lane from the saved database staged afresh. Both
     copies started at 7.0% of pages changed.
     - **Pages sent:** 1,399,373 with off, 468,025 with m1 (0.334; the classification predicted 0.376). Data sent
       11.48 GB against 3.84 GB.
     - **Copy time:** 20.10 s against 13.95 s (0.694). pgdelta CPU on both VMs: 0.898.
     - **Gates:** both copies passed recovery, TPC-C consistency and pg_amcheck. The source has data checksums, and
       no masked page of B failed the receiver's check.
     - **Where the time went:** the sender's send loop fell from 14.1 s to 6.1 s. The receiver's hashing of B rose
       13% (10.45 to 11.85 s: the mask on Ice Lake), while rebuilding and fsync halved.
     - **What binds m1's run now:** one destination thread, 79% of the time.
     - Every prediction held. All five are in the pre-registration, kept outside the repository.
     - The local model didn't predict the gain (pages sent m1/off: 0.921 locally, 0.334 on the VM). The offline
       classification of the VM's own pages did.
   - Follow-up December 7, the receiver's job count with m1 (bench `hammerdb.receive_jobs`, 2cafd53):
     - **The control reproduced:** receiver jobs 8 took 13.89 s, against step 7's 13.95 s.
     - **Jobs 16:** hashing the old copy fell from 11.70 to 8.82 s, but the copy only from 13.89 to 13.44 s (0.968),
       a tie under the 5% bar. The destination's cores were all busy half the copy, and its writing and the sender's
       send loop slowed.
     - **Not changed:** the job count, or the receiver's per-page work. Removing the mask's cost there (about 1.4 s
       of hashing) would save at most about 3% of the copy.
8. **A held-out session** before any default changes (rule 15). Done December 7: two cells under a heavy TPROC-C
   load (256 users, 16 local SSDs), nothing about m1 tuned on them, the rule fixed beforehand (pages m1/off ≤ 1.00
   and copy time ≤ 1.05, every gate passed):
   - **50 GB:** pages 0.882, copy time 0.947 (6.1 s saved of 115 s).
   - **500 GB** (the third try: the first ran m1 in both lanes, after an edit of mine reached its VMs; the second lost
     its gcloud sign-in): pages 0.604, copy time 0.903 (501 s to 453 s). The m1 lane started with fewer pages
     changed (23.0% against 26.7%); per page changed, pages are 0.700, and the time effect alone is about 0.92-0.93
     (inferred from two m1 lanes of the first try).
   - Every copy recovered and passed TPC-C consistency and pg_amcheck; no masked page of B failed its checksum.
   - **Not predicted:** frames rose 1.5-1.9×, since masked pages break the runs of changed pages.
   - **So m1 became the default `--page-mask` for live sources** (f9f37f3). Other source kinds stay off.
   - **The same cell, a separate lever:** keeping the native send loop's buffers across batches cut its readers'
     time 56%, but the copy tied (0.982) with source CPU 0.973, and the rule reverted it. Under this load postgres
     takes the CPU pgdelta frees, and the backup start's checkpoint, about half the copy, is untouched.

Rough effort: steps 1-5 one to two days; the VM session about $3-5.

**Predictions to register (inferred, not measured):**
- At 7% changed, pages sent fall about 62% with M1 and 72% with M2 against mask off, less the pages changed during
  the copy, which both send.
- The copy's time falls by less, since both sides still read and hash every page.

## 9. Open decisions for the owner
- ~~M1 by default with M2 only when provable, or M1 only.~~ Settled December 7: M1 only (owner: "M1 only, stop"). M2 and its history check (step 3) aren't built; `--page-mask m2` stays refused.
- ~~Off by default until a held-out session.~~ Settled December 7: the held-out session passed, and m1 is the default for live sources.
- Omni: checked locally on 17.10.0 instead of asking Google (owner, Dec 7: "Let's just check it ourselves"); it passed. Before an Omni claim covers other versions, repeat the check on them.

## Sources
PostgreSQL REL_17_STABLE:
- src/backend/access/common/bufmask.c: mask_page_hint_bits, mask_unused_space, mask_lp_flags
- src/backend/access/heap/heapam.c: heap_mask
- src/backend/access/nbtree/nbtxlog.c: btree_mask
- src/include/access/nbtree.h: MAX_BT_CYCLE_ID, BTP_* flags
- src/include/access/htup_details.h: infomask bits
- src/backend/access/heap/heapam_visibility.c: cmin/cmax read only for the current transaction
- src/bin/pg_rewind/pg_rewind.c: the checksum or wal_log_hints requirement, the divergence test, the same-timeline
  case
- src/backend/storage/buffer/bufmgr.c: MarkBufferDirtyHint during recovery

Measured: runs/hdb50-lssd-pageclass (lanes/pgdelta-inplace/pageclass.json); pre-registration and results in
runs/_plans/hdb50-lssd-pageclass.prereg.md.
