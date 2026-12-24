"""Diskstats parsing for the SW24 night disk series.

Linux ``/proc/diskstats`` is the only source under test. Sectors stay 512-byte
units, kernel times stay milliseconds until a later delta converts them, and
discard/flush appear only when the row is long enough.
"""
import unittest

from watch_dog.metrics.rates import DISKSTATS_SECTOR_BYTES, parse_diskstats


NIGHT_SECONDS = 37_200
SATA_SSD_BYTES = 480 * 1024 ** 3
APT_BYTES = 527 * 1024 * 1024


def _diskstats(name, reads=0, read_sectors=0, read_ms=0, writes=0, write_sectors=0, write_ms=0,
               inflight=0, io_ms=0, weighted_ms=0, discard=None, flush=None):
    fields = [
        8, 0, name, reads, 0, read_sectors, read_ms, writes, 0, write_sectors, write_ms,
        inflight, io_ms, weighted_ms,
    ]
    if discard is not None or flush is not None:
        count, spent = discard if discard is not None else (0, 0)
        fields.extend((count, 0, 0, spent))
    if flush is not None:
        fields.extend(flush)
    return ' '.join(str(item) for item in fields)


class Sw24DiskstatsParseTests(unittest.TestCase):
    def test_linux7_sata_row_keeps_discard_flush_and_512_byte_sectors(self):
        text = _diskstats(
            'sda', reads=12, read_sectors=8, read_ms=15, writes=40, write_sectors=80,
            write_ms=200, inflight=1, io_ms=210, weighted_ms=220,
            discard=(3, 9), flush=(4, 11))
        parsed = dict(parse_diskstats(text))
        self.assertEqual(set(parsed), {'sda'})
        counters = parsed['sda']
        self.assertEqual(DISKSTATS_SECTOR_BYTES, 512)
        self.assertEqual(counters['read_bytes'], 8 * 512)
        self.assertEqual(counters['write_bytes'], 80 * 512)
        self.assertEqual(counters['read_time'], 15)
        self.assertEqual(counters['write_time'], 200)
        self.assertEqual(counters['in_flight'], 1)
        self.assertEqual(counters['io_time'], 210)
        self.assertEqual(counters['weighted_time'], 220)
        self.assertEqual(counters['discard_count'], 3)
        self.assertEqual(counters['discard_time'], 9)
        self.assertEqual(counters['flush_count'], 4)
        self.assertEqual(counters['flush_time'], 11)

    def test_short_kernel_row_does_not_invent_discard_or_flush(self):
        parsed = dict(parse_diskstats(_diskstats('sda', writes=2, write_sectors=4, write_ms=5)))
        self.assertNotIn('discard_count', parsed['sda'])
        self.assertNotIn('discard_time', parsed['sda'])
        self.assertNotIn('flush_count', parsed['sda'])
        self.assertNotIn('flush_time', parsed['sda'])

    def test_partition_and_parent_stay_separate_rows(self):
        text = '\n'.join((
            _diskstats('sda', writes=10, write_sectors=100, write_ms=50, discard=(1, 2), flush=(1, 1)),
            _diskstats('sda1', writes=4, write_sectors=40, write_ms=20, discard=(0, 0), flush=(0, 0)),
        ))
        parsed = dict(parse_diskstats(text))
        self.assertEqual(set(parsed), {'sda', 'sda1'})
        self.assertEqual(parsed['sda']['write_bytes'], 100 * 512)
        self.assertEqual(parsed['sda1']['write_bytes'], 40 * 512)
        self.assertNotEqual(
            parsed['sda']['write_bytes'],
            parsed['sda']['write_bytes'] + parsed['sda1']['write_bytes'])

    def test_bad_short_and_duplicate_rows_are_skipped(self):
        text = '\n'.join((
            _diskstats('sda', writes=4, write_sectors=8),
            '8 1 bad x 0 0 0 0 0 0 0 0 0 0',
            '8 2 short 1 2 3',
            _diskstats('sda', writes=9, write_sectors=18),
            'not-a-document',
        ))
        parsed = parse_diskstats(text)
        self.assertEqual([name for name, _counters in parsed], ['sda'])
        self.assertEqual(parsed[0][1]['write_count'], 4)
        self.assertEqual(parse_diskstats(''), [])
        self.assertIsNone(parse_diskstats(None))

    def test_apt_burst_of_527_mib_is_an_exact_sector_count(self):
        sectors = APT_BYTES // 512
        self.assertEqual(APT_BYTES, 527 * 1024 * 1024)
        self.assertEqual(sectors * 512, APT_BYTES)
        parsed = dict(parse_diskstats(_diskstats(
            'sda', writes=1_054, write_sectors=sectors, write_ms=5,
            discard=(0, 0), flush=(1, 1))))
        self.assertEqual(parsed['sda']['write_bytes'], APT_BYTES)
        self.assertEqual(parsed['sda']['write_time'], 5)
        self.assertLess(APT_BYTES, SATA_SSD_BYTES)
        self.assertEqual(NIGHT_SECONDS, 37_200)


if __name__ == '__main__':
    unittest.main()
