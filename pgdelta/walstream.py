"""A live source's WAL streamed by PostgreSQL's own pg_receivewal (owner decision, December 1, 2026).

pgdelta used to send the WAL a backup needs itself, after pg_backup_stop: on a busy source that was as long
again as the copy (the 500 GB HammerDB run of November 30: 491 GB of WAL, 1,508 s after the data files). Like
pg_basebackup -X stream, the WAL now streams while the data files are sent:

- The receiver starts pg_receivewal against the source, into a directory of its own beside the copy, and
  waits until it streams before it listens. The sender can only connect, and so call pg_backup_start, after
  that, so the stream holds every segment from the backup's start on.
- pg_receivewal streams without a slot: it cannot use the sender's temporary slot, which belongs to the
  sender's psql session. That slot keeps every segment from just before pg_backup_start until the sender drops
  it, which, when the WAL is streamed, it does only after the receiver's COMPLETE, so nothing the stream still
  needs is removed or recycled.
- pg_backup_stop switches to a new segment, so the segment holding the stop LSN is soon complete and
  pg_receivewal gives it its final name. The receiver waits for that name, stops pg_receivewal, checks that
  every segment from the backup's start through its stop is there, whole, and moves them into the copy's
  pg_wal.

As with pg_basebackup, nothing re-hashes the WAL: each record's CRC is checked when the copy replays it, and
recovery refuses to finish before the backup's end.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time

from pgdelta import live
from pgdelta.errors import InvalidInput, TransferError

PARTIAL = '.partial'
_SEGMENT = re.compile(r'[0-9A-F]{24}')
START_TIMEOUT = 30.0  # seconds pg_receivewal may take to begin streaming
WAIT_TIMEOUT = 600.0  # seconds the receiver waits, at COMPLETE, for the backup's last segment
STOP_TIMEOUT = 30.0
POLL_SECONDS = 0.02


def default_binary(pg_controldata=None):
    """pg_receivewal beside the given pg_controldata binary, if it names a directory; else from PATH."""
    if pg_controldata and os.sep in str(pg_controldata):
        candidate = Path(pg_controldata).parent / 'pg_receivewal'
        if candidate.exists():
            return str(candidate)
    return 'pg_receivewal'


def stream_directory(target):
    """Where the stream is written: beside the copy (B in place, else O), on its file system, never inside it."""
    target = Path(target).absolute()
    return target.with_name(f'.{target.name}.pgdelta-wal-{os.getpid()}')


class WalStream:
    def __init__(self, conninfo, directory, binary='pg_receivewal'):
        if not conninfo:
            raise InvalidInput('--wal-conn needs a connection string to the source server')
        self.conninfo, self.directory, self.binary = conninfo, Path(directory), binary
        self.log_path = self.directory.with_name(self.directory.name + '.log')
        self.process = None
        self.start_seconds = self.wait_seconds = None
        self.first = None  # the first segment the stream holds
        self.moved = []  # [name] moved into the copy's pg_wal
        self.finished = False  # the backup's WAL is in the copy: the log need not be kept

    def start(self, timeout=START_TIMEOUT):
        """Run pg_receivewal and return once it streams (its first .partial segment exists)."""
        started = time.perf_counter()
        os.mkdir(self.directory, 0o700)
        with open(self.log_path, 'wb') as log:
            try:
                self.process = subprocess.Popen(
                    [self.binary, '--dbname', self.conninfo, '--directory', str(self.directory), '--no-loop',
                     '--verbose'], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            except OSError as exc:
                raise InvalidInput(f'cannot run {self.binary}: {exc.strerror}') from exc
        deadline = time.monotonic() + timeout
        while not self._names(partial=True):
            self._check_running('before it began streaming')
            if time.monotonic() > deadline:
                raise TransferError(f'pg_receivewal did not begin streaming within {timeout:.0f} s; see {self.log_path}')
            time.sleep(POLL_SECONDS)
        self.first = min(self._names(partial=True) | self._names())
        self.start_seconds = round(time.perf_counter() - started, 4)

    def finish(self, timeline, start_lsn, stop_lsn, segment_size, pg_wal, timeout=WAIT_TIMEOUT):
        """Wait for the backup's last segment, stop pg_receivewal and move the backup's segments into `pg_wal`.

        Returns [name] of the segments moved, in order.
        """
        started = time.perf_counter()
        needed = [name for _, name in live.wal_segments(timeline, start_lsn, stop_lsn, segment_size)]
        if self.first is None or self.first > needed[0]:
            raise TransferError(f'the WAL stream began at segment {self.first}, after the backup\'s first, '
                                f'{needed[0]}: pg_receivewal must be streaming before the sender connects')
        deadline = time.monotonic() + timeout
        while not (self.directory / needed[-1]).exists():
            self._check_running(f'before it received {needed[-1]}, the backup\'s last WAL segment')
            if time.monotonic() > deadline:
                raise TransferError(f'pg_receivewal had not received {needed[-1]}, the backup\'s last WAL segment, '
                                    f'{timeout:.0f} s after the copy\'s last file; see {self.log_path}')
            time.sleep(POLL_SECONDS)
        self.stop()
        for name in needed:
            path = self.directory / name
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                raise TransferError(f'WAL segment {name} is missing from the stream') from None
            if size != segment_size:
                raise TransferError(f'WAL segment {name} holds {size} bytes, not {segment_size}')
        os.makedirs(pg_wal, exist_ok=True)
        for name in needed:
            os.replace(self.directory / name, Path(pg_wal) / name)
        self.moved = needed
        self.wait_seconds = round(time.perf_counter() - started, 4)
        self.finished = True
        return needed

    def stop(self, timeout=STOP_TIMEOUT):
        """Stop pg_receivewal (SIGINT, its normal way to end); kill it if it does not exit in `timeout` s."""
        if self.process is None or self.process.poll() is not None:
            return
        self.process.send_signal(signal.SIGINT)
        try:
            self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def close(self):
        """Stop pg_receivewal and remove its directory; safe to repeat. Its log stays beside the copy unless the
        backup's WAL was moved into the copy."""
        self.stop()
        shutil.rmtree(self.directory, ignore_errors=True)
        if self.finished:
            try:
                self.log_path.unlink()
            except FileNotFoundError:
                pass

    def summary(self, segment_size=None):
        return {'binary': self.binary, 'first_segment': self.first, 'segments': len(self.moved),
                'bytes': len(self.moved) * segment_size if segment_size else None,
                'start_seconds': self.start_seconds, 'wait_seconds': self.wait_seconds}

    def _names(self, partial=False):
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return set()
        if partial:
            return {name[:-len(PARTIAL)] for name in names
                    if name.endswith(PARTIAL) and _SEGMENT.fullmatch(name[:-len(PARTIAL)])}
        return {name for name in names if _SEGMENT.fullmatch(name)}

    def _check_running(self, when):
        if self.process is not None and self.process.poll() is not None:
            try:
                tail = self.log_path.read_text(errors='replace').strip().splitlines()[-3:]
            except OSError:
                tail = []
            raise TransferError(f'pg_receivewal exited with status {self.process.returncode} {when}'
                                + (f': {" / ".join(tail)}' if tail else ''))
