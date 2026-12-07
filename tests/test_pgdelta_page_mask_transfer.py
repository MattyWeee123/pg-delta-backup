"""--page-mask end to end (build step 2 of docs/research/2026-12-07-masked-page-comparison.md): both ends hash the
files the relation kinds name in their canonical forms, so a page of B that differs from S's only in a field M1
ignores is kept, and every other difference is still sent; the kinds' lookup, the HELLO field and the refusals.
"""

import io
import struct
import tempfile
import unittest
from pathlib import Path

from pgdelta import live, pagemask, receiver, relkinds
from pgdelta.errors import InvalidInput, ProtocolError
from pgdelta.hashing import Hasher
from pgdelta.inventory import FileEntry
from pgdelta.pagemask import BTREE, HEAP, M1, M2, NONE
from pgdelta.tree import HashPool, hash_file, hash_stream

from pgdelta_support import PAGE, transfer, write_tree
from test_pgdelta_pagemask import heap_base, leaf_base, tup, xor16

KEY = bytes(range(32))
HEAP_PATH, BTREE_PATH, OTHER_PATH = 'base/5/16384', 'base/5/16385', 'base/5/16386'
SEGMENT_PATH, FSM_PATH = 'base/5/16384.1', 'base/5/16384_fsm'
KINDS = relkinds.RelationKinds({HEAP_PATH: HEAP, BTREE_PATH: BTREE})


def pages(base, count):
    """`count` pages from `base`, each with its own LSN, so no two are alike."""
    out = []
    for index in range(count):
        page = base()
        struct.pack_into('<I', page, 4, 0x1000 + index)
        out.append(page)
    return out


def change(page_list, index, *edits):
    page = bytearray(page_list[index])
    for edit in edits:
        edit(page)
    copy = list(page_list)
    copy[index] = page
    return copy


def checksum(p):
    xor16(p, 8, 0x5A5A)


def t_cid(p):
    xor16(p, tup(p, 1) + 8, 0x0003)


def unused(p):
    p[struct.unpack_from('<H', p, 12)[0] + 3] ^= 0x40


def lsn(p):
    p[4] ^= 0x01


def xmin_committed(p):
    xor16(p, tup(p, 2) + 20, pagemask.HEAP_XMIN_COMMITTED)


def cycle_id(p):
    struct.pack_into('<H', p, PAGE - 2, 9)


def has_garbage(p):
    xor16(p, PAGE - 16 + 12, pagemask.BTP_HAS_GARBAGE)


def trees():
    """S and B: B differs from S in hint fields (kept under m1), in an outcome hint (M2's, sent under m1), in the LSN
    (always sent), and in a file of no known kind and a free space map (compared byte for byte)."""
    heap, btree, other, segment = pages(heap_base, 12), pages(leaf_base, 4), pages(heap_base, 4), pages(heap_base, 4)
    fsm = [bytearray(b'\x01' * PAGE)]
    source = {HEAP_PATH: heap, BTREE_PATH: btree, OTHER_PATH: other, SEGMENT_PATH: segment, FSM_PATH: fsm}
    old_heap = change(change(change(change(heap, 0, checksum, t_cid), 5, unused), 9, lsn), 10, xmin_committed)
    basis = {HEAP_PATH: old_heap,
             BTREE_PATH: change(change(btree, 1, cycle_id), 3, has_garbage),
             OTHER_PATH: change(other, 2, checksum),
             SEGMENT_PATH: change(segment, 0, checksum, unused),
             FSM_PATH: change(fsm, 0, lambda p: xor16(p, 8, 1))}
    join = lambda files: {path: b''.join(bytes(p) for p in page_list) for path, page_list in files.items()}
    return join(source), join(basis)


SENT_OFF = 9  # heap 0, 5, 9, 10; btree 1, 3; other 2; segment 0; fsm 0
KEPT_M1 = {(HEAP_PATH, 0), (HEAP_PATH, 5), (BTREE_PATH, 1), (SEGMENT_PATH, 0)}


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source_files, self.basis_files = trees()
        self.source = write_tree(self.root / 'S', self.source_files)
        self.basis = write_tree(self.root / 'B', self.basis_files)

    def run_transfer(self, name, **kwargs):
        output = self.root / name
        outcome = transfer(self.source, self.basis, output, block=PAGE, **kwargs)
        self.assertIsNone(outcome.sender_error)
        self.assertIsNone(outcome.receiver_error)
        return outcome, output

    def check_output(self, output, kept):
        for path, data in self.source_files.items():
            written = (output / path).read_bytes()
            self.assertEqual(len(written), len(data), path)
            for index in range(len(data) // PAGE):
                piece = slice(index * PAGE, (index + 1) * PAGE)
                expected = self.basis_files[path] if (path, index) in kept else data
                self.assertEqual(written[piece], expected[piece], (path, index))

    def test_off_sends_every_differing_page(self):
        outcome, output = self.run_transfer('O-off')
        self.assertEqual(outcome.sender['pages']['sent'], SENT_OFF)
        self.assertNotIn('page_mask', outcome.sender)
        self.assertNotIn('page_mask', outcome.receiver)
        self.check_output(output, set())

    def test_m1_keeps_pages_that_differ_only_in_hint_fields(self):
        for jobs, backend in ((1, 'thread'), (2, 'process')):
            with self.subTest(jobs=jobs, backend=backend):
                outcome, output = self.run_transfer(
                    f'O-m1-{backend}', page_mask=M1, relation_kinds=KINDS, jobs=jobs, hash_backend=backend,
                    receiver_jobs=jobs, receiver_options={'hash_backend': backend})
                stats = outcome.sender
                self.assertEqual(stats['pages']['sent'], SENT_OFF - len(KEPT_M1))
                self.assertEqual(outcome.receiver['pages_received'], SENT_OFF - len(KEPT_M1))
                self.assertEqual({key: stats['page_mask'][key] for key in ('level', 'files', 'heap_files',
                                                                          'btree_files')},
                                 {'level': 1, 'files': 3, 'heap_files': 2, 'btree_files': 1})
                self.assertEqual(outcome.receiver['page_mask'],
                                 {'level': 1, 'files': 3, 'heap_files': 2, 'btree_files': 1})
                self.check_output(output, KEPT_M1)
                # Every kept page is S's page in the canonical form.
                for path, index in KEPT_M1:
                    piece = slice(index * PAGE, (index + 1) * PAGE)
                    kind = KINDS.kind_of(path)
                    self.assertEqual(pagemask.mask((output / path).read_bytes()[piece], kind),
                                     pagemask.mask(self.source_files[path][piece], kind))

    def test_refusals(self):
        outcome = transfer(self.source, self.basis, self.root / 'O-m2', block=PAGE, page_mask=M2,
                           relation_kinds=KINDS)
        self.assertIsInstance(outcome.sender_error, InvalidInput)
        self.assertIn('build step 3', str(outcome.sender_error))
        outcome = transfer(self.source, self.basis, self.root / 'O-nokinds', block=PAGE, page_mask=M1)
        self.assertIsInstance(outcome.sender_error, InvalidInput)
        self.assertIn('--page-mask needs --source-kind live', str(outcome.sender_error))


class HashingTests(unittest.TestCase):
    def test_masked_trees_agree_on_every_path(self):
        source, _ = trees()
        data = source[HEAP_PATH]
        hasher, mask = Hasher(KEY), (HEAP, M1)
        with tempfile.TemporaryDirectory() as temp:
            path = write_tree(temp, {'f': data}) / 'f'
            serial = hash_file(path, None, PAGE, 4, hasher=hasher, mask=mask)
            with HashPool(2, backend='process', key=KEY) as pool:
                pooled = hash_file(path, None, PAGE, 4, hasher=hasher, pool=pool, mask=mask)
            streamed = hash_stream(io.BytesIO(data), hasher, PAGE, 4, mask=mask)
            canonical = b''.join(pagemask.mask(data[i:i + PAGE], HEAP) for i in range(0, len(data), PAGE))
            reference = hash_stream(io.BytesIO(canonical), hasher, PAGE, 4)
            plain = hash_file(path, None, PAGE, 4, hasher=hasher)
        self.assertEqual(serial, pooled)
        self.assertEqual(serial, streamed)
        self.assertEqual(serial.digest, reference.digest)
        self.assertNotEqual(serial.digest, plain.digest)  # heap_base's free space holds garbage

    def test_live_reader_masks_data_files(self):
        """A live source's data file, read at its listed length whole (the pool) or short (page by page, zeros
        past its end): its pages hashed in their canonical forms."""
        source, _ = trees()
        data = source[HEAP_PATH]
        hasher, mask = Hasher(KEY), (HEAP, M1)
        canonical = lambda blob: b''.join(pagemask.mask(blob[i:i + PAGE], HEAP) for i in range(0, len(blob), PAGE))
        with tempfile.TemporaryDirectory() as temp:
            root = write_tree(temp, {HEAP_PATH: data, 'short': data[:5 * PAGE]})
            reader = live.Reader(root, root, hasher, PAGE, 4)
            whole = reader.hash(FileEntry(HEAP_PATH, len(data), 0o600), mask)
            short = reader.hash(FileEntry('short', len(data), 0o600), mask)
            plain = reader.hash(FileEntry(HEAP_PATH, len(data), 0o600))
        self.assertEqual(whole.digest, hash_stream(io.BytesIO(canonical(data)), hasher, PAGE, 4).digest)
        padded = canonical(data[:5 * PAGE]) + bytes(len(data) - 5 * PAGE)
        self.assertEqual(short.digest, hash_stream(io.BytesIO(padded), hasher, PAGE, 4).digest)
        self.assertEqual(reader.counts['files_shrunk'], 1)
        self.assertNotEqual(whole.digest, plain.digest)


class KindsTests(unittest.TestCase):
    def test_kind_of(self):
        kinds = relkinds.RelationKinds({'base/5/16384': HEAP, 'global/1262': HEAP, 'base/5/2662': BTREE})
        for path, kind in (('base/5/16384', HEAP), ('base/5/16384.1', HEAP), ('base/5/16384.12', HEAP),
                           ('base/5/16384_fsm', NONE), ('base/5/16384_vm', NONE), ('base/5/16384_init', NONE),
                           ('base/5/16384.x', NONE), ('base/6/16384', NONE), ('global/1262', HEAP),
                           ('global/pg_control', NONE), ('base/5/2662', BTREE), ('pg_wal/000000010000000000000001',
                                                                                  NONE),
                           ('base/5/PG_VERSION', NONE), ('x/base/5/16384', NONE)):
            self.assertEqual(kinds.kind_of(path), kind, path)

    def test_connect_argument(self):
        self.assertEqual(relkinds.quote_connect_argument('bank'), "'bank'")
        self.assertEqual(relkinds.quote_connect_argument("it's a\\db"), "'it''s a\\\\db'")
        with self.assertRaises(ValueError):
            relkinds.quote_connect_argument('two\nlines')


class HelloTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(receiver.parse_page_mask({'level': 1, 'files': [[0, HEAP], [3, BTREE]]}, 4, PAGE),
                         (1, {0: (HEAP, 1), 3: (BTREE, 1)}))
        self.assertEqual(receiver.parse_page_mask({'level': 1, 'files': []}, 0, PAGE), (1, {}))
        for value, files, block in (({'level': 2, 'files': []}, 1, PAGE),
                                    ({'level': True, 'files': []}, 1, PAGE),
                                    ({'level': 1, 'files': []}, 1, 4096),
                                    ({'level': 1}, 1, PAGE),
                                    ({'level': 1, 'files': [], 'x': 1}, 1, PAGE),
                                    ({'level': 1, 'files': [[1, HEAP]]}, 1, PAGE),
                                    ({'level': 1, 'files': [[0, NONE]]}, 1, PAGE),
                                    ({'level': 1, 'files': [[0, 3]]}, 1, PAGE),
                                    ({'level': 1, 'files': [[0, HEAP], [0, BTREE]]}, 1, PAGE),
                                    ({'level': 1, 'files': [[0]]}, 1, PAGE),
                                    ([1], 1, PAGE)):
            with self.subTest(value=value, block=block), self.assertRaises(ProtocolError):
                receiver.parse_page_mask(value, files, block)


if __name__ == '__main__':
    unittest.main()
