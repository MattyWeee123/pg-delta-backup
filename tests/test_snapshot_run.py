"""bench/hammer.py's snapshot runs: options and config, the change meter's warm-up logic (on a fake clock), the
snapshot check, the monitor's split start, the provisioning guard for restored disks, and the run's steps."""
import json
import unittest
from types import SimpleNamespace

from bench import config, gcp, hammer, steps
from bench.monitor.session import Monitor

SNAP = {'where': 'gcp', 'workload': 'hammerdb', 'disk_gb': 900, 'disk_type': 'pd-ssd', 'machine': 'n2-highmem-16',
        'link': '1gbit', 'methods': ['pg_basebackup', 'pgdelta-inplace'],
        'hammerdb': {'snapshot': 'pgd-hdb480-s0-hdb50gb0a31', 'warehouses': 480}}


class Clock:
    """time.time and time.sleep, with time moving only when slept."""

    def __init__(self):
        self.now = 1000.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, seconds)


def run_meter(share_at, **opts):
    """meter with readings share_at(seconds since the cut) on a fake clock; returns (result, live calls)."""
    c = Clock()
    cut = c.now
    h = {**hammer.DEFAULTS, **opts}
    heard = []
    result = hammer.meter(lambda: (share_at(c.now - cut), 123), h, cut, log=lambda m: None, clock=c.clock,
                          sleep=c.sleep, live=lambda readings, due: heard.append((len(readings), due)))
    return result, heard


class SnapshotRun(unittest.TestCase):
    def test_config(self):
        cfg = config.load(SNAP)
        self.assertEqual(cfg.hammerdb['change_target'], 0.10)
        self.assertEqual((cfg.hammerdb['rampup_minutes'], cfg.hammerdb['baseline_minutes']), (10, 5.0))
        self.assertEqual(cfg.spare_disk_gb, 0)
        for bad in ({'methods': ['pg_basebackup', 'pgdelta']},  # a new copy beside the old one won't fit
                    {'repeats': 2}, {'spare_disk_gb': 100},
                    {'hammerdb': {**SNAP['hammerdb'], 'case': 'upgrade'}},
                    {'hammerdb': {**SNAP['hammerdb'], 'change_target': 1.5}},
                    {'hammerdb': {**SNAP['hammerdb'], 'change_band': 0.2}},
                    {'hammerdb': {**SNAP['hammerdb'], 'rampup_minutes': 2.5}},
                    {'hammerdb': {**SNAP['hammerdb'], 'baseline_minutes': 0}},
                    {'hammerdb': {**SNAP['hammerdb'], 'snapshot': 'Bad Name'}},
                    {'hammerdb': {**SNAP['hammerdb'], 'save_snapshots': True}}):
            with self.assertRaises(ValueError, msg=bad):
                config.load({**SNAP, **bad})

    def test_meter_closes_in_on_the_aim(self):
        # 1% a minute: the first reading at 3 s, then each halfway to the predicted 9.75%
        result, heard = run_meter(lambda s: s / 6000)
        self.assertEqual(result['reason'], 'predicted')
        self.assertAlmostEqual(result['copy_s'], 585.0, delta=1)  # 9.75 minutes
        self.assertAlmostEqual(result['predicted_share'], 0.0975, places=4)
        times = [r['s'] for r in result['readings']]
        self.assertEqual(times[0], 3.0)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertTrue(all(b < a for a, b in zip(gaps, gaps[1:])))  # closing in
        self.assertLessEqual(len(times), 7)
        self.assertEqual(heard[-1][1], 1000.0 + 585.0)  # the viewer hears when the copy is due

    def test_meter_on_a_bending_curve_lands_in_the_band(self):
        import math
        curve = lambda s: 0.3 * (1 - math.exp(-s / 1800))  # bends down: a straight line predicts early
        result, _ = run_meter(curve)
        share = curve(result['copy_s'])
        self.assertGreaterEqual(share, 0.095)
        self.assertLess(share, 0.10)

    def test_meter_starts_at_once_when_the_first_reading_is_past_the_target(self):
        result, heard = run_meter(lambda s: 0.3)  # pages change faster than the meter reads: start, then report
        self.assertEqual((result['reason'], len(result['readings']), result['copy_s']), ('over', 1, 3.0))
        self.assertEqual(heard[-1][0], 1)

    def test_meter_starts_at_once_inside_or_over_the_band(self):
        result, _ = run_meter(lambda s: 0.02 if s < 20 else 0.097, first_reading_s=15.0)
        self.assertEqual((result['reason'], len(result['readings'])), ('in band', 2))
        result, _ = run_meter(lambda s: 0.02 if s < 20 else 0.2, first_reading_s=15.0)
        self.assertEqual(result['reason'], 'over')

    def test_meter_gives_up(self):
        result, _ = run_meter(lambda s: 0.0, warmup_max_minutes=10.0)
        self.assertEqual(result['reason'], 'gave up')
        self.assertLessEqual(result['copy_s'], 600.0)

    def test_follow_and_cut(self):
        class FakeVM:
            def __init__(self, answers):
                self.ip, self.name, self.said, self.answers = '10.0.0.2', 'vm', [], answers

            def ssh(self, command, check=True, timeout=None):
                self.said.append(command)
                for key, value in self.answers:
                    if key in command:
                        return value() if callable(value) else value
                return ''

        behind = iter(['5000000', '1000', '-10'])
        src = FakeVM([('CHECKPOINT', '0/3000028|0/3000100\n'), ('pg_replication_slots WHERE', '0\n')])
        dst = FakeVM([('pg_last_wal_replay_lsn', lambda: next(behind))])
        cut = hammer._cut(src, dst, True, hammer.DEFAULTS, log=lambda m: None)
        self.assertEqual((cut['redo'], cut['end'], cut['lag_bytes']), ('0/3000028', '0/3000100', 5000000))
        self.assertTrue(any('pg_ctl -D /data/S -m fast' in c for c in dst.said))  # the standby stopped
        self.assertTrue(any('rm -f /data/S/standby.signal' in c for c in dst.said))
        self.assertTrue(any('pg_drop_replication_slot' in c for c in src.said))  # its slot gone
        src = FakeVM([('CHECKPOINT', '0/3000028|0/3000100\n'), ('write_lsn', '-1')])
        dst = FakeVM([])
        hammer._cut(src, dst, False, hammer.DEFAULTS, log=lambda m: None)
        self.assertTrue(any('follow.pid' in c and 'kill' in c for c in dst.said))  # pg_receivewal stopped

    def test_changed_counts_from_the_cut_to_the_copy(self):
        sql = hammer.CHANGED.format(since='0/3000028', upto='0/9000060')
        self.assertIn("end_lsn > '0/3000028' AND start_lsn < '0/9000060'", sql)
        src = SimpleNamespace(ssh=lambda command: '500|10000|1234|0/3000028|0/9000060\n')
        got = hammer._changed(src, 'pg', '0/3000028', '0/9000060')
        self.assertEqual((got['share'], got['from'], got['to']), (0.05, '0/3000028', '0/9000060'))

    def test_start_wal(self):
        vm = SimpleNamespace(ssh=lambda c, check=True: 'START WAL LOCATION: 0/9000060 (file 000000010000000000000009)\n')
        self.assertEqual(hammer._start_wal(vm, '/data/S'), '0/9000060')

    def test_live_status(self):
        import tempfile
        from pathlib import Path
        from bench.live import Live
        with tempfile.TemporaryDirectory() as d:
            live = Live(Path(d))
            live.lane('pgdelta-inplace', 'pgdelta (in place)', target=0.1, band=0.005)
            live.phase('ramp-up', 2000.0)
            live.meter([{'s': 15.0, 'share': 0.01}], 1500.0)
            got = json.loads((Path(d) / 'live.json').read_text())
            self.assertEqual((got['phase'], got['phase_ends'], got['copy_due']), ('ramp-up', 2000.0, 1500.0))
            self.assertEqual(got['readings'][0]['share'], 0.01)
        Live(None).phase('baseline')  # no run folder: nothing written, nothing fails

    def test_driver_vm_gets_a_sampler(self):
        said = []
        vm = SimpleNamespace(ssh=lambda command, **kw: said.append(command) or '')
        mon = Monitor({'enabled': True}, psql='psql')
        hammer._driver_monitor_start(mon, hammer.Driver(vm.ssh, '.', vm=vm), 'lane', '10.0.0.2')
        self.assertIn('sampler.py --out /data/mon/lane/host-driver.jsonl', said[0])
        self.assertNotIn('perf record', said[0])
        hammer._driver_monitor_start(mon, hammer.Driver(vm.ssh, '.'), 'lane', '10.0.0.2')  # no VM: nothing
        self.assertEqual(len(said), 1)

    def test_a_failed_create_still_finds_a_running_vm(self):
        vm = SimpleNamespace(name='pgd-x-src', zone='us-east1-b')
        nic = {'networkInterfaces': [{'networkIP': '10.0.0.9'}]}
        ok = SimpleNamespace(returncode=0, stdout=json.dumps([nic]), stderr='')
        self.assertEqual(hammer.created_ip(None, vm, ok, log=lambda m: None), '10.0.0.9')
        failed = SimpleNamespace(returncode=1, stdout='', stderr='ERROR: something went wrong')
        states = iter(['PROVISIONING', 'RUNNING'])
        describe = lambda *a, check=True: SimpleNamespace(returncode=0, stdout=json.dumps({**nic, 'status': next(states)}))
        said = []
        self.assertEqual(hammer.created_ip(describe, vm, failed, log=said.append, sleep=lambda s: None), '10.0.0.9')
        self.assertIn('something went wrong', said[0])
        gone = lambda *a, check=True: SimpleNamespace(returncode=1, stdout='')
        with self.assertRaises(RuntimeError):
            hammer.created_ip(gone, vm, failed, log=lambda m: None)

    def test_titles_say_hammerdb(self):
        from bench import runner
        cfg = config.load({**SNAP, 'local_ssds': 16})
        self.assertIn('480 warehouses, 256 users, 10% changed', runner.title_of(cfg))
        self.assertIn('16 local SSDs', runner.title_of(cfg))
        self.assertIn('10 min ramp-up', runner._setup_line(cfg)['schedule'])

    def test_baseline_window_in_the_slowdown(self):
        from bench.monitor import analyze
        rows = [{'k': 'q', 't': t, 'db': {'tpcc': [c]}} for t, c in ((0, 0), (100, 1000), (200, 2000), (300, 2500),
                                                                     (400, 3000), (500, 4000))]
        out = analyze.workload(rows, [0, 500], 300, 400, baseline=[100, 200])
        self.assertEqual((out['before_commits_s'], out['behind_commits_s'], out['during_commits_s']), (10.0, 5.0, 5.0))
        self.assertEqual(out['slowdown'], 0.5)

    def test_wal_guard(self):
        import time
        h = config.load(SNAP).hammerdb
        src = SimpleNamespace(ssh=lambda command: '6000000000\n')  # 6 GB of WAL
        link = {'to_dest': 940.0, 'from_dest': 950.0}  # ~117 MB/s
        t0 = time.time() - 600  # in 10 minutes: 10 MB/s, well under half the link
        self.assertAlmostEqual(hammer._wal_guard(src, '0/0', t0, link, h, log=lambda m: None), 10.0, delta=0.5)
        with self.assertRaises(RuntimeError):  # in 1 minute: 100 MB/s, most of the link
            hammer._wal_guard(src, '0/0', time.time() - 60, link, h, log=lambda m: None)

    def test_check_snapshot(self):
        cfg = config.load(SNAP)
        info = {'status': 'READY', 'diskSizeGb': '200', 'labels': {'pgd-warehouses': '480'}, 'storageBytes': '5'}
        fake = lambda *a: SimpleNamespace(stdout=json.dumps(info))
        self.assertEqual(hammer.check_snapshot('s', cfg, fake)['warehouses'], 480)
        for change in ({'status': 'CREATING'}, {'diskSizeGb': '1000'}, {'labels': {'pgd-warehouses': '4800'}}):
            bad = {**info, **change}
            with self.assertRaises((RuntimeError, ValueError)):
                hammer.check_snapshot('s', cfg, lambda *a: SimpleNamespace(stdout=json.dumps(bad)))

    def test_monitor_start_without_profilers(self):
        mon = Monitor({'enabled': True}, psql='psql')
        cheap = mon.start('source', 'lane', peers=['10.0.0.3'], profilers=False)
        self.assertIn('sampler.py', cheap)
        self.assertNotIn('perf record', cheap)
        self.assertIn('perf record', mon.start_profilers('source', 'lane'))
        self.assertIn('perf record', mon.start('source', 'lane', peers=['10.0.0.3']))

    def test_provision_keeps_a_restored_disk(self):
        self.assertIn('blkid /dev/disk/by-id/google-data', gcp.PROVISION)
        guard = gcp.PROVISION.index('blkid')
        self.assertLess(guard, gcp.PROVISION.index('mkfs.ext4 -q -F -m 0 /dev/disk/by-id/google-data'))
        self.assertIn('resize2fs', gcp.PROVISION)

    def test_steps_in_run_order(self):
        cfg = config.load(SNAP)
        ids = [s['id'] for s in steps.plan(cfg)]
        self.assertEqual(ids[:3], ['vms', 'install', 'prepare'])
        self.assertNotIn('build', ids)
        self.assertLess(ids.index('preread'), ids.index('lane:pgdelta-inplace'))
        self.assertLess(ids.index('lane:pgdelta-inplace'), ids.index('lane:pg_basebackup'))

    def test_offcpu_under_load_leaves_the_backends_out(self):
        from bench.monitor.session import OFFCPU_COMMS_UNDER_LOAD
        loaded = Monitor({}, offcpu_comms=OFFCPU_COMMS_UNDER_LOAD).start_profilers('source', 'pgdelta-inplace')
        self.assertIn("--comm pg_basebackup --comm python3 --comm 'pgdelta-*' --comm pg_receivewal >", loaded)
        self.assertNotIn('--comm postgres', loaded)
        self.assertIn('--comm postgres', Monitor({}).start_profilers('source', 'pgdelta-inplace'))

    def test_a_failed_profile_fetch_is_named_not_fatal(self):
        import subprocess
        import tempfile
        from pathlib import Path

        class Mon:
            def __init__(self):
                self.fetched = []

            def fetch(self, vm, role, lane, run_dir):
                if role == 'source':
                    raise subprocess.CalledProcessError(255, ['gcloud', 'compute', 'scp'], stderr=b'Connection reset')
                self.fetched.append(role)

        mon, said = Mon(), []
        with tempfile.TemporaryDirectory() as d:
            missing = gcp._fetch_profiles(mon, (('src', 'source'), ('dst', 'dest')), 'pg_basebackup', Path(d),
                                          said.append)
        self.assertEqual(mon.fetched, ['dest'])
        self.assertEqual(len(missing), 1)
        self.assertTrue(missing[0].startswith('source: CalledProcessError'))
        self.assertIn('Connection reset', missing[0])
        self.assertIn('going on without them', said[0])


class PageMasks(unittest.TestCase):
    """hammerdb.page_masks (the masked comparison's step 7): one pgdelta-in-place lane per --page-mask, every lane
    from the saved database, staged afresh before each later lane."""
    CFG = {**SNAP, 'local_ssds': 16, 'methods': ['pgdelta-inplace'],
           'hammerdb': {**SNAP['hammerdb'], 'page_masks': ['off', 'm1']}}

    def test_lanes_and_steps(self):
        cfg = config.load(self.CFG)
        self.assertEqual([(lane['id'], lane['page_mask']) for lane in cfg.lanes()],
                         [('pgdelta-inplace-off', 'off'), ('pgdelta-inplace-m1', 'm1')])
        ids = [s['id'] for s in steps.plan(cfg)]
        self.assertNotIn('restage:pgdelta-inplace-off', ids)  # the first lane uses the session's staging
        self.assertEqual(ids.index('restage:pgdelta-inplace-m1') + 1, ids.index('lane:pgdelta-inplace-m1'))
        self.assertLess(ids.index('lane:pgdelta-inplace-off'), ids.index('restage:pgdelta-inplace-m1'))
        plain = config.load({**SNAP, 'local_ssds': 16, 'methods': ['pgdelta-inplace']})
        self.assertEqual([lane['id'] for lane in plain.lanes()], ['pgdelta-inplace'])  # unchanged by default
        self.assertNotIn('restage', ' '.join(s['id'] for s in steps.plan(plain)))

    def test_bad_masks(self):
        h = self.CFG['hammerdb']
        for bad in ({'hammerdb': {**h, 'page_masks': ['m2']}},  # refused until its history check exists
                    {'hammerdb': {**h, 'page_masks': []}},
                    {'hammerdb': {**h, 'page_masks': ['off', 'off']}},
                    {'hammerdb': {**h, 'page_masks': 'm1'}},
                    {'local_ssds': 0},  # restaging copies from the snapshot's disk onto local SSDs
                    {'methods': ['pg_basebackup', 'pgdelta-inplace']},
                    {'hammerdb': {**h, 'pageclass': True}}):
            with self.assertRaises(ValueError, msg=bad):
                config.load({**self.CFG, **bad})
        with self.assertRaises(ValueError):  # a masked lane needs a snapshot run
            config.load({'where': 'gcp', 'workload': 'hammerdb', 'hammerdb': {'page_masks': ['m1']}})

    def test_receive_jobs(self):
        cfg = config.load({**self.CFG, 'hammerdb': {**self.CFG['hammerdb'], 'page_masks': ['m1'], 'receive_jobs': [8, 16]}})
        lanes = cfg.lanes()
        self.assertEqual([(lane['id'], lane['page_mask'], lane['receive_jobs']) for lane in lanes],
                         [('pgdelta-inplace-m1-rj8', 'm1', 8), ('pgdelta-inplace-m1-rj16', 'm1', 16)])
        ids = [s['id'] for s in steps.plan(cfg)]
        self.assertEqual(ids.index('restage:pgdelta-inplace-m1-rj16') + 1, ids.index('lane:pgdelta-inplace-m1-rj16'))
        self.assertEqual(hammer.inplace_lanes(cfg.hammerdb), 2)
        one = config.load({**self.CFG, 'local_ssds': 0, 'hammerdb': {**self.CFG['hammerdb'], 'page_masks': ['m1'],
                                                                      'receive_jobs': [16]}})
        self.assertEqual([lane['id'] for lane in one.lanes()], ['pgdelta-inplace-m1-rj16'])  # one lane: no restage
        h = self.CFG['hammerdb']
        for bad in ([], [0], [8, 8], 'x', [True], [2.5]):
            with self.assertRaises(ValueError, msg=bad):
                config.load({**self.CFG, 'hammerdb': {**h, 'receive_jobs': bad}})
        args = [' '.join(hammer._receive_args(cfg.hammerdb, '/data/S', True, False, '10.0.0.2', lane)) for lane in lanes]
        self.assertIn('--jobs 8 ', args[0])
        self.assertIn('--jobs 16 ', args[1])
        self.assertIn('--jobs 8 ', ' '.join(hammer._receive_args(cfg.hammerdb, '/data/S', True, False, 'x', {})))
        self.assertEqual(args[0].replace('--jobs 8 ', '--jobs 16 '), args[1])  # nothing else differs
        self.assertIn('--in-place', args[0])
        with self.assertRaises(ValueError):  # two lanes need the restaging (local SSDs)
            config.load({**self.CFG, 'local_ssds': 0, 'hammerdb': {**h, 'page_masks': ['m1'], 'receive_jobs': [8, 16]}})

    def test_send_buffers(self):
        h = self.CFG['hammerdb']
        cfg = config.load({**self.CFG, 'hammerdb': {**h, 'page_masks': ['m1'], 'send_buffers': ['fresh', 'kept']}})
        lanes = cfg.lanes()
        self.assertEqual([(lane['id'], lane['page_mask'], lane['send_buffers']) for lane in lanes],
                         [('pgdelta-inplace-m1-sbfresh', 'm1', 'fresh'), ('pgdelta-inplace-m1-sbkept', 'm1', 'kept')])
        self.assertEqual(hammer.inplace_lanes(cfg.hammerdb), 2)
        self.assertEqual([hammer._send_env(lane) for lane in lanes],
                         ['PGDELTA_SEND_BUFFERS=fresh ', 'PGDELTA_SEND_BUFFERS=kept '])
        self.assertEqual(hammer._send_env({'id': 'pgdelta-inplace'}), '')
        self.assertIn('send buffers fresh', lanes[0]['label'])
        self.assertEqual([step['id'] for step in steps.plan(cfg) if step['id'].startswith('restage')],
                         ['restage:pgdelta-inplace-m1-sbkept'])
        for bad in ([], ['fresh', 'fresh'], ['slab'], 'kept'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'send_buffers'):
                config.load({**self.CFG, 'hammerdb': {**h, 'send_buffers': bad}})
        with self.assertRaisesRegex(ValueError, 'send_buffers'):
            config.load({**self.CFG, 'local_ssds': 0, 'hammerdb': {**h, 'send_buffers': ['fresh', 'kept']}})

    def test_send_args(self):
        h = config.load(self.CFG).hammerdb
        off, m1 = (hammer._send_args(h, '10.0.0.3', '/pg', lane) for lane in config.load(self.CFG).lanes())
        self.assertEqual(off[-1], '--page-mask off')  # given, so the lane doesn't follow pgdelta's default
        self.assertEqual(m1, off[:-1] + ['--page-mask m1'])
        self.assertEqual(hammer._send_args(h, '10.0.0.3', '/pg', {'id': 'pgdelta-inplace'}), off)
        self.assertIn('--hash sha256', ' '.join(hammer._send_args({**h, 'pgdelta_hash': 'sha256'}, 'x', '/pg', {})))

    def test_restage(self):
        class FakeVM:
            def __init__(self, ip):
                self.ip, self.said = ip, []

            def ssh(self, command, check=True, timeout=None):
                self.said.append(command)
                if 'cd /snap/S' in command:
                    return '117674079296 100.0 271.5\n'
                if 'xargs -0 -n 64 -P 8 cat' in command:
                    return '49172706547 10.0 11.5\n'
                return ''

        src, dst = FakeVM('10.0.0.2'), FakeVM('10.0.0.3')
        got = hammer._restage(src, dst, None, {'preread': True}, log=lambda m: None)
        self.assertEqual(got['stage']['source'], {'bytes': 117674079296, 's': 171.5})
        self.assertEqual(got['preread']['dest'], {'bytes': 49172706547, 's': 1.5})
        for vm in (src, dst):
            staged = next(c for c in vm.said if 'cd /snap/S' in c)
            # the old files go, the snapshot's disk comes back (read-only), then the usual staging
            self.assertLess(staged.index('rm -rf /data/S '), staged.index('mount -o noatime,ro'))
            self.assertLess(staged.index('mount -o noatime,ro'), staged.index(hammer.STAGE))
        self.assertTrue(any('10.0.0.3/32 trust' in c and 'summarize_wal = on' in c for c in src.said))
        self.assertTrue(any('drop_caches' in c for c in dst.said))
        self.assertLess(next(i for i, c in enumerate(src.said) if 'cd /snap/S' in c),
                        next(i for i, c in enumerate(src.said) if 'pg_hba.conf' in c))

    def test_session_restages_before_each_later_lane(self):
        from contextlib import contextmanager
        from unittest import mock

        class FakeVM:
            def __init__(self, ip):
                self.ip = ip

            def ssh(self, command, check=True, timeout=None):
                if 'cd /snap/S' in command or 'xargs -0 -n 64 -P 8 cat' in command:
                    return '1000 1.0 2.0\n'
                return '0/3000028\n' if 'redo_lsn' in command else '1000\n'

        order, cfg = [], config.load(self.CFG)

        @contextmanager
        def step(step_id):
            order.append(step_id)
            yield

        lane = lambda cfg, h, src, dst, driver, lane, *rest: order.append(('ran', lane.get('page_mask'))) or {'t1': 1.0}
        with mock.patch.object(hammer, '_snap_lane', side_effect=lane), \
                mock.patch.object(hammer, '_restage', side_effect=lambda *a, **k: order.append('restaged') or {}), \
                mock.patch.object(hammer, '_start'), mock.patch.object(hammer, '_stop'), \
                mock.patch.object(hammer, 'cap_link'), \
                mock.patch.object(hammer, 'measure_link', return_value={'to_dest': 1.0, 'from_dest': 1.0}):
            facts = {'lanes': {}}
            hammer._snap_session(cfg, cfg.hammerdb, FakeVM('10.0.0.2'), FakeVM('10.0.0.3'), None, None,
                                 lambda m: None, step, SimpleNamespace(on=False), gcp, None, facts, [], None)
        lanes = [x for x in order if x not in ('stage', 'prepare', 'preread')]
        self.assertEqual(lanes, ['lane:pgdelta-inplace-off', ('ran', 'off'), 'restage:pgdelta-inplace-m1', 'restaged',
                                 'lane:pgdelta-inplace-m1', ('ran', 'm1')])
        self.assertEqual(set(facts['lanes']), {'pgdelta-inplace-off', 'pgdelta-inplace-m1'})


class CodeAtLaunch(unittest.TestCase):
    """The code the VMs run is packed at launch, before any VM exists (held-out cell HB, Dec 7: an edit made while
    its VMs started reached them), its hash is logged, and the tarball is gone when the session ends."""

    def test_packed_before_the_vms_and_removed_after(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest import mock
        order, said = [], []

        def pack(path):
            order.append('pack')
            Path(path).write_bytes(b'code')

        def gcloud(*args, check=True):
            order.append(' '.join(args[:3]))
            if args[:3] == ('compute', 'instances', 'create'):
                raise RuntimeError('stop here')
            return subprocess.CompletedProcess(args, 0, '', '')

        cfg = config.load(PageMasks.CFG)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(gcp, '_code_tarball', side_effect=pack), \
                mock.patch.object(gcp, 'gcloud', side_effect=gcloud), \
                mock.patch.object(hammer, 'check_snapshot', return_value={}):
            with self.assertRaisesRegex(RuntimeError, 'stop here'):
                hammer.run(cfg, Path(tmp), log=said.append)
            self.assertFalse(Path(tmp, 'code.tgz').exists())
        self.assertEqual(order[0], 'pack')
        self.assertIn('compute instances create', order)
        self.assertIn('compute instances delete', order)  # the VMs it tried to create are deleted
        self.assertTrue(any(line.startswith('code packed at launch: sha256 ') for line in said), said)


class DeleteVMs(unittest.TestCase):
    def test_a_refused_delete_is_named(self):
        """An expired sign-in made every delete fail while the log said nothing; now each VM left running is named."""
        import subprocess
        from unittest import mock

        def fake(*args, check=True, timeout=None):
            name = args[3]
            if name == 'b':
                return subprocess.CompletedProcess(args, 1, '', 'ERROR: (gcloud.compute.instances.delete) Reauthentication failed.\nmore')
            if name == 'c':
                raise subprocess.TimeoutExpired('gcloud', 5)
            return subprocess.CompletedProcess(args, 0, '', '')

        logged = []
        vms = [SimpleNamespace(name=n, zone='us-central1-a') for n in 'abc']
        with mock.patch.object(gcp, 'gcloud', side_effect=fake):
            left = gcp.delete_vms(vms, logged.append)
        self.assertEqual(left, ['b', 'c'])
        self.assertEqual(len(logged), 2)
        self.assertIn('VM NOT DELETED, still running: b (ERROR: (gcloud.compute.instances.delete) Reauthentication failed.)', logged[0])
        self.assertIn('gcloud compute instances delete b --zone us-central1-a --quiet', logged[0])
        self.assertIn('still running: c', logged[1])
        with mock.patch.object(gcp, 'gcloud', return_value=subprocess.CompletedProcess([], 0, '', '')):
            logged.clear()
            self.assertEqual(gcp.delete_vms(vms, logged.append, zone='z'), [])
        self.assertEqual(logged, [])


class LocalSSD(unittest.TestCase):
    """The local SSD setup: the snapshot restores onto the data disk and is copied onto striped local SSDs."""

    def test_config(self):
        cfg = config.load({**SNAP, 'local_ssds': 16})
        self.assertEqual(cfg.local_ssds, 16)
        for bad in ({'local_ssds': 3},  # not a count an N2 accepts
                    {'local_ssds': 1},  # one disk: nothing to stripe
                    {'local_ssds': 2, 'hammerdb': {**SNAP['hammerdb'], 'warehouses': 4800,
                                                   'snapshot': 'pgd-hdb4800-s0-hdb500gb2729'}}):  # too small
            with self.assertRaises(ValueError, msg=bad):
                config.load({**SNAP, **bad})
        with self.assertRaises(ValueError):  # local SSDs start empty: only a snapshot run can fill them
            config.load({'where': 'gcp', 'local_ssds': 16})

    def test_disk_flags(self):
        flags = hammer.disk_args(config.load({**SNAP, 'local_ssds': 16}), 'vm')
        self.assertIn('source-snapshot=pgd-hdb480-s0-hdb50gb0a31', flags[0])
        self.assertEqual(flags[1:], ['--local-ssd=interface=NVME'] * 16)
        self.assertEqual(len(hammer.disk_args(config.load(SNAP), 'vm')), 1)  # no spare disk, no local SSDs

    def test_provision_stripes_and_moves_the_snapshot(self):
        p = gcp.PROVISION
        self.assertIn('if [ -n "$nvme" ]; then data=/snap; else data=/data; fi', p)
        self.assertLess(p.index('data=/snap'), p.index('mount -o noatime /dev/disk/by-id/google-data $data'))
        self.assertLess(p.index('mdadm --create /dev/md0 --level=0'), p.index('mount -o noatime /dev/md0 /data'))
        self.assertIn('lazy_itable_init=0', p)  # no background zeroing during the measurements

    def test_stage_checks_the_copy(self):
        self.assertIn('/snap/S', hammer.STAGE)
        self.assertIn('exit 1', hammer.STAGE)  # sizes must match
        self.assertLess(hammer.STAGE.index('du -sb'), hammer.STAGE.index('umount /snap'))

    def test_steps_cost_and_limits(self):
        from bench import cost
        from bench.monitor import limits
        cfg = config.load({**SNAP, 'local_ssds': 16})
        ids = [s['id'] for s in steps.plan(cfg)]
        self.assertEqual(ids[:4], ['vms', 'install', 'stage', 'prepare'])
        self.assertNotIn('stage', [s['id'] for s in steps.plan(config.load(SNAP))])
        extra = cost.hourly(cfg) - cost.hourly(config.load(SNAP))
        self.assertAlmostEqual(extra, 2 * 16 * 375 * cost.LOCAL_SSD_MONTHLY / cost.HOURS_PER_MONTH, places=3)
        got = limits.expected('n2-highmem-16', 'pd-ssd', 900, local_ssds=16)
        self.assertEqual(got['disk_mib_s'], 6240)
        self.assertTrue(any('24 or more vCPUs' in n for n in got['notes']))
        self.assertEqual(limits.expected('n2-highmem-16', 'pd-ssd', 900)['disk_mib_s'], 672)  # pd-ssd unchanged


if __name__ == '__main__':
    unittest.main()
