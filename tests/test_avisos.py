import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import avisos

FIXTURES = Path(__file__).parent / 'fixtures'
# Real files of AEMET's public CAP channel: 2-dic-2026 19:06 UTC (yellow, 58 zones) and 7-dic-2026 08:27 UTC
# (47 zones, one orange warning).
TAR_DEC2 = (FIXTURES / 'avisos_2026-12-02T1906Z.tar.gz').read_bytes()
TAR_DEC7 = (FIXTURES / 'avisos_2026-12-07T0827Z.tar.gz').read_bytes()
RSS_DEC7 = (FIXTURES / 'avisos_rss_2026-12-07T0827Z.xml').read_bytes()
LINK_DEC7 = 'https://www.aemet.es/documentos_d/eltiempo/prediccion/avisos/cap/Z_CAP_C_LEMM_20261207075643_AFAE.tar.gz'
NOW = datetime(2026, 12, 7, 8, 27, 10, tzinfo=timezone.utc)


def fake_fetch(tar=TAR_DEC7, rss=RSS_DEC7):
    def fetch(url, limit, timeout):
        return rss if url == avisos.RSS_URL else tar
    return fetch


class ParseTest(unittest.TestCase):
    def test_real_file_of_7_december(self):
        zones = avisos.zones_from_tar(TAR_DEC7)
        self.assertEqual(len(zones), 47)
        alerts = [(code, alert) for code, zone in zones.items() for alert in zone['alerts']]
        self.assertEqual(len(alerts), 22)
        self.assertEqual(sorted({a['level'] for _, a in alerts}), ['amarillo', 'naranja'])
        self.assertEqual(sum(a['level'] == 'naranja' for _, a in alerts), 1)
        # Only the Spanish block is used and it carries its own expiry.
        self.assertTrue(all(a['expires'] and a['onset'] and a['headline'] for _, a in alerts))
        # The most severe warning of a zone comes first.
        order = {'rojo': 0, 'naranja': 1, 'amarillo': 2}
        for zone in zones.values():
            levels = [order[a['level']] for a in zone['alerts']]
            self.assertEqual(levels, sorted(levels))

    def test_green_zones_have_no_alerts(self):
        zones = avisos.zones_from_tar(TAR_DEC7)
        self.assertEqual(sum(not zone['alerts'] for zone in zones.values()), 32)

    def test_real_file_of_2_december(self):
        zones = avisos.zones_from_tar(TAR_DEC2)
        self.assertEqual(len(zones), 58)
        self.assertEqual(sum(len(z['alerts']) for z in zones.values()), 72)

    def test_levels_follow_the_cap_annex(self):
        self.assertEqual(avisos.LEVELS, {'Minor': 'verde', 'Moderate': 'amarillo', 'Severe': 'naranja', 'Extreme': 'rojo'})

    def test_unknown_severity_is_an_error(self):
        xml = (b'<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><status>Actual</status><info>'
               b'<language>es-ES</language><severity>Unknown</severity></info></alert>')
        with self.assertRaises(avisos.AvisosError):
            avisos.parse_alert(xml)

    def test_extreme_is_red(self):
        xml = (b'<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><status>Actual</status><info>'
               b'<language>es-ES</language><severity>Extreme</severity><onset>2026-12-08T00:00:00+01:00</onset>'
               b'<expires>2026-12-08T23:59:59+01:00</expires><area><areaDesc>Zona X</areaDesc><geocode>'
               b'<valueName>AEMET-Meteoalerta zona</valueName><value>999999</value></geocode></area></info></alert>')
        alert = avisos.parse_alert(xml)
        self.assertEqual((alert['level'], alert['zone']), ('rojo', '999999'))

    def test_garbage_tar_and_too_few_zones_fail(self):
        with self.assertRaises(avisos.AvisosError):
            avisos.zones_from_tar(b'not a tar')
        with self.assertRaises(avisos.AvisosError):
            avisos.zones_from_tar(bytes(10240))


class RssTest(unittest.TestCase):
    def test_finds_the_complete_file_and_its_time(self):
        link, moment = avisos.file_link(RSS_DEC7)
        self.assertEqual(link, LINK_DEC7)
        self.assertEqual(moment, datetime(2026, 12, 7, 7, 56, 43, tzinfo=timezone.utc))

    def test_rejects_an_unexpected_link(self):
        rss = RSS_DEC7.replace(b'https://www.aemet.es/documentos_d', b'https://evil.example/documentos_d')
        with self.assertRaises(avisos.AvisosError):
            avisos.file_link(rss)

    def test_rejects_rss_without_the_file_or_broken(self):
        with self.assertRaises(avisos.AvisosError):
            avisos.file_link(b'<rss><channel></channel></rss>')
        with self.assertRaises(avisos.AvisosError):
            avisos.file_link(b'<rss><channel>')


class RunTest(unittest.TestCase):
    def test_good_read_writes_the_file_with_the_check_time(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(avisos, 'fetch', fake_fetch()):
            self.assertTrue(avisos.run(tmp, now=NOW))
            document = json.loads((Path(tmp) / 'avisos.json').read_text())
        self.assertEqual(document['checked_at'], '2026-12-07T08:27:10Z')
        self.assertEqual(document['source_time'], '2026-12-07T07:56:43Z')
        self.assertEqual(document['source_file'], 'Z_CAP_C_LEMM_20261207075643_AFAE.tar.gz')
        self.assertIn('AEMET', document['attribution'])
        self.assertEqual(document['zones_listed'], 47)

    def test_failure_keeps_the_old_file_and_its_old_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(avisos, 'fetch', fake_fetch()):
                avisos.run(tmp, now=NOW)
            before = (Path(tmp) / 'avisos.json').read_text()
            later = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
            for failing in (OSError('timeout'), avisos.AvisosError('HTTP 503')):
                with mock.patch.object(avisos, 'fetch', side_effect=failing):
                    self.assertFalse(avisos.run(tmp, now=later))
                self.assertEqual((Path(tmp) / 'avisos.json').read_text(), before)
            with mock.patch.object(avisos, 'fetch', fake_fetch(tar=b'junk')):
                self.assertFalse(avisos.run(tmp, now=later))
            self.assertEqual((Path(tmp) / 'avisos.json').read_text(), before)

    def test_failure_without_previous_file_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(avisos, 'fetch', side_effect=OSError('x')):
            self.assertFalse(avisos.run(tmp, now=NOW))
            self.assertFalse((Path(tmp) / 'avisos.json').exists())


class DelayLogTest(unittest.TestCase):
    def test_one_entry_per_check_and_none_for_a_failed_read(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(avisos, 'fetch', fake_fetch()):
            data, site = Path(tmp) / 'data', Path(tmp) / 'site'
            avisos.run(data, now=NOW)
            avisos.record_delay(data, site, now=datetime(2026, 12, 7, 8, 29, 40, tzinfo=timezone.utc))
            # Next cycle: the read failed, avisos.json is the old one -> no new entry.
            avisos.record_delay(data, site, now=datetime(2026, 12, 7, 8, 44, 40, tzinfo=timezone.utc))
            log = json.loads((site / 'avisos-registro.json').read_text())
        self.assertEqual(log, [{'checked_at': '2026-12-07T08:27:10Z', 'built_at': '2026-12-07T08:29:40Z', 'delay_s': 150}])

    def test_old_entries_are_dropped_after_21_days(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(avisos, 'fetch', fake_fetch()):
            data, site = Path(tmp) / 'data', Path(tmp) / 'site'
            avisos.run(data, now=NOW)
            avisos.record_delay(data, site, now=datetime(2026, 12, 7, 8, 29, tzinfo=timezone.utc))
            avisos.record_delay(data, site, now=datetime(2026, 12, 30, 8, 29, tzinfo=timezone.utc))
            log = json.loads((site / 'avisos-registro.json').read_text())
        self.assertEqual(log, [])

    def test_no_avisos_file_no_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            avisos.record_delay(Path(tmp) / 'data', Path(tmp) / 'site')
            self.assertFalse((Path(tmp) / 'site' / 'avisos-registro.json').exists())


class ZoneTableTest(unittest.TestCase):
    def test_table_covers_the_zones_in_the_real_files(self):
        table = json.loads((Path(__file__).resolve().parents[1] / 'avisos-zonas.json').read_text())
        self.assertEqual((len(table['zones']), len(table['municipios'])), (182, 8124))
        self.assertEqual(table['municipios']['28079'], '722802')  # Madrid
        land = {code[:-1] if code.endswith('C') else code for code in avisos.zones_from_tar(TAR_DEC2)}
        self.assertTrue(land <= set(table['zones']))
        self.assertTrue(set(table['municipios'].values()) <= set(table['zones']))


if __name__ == '__main__':
    unittest.main()
