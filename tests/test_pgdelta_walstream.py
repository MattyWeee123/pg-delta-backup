"""pgdelta.walstream: pg_receivewal streaming a live source's WAL beside the copy, then moved into its pg_wal.

A stand-in pg_receivewal (a Python script) writes its first .partial segment and waits for SIGINT; the tests
write the segments it would have received.
"""

import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest

from pgdelta import live, walstream
from pgdelta.errors import InvalidInput, TransferError
from pgdelta_support import PAGE, snapshot, transfer, write_tree

MIB = 1 << 20
SEGMENT = MIB  # the smallest segment size, to keep the files small


def fake_receivewal(path, first='000000010000000000000003', exit_code=None):
    """A stand-in pg_receivewal: writes `first`.partial into --directory, then waits for SIGINT (or exits)."""
    path.write_text(textwrap.dedent(f'''\
        #!{sys.executable}
        import os, signal, sys, time
        directory = sys.argv[sys.argv.index('--directory') + 1]
        if {exit_code!r} is not None:
            print('pg_receivewal: error: could not connect to server', flush=True)
            sys.exit({exit_code!r})
        with open(os.path.join(directory, '{first}.partial'), 'wb') as stream:
            stream.truncate({SEGMENT})
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
        while True:
            time.sleep(0.05)
    '''))
    path.chmod(0o755)
    return str(path)


class WalStreamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pg_wal = self.root / 'B' / 'pg_wal'
        self.pg_wal.mkdir(parents=True)

    def stream(self, **fake):
        stream = walstream.WalStream('host=stub user=u', walstream.stream_directory(self.root / 'B'),
                                     fake_receivewal(self.root / 'pg_receivewal', **fake))
        self.addCleanup(stream.close)
        return stream

    def received(self, stream, *segments):
        for segno in segments:
            (stream.directory / live.wal_file_name(1, segno, SEGMENT)).write_bytes(bytes([segno]) * SEGMENT)

    def test_the_backups_segments_are_moved_into_pg_wal(self):
        stream = self.stream()
        stream.start()
        self.assertEqual(stream.first, '000000010000000000000003')
        self.assertEqual(stream.directory.parent, self.root)  # beside the copy, never inside it
        self.received(stream, 3, 4, 5)
        (self.pg_wal / '000000010000000000000004').write_bytes(b'an old, recycled segment of B')
        names = stream.finish(1, 3 * SEGMENT + 40, 5 * SEGMENT + 100, SEGMENT, self.pg_wal)
        self.assertEqual(names, [live.wal_file_name(1, segno, SEGMENT) for segno in (3, 4, 5)])
        for segno in (3, 4, 5):
            self.assertEqual((self.pg_wal / live.wal_file_name(1, segno, SEGMENT)).read_bytes(),
                             bytes([segno]) * SEGMENT)
        self.assertIsNotNone(stream.process.returncode)  # stopped
        self.assertEqual(stream.summary(SEGMENT)['bytes'], 3 * SEGMENT)
        stream.close()
        self.assertFalse(stream.directory.exists())
        self.assertFalse(stream.log_path.exists())  # only a failed stream's log is kept

    def test_a_stop_lsn_on_a_segment_boundary_needs_no_further_segment(self):
        stream = self.stream()
        stream.start()
        self.received(stream, 3, 4)
        self.assertEqual(len(stream.finish(1, 3 * SEGMENT + 40, 5 * SEGMENT, SEGMENT, self.pg_wal)), 2)

    def test_a_stream_that_began_after_the_backup_is_refused(self):
        stream = self.stream(first='000000010000000000000004')
        stream.start()
        self.received(stream, 4, 5)
        with self.assertRaisesRegex(TransferError, 'stream began at segment 000000010000000000000004'):
            stream.finish(1, 3 * SEGMENT + 40, 5 * SEGMENT + 100, SEGMENT, self.pg_wal)

    def test_a_missing_segment_is_refused(self):
        stream = self.stream()
        stream.start()
        self.received(stream, 3, 5)
        with self.assertRaisesRegex(TransferError, '000000010000000000000004 is missing'):
            stream.finish(1, 3 * SEGMENT + 40, 5 * SEGMENT + 100, SEGMENT, self.pg_wal)

    def test_pg_receivewal_that_fails_to_start_says_why(self):
        stream = self.stream(exit_code=1)
        with self.assertRaisesRegex(TransferError, 'exited with status 1 before it began streaming.*could not connect'):
            stream.start()

    def test_waiting_for_the_last_segment_times_out(self):
        stream = self.stream()
        stream.start()
        self.received(stream, 3)
        with self.assertRaisesRegex(TransferError, 'had not received 000000010000000000000004'):
            stream.finish(1, 3 * SEGMENT + 40, 4 * SEGMENT + 100, SEGMENT, self.pg_wal, timeout=0.2)

    def test_a_missing_binary_is_invalid_input(self):
        stream = walstream.WalStream('host=stub', walstream.stream_directory(self.root / 'B'),
                                     str(self.root / 'no-such-pg_receivewal'))
        self.addCleanup(stream.close)
        with self.assertRaises(InvalidInput):
            stream.start()

    def test_the_default_binary_sits_beside_pg_controldata(self):
        bindir = self.root / 'bin'
        bindir.mkdir()
        (bindir / 'pg_receivewal').write_text('')
        self.assertEqual(walstream.default_binary(str(bindir / 'pg_controldata')), str(bindir / 'pg_receivewal'))
        self.assertEqual(walstream.default_binary('pg_controldata'), 'pg_receivewal')
        self.assertEqual(walstream.default_binary(None), 'pg_receivewal')


class StoppedSourceTests(unittest.TestCase):
    def test_a_stream_given_for_a_stopped_source_is_closed_unused(self):
        class Stream:
            closed = False

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_tree(root / 'S', {'base/1/rel': b'a' * (2 * PAGE)})
            write_tree(root / 'B', {'base/1/rel': b'b' * (2 * PAGE)})
            stream = Stream()
            outcome = transfer(root / 'S', root / 'B', root / 'O', receiver_options={'wal_stream': stream})
            self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
            self.assertTrue(stream.closed)
            self.assertNotIn('wal_stream', outcome.receiver)
            self.assertEqual(snapshot(root / 'O'), snapshot(root / 'S'))


if __name__ == '__main__':
    unittest.main()
