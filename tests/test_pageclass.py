"""bench/monitor/pageclass.py (owner's yes, December 7, 2026): pages that differ from the old copy, sorted by
whether a WAL-logged change explains them and, if not, by the fields they differ in; and hammerdb.pageclass, the
snapshot lane that runs it in place of a copy."""
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path

from bench import config, hammer
from bench.monitor import pageclass

BLCKSZ = 8192


def heap_page(lsn=0x1000, payload=b'row-data-' * 4):
    """A heap page with one normal tuple: header, a line pointer, the tuple at the page's end."""
    p = bytearray(BLCKSZ)
    tuple_len = 24 + len(payload)
    off = BLCKSZ - ((tuple_len + 7) // 8) * 8
    struct.pack_into('<II', p, 0, lsn >> 32, lsn & 0xFFFFFFFF)
    struct.pack_into('<HHHHH', p, 10, 0, 28, off, BLCKSZ, BLCKSZ | 4)  # flags, lower, upper, special, version
    struct.pack_into('<I', p, 24, off | (1 << 15) | (tuple_len << 17))
    struct.pack_into('<III', p, off, 700, 0, 3)          # xmin, xmax, t_cid
    struct.pack_into('<HHB', p, off + 18, 1, 0x0800, 24)  # infomask2, infomask (XMAX_INVALID), t_hoff
    p[off + 24:off + tuple_len] = payload
    return bytes(p), off


def flip(page, *edits):
    q = bytearray(page)
    for at, x in edits:
        q[at] ^= x
    return bytes(q)


class Classifier(unittest.TestCase):
    def test_regions_and_verdicts(self):
        p, off = heap_page()
        cases = {flip(p, (10, 0x02), (8, 1)): 'header_hints_only',          # PD_PAGE_FULL
                 flip(p, (20, 0x7F), (8, 1)): 'header_hints_only',          # pd_prune_xid
                 flip(p, (off + 21, 0x01), (8, 1)): 'tuple_or_index_hints',  # HEAP_XMIN_COMMITTED
                 flip(p, (off + 8, 0x01), (8, 1)): 'tuple_or_index_hints',   # t_cid
                 flip(p, (100, 0x01), (8, 1)): 'unused_space_only',
                 flip(p, (10, 0x04), (8, 1)): 'other',                      # PD_ALL_VISIBLE is WAL-logged
                 flip(p, (off + 30, 0x01), (8, 1)): 'other',                # the row's data
                 flip(p, (off + 1, 0x01), (8, 1)): 'other',                 # xmin itself
                 flip(p, (5, 0x01)): 'lsn_differs'}
        for q, want in cases.items():
            self.assertEqual(pageclass.verdict(pageclass.regions(q, p, 0)), want)
        self.assertEqual(pageclass.regions(flip(p, (9, 1)), p, 1), {'fsm_page'})

    def test_main_counts_and_levels(self):
        p, off = heap_page(lsn=0x1000)
        src_pages = [p,                                    # identical
                     flip(p, (10, 0x02), (8, 1)),          # excess: header hint
                     flip(p, (off + 21, 0x01), (8, 1)),    # excess: tuple hint
                     flip(p, (100, 1), (8, 1)),            # excess: unused space
                     flip(p, (off + 30, 1), (8, 1)),       # excess: other (data, same LSN)
                     heap_page(lsn=0x9000)[0],             # changed: LSN past the cut
                     flip(p, (off + 31, 1)),               # changed: listed in the WAL summaries
                     p]                                    # new: the old file is shorter
        with tempfile.TemporaryDirectory() as d:
            for side, pages in (('src', src_pages), ('old', [p] * 7)):
                os.makedirs(f'{d}/{side}/base/5')
                Path(f'{d}/{side}/base/5/16384').write_bytes(b''.join(pages))
            Path(f'{d}/changed.tsv').write_text('1663,5,16384,0,6\n')
            Path(f'{d}/names.tsv').write_text('16384,stock\n')
            pageclass.main(['--src', f'{d}/src', '--old', f'{d}/old', '--redo', '0/5000', '--since', '0/800',
                            '--changed', f'{d}/changed.tsv', '--names', f'{d}/names.tsv', '--out', f'{d}/o.json',
                            '--jobs', '1'])
            out = json.loads(Path(f'{d}/o.json').read_text())
        self.assertEqual((out['pages'], out['identical'], out['changed'], out['excess'], out['new']), (8, 1, 2, 4, 1))
        self.assertEqual(list(out['levels_cumulative'].values()), [1, 2, 2, 3])
        self.assertEqual(out['differing_pages_without_mask'], 7)
        self.assertEqual(out['differing_pages_with_level4_mask'], 4)
        self.assertEqual(out['by_relation'][0]['name'], 'stock')
        self.assertEqual(out['excess_by_where'], {'old page last modified in this lane': 4})
        self.assertEqual(out['summary_lsn_disagreements'], {'lsn_only': 1, 'summary_only': 1})


class Lane(unittest.TestCase):
    SNAP = {'where': 'gcp', 'workload': 'hammerdb', 'disk_gb': 900, 'disk_type': 'pd-ssd', 'machine': 'n2-highmem-16',
            'link': 'full', 'methods': ['pgdelta-inplace'],
            'hammerdb': {'snapshot': 'pgd-hdb480-s0-hdb50gb0a31', 'warehouses': 480, 'pageclass': True}}

    def test_config(self):
        self.assertTrue(config.load(self.SNAP).hammerdb['pageclass'])
        self.assertFalse(hammer.DEFAULTS['pageclass'])
        for bad in ({'methods': ['pg_basebackup', 'pgdelta-inplace']},
                    {'hammerdb': {**self.SNAP['hammerdb'], 'pageclass': 'yes'}},
                    {'hammerdb': {'warehouses': 480, 'pageclass': True}}):
            with self.assertRaises(ValueError, msg=bad):
                config.load({**self.SNAP, **bad})

    def test_phase_stops_the_load_streams_the_files_and_classifies(self):
        report = {'differing_pages_without_mask': 10, 'identical': 90}

        class FakeVM:
            def __init__(self, ip, answers):
                self.ip, self.name, self.said, self.answers = ip, 'vm', [], answers

            def ssh(self, command, check=True, timeout=None):
                self.said.append(command)
                for key, value in self.answers:
                    if key in command:
                        return value
                return ''

            def scp_from(self, remote, local):
                Path(local).write_text(json.dumps(report))

        class Driver:
            stopped = []

            def logs(self, name):
                return 'hammerdb log'

            def stop(self, name):
                self.stopped.append(name)

        class Live:
            def __getattr__(self, name):
                return lambda *a, **k: None

        src = FakeVM('10.0.0.2', [('CHECKPOINT', '0/9000028\n'), ('pg_get_wal_summarizer_state', 't\n'),
                                  ('SELECT (SELECT count(*)', '700|10000|1234|0/3000028|0/9000028\n')])
        dst = FakeVM('10.0.0.3', [('pageclass.py', 'selftest 9/9; done\n')])
        timing = {'behind': {'meter': {'band': [0.065, 0.07]}, 'outage_s': 40.0}}
        hammer.time.sleep, sleep = (lambda s: None), hammer.time.sleep
        try:
            with tempfile.TemporaryDirectory() as d:
                driver = Driver()
                got = hammer._pageclass_phase(src, dst, driver, 'pgd-load-x', {'id': 'x', 'method': 'pgdelta-inplace',
                                              'label': 'pgdelta (in place)'}, Path(d), hammer.Monitor({'enabled': False}),
                                              {'redo': '0/3000028', 't': 1.0}, '0/1000000', timing, {'load_start': 0.5},
                                              Live(), log=lambda m: None)
                self.assertEqual((Path(d) / 'lanes/x/hammerdb.log').read_text(), 'hammerdb log')
        finally:
            hammer.time.sleep = sleep
        self.assertEqual(driver.stopped, ['pgd-load-x'])
        self.assertEqual(got['pageclass'], report)
        self.assertAlmostEqual(timing['behind']['at_copy']['share'], 0.07)
        self.assertFalse(timing['behind']['at_copy']['in_band'])
        said = '\n'.join(src.said)
        self.assertIn("end_lsn > '0/3000028' AND start_lsn < '0/9000028'", said)  # the blocks from the cut to the stop
        self.assertIn('pg_ctl -D /data/S -m fast', said)                          # the source stopped before its files go
        self.assertLess(said.index('pg_ctl -D /data/S -m fast'), said.index('pipe.py send 10.0.0.3 7000'))
        self.assertTrue(any('pipe.py recv 7000 | tar -C /data/pc -xf -' in c for c in dst.said))
        run = next(c for c in dst.said if 'pageclass.py' in c)
        self.assertIn('--old /data/S --redo 0/3000028 --since 0/1000000', run)


if __name__ == '__main__':
    unittest.main()
