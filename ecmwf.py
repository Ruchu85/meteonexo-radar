#!/usr/bin/env python3
"""Forecast of every Spanish municipality from ECMWF open data (IFS), one file per municipality.

Source: ECMWF open data, CC BY 4.0 (https://www.ecmwf.int/en/forecasts/datasets/open-data), read from its
public copy on Google Cloud. Two products of the same model are used:
- the single high-resolution forecast (0.1 degrees, about 9 km): temperature, wind, gusts, clouds, humidity;
- the ensemble, 50 runs of the model (0.25 degrees): probability and amount of rain, and the trend of
  days 9 to 15 (median and spread of the 50 runs).

What ECMWF publishes and what is derived here (the site's /metodologia page explains the same rules):
- steps are 3-hourly up to +144 h and 6-hourly afterwards. The hourly values of the first three days are
  interpolated between those steps; rain is never split into hours: an hour carries its 3-hour block.
- temperatures are corrected to the altitude of the town (LAPSE) because the model's ground is smoother.
- probability of rain = share of the 50 runs with at least WET_MM in the period: 0.5 mm in a day, 0.3 mm in
  six hours, 0.2 mm in three. A shorter period needs less, or a day of light rain would look dry hour by
  hour. A day is never given less than any of its parts.
- rain amount = mean of the 50 runs.
- there is no fog, UV index or snow level in the open data, so none is given.

A run is processed once. Fields are kept in a small store by valid time, so the hours already gone of the
current day survive when a newer run starts later. A failed run never replaces the published files.
"""
import argparse
import json
import logging
import math
import multiprocessing
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

import provincias

UTC = timezone.utc
SOURCE = 'https://storage.googleapis.com/ecmwf-open-data'
LAPSE = 0.0065                 # degrees per metre
WET_MM = {3: 0.2, 6: 0.3, 24: 0.5}  # hours: millimetres from which that period counts as wet
# Probability from which the sky description mentions rain: what reads 40 % in a block or 50 % in a day.
WET_BLOCK, WET_DAY = 37.5, 47.5
# Eight days in detail: after midnight, with the run of the day before, the site still has seven.
DETAIL_DAYS, TOTAL_DAYS, HOURLY_DAYS = 8, 15, 3
DETAIL_LAST = 192              # hours
MEMBERS = 50
OPER = ('2t', '2d', 'mx2t', 'mn2t', '10u', '10v', '10fg', 'lcc', 'mcc', 'hcc', 'mucape')
STORE_VERSION = 4
FOLDER = 'prevision'
MIN_PLACES = 8000
ZONES = (ZoneInfo('Europe/Madrid'), ZoneInfo('Atlantic/Canary'))
LOG = logging.getLogger('tiempoen.ecmwf')
BASE = {11: 'Despejado', 12: 'Poco nuboso', 13: 'Intervalos nubosos', 14: 'Nuboso', 15: 'Muy nuboso', 16: 'Cubierto', 17: 'Nubes altas'}
WINDS = ('N', 'NE', 'E', 'SE', 'S', 'SO', 'O', 'NO')


def iso(moment):
    return moment.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_iso(text):
    return datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC)


# ---------------------------------------------------------------- download

_session = None


def session():
    global _session
    if _session is None:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        _session = requests.Session()
        _session.headers['User-Agent'] = 'TiempoEn-forecast/1.0'
        _session.mount('https://', HTTPAdapter(pool_maxsize=16, max_retries=Retry(
            total=5, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=['GET', 'HEAD'])))
    return _session


def url(run, kind, step):
    """kind: 'oper' (0.1 degree run), 'enfo' (0.25 degree ensemble) or 'coarse' (0.25 degree run: the ensemble's ground)."""
    grid, folder, tail = {'oper': ('0p1', 'oper', 'oper-fc-sfc'), 'enfo': ('0p25', 'enfo', 'enfo-ef'), 'coarse': ('0p25', 'oper', 'oper-fc')}[kind]
    return f"{SOURCE}/{run:%Y%m%d}/{run:%H}z/ifs/{grid}/{folder}/{run:%Y%m%d%H}0000-{step}h-{tail}"


def last_step(run):
    return 360 if run.hour in (0, 12) else 144


def published(run):
    """True when the last step of both products is there: ECMWF uploads the steps in order."""
    oper = min(last_step(run), DETAIL_LAST)
    return all(session().head(url(run, kind, step) + '.index', timeout=30).status_code == 200
               for kind, step in (('oper', oper), ('enfo', last_step(run))))


def newest_run(now, after=None):
    """Newest complete run, or None when nothing newer than `after` is complete."""
    run = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=now.hour % 6)
    for _ in range(8):
        if after and run <= after:
            return None
        if now - run > timedelta(hours=5) and published(run):
            return run
        run -= timedelta(hours=6)
    return None


def base_name(param):
    """mx2t3, mx2t6, 10fg3... are the same quantity over the last step."""
    return re.sub(r'^(m[xn]2t|10fg)\d$', r'\1', param)


def ask(address, headers=None, status=200, length=None):
    """A complete reply. A connection that breaks half way is tried again, like an incomplete one."""
    import requests
    problem = ''
    for attempt in range(4):
        if attempt:
            time.sleep(2 * attempt - 1)
        try:
            reply = session().get(address, headers=headers, timeout=120)
        except requests.RequestException as error:
            problem = type(error).__name__
            continue
        if reply.status_code == status and length in (None, len(reply.content)):
            return reply
        problem = f'status {reply.status_code}, {len(reply.content)} bytes'
    raise RuntimeError(f'{address}: {problem}')


def read_step(args):
    """Runs in a worker process: downloads the wanted fields of one file and keeps the towns' grid points."""
    run, kind, step, wanted, points = args
    import eccodes
    address = url(run, kind, step)
    reply = ask(address + '.index')
    jobs = []
    for line in reply.text.splitlines():
        item = json.loads(line)
        name = base_name(item['param'])
        if item['levtype'] == 'sfc' and name in wanted:
            jobs.append((name, int(item.get('number') or 0), item['_offset'], item['_length']))

    def download(job):
        name, number, offset, length = job
        part = ask(address + '.grib2', {'Range': f'bytes={offset}-{offset + length - 1}'}, 206, length)
        return name, number, part.content

    out = {}
    with ThreadPoolExecutor(6) as pool:
        for name, number, message in pool.map(download, jobs):
            handle = eccodes.codes_new_from_message(message)
            try:
                values = eccodes.codes_get_values(handle)
                if points is None:
                    keys = {k: eccodes.codes_get(handle, k) for k in (
                        'Ni', 'Nj', 'latitudeOfFirstGridPointInDegrees', 'longitudeOfFirstGridPointInDegrees', 'iDirectionIncrementInDegrees')}
                    out[name], out['grid'] = values.astype(np.float32), keys
                    continue
                out.setdefault(name, {})[number] = values[points].astype(np.float32)
            finally:
                eccodes.codes_release(handle)
    if points is not None:
        out = {name: fields[0] if kind == 'oper' else np.stack([fields[n] for n in sorted(fields)]) for name, fields in out.items()}
    missing = set(wanted) - set(out)
    if missing:
        raise RuntimeError(f'{kind} +{step} h: missing {sorted(missing)}')
    if kind == 'enfo' and points is not None and any(len(v) != MEMBERS for v in out.values()):
        raise RuntimeError(f'enfo +{step} h: not {MEMBERS} members')
    return step, out


# ---------------------------------------------------------------- places and grid

def load_places(path=Path(__file__).with_name('lugares.json')):
    raw = json.loads(path.read_text(encoding='utf8'))
    rows = raw['places']
    return {'codes': [r[0] for r in rows], 'lat': np.array([r[1] for r in rows]), 'lng': np.array([r[2] for r in rows]),
            'alt': np.array([r[3] for r in rows], dtype=float), 'canary': np.array([bool(r[4]) for r in rows]),
            'slugs': {r[5]: i for i, r in enumerate(rows) if len(r) > 5}, 'home': raw['home']}


def nearest_points(places, grid, height, land):
    """Grid point of each town: on land, near, and at a similar altitude (300 m weigh like 10 km)."""
    ni, nj, step = grid['Ni'], grid['Nj'], grid['iDirectionIncrementInDegrees']
    row = (grid['latitudeOfFirstGridPointInDegrees'] - places['lat']) / step
    col = (places['lng'] - grid['longitudeOfFirstGridPointInDegrees']) % 360 / step
    best, cost = np.zeros(len(row), dtype=np.int64), np.full(len(row), np.inf)
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            r, c = np.clip(np.rint(row) + di, 0, nj - 1), (np.rint(col) + dj) % ni
            index = (r * ni + c).astype(np.int64)
            shift = (np.rint(col) + dj - col) * np.cos(np.radians(places['lat']))
            km = 111.2 * step * np.hypot(r - row, shift)
            value = km + np.abs(height[index] - places['alt']) / 30 + np.where(land[index] >= 0.5, 0, 200)
            closer = value < cost
            best[closer], cost[closer] = index[closer], value[closer]
    return best


def grid_points(run, places, kind):
    """Grid point of each town and the correction, in degrees, for the height of the model's ground there."""
    _, out = read_step((run, 'coarse' if kind == 'enfo' else 'oper', 0, ('z', 'lsm'), None))
    height = out['z'] / 9.80665
    points = nearest_points(places, out['grid'], height, out['lsm'])
    return points, np.clip(height[points] - places['alt'], -1000, 1000) * LAPSE


# ---------------------------------------------------------------- store (by valid time)

def steps_between(first, last):
    return [s for s in range(3, 361, 3) if first < s <= last and (s <= 144 or s % 6 == 0)]


def oper_window(fields, length, warm):
    return {'mx': fields['mx2t'] - 273.15 + warm, 'mn': fields['mn2t'] - 273.15 + warm, 't': fields['2t'] - 273.15 + warm,
            'rh': humidity(fields['2t'] - 273.15, fields['2d'] - 273.15), 'u': fields['10u'], 'v': fields['10v'],
            'gust': fields['10fg'], 'lc': as_share(fields['lcc']), 'mc': as_share(fields['mcc']), 'hc': as_share(fields['hcc']),
            'cape': fields['mucape'], 'len': np.float32(length)}


def as_share(cloud):
    """Cloud cover as 0-1 whether the file gives a fraction or a percentage."""
    return np.clip(cloud / (100 if np.nanmax(cloud) > 1.5 else 1), 0, 1)


def humidity(t, d):
    return np.clip(100 * np.exp(17.625 * d / (243.04 + d) - 17.625 * t / (243.04 + t)), 1, 100)


def share_wet(amount, hours):
    return 100 * (amount >= WET_MM[hours]).mean(axis=0)


def local_date(moment, canary):
    return moment.astimezone(ZONES[int(canary)]).date()


def block_day(end, length, canary):
    """A block belongs to the local day of its midpoint."""
    return local_date(end - timedelta(hours=float(length) / 2), canary)


def fetch(run, places, store, workers, backfill_from):
    """Downloads one run and merges it into the store: {'win': {end: fields}, 'prob': {...}, 'trend': {...}}."""
    started = time.monotonic()
    grids = {kind: grid_points(run, places, kind) for kind in ('oper', 'enfo')}
    (oper_pts, oper_warm), (ens_pts, ens_warm) = grids['oper'], grids['enfo']
    n = len(places['codes'])
    detail_last = min(last_step(run), DETAIL_LAST)
    detail = steps_between(0, detail_last)
    # From the last day in detail: it is the first one of the 15-day table until the date changes, and needs its margin.
    trend_dates = [run.date() + timedelta(days=i) for i in range(DETAIL_DAYS - 1, TOTAL_DAYS)] if last_step(run) == 360 else []

    def step_at(day, hour):
        return int((datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(hours=hour) - run).total_seconds() // 3600)

    ens = {step: {'tp'} for step in detail}
    for day in trend_dates:
        for hour, names in ((0, {'tp'}), (24, {'tp'}), (6, {'mn2t'}), (18, {'mx2t'}), (12, {'tcc', 'mn2t'})):
            if step_at(day, hour) <= last_step(run):
                ens.setdefault(step_at(day, hour), set()).update(names)
    jobs = [(run, 'oper', s, OPER, oper_pts) for s in detail] + [(run, 'enfo', s, tuple(sorted(v)), ens_pts) for s, v in ens.items() if s > 0]
    # Blocks of today that this run no longer covers, from the runs that did (only when the store lacks them).
    gaps = []
    end = backfill_from
    while end <= run:
        if iso(end) not in store['win']:
            old = end - timedelta(hours=3)
            old -= timedelta(hours=old.hour % 12)
            step = int((end - old).total_seconds() // 3600)
            gaps.append((end, old, step))
            jobs.append((old, 'oper', step, OPER, oper_pts))
            jobs += [(old, 'enfo', s, ('tp',), ens_pts) for s in {step, step - 3} if s > 0]
        end += timedelta(hours=3)
    done = {}
    # New processes, not copies of this one: a copy shares its open connections and the replies get mixed up.
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context('spawn')) as pool:
        for job, (step, out) in zip(jobs, pool.map(read_step, jobs)):
            done[job[0], job[1], step] = out
    LOG.info('%s: %d files read in %.0f s', iso(run), len(jobs), time.monotonic() - started)

    zero = np.zeros((MEMBERS, n), dtype=np.float32)
    rain = lambda r, s: zero if s <= 0 else done[r, 'enfo', s]['tp'] * 1000   # accumulated since the run, m to mm
    for end, old, step in gaps:
        amount = np.clip(rain(old, step) - rain(old, step - 3), 0, None)
        store['win'][iso(end)] = {**oper_window(done[old, 'oper', step], 3, oper_warm), 'p': share_wet(amount, 3), 'mm': amount.mean(axis=0)}
    blocks, previous = [], 0
    for step in detail:
        amount = np.clip(rain(run, step) - rain(run, previous), 0, None)
        end, length = run + timedelta(hours=step), step - previous
        store['win'][iso(end)] = {**oper_window(done[run, 'oper', step], length, oper_warm), 'p': share_wet(amount, length), 'mm': amount.mean(axis=0)}
        blocks.append((end, length, amount))
        previous = step
    # Rain over a day or a quarter of a day needs each member's total, not the probabilities of its blocks.
    canary = places['canary']
    totals, reach = {}, {}
    for zone in (False, True):
        for end, length, amount in blocks:
            middle = (end - timedelta(hours=length / 2)).astimezone(ZONES[int(zone)])
            day = middle.date().isoformat()
            for key in (day, f'{day}/{middle.hour // 6}'):
                totals.setdefault((key, zone), np.zeros((MEMBERS, n), dtype=np.float32))
                totals[key, zone] += amount
            reach[day, zone] = middle.hour + length / 2
    for (key, zone), amount in totals.items():
        if reach[key.split('/')[0], zone] < 22:
            continue  # the run ends before that day does: an older, complete figure is better
        mask = canary == zone
        target = store['prob'].setdefault(key, np.full(n, np.nan, dtype=np.float32))
        target[mask] = share_wet(amount, 6 if '/' in key else 24)[mask]
    for day in trend_dates:
        s0, s1, low, high, noon = (step_at(day, h) for h in (0, 24, 6, 18, 12))
        if s1 > last_step(run):
            continue
        amount = np.clip(rain(run, s1) - rain(run, s0), 0, None)
        maxima = done[run, 'enfo', high]['mx2t'] - 273.15 + ens_warm
        # Winter sunrise comes after 06 UTC: the minimum may fall in the 06-12 block.
        minima = np.minimum(done[run, 'enfo', low]['mn2t'], done[run, 'enfo', noon]['mn2t']) - 273.15 + ens_warm
        store['trend'][day.isoformat()] = {
            'p': share_wet(amount, 24), 'mm': amount.mean(axis=0), 'max': np.median(maxima, axis=0), 'min': np.median(minima, axis=0),
            'maxLow': np.percentile(maxima, 10, axis=0), 'maxHigh': np.percentile(maxima, 90, axis=0),
            'cloud': np.median(as_share(done[run, 'enfo', noon]['tcc']), axis=0)}
    store['run'] = iso(run)
    if last_step(run) == 360:
        store['long'] = iso(run)
    oldest = iso(run - timedelta(hours=30))
    store['win'] = {k: v for k, v in store['win'].items() if k > oldest}
    today = (run - timedelta(days=1)).date().isoformat()
    store['prob'] = {k: v for k, v in store['prob'].items() if k >= today}
    store['trend'] = {k: v for k, v in store['trend'].items() if k >= today}
    return store


def save_store(path, store):
    flat = {'run': np.array(store['run']), 'long': np.array(store.get('long') or ''), 'version': np.array(STORE_VERSION)}
    for key, fields in store['win'].items():
        for name, value in fields.items():
            flat[f'win|{key}|{name}'] = np.asarray(value, dtype=np.float32)
    for key, value in store['prob'].items():
        flat[f'prob|{key}'] = value.astype(np.float32)
    for key, fields in store['trend'].items():
        for name, value in fields.items():
            flat[f'trend|{key}|{name}'] = np.asarray(value, dtype=np.float32)
    temporary = path.with_name('store.tmp.npz')
    np.savez_compressed(temporary, **flat)
    os.replace(temporary, path)


def load_store(path, count):
    empty = {'run': None, 'long': '', 'win': {}, 'prob': {}, 'trend': {}}
    try:
        with np.load(path) as raw:
            if int(raw['version']) != STORE_VERSION:
                return empty
            store = {**empty, 'run': str(raw['run']), 'long': str(raw['long']) if 'long' in raw.files else '', 'win': {}, 'prob': {}, 'trend': {}}
            for name in raw.files:
                parts = name.split('|')
                if len(parts) < 2:
                    continue
                value = raw[name]
                if value.ndim and len(value) != count:
                    return empty
                if parts[0] == 'prob':
                    store['prob'][parts[1]] = value
                else:
                    store[parts[0]].setdefault(parts[1], {})[parts[2]] = value
            return store
    except (OSError, ValueError, KeyError):
        return empty


# ---------------------------------------------------------------- from fields to a forecast

def cloud_code(low, mid, high):
    """Sky state from the cloud layers. High cloud lets the sun through: it counts for a third."""
    thick = 1 - (1 - low) * (1 - mid)
    cover = np.maximum(thick, 1 - (1 - thick) * (1 - high / 3))
    code = cover_code(cover)
    return np.where((thick < 0.2) & (high >= 0.6), 17, code)


def cover_code(cover):
    return np.select([cover < 0.12, cover < 0.35, cover < 0.65, cover < 0.85, cover < 0.95], [11, 12, 13, 14, 15], 16)


def wet_bulb(t, rh):
    """Stull (2011): decides between rain and snow better than the air temperature."""
    return (t * np.arctan(0.151977 * np.sqrt(rh + 8.313659)) + np.arctan(t + rh) - np.arctan(rh - 1.676331)
            + 0.00391838 * rh ** 1.5 * np.arctan(0.023101 * rh) - 4.686035)


def with_rain(code, wet, heavy, snow, storm):
    """Adds rain, snow or storm to a sky code, following the numbering the site already draws."""
    level = np.select([code == 14, code == 15, code == 16], [1, 2, 3], 0)
    kind = np.select([storm & heavy, storm, snow & heavy, snow, heavy], [51, 61, 33, 71, 23], 43) + level
    return np.where(wet, kind, code)


def describe(code):
    code = int(code)
    if code in BASE:
        return BASE[code]
    first, tail = {5: (51, 'tormenta'), 6: (61, 'tormenta'), 3: (33, 'nieve'), 7: (71, 'nieve d\u00e9bil'),
                   2: (23, 'lluvia'), 4: (43, 'lluvia d\u00e9bil')}[code // 10]
    return f'{BASE[13 + code - first]} con {tail}'


def compass(u, v):
    return np.rint(np.degrees(np.arctan2(-u, -v)) % 360 / 45).astype(int) % 8


def feels_like(t, wind, rh):
    """Wind chill (Environment Canada / AEMET) at 10 degrees or less, heat index (Rothfusz) from 27."""
    chill = 13.12 + 0.6215 * t - 11.37 * np.maximum(wind, 5) ** 0.16 + 0.3965 * t * np.maximum(wind, 5) ** 0.16
    f = t * 1.8 + 32
    heat = (-42.379 + 2.04901523 * f + 10.14333127 * rh - .22475541 * f * rh - .00683783 * f * f - .05481717 * rh * rh
            + .00122874 * f * f * rh + .00085282 * f * rh * rh - .00000199 * f * f * rh * rh - 32) / 1.8
    return np.where((t <= 10) & (wind > 4.8), np.minimum(chill, t), np.where((t >= 27) & (rh >= 40), np.maximum(heat, t), t))


def is_night(moment, lat, lng):
    """Sun below the horizon (approximation good to a couple of minutes)."""
    day = moment.timetuple().tm_yday + (moment.hour + moment.minute / 60) / 24
    g = 2 * math.pi / 365 * (day - 1)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = 0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
    angle = np.radians((moment.hour * 60 + moment.minute + eq + 4 * lng) / 4 - 180)
    phi = np.radians(lat)
    return np.sin(phi) * math.sin(decl) + np.cos(phi) * math.cos(decl) * np.cos(angle) < math.sin(math.radians(-0.833))


def smooth_hours(times, values, wanted):
    """Shape-preserving interpolation between model steps: no invented peaks."""
    from scipy.interpolate import PchipInterpolator
    return PchipInterpolator(np.array(times), np.stack(values), axis=0, extrapolate=True)(np.array(wanted))


def forecast(store, places, zone):
    """Columns for the towns of one time zone: {'days': [...], 'hours': [...]}, every value an array."""
    mask = places['canary'] == zone
    tz = ZONES[int(zone)]
    lat, lng = places['lat'][mask], places['lng'][mask]
    run = parse_iso(store['run'])
    first = min(run.astimezone(tz).date(), local_date(run, zone))
    ends = sorted(store['win'])
    windows = []
    for key in ends:
        w = store['win'][key]
        end, length = parse_iso(key), float(w['len'])
        windows.append({'end': end, 'start': end - timedelta(hours=length), 'len': length, 'day': block_day(end, length, zone),
                        **{k: v[mask] for k, v in w.items() if np.ndim(v)}})
    clock = lambda moment: moment.timestamp() / 3600
    times = [clock(w['end']) for w in windows]
    series = {k: [w[k] for w in windows] for k in ('t', 'rh', 'lc', 'mc', 'hc')}
    series['wind'] = [np.hypot(w['u'], w['v']) * 3.6 for w in windows]
    for w, wind in zip(windows, series['wind']):
        w['wind'] = wind
        w['snow'] = wet_bulb(w['t'], w['rh']) <= 1.0
        w['storm'] = (w['cape'] >= 500) & (w['mm'] / w['len'] * 3 >= 0.5)
        w['heavy'] = w['mm'] / w['len'] * 3 >= 1

    def slots(day):
        """Local hours of a day: (moment of the start, length)."""
        start = datetime(day.year, day.month, day.day, tzinfo=tz)
        offset = (day - first).days
        size = 1 if offset < HOURLY_DAYS else 3
        return [(start.replace(hour=h), size) for h in range(0, 24, size)]

    days_wanted = [first + timedelta(days=i) for i in range(DETAIL_DAYS)]
    covered = {w['day'] for w in windows}
    by_day = {d: [w for w in windows if w['day'] == d] for d in days_wanted if d in covered}
    # A day is given only when its blocks reach the evening.
    by_day = {d: ws for d, ws in by_day.items() if ws[-1]['end'] >= datetime(d.year, d.month, d.day, 21, tzinfo=tz)}
    hour_slots = [(moment, size) for day in by_day for moment, size in slots(day)]
    middles = [clock(m) + (size / 2 if size > 1 else 0) for m, size in hour_slots]
    fine = {k: smooth_hours(times, v, middles) for k, v in series.items()}
    hours, shared = [], {}
    for i, (moment, size) in enumerate(hour_slots):
        middle = moment.astimezone(UTC) + timedelta(hours=size / 2)
        # The blocks do not start at midnight in Spain: the hour they share between two days takes the nearest block of
        # its own day, so that no hour gives more rain than its day.
        day_blocks = by_day[moment.date()]
        away = lambda w: max((w['start'] - middle).total_seconds(), (middle - w['end']).total_seconds(), 0)
        block = min(day_blocks, key=away)
        if away(block) > 5400:
            continue
        shared[id(block)] = shared.get(id(block), 0) + size
        low, high = np.min([w['mn'] for w in day_blocks], axis=0), np.max([w['mx'] for w in day_blocks], axis=0)
        t, rh, wind = np.clip(fine['t'][i], low, high), np.clip(fine['rh'][i], 1, 100), np.clip(fine['wind'][i], 0, None)
        nearest = min(windows, key=lambda w: abs(clock(w['end']) - middles[i]))
        blow, towards = wind, compass(nearest['u'], nearest['v'])
        # The model gives the wind of an instant: a three-hour slot shows the strongest it has inside.
        for w in windows if size > 1 else ():
            if moment <= w['end'] < moment + timedelta(hours=size):
                blow, towards = np.maximum(wind, w['wind']), np.where(w['wind'] >= wind, compass(w['u'], w['v']), towards)
        clouds = [np.clip(fine[k][i], 0, 1) for k in ('lc', 'mc', 'hc')]
        clear = cloud_code(*clouds)
        code = with_rain(clear, block['p'] >= WET_BLOCK, block['heavy'], block['snow'], block['storm'])
        hours.append({'block': block, 'clear': clear, 'date': moment.date(), 'hour': moment.hour, 'size': size, 't': t, 'feels': feels_like(t, wind, rh), 'rh': rh,
                      'p': block['p'], 'mm': block['mm'] * size, 'code': code, 'night': is_night(middle, lat, lng),
                      'wind': blow, 'dir': towards, 'gust': np.maximum(block['gust'] * 3.6, blow),
                      'cloud': 100 * (1 - (1 - clouds[0]) * (1 - clouds[1]) * (1 - clouds[2]))})

    for h in hours:
        h['mm'] = h['mm'] / shared[id(h['block'])]

    def sky_of(blocks, items, probability, threshold, drawn=None):
        """Average sky of some hours plus the rain of their blocks. `drawn`: which blocks decide between rain and snow."""
        light = np.stack([~h['night'] for h in items]).astype(float) + 0.05
        code = np.average(np.stack([cover_rank(h) for h in items]), axis=0, weights=light)
        total = np.sum([w['mm'] for w in blocks], axis=0)
        chosen = np.ones((len(blocks), mask.sum())) if drawn is None else np.stack(drawn) + 1e-6
        weight = np.stack([w['mm'] + 1e-6 for w in blocks]) * chosen
        snow = np.average(np.stack([w['snow'] for w in blocks]).astype(float), axis=0, weights=weight) >= 0.5
        storm = np.any([w['storm'] & (c > 0.5) for w, c in zip(blocks, chosen)], axis=0)
        heavy = (total >= 2) | np.any([w['heavy'] for w in blocks], axis=0)
        return with_rain(cover_code(code), probability >= threshold, heavy, snow, storm)

    def strongest(items):
        """Wind of some hours, the same ones the page lists: the last block of a day ends in the next one."""
        winds = np.stack([h['wind'] for h in items])
        return winds.max(axis=0), np.take_along_axis(np.stack([h['dir'] for h in items]), winds.argmax(axis=0)[None], 0)[0]

    def cover_rank(h):
        return h['cover']

    for i, h in enumerate(hours):
        moment = datetime(h['date'].year, h['date'].month, h['date'].day, h['hour'], tzinfo=tz)
        j = hour_slots.index((moment, h['size']))
        thick = 1 - (1 - np.clip(fine['lc'][j], 0, 1)) * (1 - np.clip(fine['mc'][j], 0, 1))
        h['cover'] = 1 - (1 - thick) * (1 - np.clip(fine['hc'][j], 0, 1) / 3)

    days = []
    for day, blocks in by_day.items():
        items = [h for h in hours if h['date'] == day]
        key = day.isoformat()
        if key not in store['prob'] or not items:
            continue
        wind, direction = strongest(items)
        feels, rhs = np.stack([h['feels'] for h in items]), np.stack([h['rh'] for h in items])
        # The coldest moment may fall between two hours: without heat it never feels warmer than the minimum of the day.
        coldest = np.min([w['mn'] for w in blocks], axis=0)
        feels_min = np.where(coldest <= 25, np.minimum(feels.min(axis=0), coldest), feels.min(axis=0))
        parts = []
        for quarter in range(4):
            part = [h for h in items if h['hour'] // 6 == quarter]
            inside = [w for w in blocks if (w['end'] - timedelta(hours=w['len'] / 2)).astimezone(tz).hour // 6 == quarter]
            p = store['prob'].get(f'{key}/{quarter}')
            if not part or not inside:
                continue
            most = np.max([w['p'] for w in inside], axis=0)
            parts.append((quarter, part, inside, most if p is None or np.isnan(p[mask]).any() else np.maximum(p[mask], most)))
        # The day is drawn with rain when any of its parts is. A rainy day may have no single block at 40 %: then its likeliest block carries the rain, so that the
        # day and its parts tell the same story.
        likeliest = np.max([p for *_, p in parts], axis=0) if parts else np.zeros(mask.sum())
        probability = np.maximum(store['prob'][key][mask], likeliest)
        threshold = np.where(probability >= WET_DAY, np.minimum(WET_BLOCK, likeliest), WET_BLOCK)
        periods, drawn = [], {}
        for quarter, part, inside, p in parts:
            drawn.update({id(w): (p >= threshold).astype(float) for w in inside})
            part_wind, part_direction = strongest(part)
            # The same inside a part drawn with rain: at least its likeliest hours carry it too.
            most = np.max([w['p'] for w in inside], axis=0)
            needed = np.where(p >= threshold, np.minimum(WET_BLOCK, most), WET_BLOCK)
            for h in part:
                w = h['block']
                h['code'] = with_rain(h['clear'], (h['p'] >= needed) & (h['p'] > 0), w['heavy'], w['snow'], w['storm'])
            periods.append({'id': f'{quarter * 6:02d}-{quarter * 6 + 6:02d}', 'code': sky_of(inside, part, p, threshold),
                            'night': np.mean([h['night'] for h in part], axis=0) > 0.5, 'p': p, 'mm': np.sum([w['mm'] for w in inside], axis=0),
                            't': np.mean([h['t'] for h in part], axis=0), 'wind': part_wind,
                            'dir': part_direction, 'gust': np.max([h['gust'] for h in part], axis=0)})
        days.append({'date': key, 'max': np.max([w['mx'] for w in blocks], axis=0), 'min': np.min([w['mn'] for w in blocks], axis=0),
                     'code': sky_of(blocks, items, likeliest, threshold, [drawn.get(id(w), np.zeros(mask.sum())) for w in blocks]), 'p': probability, 'mm': np.sum([w['mm'] for w in blocks], axis=0),
                     'wind': wind, 'dir': direction, 'gust': np.max([h['gust'] for h in items], axis=0),
                     'feelsMax': feels.max(axis=0), 'feelsMin': feels_min, 'rhMin': rhs.min(axis=0), 'rhMax': rhs.max(axis=0),
                     'periods': periods})
    last = days[-1]['date'] if days else ''
    for key in sorted(store['trend']):
        f = {k: v[mask] for k, v in store['trend'][key].items()}
        if key == last:
            # Its figures come from the detailed run: the margin always holds them.
            days[-1].update(maxLow=np.minimum(f['maxLow'], days[-1]['max']), maxHigh=np.maximum(f['maxHigh'], days[-1]['max']))
        if key <= last:
            continue
        code = with_rain(cover_code(f['cloud']), f['p'] >= WET_DAY, f['mm'] >= 2, (f['max'] + f['min']) / 2 <= 1, np.zeros(mask.sum(), bool))
        days.append({'date': key, 'trend': True, 'max': f['max'], 'min': f['min'], 'maxLow': f['maxLow'], 'maxHigh': f['maxHigh'],
                     'code': code, 'p': f['p'], 'mm': f['mm']})
    return {'days': days[:TOTAL_DAYS], 'hours': hours, 'codes': [c for c, m in zip(places['codes'], mask) if m]}


def whole(values):
    return np.rint(values).astype(int).tolist()


def tenths(values):
    """Under 0.1 mm there is nothing to show; whole numbers lose the .0 to save space."""
    return [int(v) if v == int(v) else v for v in np.round(values.astype(float), 1).tolist()]


def hundredths(values):
    """Hours: the page adds them up in columns, which with tenths would not give the total of the day."""
    return [int(v) if v == int(v) else v for v in np.round(values.astype(float), 2).tolist()]


def fives(values):
    """50 runs do not support a finer figure than 5 % steps; 1-4 % and 96-99 % keep a visible doubt."""
    v = np.asarray(values, dtype=float)
    out = np.rint(v / 5) * 5
    return np.where((v > 0) & (out == 0), 2, np.where((v < 100) & (out == 100), 95, out)).astype(int).tolist()


def entries(data, issued, fetched):
    """{INE code: file contents} from the columns of forecast()."""
    hours, days = data['hours'], data['days']
    start = hours[0]['date']
    offsets = [(h['date'] - start).days * 24 + h['hour'] for h in hours]
    columns = {'temp': [whole(h['t']) for h in hours], 'feels': [whole(h['feels']) for h in hours], 'rain': [fives(h['p']) for h in hours],
               'mm': [hundredths(h['mm']) for h in hours], 'rh': [whole(h['rh']) for h in hours], 'wind': [whole(h['wind']) for h in hours],
               'dir': [h['dir'].tolist() for h in hours], 'gust': [whole(h['gust']) for h in hours], 'cloud': [whole(h['cloud']) for h in hours],
               'sky': [np.where(h['night'], -h['code'], h['code']).astype(int).tolist() for h in hours]}
    ready = []
    for d in days:
        keep = {'date': d['date'], 'max': whole(d['max']), 'min': whole(d['min']), 'code': d['code'].astype(int).tolist(),
                'p': fives(d['p']), 'mm': tenths(d['mm']), 'trend': d.get('trend', False)}
        for name in ('maxLow', 'maxHigh', 'wind', 'gust', 'feelsMax', 'feelsMin', 'rhMin', 'rhMax'):
            if name in d:
                keep[name] = whole(d[name])
        if 'dir' in d:
            keep['dir'] = d['dir'].tolist()
        keep['periods'] = [{'id': p['id'], 'code': p['code'].astype(int).tolist(), 'night': p['night'].tolist(), 'p': fives(p['p']), 'mm': tenths(p['mm']),
                            't': whole(p['t']), 'wind': whole(p['wind']), 'dir': p['dir'].tolist(), 'gust': whole(p['gust'])} for p in d.get('periods', [])]
        ready.append(keep)
    result = {}
    for i, code in enumerate(data['codes']):
        out = []
        for d in ready:
            day = {'date': d['date'], 'max': d['max'][i], 'min': d['min'][i], 'sky': describe(d['code'][i]), 'skyCode': str(d['code'][i]),
                   'rainProbability': d['p'][i], 'rainMm': d['mm'][i]}
            if 'maxLow' in d:
                day.update(maxLow=d['maxLow'][i], maxHigh=d['maxHigh'][i])
            if d['trend']:
                day['trend'] = True
            else:
                day.update(windSpeed=d['wind'][i], windDirection=WINDS[d['dir'][i]], gust=d['gust'][i], feelsMax=d['feelsMax'][i],
                           feelsMin=d['feelsMin'][i], humidityMin=d['rhMin'][i], humidityMax=d['rhMax'][i],
                           periods=[{'period': p['id'], 'sky': describe(p['code'][i]), 'skyCode': str(p['code'][i]) + ('n' if p['night'][i] else ''),
                                     'temp': p['t'][i], 'rainProbability': p['p'][i], 'rainMm': p['mm'][i], 'windSpeed': p['wind'][i],
                                     'windDirection': WINDS[p['dir'][i]], 'gust': p['gust'][i]} for p in d['periods']])
            out.append(day)
        result[code] = {'version': 2, 'source': 'ECMWF', 'fetchedAt': fetched, 'daily': {'days': out, 'issued': issued, 'source': 'ECMWF'},
                        'hourly': {'issued': issued, 'start': start.isoformat(), 'at': offsets, **{k: [row[i] for row in v] for k, v in columns.items()}}}
    return result


def problems(result, codes):
    """Reasons not to publish. Values out of any Spanish record mean a decoding or a unit error."""
    issues = []
    if len(result) < MIN_PLACES or len(result) != len(codes):
        issues.append(f'{len(result)} municipalities of {len(codes)}')
    for code, entry in result.items():
        days = entry['daily']['days']
        if len(days) < 10 or len(entry['hourly']['at']) < 60:
            issues.append(f'{code}: {len(days)} days, {len(entry["hourly"]["at"])} hours')
        elif any(not -35 <= d['min'] <= d['max'] <= 50 or not 0 <= d['rainProbability'] <= 100 or not 0 <= d['rainMm'] <= 500 for d in days):
            issues.append(f'{code}: values out of range')
        if len(issues) > 5:
            break
    dates = [d['date'] for d in next(iter(result.values()))['daily']['days']] if result else []
    if any(datetime.fromisoformat(b) - datetime.fromisoformat(a) != timedelta(days=1) for a, b in zip(dates, dates[1:])):
        issues.append(f'days with a gap: {dates}')
    return issues


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf8')


DAY_KEYS = ('date', 'max', 'min', 'sky', 'skyCode', 'rainProbability', 'trend')


def short_day(day, i):
    """A day for the map of the home page. The first ones keep their parts: what is already over is not announced."""
    out = {k: day[k] for k in DAY_KEYS if k in day}
    if i < 3 and 'periods' in day:
        out['periods'] = [{k: p[k] for k in ('period', 'sky', 'skyCode', 'rainProbability')} for p in day['periods']]
    return out


def publish(folder, result, places, issued, fetched):
    """Everything goes to a temporary folder that replaces the published one in a single move."""
    target, staging, old = folder / FOLDER, folder / (FOLDER + '.new'), folder / (FOLDER + '.old')
    for leftover in (staging, old):
        shutil.rmtree(leftover, ignore_errors=True)
    (staging / 'municipios').mkdir(parents=True)
    for code, entry in result.items():
        write(staging / 'municipios' / f'{code}.json', entry)
    head = {'version': 2, 'source': 'ECMWF', 'issued': issued, 'generatedAt': fetched}
    write(staging / 'portada.json', {**head, 'cities': {slug: {'issued': issued, 'fetchedAt': fetched, 'days': [
        short_day(d, i) for i, d in enumerate(result[places['codes'][places['slugs'][slug]]]['daily']['days'][:8])]} for slug in places['home']}})
    summary = provincias.summary(result, fetched)
    if not summary['days']:
        raise ValueError('no date covers every province')
    write(staging / 'provincias.json', {**summary, 'version': 2, 'source': 'ECMWF', 'issued': issued})
    write(staging / 'index.json', {**head, 'count': len(result)})
    if target.exists():
        target.rename(old)
    staging.rename(target)
    shutil.rmtree(old, ignore_errors=True)


def runs_needed(run, store):
    """The 06 and 18 UTC runs reach six days and the page says that the rest is six hours older: if that longer run was
    missed, it goes first."""
    before = run - timedelta(hours=6)
    return [before, run] if last_step(run) < 360 and store['long'] != iso(before) else [run]


def main():
    sys.stdout.reconfigure(line_buffering=True)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s', stream=sys.stdout)
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', default=os.environ.get('ECMWF_DATA_DIR', 'ecmwf-data'))
    parser.add_argument('--workers', type=int, default=os.cpu_count() or 4)
    parser.add_argument('--check', action='store_true', help='only say whether a newer run is ready (exit 0 = yes, 3 = no)')
    parser.add_argument('--render', action='store_true', help='write the files again from the stored fields')
    parser.add_argument('--run', help='process this run (YYYYMMDDHH) instead of the newest one')
    args = parser.parse_args()
    folder = Path(args.output)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        current = parse_iso(json.loads((folder / FOLDER / 'index.json').read_text(encoding='utf8'))['issued'])
    except (OSError, ValueError, KeyError):
        current = None
    now = datetime.now(UTC)
    if args.check:
        run = newest_run(now, current)
        LOG.info('Published run: %s. Newer run ready: %s', current and iso(current), run and iso(run))
        return 0 if run else 3
    places = load_places()
    store = load_store(folder / 'store.npz', len(places['codes']))
    if not args.render:
        run = datetime.strptime(args.run, '%Y%m%d%H').replace(tzinfo=UTC) if args.run else newest_run(now, current)
        if not run:
            LOG.info('No newer run than %s', current and iso(current))
            return 0
        runs = runs_needed(run, store)
        for each in runs:
            store = fetch(each, places, store, args.workers, datetime(each.year, each.month, each.day, tzinfo=UTC))
        save_store(folder / 'store.npz', store)
    fetched, issued = iso(now), store['run']
    result = {}
    for zone in (False, True):
        result.update(entries(forecast(store, places, zone), issued, fetched))
    issues = problems(result, places['codes'])
    if issues:
        LOG.error('Not published, the previous files stay: %s', '; '.join(issues))
        return 1
    publish(folder, dict(sorted(result.items())), places, issued, fetched)
    LOG.info('Published %d municipalities, run %s', len(result), issued)
    return 0


if __name__ == '__main__':
    sys.exit(main())
