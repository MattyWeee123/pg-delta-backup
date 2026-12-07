"""The page oracle (tests/pgdelta_oracle.py, build step 5): PostgreSQL's heap_mask and btree_mask as ported mask what
they should, everything the masked comparison ignores PostgreSQL's masks ignore too, and compare() finds a copy that
differs from its source and none that doesn't.
"""

import struct
import tempfile
import unittest

from pgdelta import pagemask, relkinds
from pgdelta.pagemask import BTREE, HEAP, M1, M2

from pgdelta_oracle import compare, pg_mask
from pgdelta_support import write_tree
from test_pgdelta_pagemask import VARIANTS, build, heap_base, heap_tuple, leaf_base, tup, variant, xor16

PAGE = pagemask.BLCKSZ
# The variants PostgreSQL's masks still see: every field the masked comparison never hides but the LSN, PD_ALL_VISIBLE,
# HEAP_COMBOCID (a HEAP_XACT_MASK bit), a HEAP_MOVED tuple's xvac (heap_mask clears t_cid's bytes on every tuple) and
# the btree LSN; and one M1 field, btree item padding, which btree_mask leaves (a real index tuple's length is always
# MAXALIGNed, so it has none).
PG_SEES = ({name for name, _, _, expectation in VARIANTS if expectation == 'never'}
           - {'LSN', 'PD_ALL_VISIBLE', 'HEAP_COMBOCID', 'xvac (HEAP_MOVED)', 'btree LSN'}) | {'btree item padding'}


class MaskTests(unittest.TestCase):
    def test_each_field(self):
        for name, base, change, _ in VARIANTS:
            kind = HEAP if base is heap_base else BTREE
            with self.subTest(name=name):
                same = pg_mask(bytes(base()), kind, 3) == pg_mask(variant(base, change), kind, 3)
                self.assertEqual(same, name not in PG_SEES)

    def test_what_the_masked_comparison_ignores_postgresql_ignores(self):
        """Every single-bit flip, at every byte of a heap and a btree leaf page, that M1 or M2 calls equal, heap_mask or
        btree_mask calls equal too, but in btree item padding (which a real index tuple never has)."""
        for base, kind in ((heap_base, HEAP), (leaf_base, BTREE)):
            page = bytes(base())
            padding = set()
            if kind == BTREE:
                for k in range(4):
                    word = struct.unpack_from('<I', page, 24 + 4 * k)[0]
                    off, length = word & 0x7FFF, word >> 17
                    padding |= set(range(off + length, off + ((length + 7) & ~7)))
            reference = {level: pagemask.mask(page, kind, level) for level in (M1, M2)}
            pg_reference = pg_mask(page, kind, 3)
            checked = 0
            for offset in range(PAGE):
                for bit in (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80):
                    changed = bytearray(page)
                    changed[offset] ^= bit
                    changed = bytes(changed)
                    for level in (M1, M2):
                        if pagemask.mask(changed, kind, level) == reference[level] and offset not in padding:
                            checked += 1
                            self.assertEqual(pg_mask(changed, kind, 3), pg_reference, (kind, offset, bit, level))
            self.assertGreater(checked, 1000)

    def test_speculative_ctid_new_pages_and_bad_bounds(self):
        token = heap_tuple()
        token = token[:16] + struct.pack('<H', 0xFFFE) + token[18:]
        a = build(HEAP, [(1, token, 0)])
        b = bytearray(a)
        struct.pack_into('<HH', b, (struct.unpack_from('<I', b, 24)[0] & 0x7FFF) + 12, 0x1234, 0x5678)  # the token
        self.assertEqual(pg_mask(bytes(a), HEAP, 7), pg_mask(bytes(b), HEAP, 7))
        masked = pg_mask(bytes(a), HEAP, 7)
        item = struct.unpack_from('<I', a, 24)[0] & 0x7FFF
        self.assertEqual(struct.unpack_from('<HHH', masked, item + 12), (0, 7, 1))
        new = bytes(PAGE)
        self.assertEqual(pg_mask(new, HEAP, 0), new)
        bad = bytearray(heap_base())
        struct.pack_into('<H', bad, 12, 20)  # pd_lower below the header: PostgreSQL would raise; compared as is
        self.assertEqual(pg_mask(bytes(bad), HEAP, 0), bytes(bad))


class CompareTests(unittest.TestCase):
    def test_compare(self):
        kinds = relkinds.RelationKinds({'base/5/100': HEAP, 'base/5/101': BTREE})
        heap = bytes(heap_base()) * 3
        btree = bytes(leaf_base()) * 2
        hinted = bytearray(heap)
        xor16(hinted, PAGE + 10, pagemask.PD_PAGE_FULL)  # page 1: a hint only
        changed = bytearray(btree)
        changed[PAGE + tup(changed[PAGE:], 2) + 8] ^= 1  # btree page 1: a key byte
        other = b'not a relation' * 10
        with tempfile.TemporaryDirectory() as temp:
            source = write_tree(f'{temp}/S', {'base/5/100': heap, 'base/5/100.1': heap, 'base/5/101': btree,
                                              'base/5/100_fsm': bytes(PAGE), 'base/5/999': other,
                                              'global/pg_control': other})
            same = write_tree(f'{temp}/same', {'base/5/100': heap, 'base/5/100.1': heap, 'base/5/101': btree})
            result = compare(same, source, kinds)
            self.assertEqual((result['files'], result['pages'], result['kept'], result['differing'],
                              result['missing'], result['sizes']), (3, 8, 0, [], [], []))
            copy = write_tree(f'{temp}/O', {'base/5/100': bytes(hinted), 'base/5/101': bytes(changed),
                                            'base/5/100.1': heap[:PAGE]})
            result = compare(copy, source, kinds)
            self.assertEqual((result['kept'], result['differing'], result['sizes']),
                             (1, [['base/5/101', 1]], [['base/5/100.1', PAGE, 3 * PAGE]]))
            missing = write_tree(f'{temp}/M', {'base/5/100': heap})
            self.assertEqual(sorted(compare(missing, source, kinds)['missing']), ['base/5/100.1', 'base/5/101'])


if __name__ == '__main__':
    unittest.main()
