"""Column placement for Metrics/Processes charts on synthetic windows.

Windows are half-open [bucket_start, bucket_end). A column is painted only
when the window shares at least one second with it. Stored min/max describe
the whole window and do not locate the peak inside that span, so an
overlapped column keeps the window max. That is a display convention, not
evidence that the peak sat in the partial tail.
"""
import unittest

from watch_dog.metrics.screen import column_chart


WIDTH = 15
HEIGHT = 5
NOW = 60
COLUMN = 10
# width 15 leaves a 6-column plot after the 8-column gutter and axis.
# now=60 and 10s columns put the origin at 0: [0,10) .. [50,60).


def _window(start, end, value=55.0):
    return {
        'bucket_start': start,
        'bucket_end': end,
        'bucket_seconds': end - start,
        'min': value,
        'max': value,
    }


def _plot(windows, now=NOW, column_seconds=COLUMN, aligned=False):
    lines, caption = column_chart(
        windows, WIDTH, HEIGHT, 'percent', now=now, column_seconds=column_seconds,
        aligned=aligned)
    rows = [str(line).split('|', 1)[1] for line in lines if '|' in str(line)]
    return rows, caption


def _drawn(windows, **kwargs):
    rows, caption = _plot(windows, **kwargs)
    if not rows:
        return [], caption, rows
    drawn = [index for index, char in enumerate(rows[-1]) if char in '█_']
    return drawn, caption, rows


class ChartSpanPlacementTests(unittest.TestCase):
    def test_seven_second_window_keeps_the_one_second_tail(self):
        drawn, caption, rows = _drawn([_window(14, 21)])
        self.assertTrue(rows)
        self.assertEqual(len(rows[-1]), 6)
        self.assertIn('55%', caption)
        self.assertEqual(drawn, [1, 2])

    def test_strict_touch_at_a_column_edge_does_not_paint_the_neighbour(self):
        left, _caption, _rows = _drawn([_window(10, 20, 40.0)])
        right, _caption, _rows = _drawn([_window(20, 30, 41.0)])
        last_inside, _caption, _rows = _drawn([_window(19, 20, 42.0)])
        first_inside, _caption, _rows = _drawn([_window(20, 21, 43.0)])
        self.assertEqual(left, [1])
        self.assertEqual(right, [2])
        self.assertEqual(last_inside, [1])
        self.assertEqual(first_inside, [2])

    def test_window_at_the_very_end_stays_in_the_last_column(self):
        closed, caption, _rows = _drawn([_window(50, 60, 33.0)])
        last_second, _caption, _rows = _drawn([_window(59, 60, 34.0)])
        clipped, _caption, _rows = _drawn([_window(58, 70, 35.0)])
        self.assertIn('33%', caption)
        self.assertEqual(closed, [5])
        self.assertEqual(last_second, [5])
        self.assertEqual(clipped, [5])

    def test_seven_versus_ten_second_columns(self):
        inside, _caption, _rows = _drawn([_window(0, 7, 21.0)])
        ends_on_edge, _caption, _rows = _drawn([_window(3, 10, 22.0)])
        crosses, _caption, _rows = _drawn([_window(7, 14, 23.0)])
        self.assertEqual(inside, [0])
        self.assertEqual(ends_on_edge, [0])
        self.assertEqual(crosses, [0, 1])

    def test_fifty_nine_versus_sixty_seconds(self):
        almost, _caption, _rows = _drawn([_window(0, 59, 18.0)])
        full, _caption, _rows = _drawn([_window(0, 60, 19.0)])
        last_only, _caption, _rows = _drawn([_window(59, 60, 20.0)])
        self.assertEqual(almost, [0, 1, 2, 3, 4, 5])
        self.assertEqual(full, [0, 1, 2, 3, 4, 5])
        self.assertEqual(last_only, [5])

    def test_sixty_second_columns_split_only_after_a_shared_second(self):
        # Six 60s columns ending at 360. Origin stays 0.
        now = 360
        almost, _caption, rows = _drawn(
            [_window(0, 59, 11.0)], now=now, column_seconds=60)
        touch, _caption, _rows = _drawn(
            [_window(0, 60, 12.0)], now=now, column_seconds=60)
        crosses, _caption, _rows = _drawn(
            [_window(59, 61, 13.0)], now=now, column_seconds=60)
        self.assertEqual(len(rows[-1]), 6)
        self.assertEqual(almost, [0])
        self.assertEqual(touch, [0])
        self.assertEqual(crosses, [0, 1])

    def test_unaligned_origin_uses_real_interval_overlap(self):
        # Processes keeps the viewport relative to now. now=65, 10s columns,
        # plot of 6: origin=5, columns [5,15) .. [55,65).
        drawn, caption, rows = _drawn([_window(14, 21)], now=65)
        self.assertEqual(len(rows[-1]), 6)
        self.assertIn('55%', caption)
        self.assertEqual(drawn, [0, 1])

    def test_aligned_partial_last_column_keeps_a_crossing_window(self):
        # Metrics snaps to the epoch grid and still ends at now=65.
        drawn, caption, rows = _drawn([_window(59, 65, 44.0)], now=65, aligned=True)
        self.assertEqual(len(rows[-1]), 6)
        self.assertIn('44%', caption)
        self.assertEqual(drawn, [4, 5])


if __name__ == '__main__':
    unittest.main()
