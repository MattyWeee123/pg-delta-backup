"""pgdelta.pagemask: the masked comparison's canonical form ignores exactly the fields it should (step 1 of
docs/research/2026-12-07-masked-page-comparison.md), the C core computes the very same bytes, and the leaf digests
follow it.

Each variant changes one field of a synthetic heap or btree page:
  m1    -- ignored by the history-free mask (and so by M2);
  m2    -- seen by M1, ignored by M2 (the outcome hints);
  never -- seen by both (the negative controls: fields the mask must never hide).
"""

import os
import random
import struct
import unittest

from pgdelta import hashing, native, pagemask
from pgdelta.pagemask import BTREE, HEAP, M1, M2, NONE

PAGE = pagemask.BLCKSZ


def _maxalign(n):
    return (n + 7) & ~7


def build(kind=HEAP, items=(), flags=0, btflags=pagemask.BTP_LEAF, level=0, cycle=0, lower_pad=0):
    """A page of `kind` whose items are (lp_flags, payload bytes or None for no storage, redirect target); the
    space between pd_lower and pd_upper and every item's padding filled with garbage, as on a primary."""
    special = PAGE if kind == HEAP else PAGE - 16
    page = bytearray(b'\xee' * PAGE)
    upper, words = special, []
    for lp_flags, payload, target in items:
        if payload is None:
            words.append((target or 0) | (lp_flags << 15))
            continue
        upper -= _maxalign(len(payload))
        page[upper:upper + len(payload)] = payload
        words.append(upper | (lp_flags << 15) | (len(payload) << 17))
    lower = 24 + 4 * len(words) + lower_pad
    for k, w in enumerate(words):
        struct.pack_into('<I', page, 24 + 4 * k, w)
    struct.pack_into('<IIHHHHHHI', page, 0, 0, 0x1000, 0x1234, flags, lower, upper, special, PAGE | 4, 0)
    if kind == BTREE:
        struct.pack_into('<IIIHH', page, special, 7, 9, level, btflags, cycle)
    return page


def heap_tuple(xmin=100, xmax=0, cid=0, infomask=0, data=b'payload-13by'):
    """A heap tuple: the 23-byte header, t_hoff 24, then `data`."""
    header = struct.pack('<IIIHHHHHB', xmin, xmax, cid, 0, 3, 1, 2, infomask, 24)
    return header + b'\x00' + data


def index_tuple(key, size=16):
    """A btree index tuple: t_tid (6 bytes), t_info (the size), then the key, `size` bytes in all."""
    body = struct.pack('<HHHH', 0, 5, 1, size) + key
    return body + bytes(size - len(body))


# heap base: tuples at lp 1..5, plus a redirect, a dead stub and an unused pointer
T1 = heap_tuple(cid=5, infomask=pagemask.HEAP_XMIN_COMMITTED, data=b'thirteen-byte')     # 37 bytes: 3 of padding
T2 = heap_tuple(xmax=200, infomask=pagemask.HEAP_XMIN_COMMITTED | pagemask.HEAP_XMAX_INVALID, data=b'x' * 16)
T3 = heap_tuple(infomask=pagemask.HEAP_XMIN_FROZEN, data=b'frozen!!')
T4 = heap_tuple(cid=2, infomask=0, data=b'no hints at all')
T5 = heap_tuple(cid=9, infomask=0x4000 | pagemask.HEAP_XMIN_COMMITTED, data=b'moved-off')  # t_field3 is xvac
HEAP_ITEMS = [(1, T1, 0), (1, T2, 0), (1, T3, 0), (1, T4, 0), (1, T5, 0), (2, None, 3), (3, None, 0), (0, None, 0)]
BT_ITEMS = [(1, index_tuple(b'hi'), 0), (1, index_tuple(b'a1'), 0), (1, index_tuple(b'b2'), 0),
            (1, index_tuple(b'c3', size=12), 0)]


def heap_base():
    return build(HEAP, HEAP_ITEMS)


def leaf_base():
    return build(BTREE, BT_ITEMS)


def internal_base():
    return build(BTREE, BT_ITEMS, btflags=0, level=1)


def lp(page, k):
    w = struct.unpack_from('<I', page, 24 + 4 * (k - 1))[0]
    return w & 0x7FFF, (w >> 15) & 3, w >> 17


def xor16(page, offset, bits):
    struct.pack_into('<H', page, offset, struct.unpack_from('<H', page, offset)[0] ^ bits)


def tup(page, k):
    return lp(page, k)[0]


def set_lp_flags(page, k, flags):
    w = struct.unpack_from('<I', page, 24 + 4 * (k - 1))[0]
    struct.pack_into('<I', page, 24 + 4 * (k - 1), (w & ~(3 << 15)) | (flags << 15))


def bt_flags(page, bits):
    xor16(page, PAGE - 16 + 12, bits)


# (name, base, change, expectation)
VARIANTS = [
    # the history-free mask ignores these
    ('checksum', heap_base, lambda p: xor16(p, 8, 0xFFFF), 'm1'),
    ('PD_PAGE_FULL', heap_base, lambda p: xor16(p, 10, pagemask.PD_PAGE_FULL), 'm1'),
    ('PD_HAS_FREE_LINES', heap_base, lambda p: xor16(p, 10, pagemask.PD_HAS_FREE_LINES), 'm1'),
    ('pd_prune_xid', heap_base, lambda p: struct.pack_into('<I', p, 20, 777), 'm1'),
    ('unused space', heap_base, lambda p: p.__setitem__(struct.unpack_from('<H', p, 12)[0] + 5, 0x5A), 'm1'),
    ('tuple padding', heap_base, lambda p: p.__setitem__(tup(p, 1) + len(T1) + 1, 0x77), 'm1'),
    ('t_cid', heap_base, lambda p: xor16(p, tup(p, 1) + 8, 0x0003), 'm1'),
    ('btree checksum', leaf_base, lambda p: xor16(p, 8, 0x0101), 'm1'),
    ('btpo_cycleid', leaf_base, lambda p: struct.pack_into('<H', p, PAGE - 2, 5), 'm1'),
    ('BTP_SPLIT_END', leaf_base, lambda p: bt_flags(p, pagemask.BTP_SPLIT_END), 'm1'),
    ('btree unused space', leaf_base, lambda p: p.__setitem__(struct.unpack_from('<H', p, 12)[0], 0x01), 'm1'),
    ('btree item padding', leaf_base, lambda p: p.__setitem__(tup(p, 4) + 12, 0x42), 'm1'),
    ('internal cycleid', internal_base, lambda p: struct.pack_into('<H', p, PAGE - 2, 77), 'm1'),
    # seen by M1, ignored by M2: the outcome hints
    ('HEAP_XMIN_COMMITTED', heap_base, lambda p: xor16(p, tup(p, 2) + 20, pagemask.HEAP_XMIN_COMMITTED), 'm2'),
    ('HEAP_XMIN_INVALID', heap_base, lambda p: xor16(p, tup(p, 4) + 20, pagemask.HEAP_XMIN_INVALID), 'm2'),
    ('HEAP_XMAX_COMMITTED', heap_base, lambda p: xor16(p, tup(p, 1) + 20, pagemask.HEAP_XMAX_COMMITTED), 'm2'),
    ('HEAP_XMAX_INVALID', heap_base, lambda p: xor16(p, tup(p, 2) + 20, pagemask.HEAP_XMAX_INVALID), 'm2'),
    ('btree LP_DEAD', leaf_base, lambda p: set_lp_flags(p, 2, pagemask.LP_DEAD), 'm2'),
    ('BTP_HAS_GARBAGE', leaf_base, lambda p: bt_flags(p, pagemask.BTP_HAS_GARBAGE), 'm2'),
    # never hidden: the negative controls
    ('LSN', heap_base, lambda p: p.__setitem__(4, p[4] ^ 0x01), 'never'),
    ('PD_ALL_VISIBLE', heap_base, lambda p: xor16(p, 10, 0x0004), 'never'),
    ('HEAP_COMBOCID', heap_base, lambda p: xor16(p, tup(p, 1) + 20, 0x0020), 'never'),
    ('HEAP_XMIN_FROZEN vs committed', heap_base, lambda p: xor16(p, tup(p, 2) + 20, pagemask.HEAP_XMIN_INVALID),
     'never'),
    ('frozen vs no hint', heap_base, lambda p: xor16(p, tup(p, 3) + 20, pagemask.HEAP_XMIN_FROZEN), 'never'),
    ('infomask2', heap_base, lambda p: xor16(p, tup(p, 1) + 18, 0x0001), 'never'),
    ('xmin', heap_base, lambda p: p.__setitem__(tup(p, 1), p[tup(p, 1)] ^ 0x01), 'never'),
    ('xmax', heap_base, lambda p: p.__setitem__(tup(p, 2) + 4, p[tup(p, 2) + 4] ^ 0x01), 'never'),
    ('ctid', heap_base, lambda p: p.__setitem__(tup(p, 1) + 14, p[tup(p, 1) + 14] ^ 0x01), 'never'),
    ('tuple data', heap_base, lambda p: p.__setitem__(tup(p, 1) + 24, p[tup(p, 1) + 24] ^ 0x01), 'never'),
    ('xvac (HEAP_MOVED)', heap_base, lambda p: xor16(p, tup(p, 5) + 8, 0x0003), 'never'),
    ('heap LP_DEAD', heap_base, lambda p: set_lp_flags(p, 4, pagemask.LP_DEAD), 'never'),
    ('redirect target', heap_base, lambda p: xor16(p, 24 + 4 * 5, 0x0001), 'never'),
    ('pd_lower', heap_base, lambda p: xor16(p, 12, 0x0004), 'never'),
    ('btree LSN', leaf_base, lambda p: p.__setitem__(0, 0x01), 'never'),
    ('btree key', leaf_base, lambda p: p.__setitem__(tup(p, 2) + 8, p[tup(p, 2) + 8] ^ 0x01), 'never'),
    ('btree heap TID', leaf_base, lambda p: p.__setitem__(tup(p, 2) + 2, p[tup(p, 2) + 2] ^ 0x01), 'never'),
    ('btpo_next', leaf_base, lambda p: p.__setitem__(PAGE - 12, p[PAGE - 12] ^ 0x01), 'never'),
    ('btpo_level', internal_base, lambda p: p.__setitem__(PAGE - 8, 2), 'never'),
    ('BTP_INCOMPLETE_SPLIT', leaf_base, lambda p: bt_flags(p, 0x0080), 'never'),
    ('internal LP_DEAD', internal_base, lambda p: set_lp_flags(p, 2, pagemask.LP_DEAD), 'never'),
]

# pages masking must leave as they are (compared byte for byte)
UNMASKABLE = [
    ('btree metapage', lambda: build(BTREE, btflags=pagemask.BTP_META, lower_pad=48), BTREE),
    ('deleted btree page', lambda: build(BTREE, btflags=pagemask.BTP_DELETED | pagemask.BTP_HAS_FULLXID), BTREE),
    ('half-dead btree page', lambda: build(BTREE, BT_ITEMS[:1], btflags=pagemask.BTP_HALF_DEAD | 1), BTREE),
    ('btree cycle id past MAX_BT_CYCLE_ID', lambda: build(BTREE, BT_ITEMS, cycle=0xFF80), BTREE),
    ('heap page read as btree', heap_base, BTREE),
    ('btree page read as heap', leaf_base, HEAP),
    ('kind none', heap_base, NONE),
    ('all zero', lambda: bytearray(PAGE), HEAP),
    ('wrong layout version', lambda: (lambda p: (struct.pack_into('<H', p, 18, PAGE | 5), p)[1])(heap_base()), HEAP),
    ('pd_lower past pd_upper', lambda: (lambda p: (struct.pack_into('<H', p, 12, 8100), p)[1])(heap_base()), HEAP),
    ('line pointer past pd_special', lambda: (lambda p: (struct.pack_into(
        '<I', p, 24, 8184 | (1 << 15) | (40 << 17)), p)[1])(heap_base()), HEAP),
    ('heap tuple shorter than its header', lambda: build(HEAP, [(1, b'short', 0)]), HEAP),
    ('misaligned item', lambda: (lambda p: (xor16(p, 24, 0x0002), p)[1])(heap_base()), HEAP),
]


def variant(base, change):
    page = base()
    change(page)
    return bytes(page)


class Reference(unittest.TestCase):
    def test_bases_are_maskable(self):
        for base, kind in ((heap_base, HEAP), (leaf_base, BTREE), (internal_base, BTREE)):
            self.assertTrue(pagemask.maskable(bytes(base()), kind), base.__name__)

    def test_each_field(self):
        for name, base, change, want in VARIANTS:
            with self.subTest(name):
                kind = HEAP if base is heap_base else BTREE
                a, b = bytes(base()), variant(base, change)
                self.assertNotEqual(a, b, 'the variant must change the page')
                m1 = pagemask.mask(a, kind, M1) == pagemask.mask(b, kind, M1)
                m2 = pagemask.mask(a, kind, M2) == pagemask.mask(b, kind, M2)
                self.assertEqual((m1, m2), {'m1': (True, True), 'm2': (False, True), 'never': (False, False)}[want])

    def test_unmaskable_pages_are_left_as_they_are(self):
        for name, make, kind in UNMASKABLE:
            with self.subTest(name):
                page = bytes(make())
                self.assertFalse(pagemask.maskable(page, kind))
                for level in (M1, M2):
                    self.assertIs(pagemask.mask(page, kind, level), page)

    def test_short_page_is_left_as_it_is(self):
        page = bytes(heap_base())[:4096]
        self.assertIs(pagemask.mask(page, HEAP), page)

    def test_canonical_form_is_stable(self):
        for base, kind in ((heap_base, HEAP), (leaf_base, BTREE)):
            for level in (M1, M2):
                once = pagemask.mask(bytes(base()), kind, level)
                self.assertEqual(pagemask.mask(once, kind, level), once)

    def test_what_the_canonical_form_keeps(self):
        page = bytes(heap_base())
        out = pagemask.mask(page, HEAP, M2)
        self.assertEqual(out[:8], page[:8])                                  # LSN
        self.assertEqual(struct.unpack_from('<H', out, 8)[0], 0)             # checksum
        off = tup(page, 3)
        self.assertEqual(struct.unpack_from('<H', out, off + 20)[0] & 0x0300, 0x0300)  # frozen stays frozen
        off = tup(page, 5)
        self.assertEqual(out[off + 8:off + 12], page[off + 8:off + 12])      # xvac kept

    def test_bad_level_and_partial_runs(self):
        with self.assertRaises(ValueError):
            pagemask.mask(bytes(heap_base()), HEAP, 3)
        with self.assertRaises(ValueError):
            pagemask.mask_run(bytes(heap_base())[:100], HEAP)
        self.assertEqual(pagemask.mask_run(b'abc', NONE), b'abc')


def _library():
    try:
        native.build()
    except (RuntimeError, OSError) as exc:
        raise unittest.SkipTest(f'cannot build the native core here: {str(exc)[:200]}')
    library = native.load()
    if library is None:
        raise unittest.SkipTest('the native core was built but does not load')
    return library


class Native(unittest.TestCase):
    """pgd_mask_page computes the reference's bytes, page by page and in runs."""

    @classmethod
    def setUpClass(cls):
        cls.library = _library()

    def pages(self):
        for name, base, change, _ in VARIANTS:
            yield name, variant(base, change), HEAP if base is heap_base else BTREE
        for name, make, kind in UNMASKABLE:
            yield name, bytes(make()), kind
        for base, kind in ((heap_base, HEAP), (leaf_base, BTREE), (internal_base, BTREE)):
            yield base.__name__, bytes(base()), kind

    def test_same_bytes_as_the_reference(self):
        for name, page, kind in self.pages():
            for k in (NONE, HEAP, BTREE):
                for level in (M1, M2):
                    with self.subTest(name, kind=k, level=level):
                        self.assertEqual(native.mask_run(self.library, page, k, level),
                                         pagemask.mask(page, k, level))
        self.assertEqual(native.mask_run(self.library, bytes(heap_base()), HEAP, M1), pagemask.mask_run(
            bytes(heap_base()), HEAP, M1))

    def test_random_damage(self):
        """Random byte and bit changes anywhere, including the header and line pointers: still the same bytes."""
        rng = random.Random(20261207)
        bases = [(heap_base, HEAP), (leaf_base, BTREE), (internal_base, BTREE)]
        for i in range(3000):
            base, kind = bases[i % 3]
            page = base()
            for _ in range(rng.randint(1, 4)):
                at = rng.randrange(PAGE) if rng.random() < 0.5 else rng.randrange(24 + 4 * 9)
                page[at] ^= 1 << rng.randrange(8)
            page = bytes(page)
            level = M1 if i % 2 else M2
            self.assertEqual(native.mask_run(self.library, page, kind, level), pagemask.mask(page, kind, level), i)

    def test_a_run_counts_and_errors(self):
        run = bytes(heap_base()) + bytes(PAGE) + bytes(heap_base())
        self.assertEqual(native.mask_run(self.library, run, HEAP, M1),
                         b''.join(pagemask.mask(run[i:i + PAGE], HEAP, M1) for i in range(0, len(run), PAGE)))
        with self.assertRaises(ValueError):
            native.mask_run(self.library, run[:-1], HEAP, M1)
        with self.assertRaises(ValueError):
            native.mask_run(self.library, run, HEAP, 0)

    def test_masked_leaves_hash_the_references_canonical_form(self):
        """pgd_hmac_sha256_masked_leaves (the mask inside the leaf loop, owner's yes after step 6): each page's digest
        is the digest of pagemask.mask's bytes, for every page above, randomly damaged ones and a new page; a short
        last piece is hashed as it is; a bad block, kind or level fails."""
        key, rng = bytes(range(32)), random.Random(7)
        pages = [(page, kind) for _, page, kind in self.pages()]
        for i in range(300):
            base, kind = ((heap_base, HEAP), (leaf_base, BTREE), (internal_base, BTREE))[i % 3]
            page = base()
            page[rng.randrange(PAGE) if i % 2 else rng.randrange(24 + 4 * 9)] ^= 1 << rng.randrange(8)
            pages.append((bytes(page), kind))
        pages.append((bytes(PAGE), HEAP))
        for kind in (HEAP, BTREE):
            for level in (M1, M2):
                run = b''.join(page for page, k in pages if k == kind) + b'tail'
                reference = b''.join(pagemask.mask(run[i:i + PAGE], kind, level)
                                     for i in range(0, len(run) - 4, PAGE)) + b'tail'
                with self.subTest(kind=kind, level=level):
                    self.assertEqual(native.hmac_sha256_leaves(self.library, key, run, PAGE, 16, kind, level),
                                     native.hmac_sha256_leaves(self.library, key, reference, PAGE, 16))
                    self.assertEqual(native.hmac_sha256_leaves(self.library, key, memoryview(run)[:PAGE * 3], PAGE,
                                                               16, kind, level),
                                     native.hmac_sha256_leaves(self.library, key, reference[:PAGE * 3], PAGE, 16))
        for block, kind, level in ((512, HEAP, M1), (PAGE, 3, M1), (PAGE, HEAP, 0), (PAGE, BTREE, 3)):
            with self.subTest(block=block, kind=kind, level=level), self.assertRaises(RuntimeError):
                native.hmac_sha256_leaves(self.library, key, bytes(heap_base()), block, 16, kind, level)
        with self.assertRaises(ValueError):
            hashing.Hasher(key, 'sha256').leaves(bytes(heap_base()), PAGE, (HEAP, 0))


class Digests(unittest.TestCase):
    """The leaf digests follow the canonical form, with every hash and with or without the native core."""

    KEY = bytes(range(hashing.KEY_SIZE))

    def algorithms(self):
        return [a for a in hashing.ALGORITHMS if hashing.usable(a)]

    def test_masked_leaves_match_only_where_the_mask_says(self):
        a = bytes(heap_base()) + bytes(leaf_base())
        hinted = variant(heap_base, lambda p: xor16(p, tup(p, 1) + 8, 0x0003)) + bytes(leaf_base())   # t_cid
        changed = variant(heap_base, lambda p: p.__setitem__(4, 1)) + bytes(leaf_base())              # LSN
        for algorithm in self.algorithms():
            with self.subTest(algorithm):
                h = hashing.Hasher(self.KEY, algorithm)
                self.assertNotEqual(h.leaves(a, PAGE), h.leaves(hinted, PAGE))
                self.assertEqual(h.leaves(a, PAGE, (HEAP, M1))[:16], h.leaves(hinted, PAGE, (HEAP, M1))[:16])
                self.assertNotEqual(h.leaves(a, PAGE, (HEAP, M1))[:16], h.leaves(changed, PAGE, (HEAP, M1))[:16])
                self.assertEqual(h.leaf(a[:PAGE], (HEAP, M1)), h.leaves(a, PAGE, (HEAP, M1))[:16])
                self.assertEqual(h.leaves(a, PAGE, (NONE, M1)), h.leaves(a, PAGE))

    def test_a_short_last_piece_is_hashed_as_it_is(self):
        h = hashing.Hasher(self.KEY, 'blake2b')
        data = bytes(heap_base()) + b'tail'
        self.assertEqual(h.leaves(data, PAGE, (HEAP, M1))[16:], h.leaves(data, PAGE)[16:])
        with self.assertRaises(ValueError):
            h.leaves(data, 512, (HEAP, M1))

    def test_native_and_python_give_the_same_digests(self):
        _library()
        data = bytes(heap_base()) + variant(heap_base, lambda p: xor16(p, 10, 0x2)) + bytes(PAGE)
        with_native = {a: hashing.Hasher(self.KEY, a).leaves(data, PAGE, (HEAP, M2)) for a in self.algorithms()}
        os.environ[native.DISABLE_ENV] = '1'
        native._loaded = False
        try:
            without = {a: hashing.Hasher(self.KEY, a).leaves(data, PAGE, (HEAP, M2)) for a in self.algorithms()}
        finally:
            del os.environ[native.DISABLE_ENV]
            native._loaded = False
        self.assertEqual(with_native, without)


class ChecksumTests(unittest.TestCase):
    """Build step 4: the Python reference of PostgreSQL's page checksum is the C core's, and checksum_failures finds
    the same pages either way (a new page passes)."""

    def test_the_reference_is_the_c_cores_checksum(self):
        library = _library()
        rng = random.Random(20261207)
        for _ in range(300):
            page = bytes(rng.getrandbits(8) for _ in range(PAGE)) if rng.random() < 0.2 else bytes(heap_base())
            blkno = rng.getrandbits(32)
            self.assertEqual(pagemask.page_checksum(page, blkno), library.pgd_page_checksum(page, blkno))

    def test_failures_native_and_python(self):
        _library()
        good = [with_sum(heap_base(), 40 + i) for i in range(4)]
        rotted = bytearray(good[2])
        rotted[struct.unpack_from('<H', rotted, 12)[0] + 1] ^= 0x10  # unused space: M1 ignores it, the checksum not
        new = bytes(PAGE)
        data = good[0] + good[1] + bytes(rotted) + good[3] + new + b'tail'
        with_native = pagemask.checksum_failures(data, 40)
        os.environ[native.DISABLE_ENV] = '1'
        native._loaded = False
        try:
            without = pagemask.checksum_failures(data, 40)
        finally:
            del os.environ[native.DISABLE_ENV]
            native._loaded = False
        self.assertEqual((with_native, without), ([2], [2]))
        self.assertEqual(len(pagemask.checksum_failures(data, 41)), 4)  # the block number counts; the new page not
        self.assertEqual(pagemask.checksum_failures(b'short', 0), [])

    def test_poison_differs_in_every_byte(self):
        digest = bytes(range(16))
        self.assertTrue(all(a != b for a, b in zip(digest, pagemask.poison(digest))))
        self.assertEqual(pagemask.poison(pagemask.poison(digest)), digest)


def with_sum(page, blkno):
    """`page` with its valid checksum for block `blkno`."""
    page = bytearray(page)
    struct.pack_into('<H', page, 8, pagemask.page_checksum(page, blkno))
    return bytes(page)


if __name__ == '__main__':
    unittest.main()
