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

from pgdelta import native, sender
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


if __name__ == '__main__':
    unittest.main()
