"""The masked page comparison's canonical form: heap and btree pages with unlogged hint fields set to fixed values.

Design and correctness argument: docs/research/2026-12-07-masked-page-comparison.md (owner's yes to build step 1,
December 7, 2026). Both ends hash a page's canonical form instead of its bytes, so a destination page that differs
from the source's only in these fields is reused instead of sent. --page-mask m1 (step 2) masks a live source's
heap and btree files (pgdelta.relkinds); level 2 waits for the history check (step 3).

This module is the reference; pgdelta/native.c's pgd_mask_page computes the very same bytes (tests compare them),
and mask_run() uses it where the native core is built.

Masking applies only to a full 8192-byte page of a known kind (HEAP, BTREE) that passes every check below. Any other
page is returned as it is, so it is compared byte for byte, as without a mask.
Checks:
  - not all zero; pd_pagesize_version is 8192 | 4;
  - 24 <= pd_lower <= pd_upper <= pd_special <= 8192, and pd_lower - 24 a multiple of 4;
  - heap: pd_special = 8192;
  - btree: pd_special = 8176; btpo_flags has none of BTP_DELETED, BTP_META, BTP_HALF_DEAD, BTP_HAS_FULLXID;
    btpo_cycleid <= MAX_BT_CYCLE_ID (0xFF7F);
  - every line pointer with storage (lp_len > 0): pd_upper <= lp_off, lp_off a multiple of 8, and
    lp_off + MAXALIGN(lp_len) <= pd_special; a heap tuple (LP_NORMAL) at least 24 bytes.
Fields masked:
  M1, history-free (level 1), either kind:
    pd_checksum := 0; PD_HAS_FREE_LINES and PD_PAGE_FULL cleared (PD_ALL_VISIBLE kept); pd_prune_xid := 0;
    the bytes from pd_lower to pd_upper := 0; each stored item's padding up to MAXALIGN := 0;
    heap: each LP_NORMAL tuple's t_cid := 0, unless HEAP_MOVED is set (then the field is xvac and kept);
    btree: BTP_SPLIT_END cleared, btpo_cycleid := 0.
  M2, outcome hints (level 2) adds:
    heap: each LP_NORMAL tuple's HEAP_XMAX_COMMITTED and HEAP_XMAX_INVALID cleared, and HEAP_XMIN_COMMITTED and
    HEAP_XMIN_INVALID cleared unless both are set (HEAP_XMIN_FROZEN, which is WAL-logged, is kept);
    btree leaf (BTP_LEAF): each LP_DEAD line pointer's flags := LP_NORMAL; BTP_HAS_GARBAGE cleared.
Never masked: the LSN, PD_ALL_VISIBLE, the other infomask bits, line pointer offsets and lengths, xmin, xmax, ctid,
tuple data, and the rest of the special space. Pages are read little-endian, as on every platform pgdelta runs on.
"""
from __future__ import annotations

import struct

BLCKSZ = 8192
NONE, HEAP, BTREE = 0, 1, 2
KINDS = {'none': NONE, 'heap': HEAP, 'btree': BTREE}
M1, M2 = 1, 2
LEVELS = (M1, M2)

PD_HAS_FREE_LINES, PD_PAGE_FULL = 0x0001, 0x0002
LP_NORMAL, LP_REDIRECT, LP_DEAD = 1, 2, 3
HEAP_XMIN_COMMITTED, HEAP_XMIN_INVALID = 0x0100, 0x0200
HEAP_XMIN_FROZEN = HEAP_XMIN_COMMITTED | HEAP_XMIN_INVALID
HEAP_XMAX_COMMITTED, HEAP_XMAX_INVALID = 0x0400, 0x0800
HEAP_MOVED = 0xC000
BTP_LEAF, BTP_DELETED, BTP_META, BTP_HALF_DEAD = 0x0001, 0x0004, 0x0008, 0x0010
BTP_SPLIT_END, BTP_HAS_GARBAGE, BTP_HAS_FULLXID = 0x0020, 0x0040, 0x0100
MAX_BT_CYCLE_ID = 0xFF7F
BT_SPECIAL = 16
MIN_HEAP_TUPLE = 24


def _maxalign(n):
    return (n + 7) & ~7


def _items(page, lower):
    """(index, word, off, flags, len) of each line pointer."""
    for k in range((lower - 24) // 4):
        w = struct.unpack_from('<I', page, 24 + 4 * k)[0]
        yield k, w, w & 0x7FFF, (w >> 15) & 3, w >> 17


def maskable(page, kind):
    """Whether `page` passes the checks for `kind` (see the module docstring)."""
    if kind not in (HEAP, BTREE) or len(page) != BLCKSZ or not any(page):
        return False
    lower, upper, special, sizever = struct.unpack_from('<HHHH', page, 12)
    if sizever != (BLCKSZ | 4) or not 24 <= lower <= upper <= special <= BLCKSZ or (lower - 24) % 4:
        return False
    if kind == HEAP:
        if special != BLCKSZ:
            return False
    else:
        if special != BLCKSZ - BT_SPECIAL:
            return False
        flags, cycle = struct.unpack_from('<HH', page, special + 12)
        if flags & (BTP_DELETED | BTP_META | BTP_HALF_DEAD | BTP_HAS_FULLXID) or cycle > MAX_BT_CYCLE_ID:
            return False
    for _, _, off, flags, ln in _items(page, lower):
        if ln == 0:
            continue
        if off < upper or off % 8 or off + _maxalign(ln) > special:
            return False
        if kind == HEAP and flags == LP_NORMAL and ln < MIN_HEAP_TUPLE:
            return False
    return True


def mask(page, kind, level=M1):
    """The canonical form of `page` (bytes); `page` itself, unchanged, where masking doesn't apply."""
    if level not in LEVELS:
        raise ValueError(f'mask level must be one of {LEVELS}, not {level!r}')
    if not maskable(page, kind):
        return page
    p = bytearray(page)
    lower, upper, special = struct.unpack_from('<HHH', p, 12)
    struct.pack_into('<H', p, 8, 0)
    struct.pack_into('<H', p, 10, struct.unpack_from('<H', p, 10)[0] & ~(PD_HAS_FREE_LINES | PD_PAGE_FULL))
    struct.pack_into('<I', p, 20, 0)
    p[lower:upper] = bytes(upper - lower)
    leaf = kind == BTREE and struct.unpack_from('<H', p, special + 12)[0] & BTP_LEAF
    for k, w, off, flags, ln in _items(p, lower):
        if ln:
            p[off + ln:off + _maxalign(ln)] = bytes(_maxalign(ln) - ln)
        if kind == HEAP and flags == LP_NORMAL:
            infomask = struct.unpack_from('<H', p, off + 20)[0]
            if not infomask & HEAP_MOVED:
                p[off + 8:off + 12] = bytes(4)
            if level >= M2:
                infomask &= ~(HEAP_XMAX_COMMITTED | HEAP_XMAX_INVALID)
                if infomask & HEAP_XMIN_FROZEN != HEAP_XMIN_FROZEN:
                    infomask &= ~HEAP_XMIN_FROZEN
                struct.pack_into('<H', p, off + 20, infomask)
        elif leaf and level >= M2 and flags == LP_DEAD:
            struct.pack_into('<I', p, 24 + 4 * k, (w & ~(3 << 15)) | (LP_NORMAL << 15))
    if kind == BTREE:
        flags = struct.unpack_from('<H', p, special + 12)[0] & ~BTP_SPLIT_END
        if level >= M2:
            flags &= ~BTP_HAS_GARBAGE
        struct.pack_into('<HH', p, special + 12, flags, 0)
    return bytes(p)


def mask_run(data, kind, level=M1):
    """`data` (a run of whole pages) with each page in its canonical form; the native core where it is built."""
    if kind == NONE:
        return data
    if len(data) % BLCKSZ:
        raise ValueError(f'a masked run is whole {BLCKSZ}-byte pages, not {len(data)} bytes')
    if level not in LEVELS:
        raise ValueError(f'mask level must be one of {LEVELS}, not {level!r}')
    from pgdelta import native
    library = native.load()
    if library is not None:
        return native.mask_run(library, data, kind, level)
    view = memoryview(data)
    return b''.join(mask(bytes(view[i:i + BLCKSZ]), kind, level) for i in range(0, len(view), BLCKSZ))
