import unittest

from watch_dog.metrics.config import Stage, effective_stages, load_metrics_config
from watch_dog.metrics.retention import aggregate, deletable, parent_closed, steady_points


class RetentionRuleTests(unittest.TestCase):
    def test_aggregate_keeps_peaks_count_and_a_real_zero(self):
        self.assertEqual(aggregate([(2, 8, 10, 2), (20, 20, 20, 1)]), (2, 20, 30, 3))
        self.assertEqual(30 / 3, 10)
        self.assertEqual(aggregate([(0, 0, 0, 1), (0, 5, 5, 1)])[0], 0)
        self.assertIsNone(aggregate([]))

    def test_age_boundary_is_closed_when_the_window_has_ended(self):
        self.assertTrue(parent_closed(0, 20, 120, 100))
        self.assertFalse(parent_closed(20, 20, 120, 100))

    def test_deletion_keeps_a_child_whose_coarser_window_is_still_inside_retention(self):
        profile = (Stage(0, 10), Stage(0, 40))
        self.assertTrue(deletable(0, 40, profile, 120, 50))
        self.assertFalse(deletable(40, 20, profile, 120, 50))

    def test_default_year_matches_the_storage_table_when_edges_align(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog-metrics.toml'
            path.write_text('# defaults\n', encoding='utf-8')
            stages = load_metrics_config(path).storage.stages
        five = effective_stages(5, stages)
        minute = effective_stages(60, stages)
        self.assertEqual(steady_points(five, 31536000), 47760)
        self.assertEqual(steady_points(minute, 31536000), 42000)


if __name__ == '__main__':
    unittest.main()
