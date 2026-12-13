"""The page oracle of the masked comparison's build step 5 (docs/research/2026-12-07-masked-page-comparison.md).

pg_mask() is PostgreSQL's own heap_mask and btree_mask, ported from REL_17_STABLE: mask_page_lsn_and_checksum,
mask_page_hint_bits, mask_unused_space and mask_lp_flags (src/backend/access/common/bufmask.c), heap_mask
(src/backend/access/heap/heapam.c) and btree_mask (src/backend/access/nbtree/nbtxlog.c). wal_consistency_checking
uses them to compare a page a standby replayed with the primary's: what they leave is WAL-logged. So a copy that
recovered to the point at which its source stopped changing must equal the source page for page under them
(compare()), whatever pgdelta kept from the old copy.

What they mask, by function:
  - mask_page_lsn_and_checksum: pd_lsn and pd_checksum := 0;
  - mask_page_hint_bits: pd_prune_xid := 0; PD_PAGE_FULL, PD_HAS_FREE_LINES and PD_ALL_VISIBLE cleared;
  - mask_unused_space: pd_lower to pd_upper := 0 (PostgreSQL raises an error on a page whose bounds are wrong; here
    such a page is compared as it is);
  - heap_mask, each LP_NORMAL tuple: t_infomask's HEAP_XACT_MASK bits (0xFFF0) cleared, or only the xmax hints when
    xmin is frozen; t_cid := 0; a speculative tuple's t_ctid := (block, offset); and every stored item's padding;
  - btree_mask: a leaf page's used line pointers' flags := LP_UNUSED; BTP_HAS_GARBAGE and BTP_SPLIT_END cleared;
    btpo_cycleid := 0.
A new page (pd_upper 0) is compared as it is, as PostgreSQL never masks one.
"""
from __future__ import annotations

from pathlib import Path
import struct

from pgdelta import pagemask, relkinds
from pgdelta.pagemask import BTREE, HEAP, NONE

BLCKSZ = pagemask.BLCKSZ
MASK_MARKER = 0
HEAP_XACT_MASK = 0xFFF0
PD_ALL_VISIBLE = 0x0004
SPEC_TOKEN_OFFSET = 0xFFFE
LP_UNUSED = 0
DEFAULT_BLOCKS_PER_SEGMENT = 131072


def _maxalign(n):
    return (n + 7) & ~7


def pg_mask(page, kind, blkno):
    """`page` (block `blkno` of a heap or btree relation) as PostgreSQL's heap_mask or btree_mask leaves it; the page
    itself where PostgreSQL wouldn't mask it (a new page, wrong bounds) or a tuple runs off it."""
    page = bytes(page)
    lower, upper, special = struct.unpack_from('<HHH', page, 12)
    if kind not in (HEAP, BTREE) or len(page) != BLCKSZ or upper == 0:
        return page
    if lower > upper or special < upper or lower < 24 or special > BLCKSZ:
        return page
    if kind == BTREE and special + 16 > BLCKSZ:
        return page
    p = bytearray(page)
    p[0:10] = bytes(10)  # mask_page_lsn_and_checksum
    struct.pack_into('<I', p, 20, MASK_MARKER)  # mask_page_hint_bits
    flags = struct.unpack_from('<H', p, 10)[0]
    struct.pack_into('<H', p, 10, flags & ~(pagemask.PD_PAGE_FULL | pagemask.PD_HAS_FREE_LINES | PD_ALL_VISIBLE))
    p[lower:upper] = bytes(upper - lower)  # mask_unused_space
    count = (lower - 24) // 4  # PageGetMaxOffsetNumber
    if kind == HEAP:
        for off in range(1, count + 1):
            at = 24 + 4 * (off - 1)
            word = struct.unpack_from('<I', p, at)[0]
            item, lp_flags, length = word & 0x7FFF, (word >> 15) & 3, word >> 17
            if lp_flags == pagemask.LP_NORMAL:
                if item + 24 > BLCKSZ:
                    return page
                infomask = struct.unpack_from('<H', p, item + 20)[0]
                if infomask & pagemask.HEAP_XMIN_FROZEN != pagemask.HEAP_XMIN_FROZEN:
                    infomask &= ~HEAP_XACT_MASK
                else:
                    infomask &= ~(pagemask.HEAP_XMAX_INVALID | pagemask.HEAP_XMAX_COMMITTED)
                struct.pack_into('<H', p, item + 20, infomask)
                struct.pack_into('<I', p, item + 8, MASK_MARKER)
                if struct.unpack_from('<H', p, item + 16)[0] == SPEC_TOKEN_OFFSET:
                    struct.pack_into('<HHH', p, item + 12, blkno >> 16, blkno & 0xFFFF, off)
            if length:
                pad = _maxalign(length) - length
                if item + length + pad > BLCKSZ:
                    return page
                p[item + length:item + length + pad] = bytes(pad)
    else:
        btflags = struct.unpack_from('<H', p, special + 12)[0]
        if btflags & pagemask.BTP_LEAF:  # mask_lp_flags
            for off in range(1, count + 1):
                at = 24 + 4 * (off - 1)
                word = struct.unpack_from('<I', p, at)[0]
                if (word >> 15) & 3 != LP_UNUSED:
                    struct.pack_into('<I', p, at, word & ~(3 << 15))
        btflags &= ~(pagemask.BTP_HAS_GARBAGE | pagemask.BTP_SPLIT_END)
        struct.pack_into('<HH', p, special + 12, btflags, 0)
    return bytes(p)


def relation_files(root, kinds):
    """{path: kind} of every heap or btree main-fork file (any segment) under `root`'s base/ and global/."""
    root, found = Path(root), {}
    for top in ('base', 'global'):
        for path in sorted((root / top).rglob('*')):
            if path.is_file():
                relative = path.relative_to(root).as_posix()
                kind = kinds.kind_of(relative)
                if kind != NONE:
                    found[relative] = kind
    return found


def compare(copy, source, kinds, blocks_per_segment=DEFAULT_BLOCKS_PER_SEGMENT):
    """The copy against its source, under pg_mask, for every heap and btree main-fork file of the source (`kinds`, a
    pgdelta.relkinds.RelationKinds read from it). Returns a dict:
      differing: [[path, page]] that differ under the mask (the oracle fails if any);
      missing, sizes: files absent from the copy, or of another size;
      kept: pages equal under the mask but not byte for byte (kept from the old copy by the masked comparison, or
            given hint fields since); files, pages: what was compared."""
    copy, source = Path(copy), Path(source)
    result = {'files': 0, 'pages': 0, 'kept': 0, 'differing': [], 'missing': [], 'sizes': []}
    for path, kind in relation_files(source, kinds).items():
        if not (copy / path).is_file():
            result['missing'].append(path)
            continue
        ours, theirs = (copy / path).read_bytes(), (source / path).read_bytes()
        if len(ours) != len(theirs):
            result['sizes'].append([path, len(ours), len(theirs)])
            continue
        result['files'] += 1
        first = relkinds.segment(path) * blocks_per_segment
        for index in range(len(theirs) // BLCKSZ):
            piece = slice(index * BLCKSZ, (index + 1) * BLCKSZ)
            result['pages'] += 1
            if ours[piece] == theirs[piece]:
                continue
            if pg_mask(ours[piece], kind, first + index) == pg_mask(theirs[piece], kind, first + index):
                result['kept'] += 1
            else:
                result['differing'].append([path, index])
    return result
