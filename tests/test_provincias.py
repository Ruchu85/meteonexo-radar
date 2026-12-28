import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import municipios
import provincias


def day(date='2027-01-02', prob=0, sky='11', high=10, low=2):
    return {'date': date, 'rainProbability': prob, 'skyCode': sky, 'max': high, 'min': low}


def country(make):
    """Two municipalities in each of the 52 provinces."""
    return {f'{p:02d}{m:03d}': {'daily': {'issued': '2026-12-28T17:31:09', 'days': [make(p, m)]}} for p in range(1, 53) for m in (1, 2)}


class ProvinceSummary(unittest.TestCase):
    def test_conditions_of_a_day(self):
        self.assertEqual(provincias.day_flags(day()), {'dry': True, 'good': True, 'rain': False, 'snow': False})
        self.assertFalse(provincias.day_flags(day(sky='16'))['good'], 'overcast is dry but not good')
        self.assertTrue(provincias.day_flags(day(sky='16'))['dry'])
        self.assertFalse(provincias.day_flags(day(prob=30))['dry'])
        self.assertFalse(provincias.day_flags(day(prob=10, sky='43'))['dry'], 'rain in the sky description')
        self.assertTrue(provincias.day_flags(day(prob=50, sky='26'))['rain'])
        for code in ('33', '36', '71', '74n'):
            self.assertTrue(provincias.day_flags(day(prob=90, sky=code))['snow'], code)
        self.assertFalse(provincias.day_flags(day(sky='81'))['good'], 'fog')

    def test_missing_data_is_not_good_weather(self):
        self.assertIsNone(provincias.day_flags(day(prob=None)))
        self.assertIsNone(provincias.day_flags(day(sky='')))

    def test_counts_per_province(self):
        data = provincias.summary(country(lambda p, m: day(prob=80 if p == 28 and m == 1 else 0, sky='26' if p == 28 and m == 1 else '12', high=10 * m)), 'now')
        self.assertEqual(data['days']['2027-01-02']['28'], {'n': 2, 'dry': 1, 'good': 1, 'rain': 1, 'snow': 0, 'max': 15, 'min': 2, 'sky': '26'})
        self.assertEqual(data['days']['2027-01-02']['08']['good'], 2)

    def test_a_date_without_every_province_is_left_out(self):
        result = country(lambda p, m: day())
        for code in ('28001', '28002'):
            result[code]['daily']['days'][0]['rainProbability'] = None
        self.assertEqual(provincias.summary(result, 'now')['days'], {})

    def test_failure_keeps_the_previous_file(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.assertTrue(municipios.publish_summary(folder, country(lambda p, m: day()), 'first'))
            self.assertFalse(municipios.publish_summary(folder, {}, 'second'))
            self.assertEqual(json.loads((folder / 'provincias.json').read_text(encoding='utf8'))['generatedAt'], 'first')


if __name__ == '__main__':
    unittest.main()
