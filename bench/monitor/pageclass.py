"""Why pages differ from the old copy: every page of a source data directory against the old copy, each differing
page that no WAL-logged change explains classified by the fields it differs in (owner's yes, December 6, 2026;
runs/_plans/local-excess*.prereg.md).

    python3 pageclass.py --src /data/Ssrc/S --old /data/S --redo R --since L --changed changed.tsv \
        [--names relnames.tsv] --out pageclass.json

A page counts as changed when its block is in the WAL summaries since the cut's redo point R (--changed: tablespace,
database, relfilenode, fork, block per line, comma- or space-separated) or its LSN is past R. A differing page that isn't changed is "excess".
Excess pages are sorted by the regions they differ in, and by the masking that would make them equal, cumulatively:
1 page-header hints (PD_PAGE_FULL, PD_HAS_FREE_LINES, pd_prune_xid), 2 plus heap tuple hint bits and t_cid,
3 plus index LP_DEAD and BTP_HAS_GARBAGE, 4 plus unused space between pd_lower and pd_upper. The page checksum is
ignored at every level and the LSN at none. These follow PostgreSQL's own masks for wal_consistency_checking
(bufmask.c, heap_mask, btree_mask) as far as the classifier goes; the masks' source is still to be read. A
negative control on synthetic variants of a real heap page runs first. Standard library only.
"""
from __future__ import annotations

import argparse
import collections
import json
import multiprocessing
import os
import re
import struct
import sys
import time

BLCKSZ, SEG_BLOCKS, CHUNK = 8192, 131072, 1 << 20
FORKS = {'': 0, '_fsm': 1, '_vm': 2, '_init': 3}
HEADER = [(0, 8, 'lsn'), (8, 10, 'checksum'), (10, 12, 'pd_flags'), (12, 14, 'pd_lower'), (14, 16, 'pd_upper'),
          (16, 18, 'pd_special'), (18, 20, 'version'), (20, 24, 'prune_xid')]
HEADER_HINTS = {'pd_flags', 'prune_xid'}
HINT_REGIONS = HEADER_HINTS | {'tuple_hint', 'tuple_cid', 'lp_flags', 'special_hint'}
LEVELS = [('1 header hints', HEADER_HINTS),
          ('2 + heap tuple hints and t_cid', HEADER_HINTS | {'tuple_hint', 'tuple_cid'}),
          ('3 + index LP_DEAD and BTP_HAS_GARBAGE', HINT_REGIONS),
          ('4 + unused space', HINT_REGIONS | {'hole'})]


def lsn_int(s):
    hi, lo = s.split('/')
    return (int(hi, 16) << 32) | int(lo, 16)


def page_lsn(p):
    hi, lo = struct.unpack_from('<II', p, 0)
    return (hi << 32) | lo


def regions(a, b, fork):
    """The set of named regions where source page a and old page b differ."""
    if fork != 0:
        return {('fsm' if fork == 1 else 'vm' if fork == 2 else 'init') + '_page'}
    if not any(b) or not any(a):
        return {'zero_page'}
    la, ua, sa = struct.unpack_from('<HHH', a, 12)
    lb, ub, sb = struct.unpack_from('<HHH', b, 12)
    if not (24 <= la <= ua <= sa <= BLCKSZ and 24 <= lb <= ub <= sb <= BLCKSZ):
        return {'nonstandard'}
    out = set()
    hole_lo, hole_hi = max(la, lb), min(ua, ub)
    heap = sa == BLCKSZ and sb == BLCKSZ
    infomask, cid = {}, set()
    if heap:  # the source's normal tuples: their infomask words and t_cid bytes
        for k in range((min(la, lb) - 24) // 4):
            w = struct.unpack_from('<I', a, 24 + 4 * k)[0]
            off, flags = w & 0x7FFF, (w >> 15) & 3
            if flags == 1 and off + 24 <= sa:
                infomask[off + 20] = infomask[off + 21] = off + 20
                cid.update(range(off + 8, off + 12))
    lp_seen = set()
    for c in range(0, BLCKSZ, 64):
        if a[c:c + 64] == b[c:c + 64]:
            continue
        for i in range(c, c + 64):
            if a[i] == b[i]:
                continue
            if i < 24:
                name = next(n for lo, hi, n in HEADER if lo <= i < hi)
                if name == 'pd_flags':
                    x = struct.unpack_from('<H', a, 10)[0] ^ struct.unpack_from('<H', b, 10)[0]
                    name = 'pd_flags' if x & ~0x3 == 0 else 'pd_flags_other'  # PD_ALL_VISIBLE is WAL-logged
                out.add(name)
            elif i < min(la, lb):
                k = (i - 24) // 4
                if k in lp_seen:
                    continue
                lp_seen.add(k)
                x = struct.unpack_from('<I', a, 24 + 4 * k)[0] ^ struct.unpack_from('<I', b, 24 + 4 * k)[0]
                out.add('lp_flags' if x & ~(3 << 15) == 0 else 'lp_other')
            elif i < max(la, lb):
                out.add('layout')
            elif hole_lo <= i < hole_hi:
                out.add('hole')
            elif i < max(ua, ub):
                out.add('layout')
            elif i < min(sa, sb):
                if heap and i in cid:
                    out.add('tuple_cid')
                elif heap and i in infomask:
                    o = infomask[i]
                    x = struct.unpack_from('<H', a, o)[0] ^ struct.unpack_from('<H', b, o)[0]
                    out.add('tuple_hint' if x & ~0x0F00 == 0 else 'tuple_other')
                else:
                    out.add('tuple_other')
            elif sa == sb == BLCKSZ - 16 and BLCKSZ - 4 <= i < BLCKSZ - 2:  # btree btpo_flags
                x = struct.unpack_from('<H', a, BLCKSZ - 4)[0] ^ struct.unpack_from('<H', b, BLCKSZ - 4)[0]
                out.add('special_hint' if x & ~0x40 == 0 else 'special_other')
            else:
                out.add('special_other')
    return out


def verdict(r):
    r = set(r) - {'checksum'}
    if not r:
        return 'checksum_only'
    if r <= {'hole'}:
        return 'unused_space_only'
    if r <= HEADER_HINTS:
        return 'header_hints_only'
    if r <= HINT_REGIONS:
        return 'tuple_or_index_hints'
    if r <= HINT_REGIONS | {'hole'}:
        return 'hints_and_unused_space'
    if 'lsn' in r:
        return 'lsn_differs'
    return 'other'


def selftest(src):
    """Negative control: synthetic variants of a real heap page must classify as expected. Returns the count."""
    for root, _, files in os.walk(os.path.join(src, 'base')):
        for f in sorted(files):
            if not re.fullmatch(r'\d+', f):
                continue
            with open(os.path.join(root, f), 'rb') as fh:
                while True:
                    p = fh.read(BLCKSZ)
                    if len(p) < BLCKSZ:
                        break
                    lo, up, sp = struct.unpack_from('<HHH', p, 12)
                    if sp != BLCKSZ or up - lo < 16 or lo < 28:
                        continue
                    w = struct.unpack_from('<I', p, 24)[0]
                    off, flags, ln = w & 0x7FFF, (w >> 15) & 3, w >> 17
                    if flags != 1 or ln < 30 or p[off + 22] >= ln:
                        continue
                    hoff = p[off + 22]
                    def v(*edits):
                        q = bytearray(p)
                        for at, x in edits:
                            q[at] ^= x
                        return bytes(q)
                    cases = [(p, None),
                             (v((off + 21, 0x01), (9, 0xFF)), 'tuple_or_index_hints'),        # HEAP_XMIN_COMMITTED
                             (v((lo + 3, 0x5A), (8, 0xFF)), 'unused_space_only'),
                             (v((off + hoff, 0x01), (8, 0xFF)), 'other'),                     # tuple data
                             (v((off + 21, 0x01), (lo + 3, 0x5A), (9, 0xFF)), 'hints_and_unused_space'),
                             (v((10, 0x02), (8, 0xFF)), 'header_hints_only'),                 # PD_PAGE_FULL
                             (v((10, 0x04), (8, 0xFF)), 'other'),                             # PD_ALL_VISIBLE
                             (v((off + 8, 0x03), (8, 0xFF)), 'tuple_or_index_hints'),         # t_cid
                             (v((4, 0x01), (8, 0xFF)), 'lsn_differs')]                        # LSN
                    for q, want in cases:
                        got = None if q == p else verdict(regions(q, p, 0))
                        if got != want:
                            raise SystemExit(f'selftest failed: wanted {want}, got {got} ({sorted(regions(q, p, 0))})')
                    return len(cases)
    raise SystemExit('selftest: no suitable heap page found')


def rel_segments(d):
    """(tablespace, db, relfilenode, fork, segment) -> path, for base/ and global/."""
    out = {}
    for sub, spc in (('base', 1663), ('global', 1664)):
        for root, _, files in os.walk(os.path.join(d, sub)):
            name = os.path.basename(root)
            db = 0 if sub == 'global' else int(name) if name.isdigit() else None
            if db is None:
                continue
            for f in files:
                m = re.fullmatch(r'(\d+)(_fsm|_vm|_init)?(?:\.(\d+))?', f)
                if m:
                    out[(spc, db, int(m.group(1)), FORKS[m.group(2) or ''], int(m.group(3) or 0))] = os.path.join(root, f)
    return out


CHANGED, REDO, OLD = set(), 0, {}  # set in main, inherited by the workers (fork)


def classify_segment(task):
    """One segment of one relation fork: counters for the whole report."""
    key, path = task
    spc, db, rel, fork, seg = key
    n, verdicts, levels, combos, by_rel, where, disagree = (collections.Counter() for _ in range(7))
    old_path = OLD.get(key)
    with open(path, 'rb') as fa, (open(old_path, 'rb') if old_path else open(os.devnull, 'rb')) as fb:
        blk0 = seg * SEG_BLOCKS
        while True:
            ca, cb = fa.read(CHUNK), fb.read(CHUNK)
            if not ca:
                break
            for i in range(len(ca) // BLCKSZ):
                a = ca[i * BLCKSZ:(i + 1) * BLCKSZ]
                b = cb[i * BLCKSZ:(i + 1) * BLCKSZ] if len(cb) >= (i + 1) * BLCKSZ else None
                blk = blk0 + i
                n['pages'] += 1
                by_sum = (spc, db, rel, fork, blk) in CHANGED
                by_lsn = any(a) and page_lsn(a) > REDO  # FSM and VM pages carry LSNs too
                if by_sum != by_lsn:
                    disagree['summary_only' if by_sum else 'lsn_only'] += 1
                if b is None:
                    n['new'] += 1
                elif a == b:
                    n['identical'] += 1
                    n['changed_but_identical'] += by_sum or by_lsn
                elif by_sum or by_lsn:
                    n['changed'] += 1
                else:
                    n['excess'] += 1
                    r = regions(a, b, fork)
                    v = verdict(r)
                    verdicts[v] += 1
                    combos[','.join(sorted(r))] += 1
                    by_rel[(rel, fork)] += 1
                    where['old page last modified in this lane' if fork == 0 and page_lsn(b) > SINCE
                          else 'old page older, or not a main fork'] += 1
                    rr = r - {'checksum'}
                    for name, allowed in LEVELS:
                        if rr <= allowed:
                            levels[name] += 1
            blk0 += len(ca) // BLCKSZ
    return n, verdicts, levels, combos, by_rel, where, disagree


SINCE = 0


def main(argv=None):
    global CHANGED, REDO, OLD, SINCE
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--src', required=True)
    ap.add_argument('--old', required=True)
    ap.add_argument('--redo', required=True, help="the cut's checkpoint redo point")
    ap.add_argument('--since', required=True, help='an LSN from before the lane changed anything (its start)')
    ap.add_argument('--changed', required=True)
    ap.add_argument('--names', help='relfilenode, relname per line (optional)')
    ap.add_argument('--out', required=True)
    ap.add_argument('--jobs', type=int, default=os.cpu_count())
    a = ap.parse_args(argv)
    t0 = time.time()
    cases = selftest(a.src)
    REDO, SINCE = lsn_int(a.redo), lsn_int(a.since)
    with open(a.changed) as fh:
        CHANGED = {tuple(int(x) for x in line.replace(',', ' ').split()) for line in fh
                   if len(line.replace(',', ' ').split()) == 5}
    S, OLD = rel_segments(a.src), rel_segments(a.old)
    totals = [collections.Counter() for _ in range(7)]
    tasks = sorted(S.items(), key=lambda kv: -os.path.getsize(kv[1]))
    with multiprocessing.get_context('fork').Pool(a.jobs) as pool:
        for part in pool.imap_unordered(classify_segment, tasks, chunksize=1):
            for t, p in zip(totals, part):
                t.update(p)
    n, verdicts, levels, combos, by_rel, where, disagree = totals
    names = {}
    if a.names and os.path.exists(a.names):
        with open(a.names) as fh:
            for line in fh:
                t = re.split(r'[\t,]', line.rstrip('\n'), maxsplit=1)
                if len(t) == 2 and t[0].isdigit():
                    names[int(t[0])] = t[1]
    old_rels = {k[:4] for k in OLD}
    pages, excess = n['pages'], n['excess']
    sent = n['changed'] + excess + n['new']
    level4 = levels[LEVELS[-1][0]]
    out = {
        'selftest_cases': cases, 'seconds': round(time.time() - t0, 1), 'redo': a.redo, 'since': a.since,
        'changed_blocks_listed': len(CHANGED), 'pages': pages, **{k: n[k] for k in
        ('identical', 'changed', 'excess', 'new', 'changed_but_identical')},
        'old_only_relations': len(old_rels - {k[:4] for k in S}),
        'summary_lsn_disagreements': dict(disagree),
        'share': {k: n[k] / pages for k in ('changed', 'excess', 'new')} if pages else {},
        'excess_per_changed': excess / n['changed'] if n['changed'] else None,
        'verdicts': dict(verdicts.most_common()),
        'levels_cumulative': {name: levels[name] for name, _ in LEVELS},
        'excess_by_where': dict(where),
        'region_combinations': dict(combos.most_common(25)),
        'by_relation': [{'relfilenode': r, 'fork': f, 'name': names.get(r), 'excess': c}
                        for (r, f), c in by_rel.most_common(20)],
        'differing_pages_without_mask': sent,
        'differing_pages_with_level4_mask': sent - level4,
        'cut_with_level4_mask': level4 / sent if sent else None,
    }
    with open(a.out, 'w') as fh:
        json.dump(out, fh, indent=1)
    s = out['share']
    print(f"selftest {cases}/{cases}; {pages} pages: changed {s.get('changed', 0):.2%}, excess {s.get('excess', 0):.2%}, "
          f"new {s.get('new', 0):.2%}; level 4 covers {level4 / max(1, excess):.1%} of the excess; differing pages "
          f"{sent} -> {sent - level4} with the mask ({out['cut_with_level4_mask'] or 0:.1%} fewer); {out['seconds']} s")


if __name__ == '__main__':
    sys.exit(main())
