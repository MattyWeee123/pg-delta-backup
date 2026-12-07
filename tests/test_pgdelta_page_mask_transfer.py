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
        # sha256 hashes masked pages in the native leaf loop where the native core is built (the bench's --hash);
        # the last case also hashes ahead on read-ahead threads, as the bench's sender does.
        for jobs, backend, extra in ((1, 'thread', {}), (2, 'process', {}), (1, 'thread', {'hash_algorithm': 'sha256'}),
                                     (2, 'process', {'hash_algorithm': 'sha256', 'hash_ahead': 1 << 30,
                                                     'read_ahead': 2})):
            with self.subTest(jobs=jobs, backend=backend, **extra):
                outcome, output = self.run_transfer(
                    f'O-m1-{backend}-{len(extra)}', page_mask=M1, relation_kinds=KINDS, jobs=jobs, hash_backend=backend,
                    receiver_jobs=jobs, receiver_options={'hash_backend': backend}, **extra)
                stats = outcome.sender
                self.assertEqual(stats['pages']['sent'], SENT_OFF - len(KEPT_M1))
                self.assertEqual(outcome.receiver['pages_received'], SENT_OFF - len(KEPT_M1))
                self.assertEqual({key: stats['page_mask'][key] for key in ('level', 'files', 'heap_files',
                                                                          'btree_files')},
                                 {'level': 1, 'files': 3, 'heap_files': 2, 'btree_files': 1})
                self.assertEqual({key: outcome.receiver['page_mask'][key] for key in ('level', 'files', 'heap_files',
                                                                                     'btree_files')},
                                 {'level': 1, 'files': 3, 'heap_files': 2, 'btree_files': 1})
                self.assertFalse(outcome.receiver['page_mask']['checksums']['checked'])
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


BPS = 16  # blocks per segment in these tests: the .1 segment's first page is block 16


def with_sum(page, blkno):
    page = bytearray(page)
    struct.pack_into('<H', page, 8, pagemask.page_checksum(page, blkno))
    return page


def checksummed_trees():
    """S and B with valid checksums (B's for its own bytes, as a standby writes them), except where B rotted.

    Kept under m1 with the check: heap 0 (t_cid), segment 0 (t_cid, block 16), btree 1 (cycle id), heap 11 (a new
    page, all zeros). Sent: heap 5 and btree 2 (a masked field rotted: the checksum fails), segment 1 (summed as
    block 1, as if the segment were ignored), heap 9 (the LSN)."""
    heap = [with_sum(p, i) for i, p in enumerate(pages(heap_base, 11))] + [bytearray(PAGE)]
    segment = [with_sum(p, BPS + i) for i, p in enumerate(pages(heap_base, 4))]
    btree = [with_sum(p, i) for i, p in enumerate(pages(leaf_base, 4))]
    resum = lambda blkno: lambda p: struct.pack_into('<H', p, 8, pagemask.page_checksum(p, blkno))
    source = {HEAP_PATH: heap, SEGMENT_PATH: segment, BTREE_PATH: btree}
    basis = {HEAP_PATH: change(change(change(heap, 0, t_cid, resum(0)), 5, unused), 9, lsn, resum(9)),
             SEGMENT_PATH: change(change(segment, 0, t_cid, resum(BPS)), 1, t_cid, resum(1)),
             BTREE_PATH: change(change(btree, 1, cycle_id, resum(1)), 2,
                                lambda p: xor16(p, PAGE - 16 + 12, pagemask.BTP_SPLIT_END))}
    join = lambda files: {path: b''.join(bytes(p) for p in page_list) for path, page_list in files.items()}
    return join(source), join(basis)


CHECKSUM_IDENTITY = {'data_checksum_version': 1, 'blocks_per_segment': BPS}
FAILED = [[HEAP_PATH, 5], [SEGMENT_PATH, 1], [BTREE_PATH, 2]]
KEPT_CHECKED = {(HEAP_PATH, 0), (SEGMENT_PATH, 0), (BTREE_PATH, 1)}
KEPT_UNCHECKED = KEPT_CHECKED | {(HEAP_PATH, 5), (SEGMENT_PATH, 1), (BTREE_PATH, 2)}


class ChecksumTransferTests(TransferTests):
    """Build step 4: where the source has data checksums, a page of B that fails its checksum is sent even where
    the mask would keep it (negative control (b)); without checksums such a page is kept, as M1 allows."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source_files, self.basis_files = checksummed_trees()
        self.source = write_tree(self.root / 'S', self.source_files)
        self.basis = write_tree(self.root / 'B', self.basis_files)

    def test_off_sends_every_differing_page(self):
        outcome, output = self.run_transfer('O-off', source_identity=CHECKSUM_IDENTITY)
        self.assertEqual(outcome.sender['pages']['sent'], 7)
        self.check_output(output, set())

    def test_m1_keeps_pages_that_differ_only_in_hint_fields(self):
        for jobs, backend in ((1, 'thread'), (2, 'process')):
            with self.subTest(jobs=jobs, backend=backend):
                outcome, output = self.run_transfer(
                    f'O-checked-{backend}', page_mask=M1, relation_kinds=KINDS, source_identity=CHECKSUM_IDENTITY,
                    jobs=jobs, hash_backend=backend, receiver_jobs=jobs, receiver_options={'hash_backend': backend})
                self.assertEqual(outcome.sender['pages']['sent'], 4)
                self.assertTrue(outcome.sender['page_mask']['checksums'])
                checks = outcome.receiver['page_mask']['checksums']
                self.assertEqual((checks['checked'], checks['reason'], checks['pages_failed']), (True, None, 3))
                self.assertEqual(sorted(checks['first_failures']), sorted(FAILED))
                self.check_output(output, KEPT_CHECKED)
                for path, data in self.source_files.items():
                    written = (output / path).read_bytes()
                    first = relkinds.segment(path) * BPS
                    self.assertEqual(pagemask.checksum_failures(written, first), [], path)

    def test_without_checksums_m1_keeps_a_rotted_masked_field(self):
        outcome, output = self.run_transfer('O-unchecked', page_mask=M1, relation_kinds=KINDS)
        self.assertEqual(outcome.sender['pages']['sent'], 1)
        self.assertFalse(outcome.sender['page_mask']['checksums'])
        self.assertEqual(outcome.receiver['page_mask']['checksums'],
                         {'checked': False, 'reason': 'the source has no data checksums', 'pages_failed': 0,
                          'first_failures': []})
        self.check_output(output, KEPT_UNCHECKED)

    test_refusals = None


class CheckedHashingTests(unittest.TestCase):
    def test_a_failing_page_gets_a_poisoned_leaf_on_every_path(self):
        source, basis = checksummed_trees()
        data = basis[HEAP_PATH]
        hasher = Hasher(KEY)
        checked, plain = (HEAP, M1, 0), (HEAP, M1)
        with tempfile.TemporaryDirectory() as temp:
            path = write_tree(temp, {'f': data}) / 'f'
            serial = hash_file(path, None, PAGE, 4, hasher=hasher, mask=checked)
            with HashPool(2, backend='process', key=KEY) as pool:
                pooled = hash_file(path, None, PAGE, 4, hasher=hasher, pool=pool, mask=checked)
            unchecked = hash_file(path, None, PAGE, 4, hasher=hasher, mask=plain)
        streamed = hash_stream(io.BytesIO(data), hasher, PAGE, 4, mask=checked)
        self.assertEqual(serial, pooled)
        self.assertEqual(serial, streamed)
        self.assertEqual(serial.failed, (5,))
        self.assertEqual(unchecked.failed, ())
        for page in range(12):
            expected = unchecked.leaf(page) if page != 5 else pagemask.poison(unchecked.leaf(page))
            self.assertEqual(serial.leaf(page), expected, page)
        # Offset by its segment's first block, the same file passes nowhere: every non-new page is summed wrong.
        self.assertEqual(len(hash_stream(io.BytesIO(data), hasher, PAGE, 4, mask=(HEAP, M1, BPS)).failed), 11)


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
    PATHS = ['base/5/16384', 'base/5/16384_fsm', 'base/5/16385.2', 'global/1262']

    def test_parse(self):
        parse = receiver.parse_page_mask
        self.assertEqual(parse({'level': 1, 'files': [[0, HEAP], [3, BTREE]], 'checksums': None}, self.PATHS, PAGE),
                         (1, None, {0: (HEAP, 1), 3: (BTREE, 1)}))
        self.assertEqual(parse({'level': 1, 'files': [[0, HEAP], [2, BTREE], [3, HEAP]],
                                'checksums': {'blocks_per_segment': 100}}, self.PATHS, PAGE),
                         (1, 100, {0: (HEAP, 1, 0), 2: (BTREE, 1, 200), 3: (HEAP, 1, 0)}))
        self.assertEqual(parse({'level': 1, 'files': [], 'checksums': None}, [], PAGE), (1, None, {}))
        none = {'checksums': None}
        for value, block in (({'level': 2, 'files': [], **none}, PAGE),
                             ({'level': True, 'files': [], **none}, PAGE),
                             ({'level': 1, 'files': [], **none}, 4096),
                             ({'level': 1, 'files': []}, PAGE),
                             ({'level': 1, **none}, PAGE),
                             ({'level': 1, 'files': [], 'x': 1, **none}, PAGE),
                             ({'level': 1, 'files': [[4, HEAP]], **none}, PAGE),
                             ({'level': 1, 'files': [[0, NONE]], **none}, PAGE),
                             ({'level': 1, 'files': [[0, 3]], **none}, PAGE),
                             ({'level': 1, 'files': [[0, HEAP], [0, BTREE]], **none}, PAGE),
                             ({'level': 1, 'files': [[0]], **none}, PAGE),
                             ({'level': 1, 'files': [], 'checksums': {'blocks_per_segment': 0}}, PAGE),
                             ({'level': 1, 'files': [], 'checksums': {'blocks_per_segment': True}}, PAGE),
                             ({'level': 1, 'files': [], 'checksums': {}}, PAGE),
                             ({'level': 1, 'files': [], 'checksums': 1}, PAGE),
                             # with checksums, a masked file must be a relation's main fork (its first block)
                             ({'level': 1, 'files': [[1, HEAP]], 'checksums': {'blocks_per_segment': 9}}, PAGE),
                             ([1], PAGE)):
            with self.subTest(value=value, block=block), self.assertRaises(ProtocolError):
                parse(value, self.PATHS, block)

if __name__ == '__main__':
    unittest.main()
