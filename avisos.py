"""Warnings (avisos) per AEMET warning zone, from AEMET's public CAP channel: no API key, no OpenData request.

The channel (www.aemet.es) has an RSS whose first useful item is a tar.gz with the complete state of the
warnings of Spain (one CAP message per zone and phenomenon). This module reads it and writes avisos.json:

- It runs right before the site is uploaded to Pages (not at the start of a run that can last 25 minutes),
  so `checked_at` is as close as possible to the publication.
- avisos.json is only rewritten when the whole read went well (RSS, file name, download, tar, XML and sanity
  checks). A failure leaves the previous file untouched, with its own old `checked_at`: a failure never
  publishes an old copy with a new time.
- Only zones present in the AEMET file are listed (it holds 47-58 of the 182 zones in the real captures). Whether a
  zone absent from the file means "no warning" is NOT assumed here: `zones_listed` says how many there are and the
  consumer (T2b) must decide, with the table in avisos-zonas.json. Green (`Minor`) is listed with an empty `alerts`.
- Levels follow AEMET's CAP annex (METEOALERTA_ANX3_CAP, v1, 2022): Minor = verde, Moderate = amarillo,
  Severe = naranja, Extreme = rojo.
- Expired warnings are not filtered here: each one carries its `expires`, and the consumer decides.
"""
import argparse
import io
import json
import os
import re
import sys
import tarfile
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

RSS_URL = 'https://www.aemet.es/documentos_d/eltiempo/prediccion/avisos/rss/CAP_AFAE_RSS.xml'
FILE_RE = re.compile(r'^https://www\.aemet\.es/documentos_d/eltiempo/prediccion/avisos/cap/'
                     r'Z_CAP_C_LEMM_(\d{14})_AFAE\.tar\.gz$')
USER_AGENT = 'meteonexo-radar/avisos (+https://github.com/ruchu85/meteonexo-radar)'
RSS_TIMEOUT = 20
DOWNLOAD_TIMEOUT = 60
MAX_RSS_BYTES = 1 << 20
MAX_TAR_BYTES = 20 << 20
MAX_XML_BYTES = 2 << 20
# The file does not list all 182 zones, only those with something to report (47 to 58 in the real captures of
# 2-7 December 2026, 32 of them with only "Minor" messages). Fewer than MIN_ZONES means a broken or partial read.
MIN_ZONES = 10
NS = {'c': 'urn:oasis:names:tc:emergency:cap:1.2'}
LEVELS = {'Minor': 'verde', 'Moderate': 'amarillo', 'Severe': 'naranja', 'Extreme': 'rojo'}
ATTRIBUTION = ('Fuente: AEMET (Agencia Estatal de Meteorología), avisos del Meteoalerta en formato CAP. '
               'Procesado por TiempoEn. https://www.aemet.es/es/eltiempo/prediccion/avisos')
OUTPUT = 'avisos.json'


class AvisosError(Exception):
    pass


def log(message):
    print(message, flush=True)


def iso(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def fetch(url, limit, timeout):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise AvisosError(f'HTTP {response.status} en {url}')
        data = response.read(limit + 1)
    if len(data) > limit:
        raise AvisosError(f'Respuesta demasiado grande en {url}')
    return data


def file_link(rss):
    """The link to the complete Spain file in the RSS, checked against the exact expected pattern."""
    try:
        root = ET.fromstring(rss)
    except ET.ParseError as error:
        raise AvisosError(f'RSS ilegible: {error}')
    for item in root.iter('item'):
        link = (item.findtext('link') or '').strip()
        if link.endswith('_AFAE.tar.gz'):
            match = FILE_RE.match(link)
            if not match:
                raise AvisosError('El enlace del fichero completo no tiene la forma esperada')
            return link, datetime.strptime(match.group(1), '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
    raise AvisosError('El RSS no trae el fichero completo de España')


def text(node, path):
    value = node.findtext(path, namespaces=NS)
    return value.strip() if value else None


def parameter(info, name):
    for node in info.findall('c:parameter', NS):
        if text(node, 'c:valueName') == name:
            return text(node, 'c:value')
    return None


def parse_alert(xml):
    """The Spanish block of one CAP message as {zone, name, level, ...}, or None if it has no usable block."""
    root = ET.fromstring(xml)
    if text(root, 'c:status') != 'Actual':
        return None
    for info in root.findall('c:info', NS):
        if not (text(info, 'c:language') or '').lower().startswith('es'):
            continue
        severity = text(info, 'c:severity')
        if severity not in LEVELS:
            raise AvisosError(f'Severidad desconocida: {severity!r}')
        area = info.find('c:area', NS)
        zone = None
        for geocode in area.findall('c:geocode', NS) if area is not None else []:
            if text(geocode, 'c:valueName') == 'AEMET-Meteoalerta zona':
                zone = text(geocode, 'c:value')
        if not zone:
            return None
        phenomenon = (parameter(info, 'AEMET-Meteoalerta parametro') or '').strip(';')
        code, _, label = phenomenon.partition(';')
        return {
            'zone': zone,
            'name': text(area, 'c:areaDesc'),
            'level': LEVELS[severity],
            'severity': severity,
            'phenomenon': code or None,
            'phenomenon_name': label.strip(';') or None,
            'event': text(info, 'c:event'),
            'effective': text(info, 'c:effective'),
            'onset': text(info, 'c:onset'),
            'expires': text(info, 'c:expires'),
            'probability': parameter(info, 'AEMET-Meteoalerta probabilidad'),
            'headline': text(info, 'c:headline'),
            'description': text(info, 'c:description'),
        }
    return None


def zones_from_tar(data):
    zones = {}
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode='r:*')
    except tarfile.TarError as error:
        raise AvisosError(f'tar ilegible: {error}')
    with archive:
        for member in archive:
            if not member.isfile() or not member.name.endswith('.xml') or member.size > MAX_XML_BYTES:
                continue
            try:
                alert = parse_alert(archive.extractfile(member).read())
            except ET.ParseError as error:
                raise AvisosError(f'XML ilegible en {member.name}: {error}')
            if alert is None:
                continue
            entry = zones.setdefault(alert['zone'], {'name': alert['name'], 'alerts': []})
            if alert['level'] != 'verde':
                entry['alerts'].append({k: v for k, v in alert.items() if k not in ('zone', 'name')})
    if len(zones) < MIN_ZONES:
        raise AvisosError(f'Solo {len(zones)} zonas en el fichero (mínimo {MIN_ZONES}); no se publica')
    order = {'rojo': 0, 'naranja': 1, 'amarillo': 2}
    for entry in zones.values():
        entry['alerts'].sort(key=lambda a: (order[a['level']], a['onset'] or '', a['phenomenon'] or ''))
    return dict(sorted(zones.items()))


def build(rss, tar_data, link, source_time, checked_at):
    zones = zones_from_tar(tar_data)
    return {
        'version': 1,
        'attribution': ATTRIBUTION,
        'checked_at': iso(checked_at),
        'source_file': link.rsplit('/', 1)[-1],
        'source_time': iso(source_time),
        'zones_listed': len(zones),
        'zones': zones,
    }


def write_atomic(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(document, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    os.replace(temporary, path)


def record_delay(data, site, now=None):
    """Delay log between the last good read and the build of the site (T2a, to fix the threshold of T2b).

    One entry per distinct `checked_at`: a run where the read failed does not add a copy with a new time.
    Kept 21 days in data/ (restored between runs) and published next to avisos.json.
    """
    data, site = Path(data), Path(site)
    source = data / OUTPUT
    if not source.exists():
        return
    now = now or datetime.now(timezone.utc)
    checked = json.loads(source.read_text(encoding='utf-8'))['checked_at']
    path = data / 'avisos-registro.json'
    log = json.loads(path.read_text()) if path.exists() else []
    if not log or log[-1]['checked_at'] != checked:
        delay = now - datetime.strptime(checked, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        log.append({'checked_at': checked, 'built_at': iso(now), 'delay_s': int(delay.total_seconds())})
    limit = iso(now - timedelta(days=21))
    log = [entry for entry in log if entry['built_at'] >= limit]
    path.write_text(json.dumps(log, separators=(',', ':')))
    site.mkdir(parents=True, exist_ok=True)
    (site / 'avisos-registro.json').write_text(json.dumps(log, separators=(',', ':')))


def run(data_dir, now=None):
    """One reading. Returns True and rewrites avisos.json only if everything went well."""
    try:
        rss = fetch(RSS_URL, MAX_RSS_BYTES, RSS_TIMEOUT)
        link, source_time = file_link(rss)
        tar_data = fetch(link, MAX_TAR_BYTES, DOWNLOAD_TIMEOUT)
        # The time of the check is taken once the read has gone well, not before downloading.
        document = build(rss, tar_data, link, source_time, now or datetime.now(timezone.utc))
    except (AvisosError, OSError, ET.ParseError) as error:
        log(f'Avisos: fallo ({error}); se conserva el fichero anterior')
        return False
    write_atomic(Path(data_dir) / OUTPUT, document)
    alerts = sum(len(z['alerts']) for z in document['zones'].values())
    log(f"Avisos: {len(document['zones'])} zonas, {alerts} avisos, fichero de AEMET {document['source_time']}")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--data-dir', default=os.environ.get('RADAR_DATA_DIR', 'data'))
    args = parser.parse_args()
    return 0 if run(args.data_dir) else 1


if __name__ == '__main__':
    sys.exit(main())
