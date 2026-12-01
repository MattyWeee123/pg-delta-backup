"""EXP-91's sender change: hashing ahead on a thread of its own (--hash-ahead). It changes when work is done, never
what is sent or written: every refresh must equal the source. (EXP-91's receiver change, reading each run back as it
was written to verify it, went with the receiver's own check on December 1, 2026.)
"""

import os
import random
import shutil
import unittest
from unittest import mock

import types

from pgdelta import cli, receiver as receiver_module, sender as sender_module
from pgdelta.errors import InvalidInput, TransferError, VerificationError
from pgdelta.inplace import CONTROL_FILE, MARKER

from pgdelta_support import PAGE, snapshot, transfer, write_tree
from test_pgdelta_engine import CONFIGS, settle
from test_pgdelta_inplace import InPlaceTestCase, in_place, pg_shapes
from test_pgdelta_live import StubServerTestCase


def heavy_trees(source, basis, seed=91):
    """Files whose 4-page nodes have most pages changed (heavy: "written" re-reads them whole), a grown and a new
    file, and unchanged ones."""
    rng = random.Random(seed)
    files = {f'base/1/{n:02d}': rng.randbytes((n % 4 + 3) * 4 * PAGE) for n in range(12)}
    write_tree(basis, dict(files, **{'PG_VERSION': b'17\n', CONTROL_FILE: bytes(PAGE)}))
    changed = {}
    for n, (path, data) in enumerate(files.items()):
        data = bytearray(data)
        if n % 3:
            for page in range(len(data) // PAGE):
                if rng.random() < 0.6:
                    data[page * PAGE + rng.randrange(PAGE)] ^= 0xFF
        changed[path] = bytes(data)
    changed['base/1/00'] += rng.randbytes(5 * PAGE)  # grown
    changed['base/1/new'] = rng.randbytes(6 * PAGE)
    write_tree(source, dict(changed, **{'PG_VERSION': b'17\n', CONTROL_FILE: bytes(PAGE)}))


class HashAheadTests(InPlaceTestCase):
    """--hash-ahead: S hashed on the planner's thread, up to a bound of bytes ahead of the file being sent."""

    def options(self, config=None, hash_ahead=1 << 30, read_ahead=3, **receiver):
        options = in_place(config) if config else {'receiver_options': {'in_place': True}}
        options['receiver_options'] = dict(options['receiver_options'], **receiver)
        return dict(options, hash_ahead=hash_ahead, read_ahead=read_ahead)

    def reset(self):
        shutil.rmtree(self.root / 'S', ignore_errors=True)
        shutil.rmtree(self.root / 'B', ignore_errors=True)

    def test_every_engine_and_bound_is_refreshed(self):
        for name, config in CONFIGS.items():
            for hash_ahead, read_ahead in ((1, 0), (8 * PAGE, 2), (1 << 30, 3)):
                with self.subTest(config=name, hash_ahead=hash_ahead, read_ahead=read_ahead):
                    self.reset()
                    pg_shapes(self.source, self.basis)
                    outcome = transfer(self.source, self.basis, None,
                                       **self.options(config, hash_ahead, read_ahead))
                    self.assert_refreshed(outcome)
                    counts = outcome.sender['hash_ahead']
                    self.assertEqual((counts['bytes'], counts['read_ahead_threads']), (hash_ahead, read_ahead))
                    self.assertGreater(counts['most_ahead_bytes'], 0)
                    if read_ahead:
                        self.assertGreater(counts['read_ahead_reads'], 0)
                    settle(self)

    def test_only_the_order_of_the_frames_changes(self):
        heavy_trees(self.source, self.basis)
        shutil.copytree(self.basis, self.root / 'B2', symlinks=True)
        ahead = transfer(self.source, self.basis, None, **self.options())
        plain = transfer(self.source, self.root / 'B2', None, receiver_options={'in_place': True})
        self.assert_refreshed(ahead)
        self.assert_refreshed(plain, self.root / 'B2')
        self.assertEqual(snapshot(self.basis), snapshot(self.root / 'B2'))
        for key in ('pages', 'nodes', 'files', 'leaf_requests'):
            self.assertEqual(ahead.sender[key], plain.sender[key], key)
        self.assertNotIn('hash_ahead', plain.sender)  # off, the statistics keep their keys
        settle(self)

    def test_many_files_planned_ahead_never_trip_the_in_place_guard(self):
        # Leaf requests are queued by the planner and sent by the sending thread before each run, so a request for
        # a file far ahead lands among another file's pages; it must still precede that file's own pages.
        files = {f'base/{number:03d}': random.Random(number).randbytes((number % 5 + 1) * PAGE)
                 for number in range(60)}
        write_tree(self.basis, dict(files, **{'PG_VERSION': b'17\n', CONTROL_FILE: bytes(PAGE)}))
        changed = {path: data[:-1] + bytes([data[-1] ^ 1]) for path, data in files.items()}
        write_tree(self.source, dict(changed, **{'PG_VERSION': b'17\n', CONTROL_FILE: bytes(PAGE)}))
        for jobs in (1, 3):
            with self.subTest(jobs=jobs):
                shutil.rmtree(self.basis)
                write_tree(self.basis, dict(files, **{'PG_VERSION': b'17\n', CONTROL_FILE: bytes(PAGE)}))
                outcome = transfer(self.source, self.basis, None, jobs=jobs, receiver_jobs=jobs,
                                   **self.options())
                self.assert_refreshed(outcome)
                settle(self)

    def test_a_new_copy_from_a_backup_reads_its_pages_ahead(self):
        heavy_trees(self.source, self.basis)
        before = snapshot(self.basis)
        outcome = transfer(self.source, self.basis, self.root / 'O', hash_ahead=4 * PAGE, read_ahead=2)
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertIsNone(outcome.receiver_error, repr(outcome.receiver_error))
        self.assertEqual(snapshot(self.root / 'O'), snapshot(self.source))
        self.assertEqual(snapshot(self.basis), before)
        self.assertGreater(outcome.sender['hash_ahead']['read_ahead_reads'], 0)
        settle(self)

    def test_one_read_ahead_runs_across_files(self):
        # The next planned file's runs join the read-ahead while this file's are still being sent; nothing sent
        # or written changes (every refresh equals the source, as above).
        heavy_trees(self.source, self.basis)
        outcome = transfer(self.source, self.basis, None, **self.options(hash_ahead=1 << 30, read_ahead=3))
        self.assert_refreshed(outcome)
        counts = outcome.sender['hash_ahead']
        self.assertGreater(counts['files_looked_ahead'], 0)
        self.assertGreater(counts['read_ahead_reads'], counts['files_looked_ahead'])
        settle(self)

    def test_a_planning_failure_ends_the_run_and_leaves_b_blocked(self):
        pg_shapes(self.source, self.basis)
        original, calls = sender_module._Sender._plan, []

        def failing(self_, index, entry, requests=None):
            calls.append(index)
            if len(calls) == 3:
                raise TransferError('cannot read source file: planted')
            return original(self_, index, entry, requests)

        with mock.patch.object(sender_module._Sender, '_plan', failing):
            outcome = transfer(self.source, self.basis, None, **self.options())
        self.assertIsInstance(outcome.sender_error, TransferError)
        self.assertIn('planted', str(outcome.sender_error))
        self.assertIsNotNone(outcome.receiver_error)
        self.assertTrue(os.path.lexists(self.basis / MARKER) or snapshot(self.basis) != snapshot(self.source))
        settle(self)

    def test_read_ahead_needs_hash_ahead(self):
        with self.assertRaisesRegex(InvalidInput, 'needs --hash-ahead'):
            sender_module.check_ahead(4, 0)
        sender_module.check_ahead(4, 1 << 20)
        with self.assertRaisesRegex(InvalidInput, 'hash-ahead must be a whole number of bytes'):
            sender_module.check_ahead(0, -1)
        with self.assertRaisesRegex(InvalidInput, 'read-ahead must be a whole number of threads'):
            sender_module.check_ahead(-1, 1 << 20)

    def test_the_command_line(self):
        self.assertEqual([cli._byte_size(text) for text in ('0', '512', '64K', '256m', '32G', '1T')],
                         [0, 512, 64 << 10, 256 << 20, 32 << 30, 1 << 40])
        for text in ('', 'G', '1.5G', '3X', '-1G'):
            with self.subTest(text=text), self.assertRaises(Exception):
                cli._byte_size(text)
        parser = cli.build_parser()
        args = parser.parse_args(['send', '--source', 'S', '--connect', 'h:1', '--hash-ahead', '32G'])
        self.assertEqual(cli._sender_kwargs(args, None)['hash_ahead'], 32 << 30)
        self.assertEqual(cli._read_ahead(args), sender_module.DEFAULT_READ_AHEAD)
        self.assertEqual(sender_module.DEFAULT_READ_AHEAD, 8)  # as before the fast path was archived (EXP-91)
        args = parser.parse_args(['send', '--source', 'S', '--connect', 'h:1'])
        self.assertEqual((cli._sender_kwargs(args, None)['hash_ahead'], cli._read_ahead(args)), (0, 0))


class ReadAheadCheckTests(unittest.TestCase):
    """A check given to the read-ahead runs on the thread that read each run, and comes back with it, in order."""

    def test_the_check_runs_on_the_reading_threads(self):
        import threading
        from pgdelta.sender import _ReadAhead

        class Handle:
            def read(self, offset, length):
                return bytes([offset // PAGE % 251]) * length

            def close(self):
                pass

        class Reader:
            def open(self, entry):
                return Handle()

        class Entry:
            path = 'base/5/16384'

        seen = []

        def checker(path, handle, first, data):
            seen.append(threading.current_thread().name)
            return data, (first, path)

        runs = [(0, Entry(), first, 2, 2 * PAGE) for first in range(0, 40, 2)]
        ahead = _ReadAhead(Reader(), runs[:5], 3, 4 * PAGE, PAGE, checker=checker)
        ahead.add(runs[5:])
        try:
            for first in range(0, 40, 2):
                data, check = ahead.next(0, first)
                self.assertEqual((data[:1], check), (bytes([first % 251]), (first, 'base/5/16384')))
        finally:
            ahead.close()
        self.assertEqual(len(seen), 20)
        self.assertTrue(all(name.startswith('pgdelta-read') for name in seen), seen)


class StallWatchTests(unittest.TestCase):
    def test_the_planners_wait_counts_while_the_sending_thread_waits_for_it(self):
        channel = types.SimpleNamespace(sending_since=None)
        inbox = sender_module.Inbox(channel)
        watch = sender_module.StallWatch(channel, inbox, 30)
        inbox.quiet_since, inbox.quiet_for = 100.0, 'basis digests of base/1/f'
        self.assertIsNone(watch.stalled(200.0))  # the sending thread is busy (sending, hashing): no stall
        inbox.taking_since = 105.0
        self.assertIsNone(watch.stalled(120.0))
        self.assertEqual(watch.stalled(140.0), 'waiting for basis digests of base/1/f')
        inbox.last_message = 130.0  # the receiver is alive
        self.assertIsNone(watch.stalled(140.0))


class LiveTests(StubServerTestCase):
    """A running server read in backup mode (the VMs' case), with both changes."""

    def test_in_place_with_both_changes(self):
        basis = self.root / 'B'
        shutil.copytree(self.datadir, basis)
        write_tree(basis, {'backup_label': b'START WAL LOCATION: an older run\n',
                           'base/5/16384': os.urandom(PAGE)})
        os.unlink(basis / 'postmaster.pid')
        with self.env():
            outcome = transfer(self.datadir, basis, None, source_kind='live', pg_controldata=self.stub,
                               pg_conn='host=stub user=u password=pw', psql=self.psql, hash_ahead=2 * PAGE,
                               read_ahead=2, receiver_options={'in_place': True})
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertIsNone(outcome.receiver_error, repr(outcome.receiver_error))
        self.assertEqual((basis / 'base/5/16384').read_bytes()[:64], bytes.fromhex('aa' * 64))
        self.assertEqual((basis / 'base/5/77777').read_bytes(), bytes.fromhex('bb' * PAGE))
        self.assertFalse(os.path.lexists(basis / MARKER))
        self.assertEqual(outcome.sender['hash_ahead']['bytes'], 2 * PAGE)
        settle(self)


if __name__ == '__main__':
    unittest.main()
