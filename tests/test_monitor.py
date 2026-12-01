"""bench/monitor: the samplers' parsing, profile folding, the changed-page count, Google's limits, the session's
commands and options, the analysis on a synthetic copy, and pgdelta's new progress fields."""
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from bench.monitor import analyze, collapse, limits, pagediff, pgpoll, sampler, session

SS = """ESTAB 0      0      10.0.0.2:5432 10.0.0.3:41234
\t cubic wscale:7,7 rto:204 rtt:0.512/0.1 mss:1448 cwnd:42 bytes_sent:1000 bytes_acked:900 bytes_received:50 retrans:0/3 delivery_rate 941.2Mbps busy:1200ms rwnd_limited:20ms(1.7%) notsent:4096 minrtt:0.2
ESTAB 0      0      10.0.0.2:5432 10.0.0.9:50000
\t cubic rtt:0.3/0.1 cwnd:10 bytes_sent:10 bytes_acked:10 bytes_received:700
ESTAB 0      0      10.0.0.2:22 10.0.0.1:60000
\t cubic bytes_sent:5 bytes_acked:5 bytes_received:5
"""

PERF = """postgres  1234 [003] 100.000001:   20408163 cpu-clock:pppH:
\tffffffff81000001 copy_user_generic+0x1 ([kernel.kallsyms])
\t55550000 XLogInsert+0x10 (/usr/lib/postgresql/17/bin/postgres)
\t55550001 [unknown] (/usr/lib/postgresql/17/bin/postgres)

pg_basebackup  99 [001] 100.000002:   20408163 cpu-clock:pppH:
\tffffffff81000002 tcp_recvmsg+0x5 ([kernel.kallsyms])

"""

BPFTRACE = """Attaching 2 probes...

    @off[@cm[args.next_pid], @tg[args.next_pid], @ks[args.next_pid], @us[args.next_pid]] =
@off[pg_basebackup, 99, 
        schedule+42
        tcp_recvmsg+100
, 
        recv+20
        main+8
]: 1500
@off[python3, 7, 
        schedule+42
, 
        _PyEval+5
]: 30
"""


class SamplerParsing(unittest.TestCase):
    def test_proc_files(self):
        cpus, extra = sampler.cpu_times('cpu  1 2 3 4 5 6 7 8 0 0\ncpu0 1 2 3 4 5 6 7 8 0 0\nctxt 99\nprocs_running 3\n')
        self.assertEqual(cpus['cpu'], [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(extra, {'ctxt': 99, 'procs_running': 3})
        line = '   8      16 sdb 10 1 800 5 20 2 1600 9 0 30 40 0 0 0 0\n'
        self.assertEqual(sampler.disk_fields(line, 'sdb'), [10, 1, 800, 5, 20, 2, 1600, 9, 0, 30, 40])
        self.assertEqual(sampler.keyed('Dirty:   12 kB\nCached:  7 kB\nOther: 1 kB\n', ('Dirty', 'Cached')),
                         {'Dirty': 12, 'Cached': 7})
        dev = 'Inter-|\n face |\n  ens4: 100 2 0 1 0 0 0 0 200 4 0 3 0 0 0 0\n'
        self.assertEqual(sampler.interface(dev, 'ens4')['tx_bytes'], 200)
        snmp = 'Tcp: RtoAlgorithm InSegs OutSegs RetransSegs\nTcp: 1 10 20 3\n'
        self.assertEqual(sampler.tcp_counters(snmp), {'InSegs': 10, 'OutSegs': 20, 'RetransSegs': 3})

    def test_connections_by_peer_with_detail_for_the_copy(self):
        by_peer, detail = sampler.parse_ss(SS, peers={'10.0.0.3'})
        self.assertEqual(by_peer, {'10.0.0.3': [1000, 900, 50, 1], '10.0.0.9': [10, 10, 700, 1]})  # ssh left out
        self.assertEqual(len(detail), 1)
        self.assertEqual((detail[0]['cwnd'], detail[0]['notsent'], detail[0]['delivery_rate']), (42, 4096, '941.2Mbps'))
        self.assertEqual(detail[0]['rwnd_limited'], '20ms(1.7%)')

    def test_a_short_run_over_a_fake_proc(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / 'stat').write_text('cpu  1 0 1 10 0 0 0 0\ncpu0 1 0 1 10 0 0 0 0\nctxt 5\n')
            (proc / 'meminfo').write_text('MemTotal: 100 kB\nDirty: 4 kB\n')
            (proc / '42').mkdir()
            (proc / '42' / 'cmdline').write_text('pg_basebackup\0-D\0/data/full\0')
            (proc / '42' / 'stat').write_text('42 (pg_basebackup) S 1 1 1 0 0 0 0 0 0 0 7 3 0 0 20 0 1 0 0')
            (proc / '42' / 'io').write_text('rchar: 10\nwchar: 20\nread_bytes: 0\nwrite_bytes: 8192\n')
            (proc / '42' / 'status').write_text('voluntary_ctxt_switches:\t4\nnonvoluntary_ctxt_switches:\t1\n')
            out = io.StringIO()
            s = sampler.Sampler(out, interval=0.01, procs_every=1, sockets_every=1, device='none', iface='none',
                                proc=str(proc), ss=('true',))
            s.run(until=3)
            lines = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertEqual(lines[0]['k'], 'h')
            kinds = [line['k'] for line in lines]
            self.assertEqual(kinds.count('s'), 3)
            self.assertIn({'k': 'c', 'pid': 42, 'cmd': 'pg_basebackup -D /data/full'}, lines)
            procs = next(line for line in lines if line['k'] == 'p')['procs']
            self.assertEqual(procs[0][:8], [42, 7, 3, 1, 10, 20, 0, 8192])


class PgPoll(unittest.TestCase):
    def test_queries_follow_the_server_version(self):
        fast17, slow17 = pgpoll.queries(170004)
        fast15, slow15 = pgpoll.queries(150010)
        self.assertIn('pg_stat_checkpointer', fast17)
        self.assertIn('checkpoints_timed', fast15)
        self.assertIsNotNone(slow17)
        self.assertIsNone(slow15)  # pg_stat_io is 16+
        self.assertTrue(fast17.endswith('::jsonb::text;'))


class Folding(unittest.TestCase):
    def test_perf_script(self):
        stacks = collapse.perf_folded(PERF.splitlines())
        self.assertEqual(stacks['postgres;[postgres];XLogInsert;copy_user_generic'], 1)
        self.assertEqual(stacks['pg_basebackup;tcp_recvmsg'], 1)

    def test_bpftrace_offcpu(self):
        stacks = collapse.bpftrace_folded(BPFTRACE)
        self.assertEqual(stacks['pg_basebackup:99;main;recv;tcp_recvmsg;schedule'], 1500)
        self.assertEqual(stacks['python3:7;_PyEval;schedule'], 30)
        self.assertEqual(len(stacks), 2)  # the quoted program line is not an entry
        self.assertIn('args.prev_comm == "pg_basebackup"', collapse.offcpu_program(['pg_basebackup']))
        # pgdelta's named threads (pgdelta.threadnames) by prefix
        self.assertIn('strncmp(args.prev_comm, "pgdelta-", 8) == 0', collapse.offcpu_program(['pgdelta-*']))

    def test_top_frames(self):
        stacks = collapse.read_folded('a;b;c 6\na;b 2\nx 2\n')
        frames = {f: (own, inc) for f, own, inc in collapse.top(stacks)}
        self.assertEqual(frames['c'], (0.6, 0.6))
        self.assertEqual(frames['b'], (0.2, 0.8))


class ChangedPages(unittest.TestCase):
    def test_counts_pages_that_differ_and_new_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp, 'old'), Path(tmp, 'new')
            (old / 'base').mkdir(parents=True)
            (new / 'base').mkdir(parents=True)
            data = os.urandom(300 * 8192)
            (old / 'base' / 'r').write_bytes(data)
            changed = bytearray(data)
            changed[5 * 8192] ^= 1
            changed[200 * 8192 + 17] ^= 1
            (new / 'base' / 'r').write_bytes(bytes(changed))
            (new / 'global').mkdir()
            (new / 'global' / 'n').write_bytes(b'x' * 8192 * 3)
            result = pagediff.diff(str(old), str(new))
            self.assertEqual((result['pages'], result['changed_pages']), (303, 5))
            self.assertEqual(result['by_category']['base'], {'pages': 300, 'changed': 2})


class Limits(unittest.TestCase):
    def test_googles_formulas(self):
        big = limits.expected('n2-highmem-16', 'pd-balanced', 1000)
        self.assertEqual((big['disk_mib_s'], big['disk_iops'], big['net_gbit_s']), (420, 9000, 32))
        capped = limits.expected('n2-standard-8', 'pd-balanced', 4000)
        self.assertEqual(capped['disk_mib_s'], 800)  # the 8-15 vCPU VM limit, under the disk's 1,200
        self.assertTrue(limits.expected('n2-standard-4', 'pd-balanced', 100)['notes'])


class Session(unittest.TestCase):
    def test_options(self):
        self.assertTrue(session.options(None)['perf'])
        self.assertFalse(session.options({'perf': False})['perf'])
        with self.assertRaises(ValueError):
            session.options({'perff': True})

    def test_commands(self):
        mon = session.Monitor({}, psql='/usr/lib/postgresql/17/bin/psql')
        start = mon.start('source', 'pgdelta-r1', peers=['10.0.0.3'])
        self.assertIn('sampler.py --out /data/mon/pgdelta-r1/host-source.jsonl --peers 10.0.0.3', start)
        self.assertIn('perf record -F 49 -g -a', start)
        self.assertIn('bpftrace -o /data/mon/pgdelta-r1/offcpu-source.txt', start)
        self.assertTrue(mon.pyspy('dest', 'x').startswith('py-spy record --nonblocking --idle'))
        self.assertIn('collapse.py perf > $D/oncpu-dest.folded', mon.stop('dest', 'x'))
        off = session.Monitor({'enabled': False})
        self.assertEqual((off.pyspy('dest', 'x'), off.receiver_events('x')), ('', ''))

    def test_calibration_takes_the_slower_disk(self):
        merged = session.merge_calibration({
            'source': {'disk': {'read_seq': {'mib_s': 400}, 'write_seq': {'mib_s': 380}}, 'net': {'x': 1}},
            'dest': {'disk': {'read_seq': {'mib_s': 410}, 'write_seq': {'mib_s': 300}}}})
        self.assertEqual((merged['disk']['read_seq']['mib_s'], merged['disk']['write_seq']['mib_s']), (400, 300))
        self.assertEqual(merged['net'], {'x': 1})


def _host_records(t0, seconds, read_mib, write_mib, net_mib, peer, thread_pct=50):
    """A sampler file for `seconds` seconds at 0.1 s, the disk and link moving at the rates given."""
    rows = [{'k': 'h', 'hz': 100, 'interval': 0.1}, {'k': 'c', 'pid': 7, 'cmd': 'python3 -m pgdelta send'}]
    disk = [0] * 11
    cpu = [0] * 8
    acked = 0
    for i in range(int(seconds * 10) + 1):
        t = t0 + i * 0.1
        rows.append({'k': 's', 't': t, 'cpu': list(cpu), 'disk': list(disk)})
        disk[2] += int(read_mib * 2048 * 0.1)
        disk[6] += int(write_mib * 2048 * 0.1)
        disk[9] += 50
        cpu[0] += 5
        cpu[3] += 5
        if i % 5 == 0:
            rows.append({'k': 'p', 't': t, 'procs': [[7, int(thread_pct * i / 10), 0, 1, 0, 0, 0, 0, 0, 0, None]]})
        if i % 10 == 0:
            rows.append({'k': 'n', 't': t, 'peers': {peer: [acked, acked, 0, 1]}, 'conns': []})
            acked += int(net_mib * (1 << 20))
    return rows


class Analysis(unittest.TestCase):
    def test_a_disk_bound_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            lane = run / 'lanes' / 'pgdelta'
            lane.mkdir(parents=True)
            t0 = 1000.0
            (lane / 'meta.json').write_text(json.dumps({'t0': t0, 't1': t0 + 20, 'method': 'pgdelta', 'arm': 'pgdelta'}))
            for name, rows in (('host-source.jsonl', _host_records(t0, 20, 395, 0, 50, '10.0.0.3')),
                               ('host-dest.jsonl', _host_records(t0, 20, 380, 20, 0, '10.0.0.2'))):
                (lane / name).write_text('\n'.join(json.dumps(r) for r in rows))
            events = [{'t': 0, 'kind': 'start', 'wall': t0 + 0.5},
                      {'t': 1, 'kind': 'progress', 'bytes_sent': 0, 'pipe': {'waits': {'leaf': [0, 0.0]}}},
                      {'t': 2, 'kind': 'progress', 'bytes_sent': 50 << 20, 'pipe': {'waits': {'leaf': [3, 0.5]}}},
                      {'t': 19, 'kind': 'done', 'bytes_read': 8000 << 20, 'bytes_sent': 900 << 20,
                       'phases': [['setup', t0 + 0.2], ['files', t0 + 1], ['receiver_finish', t0 + 18]],
                       'pipe': {'waits': {'leaf': [9, 1.0]}}}]
            (lane / 'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
            (lane / 'pyspy-source.folded').write_text('main;send;hash 80\nmain;recv 20\n')
            (run / 'calibration.json').write_text(json.dumps({
                'disk': {'read_seq': {'mib_s': 400}, 'write_seq': {'mib_s': 400}},
                'net': {'to_peer_1': {'gbit_s': 10}}, 'hash': {'all_cores_mb_s': 4000}}))
            (run / 'roles.json').write_text(json.dumps({'source_ip': '10.0.0.2', 'dest_ip': '10.0.0.3'}))
            [report] = analyze.analyze(run)
            self.assertEqual(report['elapsed_s'], 20.0)
            share = report['bottleneck_share']
            self.assertGreater(share.get('source disk read', 0), 0.8)
            self.assertEqual(report['best_possible']['limited_by'], 'source disk read')
            self.assertAlmostEqual(report['best_possible']['seconds'], 19.75, delta=0.6)
            self.assertEqual([p['phase'] for p in report['phases']], ['launch', 'setup', 'files', 'receiver_finish'])
            self.assertEqual(report['profiles']['pyspy-source']['top'][0][0], 'hash')
            self.assertTrue((run / 'profile.html').read_text().startswith('<!doctype html>'))


class PgdeltaProgress(unittest.TestCase):
    def test_sender_reports_phases_queues_and_waits(self):
        from pgdelta import cli
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'S').mkdir()
            (root / 'B').mkdir()
            data = os.urandom(64 * 8192)
            (root / 'B' / 'f').write_bytes(data)
            (root / 'S' / 'f').write_bytes(data[:-1] + b'x')
            with redirect_stderr(io.StringIO()):
                code = cli.main(['local', '--source', str(root / 'S'), '--basis', str(root / 'B'),
                                 '--output', str(root / 'O'), '--reuse-any-basis', '--block', '8192',
                                 '--hash-ahead', '1M', '--read-ahead', '2', '--events', str(root / 'ev.jsonl')])
            self.assertEqual(code, 0)
            events = [json.loads(line) for line in (root / 'ev.jsonl').read_text().splitlines()]
            self.assertIn('wall', events[0])
            done = events[-1]
            self.assertEqual([name for name, _ in done['phases']], ['setup', 'files', 'receiver_finish'])
            self.assertEqual(set(done['pipe']['waits']), {'accept', 'basis', 'leaf', 'complete'})
            self.assertEqual(done['pipe']['leaf_requests'], 1)

    def test_receiver_progress_samples_its_counters(self):
        from pgdelta import receiver
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            counts = receiver._Counts()
            counts.pages_received = 5
            fake = SimpleNamespace(counts=counts, channel=SimpleNamespace(received=SimpleNamespace(total=99)),
                                   recv_wait_seconds=1.5, fsync_seconds=0.25, decompressing=[], syncer=None)
            progress = receiver._ReceiverProgress(fake, str(Path(tmp, 'r.jsonl')))
            progress.finish(True)
            events = [json.loads(line) for line in Path(tmp, 'r.jsonl').read_text().splitlines()]
            self.assertEqual(events[0]['kind'], 'start')
            self.assertEqual(events[-1]['kind'], 'done')
            self.assertEqual((events[-1]['pages_received'], events[-1]['bytes_received']), (5, 99))
            self.assertIsNone(receiver._ReceiverProgress(fake, None).log)


if __name__ == '__main__':
    unittest.main()


class HammerRun(unittest.TestCase):
    def test_options_and_config(self):
        from bench import config, hammer
        cfg = config.load({'where': 'gcp', 'workload': 'hammerdb', 'disk_gb': 900, 'spare_disk_gb': 1800,
                           'disk_type': 'pd-ssd', 'machine': 'n2-highmem-16'})
        self.assertEqual((cfg.hammerdb['warehouses'], cfg.hammerdb['vus'], cfg.hammerdb['case']), (3200, 256, 'failover'))
        # 3,200 warehouses: 336 GB of data and 64 GiB of WAL, as the first full-size run measured (333 + 63)
        self.assertAlmostEqual(cfg.database_bytes / 1e9, 404.7, places=0)
        with self.assertRaises(ValueError):  # no spare disk for the pristine copies
            config.load({'where': 'gcp', 'workload': 'hammerdb', 'disk_gb': 900, 'machine': 'n2-highmem-16'})
        with self.assertRaises(ValueError):  # the database and its room to grow don't fit on 500 GB
            config.load({'where': 'gcp', 'workload': 'hammerdb', 'disk_gb': 500, 'spare_disk_gb': 1800})
        for bad in ({'case': 'nope'}, {'vus': 0}, {'before_minutes': 20}, {'checks': ['x']}, {'pg': {'a;b': 1}}):
            with self.assertRaises(ValueError):
                hammer.options(bad)
        with self.assertRaises(ValueError):  # 3,200 warehouses don't fit twice on 200 GB
            config.load({'where': 'gcp', 'workload': 'hammerdb', 'disk_gb': 200})
        with self.assertRaises(ValueError):
            config.load({'where': 'laptop', 'workload': 'hammerdb'})

    def test_check_passes_only_with_no_violations(self):
        from bench import hammer
        calls = []

        class VM:
            def ssh(self, command, check=True, timeout=None):
                calls.append(command)
                if 'json_build_object' in command:
                    return '{"warehouse_ytd": 0, "next_order_id": 0, "new_order_span": %d, "order_lines": 0, ' \
                           '"districts": 40}\n' % self.violations
                return 'AMCHECK_OK\n' if 'pg_amcheck' in command else ''

        vm = VM()
        vm.violations = 0
        self.assertTrue(hammer.check_copy(vm, '/data/Bw', ['consistency', 'amcheck'], '/pg')['ok'])
        vm.violations = 2
        self.assertFalse(hammer.check_copy(vm, '/data/Bw', ['consistency'], '/pg')['ok'])
        self.assertTrue(any('pg_ctl -D /data/Bw -m fast' in c for c in calls))  # always stopped again

    def test_a_copy_with_a_manifest_must_pass_pg_verifybackup_first(self):
        from bench import hammer
        calls = []

        class VM:
            verified = True

            def ssh(self, command, check=True, timeout=None):
                calls.append(command)
                if command.startswith('test -f'):
                    return 'yes\n'
                if 'pg_verifybackup' in command:
                    return 'backup successfully verified\nVERIFY_OK\n' if self.verified else 'error: "PG_VERSION" is missing'
                return 'AMCHECK_OK\n' if 'pg_amcheck' in command else ''

        vm = VM()
        result = hammer.check_copy(vm, '/data/Bw', ['amcheck'], '/pg')
        self.assertEqual((result['ok'], result['verifybackup']), (True, 'ok'))
        verify, start = (next(i for i, c in enumerate(calls) if key in c) for key in ('pg_verifybackup', 'pg_ctl'))
        self.assertLess(verify, start)  # before recovery changes the files
        vm.verified = False
        result = hammer.check_copy(vm, '/data/Bw', ['amcheck'], '/pg')
        self.assertFalse(result['ok'])
        self.assertIn('PG_VERSION', result['verifybackup'])

    def test_driver_copies_its_script_in(self):
        from bench import hammer
        ran = []
        hammer.Driver(ran.append, '/repo/hdb', network='host').start('x', 'run_timed.tcl', {'TPCC_VU': 4}, 'img')
        self.assertIn('sudo docker create --name x --network host -e TPCC_VU=4 img ./hammerdbcli auto /tmp/run_timed.tcl',
                      ran[0])
        self.assertIn('sudo docker cp /repo/hdb/run_timed.tcl x:/tmp/run_timed.tcl', ran[0])

    def test_the_code_tarball_carries_what_every_vm_runs(self):
        import tarfile
        from bench import gcp
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'code.tgz')
            gcp._code_tarball(path)
            names = set(tarfile.open(path).getnames())
        for needed in ('benchmarks/workloads/hammerdb/build_schema.tcl', 'benchmarks/workloads/hammerdb/run_timed.tcl',
                       'bench/monitor/sampler.py', 'bench/monitor/pagediff.py', 'pgdelta/sender.py'):
            self.assertIn(needed, names)

    def test_cost_and_quota_count_the_spare_disks(self):
        from bench import config, cost
        base = {'where': 'gcp', 'workload': 'hammerdb', 'disk_gb': 900, 'disk_type': 'pd-ssd', 'machine': 'n2-highmem-16'}
        with_spare = cost.hourly(config.load({**base, 'spare_disk_gb': 1800}))
        more = cost.hourly(config.load({**base, 'spare_disk_gb': 3600}))
        self.assertAlmostEqual(more - with_spare, 2 * 1800 * 0.04 / 730, places=3)  # hourly() rounds
        self.assertAlmostEqual(cost.spare_mbps(config.load({**base, 'spare_disk_gb': 1800})), 226.8, places=1)

    def test_watchdog_stops_the_copy_when_a_disk_fills(self):
        from bench import hammer

        class VM:
            def __init__(self, name, free):
                self.name, self.free = name, free

            def ssh(self, command, check=True, timeout=None):
                return f'{self.free} 1000\n' if command.startswith('df ') else ''

        killed = []
        roomy, full = VM('src', 600), VM('dst', 50)
        with hammer.Watchdog([roomy, full], lambda: killed.append(1), every=0.01) as dog:
            for _ in range(200):
                if killed:
                    break
                time.sleep(0.01)
        self.assertEqual(killed, [1])
        self.assertIn('dst', dog.reason)
        self.assertIn('/data down to 0 GB free of 0 GB', dog.reason)
        killed.clear()
        with hammer.Watchdog([roomy], lambda: killed.append(1), every=0.01) as dog:
            time.sleep(0.1)
        self.assertEqual((killed, dog.reason, dog.lowest['src']), ([], None, 600))

    def test_salvage_keeps_what_each_vm_answers(self):
        from bench import hammer

        class VM:
            def __init__(self, fail):
                self.fail = fail

            def ssh(self, command, check=True, timeout=None):
                if self.fail:
                    raise RuntimeError('gone')
                return f'ran: {command[:10]}'

        with tempfile.TemporaryDirectory() as tmp:
            hammer.salvage({'source': VM(False), 'dest': VM(True)}, Path(tmp), log=lambda m: None)
            self.assertIn('ran: df', Path(tmp, 'failure', 'source-disk.txt').read_text())
            self.assertIn('not saved: gone', Path(tmp, 'failure', 'dest-dmesg.txt').read_text())

    def test_copy_error_lines(self):
        from bench.lanes import error_lines, pump_pg_basebackup
        import io
        text = ('100/2000 kB (5%), 0/1 tablespace\r900/2000 kB (45%), 0/1 tablespace\r'
                'pg_basebackup: error: could not write to file "x": No space left on device\n'
                'pg_basebackup: removing data directory "/data/full"\n')
        said = error_lines(text)
        self.assertIn('No space left on device', said)
        self.assertNotIn('kB (', said)

        class Events:
            def due(self):
                return False

            def emit(self, *a, **k):
                pass

        raw = io.BytesIO()
        self.assertEqual(pump_pg_basebackup(io.BytesIO(text.encode()), Events(), raw), 2000 * 1024)
        self.assertEqual(raw.getvalue(), text.encode())

    def test_free_space_and_new_orders(self):
        rows = [{'k': 'h', 'mounts': {'/data': 1000}}, {'k': 's', 'df': {'/data': 400}}, {'k': 's', 'df': {'/data': 90}},
                {'k': 's', 'df': {'/data': 120}}]
        self.assertEqual(analyze.disk_free(rows), {'/data': {'min_free_bytes': 90, 'size_bytes': 1000}})
        orders = [{'k': 'o', 't': t, 'orders': n} for t, n in ((0, 0), (10, 600), (20, 900), (30, 1500))]
        load = analyze.workload([], [0, 30], 10, 20, orders)
        self.assertEqual((load['before_new_orders_min'], load['during_new_orders_min'], load['after_new_orders_min']),
                         (3600.0, 1800.0, 3600.0))

    def test_sampler_records_free_space(self):
        import io
        from bench.monitor import sampler
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            sampler.Sampler(out, interval=0.01, device='none', iface='lo', mounts=[tmp, '/no/such/dir']).run(until=2)
            lines = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(list(lines[0]['mounts']), [tmp])
        self.assertGreater(lines[1]['df'][tmp], 0)

    def test_slowdown(self):
        rows = [{'k': 'q', 't': t, 'db': {'tpcc': [c, 0]}} for t, c in ((0, 0), (10, 1000), (20, 1500), (30, 2500))]
        load = analyze.workload(rows, [0, 30], 10, 20)
        self.assertEqual((load['before_commits_s'], load['during_commits_s'], load['slowdown']), (100.0, 50.0, 0.5))
