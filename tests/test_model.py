import datetime as dt
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

spec = importlib.util.spec_from_file_location('model', Path(__file__).resolve().parents[1] / 'model.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
RUN = dt.datetime(2026, 10, 26, 12, tzinfo=dt.timezone.utc)


class ModelTests(unittest.TestCase):
    def test_steps_cover_five_days(self):
        self.assertEqual(m.STEPS[:3], [0, 1, 2]); self.assertEqual(m.STEPS[-1], 120)
        self.assertIn(78, m.STEPS); self.assertNotIn(79, m.STEPS); self.assertIn(81, m.STEPS)

    def test_rates_from_accumulations_hourly_and_three_hourly(self):
        a = lambda v: np.full((2, 2), v, dtype=np.float32)
        out = m.rates({0: a(0), 1: a(1.5), 2: a(1.5), 78: a(10), 81: a(16), 84: a(15)})
        self.assertEqual(float(out[1][0, 0]), 1.5)
        self.assertEqual(float(out[2][0, 0]), 0.0)
        self.assertEqual(float(out[81][0, 0]), 2.0, '6 mm in 3 h -> 2 mm/h')
        self.assertEqual(float(out[84][0, 0]), 0.0, 'negative accumulation noise is clipped')
        self.assertNotIn(0, out)

    def test_render_clouds_under_rain_and_counts_wet_pixels(self):
        rate = np.zeros((4, 4), dtype=np.float32); rate[0, 0] = 0.05; rate[1, 1] = 3; rate[2, 2] = 50
        clouds = np.zeros((4, 4), dtype=np.float32); clouds[3, 3] = 100; clouds[3, 2] = 20
        rgba, wet = m.render(rate, clouds)
        self.assertEqual(wet, 2, 'below 0.1 mm/h is not rain')
        self.assertEqual(rgba[0, 0, 3], 0)
        self.assertEqual(rgba[1, 1, 3], 245); self.assertEqual(rgba[2, 2, :3].tolist(), m.RATE_COLORS[-1].astype(int).tolist())
        self.assertEqual(rgba[3, 3, 3], 170, 'overcast sky is a translucent slate grey'); self.assertEqual(rgba[3, 2, 3], 0)

    def test_regridder_interpolates_scattered_cells_to_the_radar_frame(self):
        # Synthetic unstructured grid: scattered cells over Iberia plus far-away cells that must be ignored.
        rng = np.random.default_rng(0)
        lat = np.concatenate([rng.uniform(32, 48, 6000), [60.0, 65.0]])
        lon = np.concatenate([rng.uniform(-14, 8, 6000), [20.0, 300.0]])     # 300 deg = -60 deg
        field = (2 * lon + lat).astype(np.float32)                         # linear -> exact interpolation
        g = m.Regridder(lat, lon, width=128)
        out = g(field)
        h, w, _, _ = m.output_shape(128)
        self.assertEqual(out.shape, (h, w)); self.assertTrue(np.isfinite(out).all())
        # North-west corner pixel ~ (-11.5, 45.6) and south-east ~ (5.5, 34.5)
        self.assertAlmostEqual(float(out[0, 0]), 2 * -11.5 + 45.6, delta=0.5)
        self.assertAlmostEqual(float(out[-1, -1]), 2 * 5.5 + 34.5, delta=0.5)
        with self.assertRaises(ValueError):
            g(field[:10])

    def test_regridder_needs_cells_over_the_radar_extent(self):
        with self.assertRaises(ValueError):
            m.Regridder(np.array([60.0, 61, 62] * 50), np.array([20.0, 21, 22] * 50), width=64)

    def test_urls_follow_the_dwd_v1_tree(self):
        self.assertEqual(m.step_url('TOT_PREC', RUN, 7),
                         'https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/TOT_PREC/r/2026-10-26T12%3A00/s/PT007H00M.grib2')

    def test_only_complete_runs_are_used(self):
        def listing(_s, url, **_k):
            if url.endswith('/TOT_PREC/r/'):
                runs = ['2026-10-26T09', '2026-10-26T12', '2026-10-26T15', '2026-10-26T18']
                return ''.join(f'<a href="{r}%3A00/">' for r in runs).encode()
            n = len(m.STEPS) if '2026-10-26T12' in url else 40
            return ''.join(f'<a href="PT{x:03d}H00M.grib2">' for x in m.STEPS[:n]).encode()
        with patch.object(m, 'fetch', side_effect=listing):
            self.assertEqual(m.complete_runs(None), [RUN], '18 UTC incomplete, 15 UTC is not a long run, 12 UTC complete')

    def test_source_cannot_be_an_arbitrary_proxy(self):
        for url in ['https://evil.example/x', 'http://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/',
                    'https://opendata.dwd.de/other/', 'https://opendata.dwd.de/weather/nwp/icon-eu/grib/']:
            with self.assertRaises(ValueError):
                m.fetch(None, url)

    def test_manifest_contract(self):
        man = m.manifest(RUN, [{'id': '20261026T130000Z'}], RUN)
        self.assertEqual(man['bounds'], list(m.BOUNDS)); self.assertEqual(man['run'], '2026-10-26T12:00:00Z')
        self.assertEqual(man['unit'], 'mm/h'); self.assertIn('DWD', man['source'])


if __name__ == '__main__':
    unittest.main()
