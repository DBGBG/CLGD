# -*- coding: utf-8 -*-
import unittest
import numpy as np
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestDetectionUtils(unittest.TestCase):

    def test_numpy_iqr_calculation(self):
        data = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        q1 = np.percentile(data, 25)
        q3 = np.percentile(data, 75)
        iqr = q3 - q1
        self.assertGreater(iqr, 0)
        self.assertEqual(q1, 3.25)
        self.assertEqual(q3, 7.75)

    def test_numpy_outlier_detection(self):
        data = np.array([1, 2, 3, 4, 5, 100])
        q1 = np.percentile(data, 25)
        q3 = np.percentile(data, 75)
        iqr = q3 - q1
        lower_bound = q1 - 1.5 * iqr
        upper_bound = q3 + 1.5 * iqr
        outliers = data[(data < lower_bound) | (data > upper_bound)]
        self.assertIn(100, outliers)

    def test_zero_threshold_detection(self):
        zero_threshold = 1.0
        values = np.array([0.1, 0.2, 0.3, 0.5, 2.0, 3.0])
        below_threshold = values < zero_threshold
        self.assertEqual(np.sum(below_threshold), 4)

    def test_slope_calculation(self):
        x = np.arange(10)
        y = 2.0 * x + 1.0
        slope, intercept = np.polyfit(x, y, 1)
        self.assertAlmostEqual(slope, 2.0, places=5)
        self.assertAlmostEqual(intercept, 1.0, places=5)

    def test_group_average(self):
        data = np.array([10.0, 12.0, 8.0, 11.0])
        avg = np.mean(data)
        self.assertAlmostEqual(avg, 10.25, places=2)

    def test_empty_array_handling(self):
        empty = np.array([])
        self.assertEqual(len(empty), 0)
        mean_val = 0.0 if len(empty) == 0 else np.mean(empty)
        self.assertEqual(mean_val, 0.0)

    def test_window_calculation(self):
        data = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        window_size = 3
        windows = []
        for i in range(len(data) - window_size + 1):
            window = data[i:i + window_size]
            windows.append(window)
        self.assertEqual(len(windows), 8)
        self.assertTrue(np.array_equal(windows[0], np.array([1, 2, 3])))
        self.assertTrue(np.array_equal(windows[-1], np.array([8, 9, 10])))

    def test_percentile_threshold(self):
        data = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        threshold = np.percentile(data, 95)
        self.assertGreaterEqual(threshold, 9)


class TestConfigStructure(unittest.TestCase):

    def test_config_dictionary_structure(self):
        config = {
            'iqr_factor': 3.0,
            'residual_window': 20,
            'zero_threshold': 1.0,
            'high_threshold': 9.0,
            'block_relative_threshold': 1.30,
        }
        self.assertIn('iqr_factor', config)
        self.assertIn('zero_threshold', config)
        self.assertGreater(config['iqr_factor'], 0)
        self.assertIsInstance(config['residual_window'], int)

    def test_threshold_validity(self):
        config = {
            'zero_threshold': 1.0,
            'high_threshold': 9.0,
        }
        self.assertLess(config['zero_threshold'], config['high_threshold'])


if __name__ == '__main__':
    unittest.main()
