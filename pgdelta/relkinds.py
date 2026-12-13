"""Which of a live source's files are heap tables or btree indexes, for the masked comparison (--page-mask).

Build step 2 of docs/research/2026-12-07-masked-page-comparison.md (owner's yes, December 7, 2026). The sender reads
each database's catalog once, after pg_backup_start has returned, in a psql process of its own (the backup session
is left alone): pg_class joined with pg_am, each relation's file through pg_relation_filenode, so a mapped catalog
gets its current file. Counted:
  - heap: a permanent table, TOAST table or materialized view (relkind r, t, m) of the heap access method;
  - btree: a permanent index (relkind i) of the btree access method.
Only the main fork is masked: base/<database oid>/<filenode> and its .N segments, or global/<filenode> for a shared
catalog. Every other file is compared byte for byte, as without a mask: the free space map and visibility map, init
forks, a relation of another access method, one created after the read, and every file of a database that can't be
read (template0, or one this role may not connect to).

Why a later change can't make a wrong kind matter: a relation keeps its file's kind for as long as that file is its
own (a rewrite to another access method gets a new filenode). A filenode whose relation is dropped after the read
and whose number is reused holds only pages written after the backup started, which WAL replay restores whatever
the copy holds; and pgdelta.pagemask's checks leave as it is any page whose layout isn't that of its kind.
"""
from __future__ import annotations

import json
import re
import subprocess
import time

from pgdelta.errors import InvalidInput, TransferError
from pgdelta.pagemask import BTREE, HEAP, NONE

GLOBAL_TABLESPACE = 1664  # pg_global; 0 is the database's default tablespace, pg_default under base/
TIMEOUT = 120.0  # seconds for one psql process
_MAIN_FORK = re.compile(r'(base/[0-9]+|global)/([0-9]+)(?:\.([0-9]+))?')

DATABASES_SQL = ("SELECT json_agg(json_build_array(oid::bigint, datname) ORDER BY oid) FROM pg_database "
                 "WHERE datallowconn AND has_database_privilege(oid, 'CONNECT')")
RELATIONS_SQL = (
    "SELECT json_build_object('database', (SELECT oid::bigint FROM pg_database WHERE datname = current_database()), "
    "'relations', COALESCE(json_agg(json_build_array(r.spc, r.filenode, r.kind)), '[]'::json)) "
    "FROM (SELECT c.reltablespace::bigint AS spc, pg_relation_filenode(c.oid)::bigint AS filenode, "
    f"CASE WHEN a.amname = 'heap' THEN {HEAP} ELSE {BTREE} END AS kind "
    "FROM pg_class c JOIN pg_am a ON a.oid = c.relam "
    "WHERE c.relpersistence = 'p' AND ((a.amname = 'heap' AND c.relkind IN ('r', 't', 'm')) "
    "OR (a.amname = 'btree' AND c.relkind = 'i'))) r WHERE r.filenode IS NOT NULL")


class RelationKinds:
    """The kinds read: `files` maps a main fork's path (no segment suffix) to HEAP or BTREE."""

    def __init__(self, files=None, databases=None, skipped=None, seconds=0.0):
        self.files = dict(files or {})
        self.databases = list(databases or [])  # [{'oid', 'name', 'heap', 'btree'}]
        self.skipped = list(skipped or [])  # [{'oid', 'name', 'error'}]
        self.seconds = seconds

    def kind_of(self, path):
        """HEAP or BTREE for a listed file that is a known relation's main fork (any segment), else NONE."""
        match = _MAIN_FORK.fullmatch(path)
        if match is None:
            return NONE
        return self.files.get(f'{match.group(1)}/{match.group(2)}', NONE)

    def summary(self):
        return {'databases': self.databases, 'skipped': self.skipped, 'relation_files': len(self.files),
                'seconds': round(self.seconds, 4)}


def segment(path):
    """The segment number of a relation main fork's file (its .N suffix, 0 without one), or None for another file."""
    match = _MAIN_FORK.fullmatch(path)
    if match is None:
        return None
    return int(match.group(3) or 0)


def quote_connect_argument(name):
    """`name` as one single-quoted argument of psql's \\connect: a quote doubled, a backslash escaped."""
    if any(ord(char) < 32 for char in name):
        raise ValueError('a database name with a control character')
    return "'" + name.replace('\\', '\\\\').replace("'", "''") + "'"


def _psql(psql, conninfo, script, timeout):
    command = [str(psql), '-X', '-q', '-A', '-t', '-v', 'ON_ERROR_STOP=1', '-d', str(conninfo)]
    try:
        result = subprocess.run(command, input=script, capture_output=True, text=True, timeout=timeout,
                                errors='surrogateescape')
    except OSError as exc:
        raise InvalidInput(f'cannot run psql ({psql}): {exc.strerror}') from exc
    except subprocess.TimeoutExpired:
        raise TransferError(f'psql did not answer within {timeout:g} s') from None
    if result.returncode:
        detail = ' '.join(result.stderr.split())[-500:] or f'psql exited with status {result.returncode}'
        raise TransferError(detail)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise TransferError(f'expected one line from psql, got {len(lines)}')
    try:
        return json.loads(lines[0])
    except ValueError as exc:
        raise TransferError(f'psql printed something other than JSON: {lines[0][:200]!r}') from exc


def read(conninfo, psql='psql', timeout=TIMEOUT):
    """The relation kinds of every database this role can connect to (see the module's description).

    A failure to list the databases fails (the run asked for a mask); a database that then can't be read is
    skipped and named in `skipped`, and its files are compared byte for byte."""
    started = time.perf_counter()
    try:
        listed = _psql(psql, conninfo, DATABASES_SQL + ';\n', timeout) or []
    except TransferError as exc:
        raise TransferError(f'--page-mask: cannot list the source\'s databases: {exc}') from None
    files, databases, skipped = {}, [], []
    for oid, name in listed:
        try:
            script = f'\\connect {quote_connect_argument(name)}\n{RELATIONS_SQL};\n'
            answer = _psql(psql, conninfo, script, timeout)
            if not isinstance(answer, dict) or answer.get('database') != oid:
                raise TransferError(f'the answer is not database {oid}\'s')
        except (TransferError, ValueError) as exc:
            skipped.append({'oid': oid, 'name': name, 'error': str(exc)})
            continue
        counts = {HEAP: 0, BTREE: 0}
        for spc, filenode, kind in answer['relations']:
            if kind not in counts:
                continue
            if spc == 0:
                files[f'base/{oid}/{filenode}'] = kind
            elif spc == GLOBAL_TABLESPACE:
                files[f'global/{filenode}'] = kind
            else:
                continue  # another tablespace: not under base/ (pgdelta refuses tablespaces)
            counts[kind] += 1
        databases.append({'oid': oid, 'name': name, 'heap': counts[HEAP], 'btree': counts[BTREE]})
    return RelationKinds(files, databases, skipped, time.perf_counter() - started)
