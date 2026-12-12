from datetime import datetime
import unittest
from koukou.forward_records import CHINA
from koukou.summary_window import (
    MAX_SUMMARY_MINUTES,
    format_summary_window,
    format_window_range,
    is_rolling_window,
    parse_summary_window,
)


class SummaryWindowTests(unittest.TestCase):
    def test_parses_single_and_combined_units(self):
        cases = [
            ('3', 4320),
            ('3d', 4320),
            ('3D', 4320),
            ('3 d', 4320),
            ('3day', 4320),
            ('3days', 4320),
            ('3天', 4320),
            ('3日', 4320),
            ('3d3h', 4500),
            ('3d 3h', 4500),
            ('3天3小时', 4500),
            ('3天 3时', 4500),
            ('2h18min', 138),
            ('2h 18min', 138),
            ('2hr 18mins', 138),
            ('2hour 18minute', 138),
            ('2hours 18minutes', 138),
            ('2小时18分', 138),
            ('2小时18分钟', 138),
            ('90min', 90),
            ('90m', 90),
            ('2d28h', 4560),
            ('30d', MAX_SUMMARY_MINUTES),
            ('1m', 1),
            ('3d！', 4320),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_summary_window(raw), expected)

    def test_empty_or_punctuation_returns_none(self):
        for raw in ('', '   ', '\t\n', '。！', '!~～，,', None):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_summary_window(raw))

    def test_invalid_inputs_raise_value_error(self):
        invalid = [
            '30d1h',
            '30d1m',
            0,
            '0',
            '0d',
            '0h0m',
            '3x',
            '3 4',
            '3 4h',
            '3d 4',
            '1.5h',
            '-3',
            '-3h',
            'abc',
            True,
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    parse_summary_window(raw)

    def test_format_summary_window_normalizes_to_non_zero_parts(self):
        self.assertEqual(format_summary_window(4320), '3 天')
        self.assertEqual(format_summary_window(4560), '3 天 4 小时')
        self.assertEqual(format_summary_window(138), '2 小时 18 分钟')
        self.assertEqual(format_summary_window(90), '1 小时 30 分钟')
        self.assertEqual(format_summary_window(1), '1 分钟')
        with self.assertRaises(ValueError):
            format_summary_window(0)
        with self.assertRaises(ValueError):
            format_summary_window(True)

    def test_is_rolling_window(self):
        for raw in ('3', '30', '', '   ', '。！', '3！', None):
            with self.subTest(raw=raw):
                self.assertFalse(is_rolling_window(raw))
        for raw in ('3d', '2h18min', '3天', '3d 3h', '3d3h！'):
            with self.subTest(raw=raw):
                self.assertTrue(is_rolling_window(raw))

    def test_format_window_range_same_day_and_cross_day(self):
        same_start = datetime.fromisoformat('2026-12-12T10:41:00+08:00').timestamp()
        same_end = datetime.fromisoformat('2026-12-12T12:59:00+08:00').timestamp()
        self.assertEqual(format_window_range(same_start, same_end), '2026年12月12日 10:41-12:59')

        cross_start = datetime.fromisoformat('2026-12-11T22:00:00+08:00').timestamp()
        cross_end = datetime.fromisoformat('2026-12-12T01:30:00+08:00').timestamp()
        self.assertEqual(format_window_range(cross_start, cross_end), '2026年12月11日 22:00 ~ 2026年12月12日 01:30')


if __name__ == '__main__':
    unittest.main()
