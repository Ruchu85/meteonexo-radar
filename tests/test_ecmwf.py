import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ecmwf

UTC = timezone.utc
RUN = datetime(2026, 12, 28, 0, tzinfo=UTC)


def towns():
    """Madrid and Santa Cruz de Tenerife: one per time zone."""
    return {'codes': ['28079', '38038'], 'lat': np.array([40.42, 28.47]), 'lng': np.array([-3.7, -16.25]), 'alt': np.array([657.0, 4.0]),
            'canary': np.array([False, True]), 'slugs': {'madrid': 0, 'santa-cruz-de-tenerife': 1}, 'home': ['madrid']}


def store(rain_at=None, temperature=10.0, last=192):
    """A flat forecast: clear sky, 10 degrees, and rain only in the block that ends at `rain_at` hours."""
    n, data = 2, {'run': ecmwf.iso(RUN), 'win': {}, 'prob': {}, 'trend': {}}
    flat = lambda v: np.full(n, v, dtype=np.float32)
    previous = -6
    for step in [-3, 0] + ecmwf.steps_between(0, last):
        wet = step == rain_at
        data['win'][ecmwf.iso(RUN + timedelta(hours=step))] = {
            'mx': flat(temperature + 3), 'mn': flat(temperature - 3), 't': flat(temperature), 'rh': flat(70), 'u': flat(0), 'v': flat(-5),
            'gust': flat(10), 'lc': flat(1 if wet else 0), 'mc': flat(0), 'hc': flat(0), 'cape': flat(0),
            'p': flat(80 if wet else 0), 'mm': flat(6 if wet else 0), 'len': np.float32(step - previous)}
        previous = step
    for i in range(8):
        day = (RUN + timedelta(days=i)).date().isoformat()
        wet = rain_at is not None and (RUN + timedelta(hours=rain_at - 1)).date().isoformat() == day
        data['prob'][day] = flat(85 if wet else 0)
    for i in range(7, 15):
        data['trend'][(RUN + timedelta(days=i)).date().isoformat()] = {
            'p': flat(20), 'mm': flat(0.4), 'max': flat(12), 'min': flat(4), 'maxLow': flat(9), 'maxHigh': flat(15), 'cloud': flat(0.5)}
    return data


def result(**options):
    out = {}
    for zone in (False, True):
        out.update(ecmwf.entries(ecmwf.forecast(store(**options), towns(), zone), ecmwf.iso(RUN), ecmwf.iso(RUN)))
    return out


class NamesAndCodes(unittest.TestCase):
    def test_step_suffixes_are_the_same_quantity(self):
        self.assertEqual([ecmwf.base_name(p) for p in ('mx2t3', 'mn2t6', '10fg3', '10fg', '2t')], ['mx2t', 'mn2t', '10fg', '10fg', '2t'])

    def test_every_code_has_a_description(self):
        for base in range(11, 18):
            for rain in ((False, False, False), (True, False, False), (False, True, False), (True, True, False), (False, False, True), (True, False, True)):
                heavy, snow, storm = (np.array([v]) for v in rain)
                for wet in (True, False):
                    text = ecmwf.describe(ecmwf.with_rain(np.array([base]), np.array([wet]), heavy, snow, storm)[0])
                    self.assertEqual(' con ' in text, wet)
        self.assertEqual(ecmwf.describe(26), 'Cubierto con lluvia')
        self.assertEqual(ecmwf.describe(43), 'Intervalos nubosos con lluvia d\u00e9bil')

    def test_wind_direction_is_where_it_comes_from(self):
        u, v = np.array([0, -5, 0, 5]), np.array([-5, 0, 5, 0])
        self.assertEqual([ecmwf.WINDS[i] for i in ecmwf.compass(u, v)], ['N', 'E', 'S', 'O'])

    def test_probability_steps_keep_the_doubt(self):
        self.assertEqual(ecmwf.fives(np.array([0, 2, 4, 48, 98, 100])), [0, 2, 5, 50, 95, 100])

    def test_humidity_and_clouds(self):
        self.assertAlmostEqual(float(ecmwf.humidity(np.array(10.0), np.array(10.0))), 100, places=3)
        self.assertEqual(ecmwf.as_share(np.array([0, 50.0, 100.0])).tolist(), [0, .5, 1])
        # Thin high cloud never makes an overcast sky.
        self.assertEqual(int(ecmwf.cloud_code(np.array(0.0), np.array(0.0), np.array(1.0))), 17)


class GridPoint(unittest.TestCase):
    def test_a_coastal_town_takes_a_land_point_at_its_height(self):
        grid = {'Ni': 3600, 'Nj': 1801, 'latitudeOfFirstGridPointInDegrees': 90.0, 'longitudeOfFirstGridPointInDegrees': 180.0, 'iDirectionIncrementInDegrees': 0.1}
        places = {'lat': np.array([40.0]), 'lng': np.array([-3.7]), 'alt': np.array([0.0])}
        height, land = np.zeros(3600 * 1801), np.zeros(3600 * 1801)
        centre = 500 * 3600 + 1763
        land[centre + 1] = 1
        self.assertEqual(int(ecmwf.nearest_points(places, grid, height, land)[0]), centre + 1)
        land[:] = 1
        self.assertEqual(int(ecmwf.nearest_points(places, grid, height, land)[0]), centre)
        height[centre] = 1500   # a summit next to a town at sea level
        self.assertNotEqual(int(ecmwf.nearest_points(places, grid, height, land)[0]), centre)


class Forecast(unittest.TestCase):
    def test_fifteen_consecutive_days_and_hours_without_gaps(self):
        for code, entry in result().items():
            days = entry['daily']['days']
            self.assertEqual([d['date'] for d in days], [(RUN + timedelta(days=i)).date().isoformat() for i in range(15)], code)
            self.assertEqual([bool(d.get('trend')) for d in days], [False] * 8 + [True] * 7)
            # The margin starts on the eighth day, still in detail, and holds its maximum.
            self.assertEqual(['maxLow' in d for d in days], [False] * 7 + [True] * 8)
            self.assertEqual((days[7]['maxLow'], days[7]['max'], days[7]['maxHigh'], len(days[7]['periods'])), (9, 13, 15, 4))
            at = entry['hourly']['at']
            self.assertEqual(at, sorted(set(at)))
            self.assertEqual(at[24:72], list(range(24, 72)))
            self.assertEqual(set(np.diff(at[72:]).tolist()), {3})
            self.assertTrue(all(len(v) == len(at) for v in entry['hourly'].values() if isinstance(v, list)))
            self.assertEqual((days[1]['max'], days[1]['min'], days[1]['sky'], len(days[1]['periods'])), (13, 7, 'Despejado', 4))
            self.assertEqual((days[1]['windSpeed'], days[1]['windDirection'], days[1]['gust']), (18, 'N', 36))

    def test_rain_shows_in_its_block_and_in_the_day(self):
        madrid = result(rain_at=39)['28079']   # 12-15 UTC of the second day: 13-16 in Madrid
        day, hours = madrid['daily']['days'][1], madrid['hourly']
        self.assertEqual((day['rainProbability'], day['rainMm']), (85, 6))
        self.assertIn('lluvia', day['sky'])
        self.assertGreaterEqual(day['rainProbability'], max(p['rainProbability'] for p in day['periods']))
        self.assertEqual([a - 24 for a, p in zip(hours['at'], hours['rain']) if p], [13, 14, 15])
        self.assertAlmostEqual(sum(hours['mm']), 6)

    def test_a_rainy_day_without_a_clear_moment_shows_rain_in_its_likeliest_part(self):
        data = store(rain_at=39)
        for block in data['win'].values():
            block['p'] = np.minimum(block['p'], 30)
        madrid = ecmwf.entries(ecmwf.forecast(data, towns(), False), ecmwf.iso(RUN), ecmwf.iso(RUN))['28079']
        day, hours = madrid['daily']['days'][1], madrid['hourly']
        self.assertEqual([p['period'] for p in day['periods'] if 'lluvia' in p['sky']], ['12-18'])
        self.assertEqual([a - 24 for a, sky in zip(hours['at'], hours['sky']) if abs(sky) > 17], [13, 14, 15])

    def test_a_day_with_a_part_drawn_with_rain_is_drawn_with_rain(self):
        data = store(rain_at=39)
        for block in data['win'].values():
            block['p'] = np.minimum(block['p'], 40)
        for share in data['prob'].values():
            np.minimum(share, 45, out=share)
        day = ecmwf.entries(ecmwf.forecast(data, towns(), False), ecmwf.iso(RUN), ecmwf.iso(RUN))['28079']['daily']['days'][1]
        self.assertEqual((day['rainProbability'], [p['period'] for p in day['periods'] if 'lluvia' in p['sky']]), (45, ['12-18']))
        self.assertIn('lluvia', day['sky'])

    def test_the_hour_shared_by_two_days_follows_its_own_day(self):
        madrid = result(rain_at=48)['28079']   # 21-24 UTC of the second day: 22-01 in Madrid
        hours, days = madrid['hourly'], madrid['daily']['days']
        self.assertEqual([a - 24 for a, p in zip(hours['at'], hours['rain']) if p], [22, 23])
        self.assertAlmostEqual(sum(hours['mm']), 6)
        self.assertEqual((days[1]['rainMm'], days[2]['rainMm'], days[2]['rainProbability']), (6, 0, 0))

    def test_the_day_is_rain_or_snow_like_the_part_that_shows_it(self):
        data = store(rain_at=39)
        cold = data['win'][ecmwf.iso(RUN + timedelta(hours=45))]
        cold.update(t=np.full(2, -4, np.float32), p=np.full(2, 20, np.float32), mm=np.full(2, 9, np.float32))
        day = ecmwf.entries(ecmwf.forecast(data, towns(), False), ecmwf.iso(RUN), ecmwf.iso(RUN))['28079']['daily']['days'][1]
        self.assertEqual([p['period'] for p in day['periods'] if 'lluvia' in p['sky']], ['12-18'])
        self.assertIn('lluvia', day['sky'])

    def test_the_wind_of_a_day_is_the_strongest_of_its_own_hours(self):
        for end in (48, 96):   # 01 of the next day in Madrid, with one-hour and with three-hour columns
            data = store()
            data['win'][ecmwf.iso(RUN + timedelta(hours=end))]['u'] = np.full(2, -20, np.float32)
            entry = ecmwf.entries(ecmwf.forecast(data, towns(), False), ecmwf.iso(RUN), ecmwf.iso(RUN))['28079']
            days, hours = entry['daily']['days'], entry['hourly']
            for i, day in enumerate(days[:8]):
                own = [w for a, w in zip(hours['at'], hours['wind']) if a // 24 == i]
                self.assertEqual(day['windSpeed'], max(own), (end, day['date']))
                self.assertEqual(max(p['windSpeed'] for p in day['periods']), max(own))
                self.assertGreaterEqual(day['gust'], day['windSpeed'])
            self.assertEqual((days[end // 24]['windSpeed'], days[end // 24]['windDirection']), (74, 'E'))
            self.assertLess(days[end // 24 - 1]['windSpeed'], 60)

    def test_a_missed_long_run_goes_first(self):
        at = lambda hour: RUN + timedelta(hours=hour)
        self.assertEqual(ecmwf.runs_needed(at(18), {'long': ecmwf.iso(at(12))}), [at(18)])
        self.assertEqual(ecmwf.runs_needed(at(18), {'long': ecmwf.iso(at(0))}), [at(12), at(18)])
        self.assertEqual(ecmwf.runs_needed(at(6), {'long': ''}), [at(0), at(6)])
        self.assertEqual(ecmwf.runs_needed(at(12), {'long': ''}), [at(12)])

    def test_night_hours_are_marked(self):
        hours = result()['28079']['hourly']
        self.assertTrue(all((sky < 0) == (at % 24 < 8 or at % 24 >= 18) for at, sky in zip(hours['at'][24:48], hours['sky'][24:48]) if at % 24 not in (8, 17)))

    def test_a_day_the_run_does_not_finish_is_left_out(self):
        dates = [d['date'] for d in result(last=138)['28079']['daily']['days'] if not d.get('trend')]
        self.assertEqual(dates[-1], '2027-01-01')

    def test_in_the_cold_it_never_feels_warmer_than_the_minimum(self):
        for entry in result(temperature=5).values():
            self.assertTrue(all(d['feelsMin'] <= d['min'] for d in entry['daily']['days'] if 'feelsMin' in d))

    def test_cold_rain_is_snow(self):
        day = result(rain_at=39, temperature=-2)['28079']['daily']['days'][1]
        self.assertIn('nieve', day['sky'])


class Publishing(unittest.TestCase):
    def test_bad_values_and_missing_towns_are_not_published(self):
        with mock.patch.object(ecmwf, 'MIN_PLACES', 2):
            good = result()
            self.assertEqual(ecmwf.problems(good, ['28079', '38038']), [])
            self.assertTrue(ecmwf.problems({'28079': good['28079']}, ['28079', '38038']))
            good['28079']['daily']['days'][0]['max'] = 285
            self.assertTrue(ecmwf.problems(good, ['28079', '38038']))

    def test_store_survives_a_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'store.npz'
            ecmwf.save_store(path, {**store(), 'long': 'x'})
            back = ecmwf.load_store(path, 2)
            self.assertEqual((back['run'], back['long'], len(back['win']), len(back['trend'])), (ecmwf.iso(RUN), 'x', len(store()['win']), 8))
            self.assertIsNone(ecmwf.load_store(path, 3)['run'])   # another list of towns: start again

    def test_files_replace_the_previous_ones(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch('provincias.MIN_PROVINCES', 2):
            for _ in range(2):
                ecmwf.publish(Path(folder), result(), towns(), ecmwf.iso(RUN), ecmwf.iso(RUN))
            root = Path(folder) / 'prevision'
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['prevision'])
            self.assertEqual(json.loads((root / 'index.json').read_text())['count'], 2)
            home = json.loads((root / 'portada.json').read_text(encoding='utf8'))['cities']
            self.assertEqual((list(home), len(home['madrid']['days'])), (['madrid'], 8))
            self.assertEqual(['periods' in d for d in home['madrid']['days']], [True] * 3 + [False] * 5)
            self.assertEqual(json.loads((root / 'municipios' / '38038.json').read_text(encoding='utf8'))['source'], 'ECMWF')


class PublishedPlaces(unittest.TestCase):
    def test_list_of_towns(self):
        places = ecmwf.load_places()
        self.assertGreaterEqual(len(places['codes']), ecmwf.MIN_PLACES)
        self.assertEqual(len(set(places['codes'])), len(places['codes']))
        self.assertTrue(all(slug in places['slugs'] for slug in places['home']))
        self.assertTrue(all(places['canary'][i] == (code[:2] in ('35', '38')) for i, code in enumerate(places['codes'])))


if __name__ == '__main__':
    unittest.main()
