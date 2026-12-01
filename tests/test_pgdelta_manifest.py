"""pgdelta.manifest: PostgreSQL's backup_manifest format, accepted by pg_verifybackup itself."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from pgdelta import manifest

FILES = [('base/5/16384', 3 * 8192, 1_700_000_000), ('backup_label', 227, 1_700_000_100), ('global/1262', 8192, 0)]


class FormatTests(unittest.TestCase):
    def test_version_2_from_postgresql_17_with_the_system_identifier(self):
        data = manifest.build(170004, '7400000000000000001', FILES, 1, '0/2000028', '0/2000138')
        parsed = json.loads(data)
        self.assertEqual(parsed['PostgreSQL-Backup-Manifest-Version'], 2)
        self.assertEqual(parsed['System-Identifier'], 7400000000000000001)
        self.assertEqual([f['Path'] for f in parsed['Files']], ['backup_label', 'base/5/16384', 'global/1262'])
        self.assertEqual(parsed['Files'][1], {'Path': 'base/5/16384', 'Size': 3 * 8192,
                                              'Last-Modified': '2023-11-14 22:13:20 GMT'})
        self.assertEqual(parsed['WAL-Ranges'], [{'Timeline': 1, 'Start-LSN': '0/2000028', 'End-LSN': '0/2000138'}])
        body, last = data[:data.rindex(b'\n', 0, len(data) - 1) + 1], data[data.rindex(b'\n', 0, len(data) - 1) + 1:]
        self.assertEqual(last, f'"Manifest-Checksum": "{hashlib.sha256(body).hexdigest()}"}}\n'.encode())

    def test_version_1_before_postgresql_17(self):
        parsed = json.loads(manifest.build(160002, '1', FILES, 2, '0/3000000', '0/4000000'))
        self.assertEqual(parsed['PostgreSQL-Backup-Manifest-Version'], 1)
        self.assertNotIn('System-Identifier', parsed)


@unittest.skipUnless(all(shutil.which(tool) for tool in ('initdb', 'pg_ctl', 'pg_basebackup', 'pg_verifybackup')),
                     'needs PostgreSQL binaries on PATH')
class VerifyBackupTests(unittest.TestCase):
    """A pg_basebackup copy whose manifest is replaced by ours passes pg_verifybackup; a missing file fails it."""

    def test_pg_verifybackup_accepts_our_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = Path(temp), dict(os.environ, LC_ALL='C')
            data_dir, copy, port = root / 'pg', root / 'copy', '55611'
            subprocess.run(['initdb', '-D', str(data_dir), '-U', 'postgres', '-A', 'trust'], check=True,
                           capture_output=True, env=env)
            with open(data_dir / 'postgresql.conf', 'a') as conf:
                conf.write(f"port={port}\nlisten_addresses='127.0.0.1'\nunix_socket_directories=''\n")
            subprocess.run(['pg_ctl', '-D', str(data_dir), '-l', str(root / 'log'), '-w', 'start'], check=True,
                           capture_output=True, env=env)
            try:
                subprocess.run(['pg_basebackup', '-h', '127.0.0.1', '-p', port, '-U', 'postgres', '-D', str(copy),
                                '-X', 'stream', '--manifest-checksums=NONE', '-c', 'fast'], check=True,
                               capture_output=True, env=env)
                version = int(subprocess.run(['psql', '-h', '127.0.0.1', '-p', port, '-U', 'postgres', '-qAt',
                                              '-c', 'show server_version_num', 'postgres'], check=True,
                                             capture_output=True, text=True, env=env).stdout)
            finally:
                subprocess.run(['pg_ctl', '-D', str(data_dir), '-m', 'fast', '-w', 'stop'], capture_output=True,
                               env=env)
            theirs = json.loads((copy / 'backup_manifest').read_text())
            files = [(path.relative_to(copy).as_posix(), path.stat().st_size, path.stat().st_mtime)
                     for path in copy.rglob('*') if path.is_file()
                     and path.relative_to(copy).parts[0] != 'pg_wal' and path.name != 'backup_manifest']
            wal = theirs['WAL-Ranges'][0]
            ours = manifest.build(version, theirs.get('System-Identifier', 0), files, wal['Timeline'],
                                  wal['Start-LSN'], wal['End-LSN'])
            (copy / 'backup_manifest').write_bytes(ours)
            result = subprocess.run(['pg_verifybackup', str(copy)], capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            # Negative control: a file whose size no longer matches the manifest. (Deleting PG_VERSION instead
            # makes PostgreSQL 18's pg_verifybackup take the copy for a tar backup and report that, not the file.)
            with open(copy / 'PG_VERSION', 'ab') as handle:
                handle.write(b'x')
            result = subprocess.run(['pg_verifybackup', str(copy)], capture_output=True, text=True, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('PG_VERSION', result.stderr)


if __name__ == '__main__':
    unittest.main()
