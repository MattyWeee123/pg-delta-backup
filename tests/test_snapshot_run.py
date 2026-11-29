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


def run_warm_up(share_at, **opts):
    """warm_up with readings share_at(minutes since start); returns (result, minutes when on_baseline ran)."""
    c = Clock()
    start = c.now
    h = {'change_target': 0.10, 'meter_minutes': 2.0, 'before_minutes': 5.0, 'warmup_max_minutes': 120.0, **opts}
    baseline = []
    result = hammer.warm_up(lambda: (share_at((c.now - start) / 60), 123), h, log=lambda m: None,
                            on_baseline=lambda: baseline.append((c.now - start) / 60), clock=c.clock, sleep=c.sleep)
    return result, baseline


class SnapshotRun(unittest.TestCase):
    def test_config(self):
        cfg = config.load(SNAP)
        self.assertEqual(cfg.hammerdb['change_target'], 0.10)
        self.assertEqual(cfg.spare_disk_gb, 0)
        for bad in ({'methods': ['pg_basebackup', 'pgdelta']},  # a new copy beside the old one won't fit
                    {'repeats': 2}, {'spare_disk_gb': 100},
                    {'hammerdb': {**SNAP['hammerdb'], 'case': 'upgrade'}},
                    {'hammerdb': {**SNAP['hammerdb'], 'change_target': 1.5}},
                    {'hammerdb': {**SNAP['hammerdb'], 'snapshot': 'Bad Name'}},
                    {'hammerdb': {**SNAP['hammerdb'], 'save_snapshots': True}}):
            with self.assertRaises(ValueError, msg=bad):
                config.load({**SNAP, **bad})

    def test_warm_up_predicts_the_crossing(self):
        # 1% a minute: readings at 2 and 4 minutes; the copy is due at 10, the baseline starts at 5
        result, baseline = run_warm_up(lambda m: m / 100)
        self.assertEqual(result['reason'], 'predicted')
        self.assertEqual(result['copy_s'], 600.0)
        self.assertEqual([r['s'] for r in result['readings']], [120.0, 240.0])
        self.assertEqual(baseline, [5.0])
        self.assertEqual(result['checkpoint_free_s'], 360.0)  # no forced checkpoint in the last 6 minutes
        self.assertAlmostEqual(result['predicted_share'], 0.10)

    def test_warm_up_starts_at_once_past_the_target(self):
        result, baseline = run_warm_up(lambda m: 0.3)  # already 30% at the first reading
        self.assertEqual((result['reason'], result['copy_s'], baseline), ('reached', 120.0, [2.0]))

    def test_warm_up_gives_up(self):
        result, baseline = run_warm_up(lambda m: 0.0, warmup_max_minutes=10.0)
        self.assertEqual(result['reason'], 'gave up')
        self.assertLessEqual(result['copy_s'], 600.0)
        self.assertEqual(len(baseline), 1)

    def test_warm_up_slowing_curve_starts_early_not_late(self):
        import math
        curve = lambda m: 0.3 * (1 - math.exp(-m / 30))  # bends down: the straight line overestimates the rate
        result, _ = run_warm_up(curve)
        self.assertEqual(result['reason'], 'predicted')
        self.assertLess(curve(result['copy_s'] / 60), 0.10)  # a little under the target, not over
        self.assertGreater(curve(result['copy_s'] / 60), 0.09)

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
