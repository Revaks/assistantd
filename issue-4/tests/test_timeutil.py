import unittest
from assistantd.timeutil import parse_duration


class ParseDuration(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(parse_duration('90s'), 90)
        self.assertEqual(parse_duration('2h'), 7200)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            parse_duration('-5m')
