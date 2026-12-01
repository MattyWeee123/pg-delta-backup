"""PostgreSQL poller for profiling a copy: the server's own view, every --every seconds, as JSON lines.

    python3 pgpoll.py --out /data/mon/pg.jsonl --psql /usr/lib/postgresql/17/bin/psql \\
                      --conn "host=/tmp user=postgres dbname=postgres" [--every 0.5] [--slow-every 10]

One psql session stays open; each tick it runs one query whose single row is a JSON object ("k": "q"), cast
through jsonb so it prints on one line:

  progress  pg_stat_progress_basebackup: pg_basebackup's phase (waiting for checkpoint, estimating size,
            streaming database files, waiting for WAL archiving, transferring WAL files) and bytes streamed
  waits     pg_stat_activity grouped by backend type, wait event and state: what every session waits on
            (HammerDB's sessions: disk reads, WAL writes, locks; pg_basebackup's walsender: reading the disk or
            writing to the network)
  senders   each walsender: its wait event, whether its connection is encrypted (pg_stat_ssl), its WAL position
  db        pg_stat_database per database: commits, rollbacks, blocks read and hit, rows changed, temp bytes
  wal       pg_stat_wal (WAL records, full-page images, bytes)
  ckpt      pg_stat_checkpointer (17+), else pg_stat_bgwriter's checkpoint counters
  lsn       the current WAL position

Every --slow-every ticks it adds pg_stat_io ("k": "io", 16+), heavier and slower moving.

With --orders (a HammerDB TPROC-C database, given as --conn ... dbname=tpcc), it polls instead the total of every
district's next order id ("k": "o"): its rise per minute is the workload's new orders per minute, the number
HammerDB reports and Google's benchmark publishes. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import time

FAST = """SELECT json_build_object(
 'k', 'q', 't', extract(epoch FROM clock_timestamp()),
 'lsn', CASE WHEN pg_is_in_recovery() THEN NULL ELSE pg_current_wal_lsn()::text END,
 'progress', (SELECT coalesce(json_agg(p), '[]') FROM (SELECT pid, phase, backup_total, backup_streamed,
     tablespaces_total, tablespaces_streamed FROM pg_stat_progress_basebackup) p),
 'waits', (SELECT coalesce(json_agg(w), '[]') FROM (SELECT backend_type, wait_event_type, wait_event, state,
     count(*) AS n FROM pg_stat_activity WHERE pid <> pg_backend_pid() GROUP BY 1, 2, 3, 4) w),
 'senders', (SELECT coalesce(json_agg(s), '[]') FROM (SELECT a.pid, a.application_name, a.wait_event_type,
     a.wait_event, a.state, ssl.ssl, ssl.version, r.state AS replication, r.sent_lsn::text AS sent_lsn,
     r.write_lsn::text AS write_lsn, r.flush_lsn::text AS flush_lsn
     FROM pg_stat_activity a LEFT JOIN pg_stat_ssl ssl USING (pid) LEFT JOIN pg_stat_replication r USING (pid)
     WHERE a.backend_type = 'walsender') s),
 'db', (SELECT json_object_agg(datname, json_build_array(xact_commit, xact_rollback, blks_read, blks_hit,
     tup_inserted, tup_updated, tup_deleted, temp_bytes)) FROM pg_stat_database WHERE datname IS NOT NULL),
 'wal', (SELECT to_json(w) FROM pg_stat_wal w),
 'ckpt', {ckpt}
)::jsonb::text;"""
CKPT_17 = '(SELECT to_json(c) FROM pg_stat_checkpointer c)'
CKPT_OLD = ("(SELECT json_build_object('num_timed', checkpoints_timed, 'num_requested', checkpoints_req, "
            "'write_time', checkpoint_write_time, 'sync_time', checkpoint_sync_time, "
            "'buffers_written', buffers_checkpoint) FROM pg_stat_bgwriter)")
SLOW = """SELECT json_build_object('k', 'io', 't', extract(epoch FROM clock_timestamp()),
 'io', (SELECT coalesce(json_agg(to_json(i)), '[]') FROM pg_stat_io i))::jsonb::text;"""
ORDERS = """SELECT json_build_object('k', 'o', 't', extract(epoch FROM clock_timestamp()),
 'orders', (SELECT sum(d_next_o_id) FROM district))::jsonb::text;"""
MARK = '-- pgpoll'


def server_version(psql, conn):
    out = subprocess.run([psql, '-X', '-Atc', 'SHOW server_version_num', conn], capture_output=True, text=True,
                         timeout=30)
    if out.returncode:
        raise SystemExit(f'pgpoll: cannot reach the server: {out.stderr.strip()}')
    return int(out.stdout.strip())


def queries(version):
    fast = FAST.replace('{ckpt}', CKPT_17 if version >= 170000 else CKPT_OLD)
    return ' '.join(fast.split()), (' '.join(SLOW.split()) if version >= 160000 else None)


class Poller:
    """One psql process fed a query per tick on stdin; each query's one-line answer is read back. The
    answer is a JSON object, so a line that isn't one (a notice, an error) is kept as {"k": "err"}."""

    def __init__(self, psql, conn, out, every=0.5, slow_every=10, orders=False):
        self.out, self.every, self.slow_every = out, every, max(1, slow_every)
        self.fast, self.slow = (' '.join(ORDERS.split()), None) if orders else queries(server_version(psql, conn))
        self.proc = subprocess.Popen([psql, '-X', '-qAt', '-v', 'ON_ERROR_STOP=0', '-P', 'pager=off', conn],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1)
        self.stopped, self.n = False, 0

    def ask(self, sql):
        # A marker query after each one: everything before the marker's echo is this query's answer.
        self.proc.stdin.write(f"{sql}\nSELECT '{MARK}';\n")
        self.proc.stdin.flush()
        lines = []
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise SystemExit('pgpoll: psql exited')
            line = line.rstrip('\n')
            if line == MARK:
                return lines
            lines.append(line)

    def run(self, until=None):
        start = time.monotonic()
        while not self.stopped and (until is None or self.n < until):
            batch = [self.fast] + ([self.slow] if self.slow and self.n % self.slow_every == 0 else [])
            for sql in batch:
                for line in self.ask(sql):
                    self.out.write((line if line.startswith('{') else json.dumps({'k': 'err', 't': time.time(),
                                                                                    'line': line[:500]})) + '\n')
            self.out.flush()
            self.n += 1
            delay = start + self.n * self.every - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--out', required=True)
    ap.add_argument('--psql', default='psql')
    ap.add_argument('--conn', default='host=/tmp user=postgres dbname=postgres')
    ap.add_argument('--every', type=float, default=0.5)
    ap.add_argument('--slow-every', type=int, default=10)
    ap.add_argument('--orders', action='store_true', help="poll a TPROC-C database's new orders instead")
    a = ap.parse_args(argv)
    with open(a.out, 'a') as out:
        poller = Poller(a.psql, a.conn, out, a.every, a.slow_every, orders=a.orders)

        def stop(*_):
            poller.stopped = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        poller.run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
