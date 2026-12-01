"""backup_manifest, as pg_basebackup writes it with --manifest-checksums=NONE (owner decision, December 1, 2026).

The copy then carries PostgreSQL's own manifest: every file, its size and modification time, and the WAL range
the backup needs, so that pg_verifybackup can check afterwards that the copy is complete and its WAL is there
and readable. There are no per-file checksums: computing them would mean a pass over every page of the copy,
the global work pgdelta exists to avoid (pg_basebackup itself offers NONE).

The format is PostgreSQL's (src/backend/backup/backup_manifest.c): version 1 for servers before 17, version 2
with the system identifier from 17 on. The last line holds the SHA-256 of everything before it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json

NAME = 'backup_manifest'


def _escape(text):
    """JSON string contents as PostgreSQL's escape_json writes them (json.dumps agrees for these paths)."""
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _mtime(seconds):
    return datetime.fromtimestamp(int(seconds), timezone.utc).strftime('%Y-%m-%d %H:%M:%S GMT')


def build(server_version, system_identifier, files, timeline, start_lsn, stop_lsn):
    """The manifest's bytes. `files`: [(path, size, mtime seconds)] of every file in the copy outside pg_wal
    (backup_label among them), in any order; `start_lsn`/`stop_lsn` as PostgreSQL prints them (X/Y)."""
    version = 2 if server_version >= 170000 else 1
    lines = [f'{{ "PostgreSQL-Backup-Manifest-Version": {version},\n']
    if version >= 2:
        lines.append(f'"System-Identifier": {int(system_identifier)},\n')
    lines.append('"Files": [\n')
    entries = [f'{{ "Path": "{_escape(path)}", "Size": {int(size)}, "Last-Modified": "{_mtime(mtime)}" }}'
               for path, size, mtime in sorted(files)]
    lines.append(',\n'.join(entries) + ('\n' if entries else ''))
    lines.append('],\n')
    lines.append('"WAL-Ranges": [\n')
    lines.append(f'{{ "Timeline": {int(timeline)}, "Start-LSN": "{start_lsn}", "End-LSN": "{stop_lsn}" }}\n')
    lines.append('],\n')
    body = ''.join(lines).encode('utf-8')
    return body + f'"Manifest-Checksum": "{hashlib.sha256(body).hexdigest()}"}}\n'.encode('ascii')
