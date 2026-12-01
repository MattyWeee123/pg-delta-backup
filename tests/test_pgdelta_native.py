"""pgdelta.native: the C core gives the very digests the Python code gives, and checks pages as PostgreSQL does.

Built here with the platform's C compiler; skipped where there is none or no libcrypto to link.
"""

import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

import socket
import threading

from pgdelta import native, protocol, sender
from pgdelta.hashing import KEY_SIZE, Hasher

PAGE = native.BLCKSZ


def _library():
    try:
        native.build()
    except (RuntimeError, OSError) as exc:
        raise unittest.SkipTest(f'cannot build the native core here: {str(exc)[:200]}')
    library = native.load()
    if library is None:
        raise unittest.SkipTest('the native core was built but does not load')
    return library


def page(lsn=0x100, upper=0x2000, fill=b'x'):
    """An 8 KiB heap-like page: pd_lsn, a zero checksum, pd_upper as given, then filler."""
    header = struct.pack('<IIHHHH', lsn >> 32, lsn & 0xFFFFFFFF, 0, 0, 24, upper)
    return header + fill * ((PAGE - len(header)) // len(fill)) + bytes((PAGE - len(header)) % len(fill))


def with_checksum(library, data, blkno):
    checksum = library.pgd_page_checksum(data, blkno)
    return data[:8] + struct.pack('<H', checksum) + data[10:]


class LeafTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.library = _library()

    def test_leaves_equal_the_python_digests_for_every_buffer_kind(self):
        hasher = Hasher(os.urandom(KEY_SIZE), 'sha256')
        self.assertIsNotNone(hasher._native)
        for size in (0, 1, PAGE - 1, PAGE, PAGE + 1, 128 * PAGE, 128 * PAGE + 77):
            data = os.urandom(size)
            expected = b''.join(hasher.leaf(data[start:start + PAGE]) for start in range(0, size, PAGE))
            for buffer in (data, bytearray(data), memoryview(bytearray(data)), memoryview(data)):
                with self.subTest(size=size, kind=type(buffer).__name__):
                    self.assertEqual(hasher.leaves(buffer, PAGE), expected)

    def test_without_the_native_core_the_digests_are_the_same(self):
        key, data = os.urandom(KEY_SIZE), os.urandom(5 * PAGE + 3)
        with_native = Hasher(key, 'sha256').leaves(data, PAGE)
        python = Hasher(key, 'sha256')
        python._native = None
        self.assertEqual(python.leaves(data, PAGE), with_native)

    def test_other_algorithms_keep_the_python_path(self):
        for algorithm in ('blake2b',):
            hasher = Hasher(os.urandom(KEY_SIZE), algorithm)
            data = os.urandom(3 * PAGE)
            self.assertIsNone(hasher._native)
            self.assertEqual(hasher.leaves(data, PAGE), b''.join(hasher.leaf(data[s:s + PAGE])
                                                                  for s in range(0, len(data), PAGE)))


class ChecksumTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.library = _library()

    def test_pg_basebackups_rules(self):
        lib = self.library
        good = with_checksum(lib, page(), 7)
        bad = good[:100] + bytes([good[100] ^ 1]) + good[101:]
        new = page(upper=0)  # never initialised: skipped
        recent = page(lsn=0x5000)  # written after the backup started: skipped
        run = good + bad + new + recent + with_checksum(lib, page(fill=b'y'), 11)
        failures, failed, skipped = native.checksum_pages(lib, run, 7, 0x5000)
        self.assertEqual((failures, failed, skipped), (1, [1], 2))
        # The block number is mixed in: the same pages as blocks 8 on all fail but the skipped ones.
        self.assertEqual(native.checksum_pages(lib, run, 8, 0x5000)[0], 3)
        with self.assertRaises(ValueError):
            native.checksum_pages(lib, good[:-1], 7, 0x5000)

    @unittest.skipUnless(shutil.which('initdb') and shutil.which('pg_ctl'), 'needs PostgreSQL binaries on PATH')
    def test_postgresqls_own_checksums_match(self):
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp) / 'pg'
            env = dict(os.environ, LC_ALL='C')
            subprocess.run(['initdb', '-D', str(data_dir), '-U', 'postgres', '-A', 'trust', '--data-checksums'],
                           check=True, capture_output=True, env=env)
            checked = 0
            for path in sorted((data_dir / 'base').rglob('*')):
                if not path.is_file() or sender._checksum_segment(f'base/{path.relative_to(data_dir / "base")}') is None:
                    continue
                data = path.read_bytes()
                if not data or len(data) % PAGE:
                    continue
                failures, failed, skipped = native.checksum_pages(self.library, data, 0, 1 << 62)
                self.assertEqual(failures, 0, f'{path.name}: pages {failed}')
                checked += len(data) // PAGE - skipped
            self.assertGreater(checked, 100)

    def test_which_files_have_checksums(self):
        cases = {'base/5/16384': 0, 'base/5/16384.3': 3, 'base/5/16384_fsm': 0, 'global/1262': 0,
                 'base/5/PG_VERSION': None, 'base/5/pg_filenode.map': None, 'global/pg_control': None,
                 'base/5/pg_internal.init': None, 'pg_xact/0000': None, 'pg_wal/000000010000000000000001': None}
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(sender._checksum_segment(path), expected)


def expected_frames(data, index, runs):
    """What the Python path writes for these runs of `data`: PAGE_DATA frames, zeros past its end."""
    out = b''
    for first, length in runs:
        chunk = data[first * PAGE:first * PAGE + length]
        chunk += bytes(length - len(chunk))
        out += protocol.HEADER.pack(protocol.PAGE_HEAD_SIZE + length, protocol.PAGE_DATA)
        out += protocol.page_data_head(index, first) + chunk
    return out


class SendLoopTests(unittest.TestCase):
    """pgdelta.native.send_runs: the native send loop's frames are those of the Python path, byte for byte."""

    @classmethod
    def setUpClass(cls):
        cls.library = _library()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def send(self, file_fd, runs, index=7, receive=True, out=None, **options):
        left, right = socket.socketpair() if out is None else out
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        got, result = bytearray(), {}

        def run():
            result.update(native.send_runs(self.library, file_fd, left.fileno(), index, PAGE, runs, **options))
            try:
                left.shutdown(socket.SHUT_WR)
            except OSError:  # the peer already closed (test_a_closed_stream_is_a_write_error)
                pass
        thread = threading.Thread(target=run)
        if not receive:
            right.close()
        thread.start()
        while receive:
            chunk = right.recv(1 << 20)
            if not chunk:
                break
            got += chunk
        thread.join(30)
        return bytes(got), result

    def file(self, data):
        path = self.root / 'rel'
        path.write_bytes(data)
        fd = os.open(path, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        return fd

    def test_frames_equal_the_python_paths(self):
        data = os.urandom(300 * PAGE + 100)  # a short last page
        runs = [(0, 128 * PAGE), (130, 3 * PAGE), (200, 100 * PAGE + 100), (301, 2 * PAGE)]  # the last past the end
        for threads, window in ((1, 2 * 128 * PAGE), (4, 8 * 128 * PAGE), (8, 64 << 20)):
            with self.subTest(threads=threads, window=window):
                got, result = self.send(self.file(data), runs, threads=threads, window=window)
                self.assertEqual(result['err'], 0)
                self.assertEqual(got, expected_frames(data, 7, runs))
                self.assertEqual((result['frames'], result['bytes']), (len(runs), len(got)))

    def test_a_vanished_file_sends_zeros(self):
        got, result = self.send(None, [(0, 2 * PAGE), (5, PAGE)])
        self.assertEqual(got, expected_frames(b'', 7, [(0, 2 * PAGE), (5, PAGE)]))

    def test_page_checksums_with_pg_basebackups_rules(self):
        lib = self.library
        pages = [with_checksum(lib, page(fill=bytes([i + 1])), 1000 + i) for i in range(6)]
        pages[2] = pages[2][:500] + bytes([pages[2][500] ^ 1]) + pages[2][501:]  # fails, and again when re-read
        pages[4] = page(upper=0)  # new: skipped
        pages[5] = page(lsn=0x9000)  # changed after the backup started: skipped
        data = b''.join(pages)
        got, result = self.send(self.file(data), [(0, 6 * PAGE)], check=True, checksum_base=1000, skip_lsn=0x9000)
        self.assertEqual(got, expected_frames(data, 7, [(0, 6 * PAGE)]))  # sent as read, failing page and all
        self.assertEqual((result['pages_checked'], result['pages_skipped'], result['failures'],
                          result['failed_blocks']), (4, 2, 1, [1002]))

    def test_a_closed_stream_is_a_write_error(self):
        _, result = self.send(self.file(os.urandom(200 * PAGE)), [(0, 128 * PAGE), (128, 64 * PAGE)], receive=False)
        self.assertEqual(result['err_stage'], 2)
        self.assertIn(result['err'], (32, 54, 57))  # EPIPE, ECONNRESET, ENOTCONN

    def test_an_unreadable_file_is_a_read_error(self):
        fd = os.open(self.root, os.O_RDONLY)  # a directory: pread fails (EISDIR)
        self.addCleanup(os.close, fd)
        _, result = self.send(fd, [(0, PAGE)])
        self.assertEqual((result['err_stage'], result['err_run'], result['frames']), (1, 0, 0))

    def test_a_non_blocking_stream_with_a_small_buffer_gets_every_byte(self):
        left, right = socket.socketpair()
        left.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        left.setblocking(False)
        data = os.urandom(256 * PAGE)
        runs = [(0, 128 * PAGE), (128, 128 * PAGE)]
        got, result = self.send(self.file(data), runs, out=(left, right))
        self.assertEqual((result['err'], got), (0, expected_frames(data, 7, runs)))

    def test_the_channel_counts_the_frames_and_refuses_an_overridden_send(self):
        left, right = socket.socketpair()
        self.addCleanup(right.close)
        channel = protocol.Channel(left.makefile('rb'), left.makefile('wb'), sock=left)
        self.addCleanup(channel.close)
        self.assertEqual(channel.raw_fd(), left.fileno())
        channel.send_raw(lambda fd: (3, 300, None), protocol.PAGE_DATA, 'PAGE_DATA')
        self.assertEqual((channel.sent.frames[protocol.PAGE_DATA], channel.sent.bytes[protocol.PAGE_DATA]), (3, 300))
        with self.assertRaises(protocol.ChannelClosed):
            channel.send_raw(lambda fd: (1, 100, 'Broken pipe'), protocol.PAGE_DATA, 'PAGE_DATA')
        with self.assertRaises(protocol.ChannelClosed):  # broken from then on
            channel.send(protocol.FILE_DONE, protocol.encode_file_done(0, 0))

        class Watching(protocol.Channel):
            def send(self, code, *parts):
                super().send(code, *parts)
        self.assertIsNone(Watching(left.makefile('rb'), left.makefile('wb')).raw_fd())


if __name__ == '__main__':
    unittest.main()
