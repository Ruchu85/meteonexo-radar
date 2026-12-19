#!/usr/bin/env python3
"""ICON-EU (DWD open data) precipitation + cloud forecast -> Web Mercator PNG sequence.

Source: Deutscher Wetterdienst open data, ICON-EU on its native triangular grid (~6.5 km), hourly to
+78 h and 3-hourly to +120 h for the 00/06/12/18 UTC runs. Since December 2026 DWD serves it only from
the v1 tree (weather/nwp/v1/m/icon-eu/p/<VAR>/r/<run>/s/PT<hhh>H00M.grib2, uncompressed, unstructured
grid); the old regular lat-lon tree (weather/nwp/icon-eu/grib/) answers 404. Cell coordinates come with
every run as CLAT/CLON, so the cells around Iberia are triangulated once per run and every field is
interpolated linearly to the radar's Web Mercator frame. Licence: free use including
commercial, attribution "Quelle: Deutscher Wetterdienst" (GeoNutzV / DL-DE-BY-2.0).

Output (in <output>/model): one PNG per valid time with clouds (grey) under precipitation rate
(mm/h colour scale), plus manifest.json. A run is processed once; later cycles reuse the files.
A failed or incomplete run never replaces the previous valid manifest.
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import urlparse

import numpy as np
from PIL import Image
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from rasterio.warp import transform
from scipy.spatial import Delaunay

UTC = dt.timezone.utc
SOURCE = 'https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/'
RUNS = ('00', '06', '12', '18')               # the runs that reach +120 h
STEPS = list(range(0, 79)) + list(range(81, 121, 3))
BOUNDS = (-11.5, 34.5, 5.5, 45.6)             # same extent as the radar, so the viewer reuses it
WIDTH = 1024
# Precipitation rate (mm/h) colour scale: drizzle -> heavy showers -> extreme.
RATE_STOPS = np.array([0.1, 0.5, 1, 2, 4, 8, 15, 30], dtype=np.float32)
RATE_COLORS = np.array([[168, 214, 240], [110, 180, 232], [55, 135, 215], [30, 90, 190],
                        [250, 210, 70], [245, 140, 50], [220, 50, 70], [160, 60, 170]], dtype=np.float32)
RUN_RE = re.compile(r'href="(\d{4}-\d{2}-\d{2})T(\d{2})%3A00/"')
STEP_RE = re.compile(r'PT(\d{3})H00M\.grib2')
LOG = logging.getLogger('meteonexo.model')
# Bump when the rendering changes: an already processed run is rendered again with the new look.
RENDER_VERSION = 3


def iso(value): return value.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def session():
    s = requests.Session()
    s.headers.update({'User-Agent': 'MeteoNexo-Model/1.0 (+DWD-opendata-consumer)'})
    s.mount('https://', HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1.5, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=['GET'])))
    return s


def fetch(s, url, limit=16 * 1024 * 1024):
    # Only DWD's open-data tree can be requested; every URL is built here.
    u = urlparse(url)
    if u.scheme != 'https' or u.netloc != 'opendata.dwd.de' or not u.path.startswith('/weather/nwp/v1/m/icon-eu/p/'):
        raise ValueError('Unexpected source URL')
    r = s.get(url, timeout=(15, 120), allow_redirects=False)
    r.raise_for_status()
    if len(r.content) > limit:
        raise ValueError('Source file exceeds limit')
    return r.content


def run_url(var, run):
    """Directory of one variable and run: .../<VAR>/r/2026-12-18T00%3A00/s/"""
    return f"{SOURCE}{var}/r/{run.strftime('%Y-%m-%dT%H')}%3A00/s/"


def step_url(var, run, step):
    return f'{run_url(var, run)}PT{step:03d}H00M.grib2'


def complete_runs(s):
    """Newest 00/06/12/18 run whose TOT_PREC directory already lists every step up to +120 h.

    Candidates are checked newest first (at most three listings) and the first complete one wins."""
    listing = fetch(s, f'{SOURCE}TOT_PREC/r/', limit=1024 * 1024).decode('utf8', 'replace')
    runs = sorted({dt.datetime.strptime(f'{d}{h}', '%Y-%m-%d%H').replace(tzinfo=UTC)
                   for d, h in RUN_RE.findall(listing) if h in RUNS}, reverse=True)
    for run in runs[:3]:
        steps = {int(x) for x in STEP_RE.findall(fetch(s, run_url('TOT_PREC', run), limit=1024 * 1024).decode('utf8', 'replace'))}
        if set(STEPS) <= steps:
            return [run]
    return []


def decode(grib):
    """GRIB2 message on the ICON unstructured grid -> (values[ncells] float32 with NaN, grid uuid)."""
    import eccodes
    h = eccodes.codes_new_from_message(grib)
    try:
        n = eccodes.codes_get(h, 'numberOfDataPoints')
        if n > 4_000_000:
            raise ValueError('Unexpected grid size')
        vals = eccodes.codes_get_values(h).astype(np.float32)
        vals[vals == eccodes.codes_get(h, 'missingValue')] = np.nan
        uuid = eccodes.codes_get_string(h, 'uuidOfHGrid') if eccodes.codes_is_defined(h, 'uuidOfHGrid') else ''
        return vals, uuid
    finally:
        eccodes.codes_release(h)


def output_shape(width=WIDTH):
    """Height of the Web Mercator frame for the radar extent (same frame as the radar images)."""
    xx, yy = transform('EPSG:4326', 'EPSG:3857', [BOUNDS[0], BOUNDS[2]], [BOUNDS[1], BOUNDS[3]])
    return round(width * (yy[1] - yy[0]) / (xx[1] - xx[0])), width, xx, yy


class Regridder:
    """Linear interpolation from scattered model cells (lat, lon in degrees) to the Mercator frame.

    Only cells inside the radar extent plus a margin are triangulated; pixels outside the
    triangulation stay NaN. Built once per run and applied to every field of that run."""

    def __init__(self, lat, lon, width=WIDTH, margin=1.0):
        lon = np.where(lon > 180, lon - 360, lon)
        keep = np.flatnonzero((lon >= BOUNDS[0] - margin) & (lon <= BOUNDS[2] + margin) &
                              (lat >= BOUNDS[1] - margin) & (lat <= BOUNDS[3] + margin) &
                              np.isfinite(lat) & np.isfinite(lon))
        if keep.size < 100:
            raise ValueError('Model grid does not cover the radar extent')
        h, w, xx, yy = output_shape(width)
        px = xx[0] + (np.arange(w) + 0.5) * (xx[1] - xx[0]) / w
        py = yy[1] - (np.arange(h) + 0.5) * (yy[1] - yy[0]) / h      # row 0 = north, like the radar
        mx, my = np.meshgrid(px, py)
        plon, plat = transform('EPSG:3857', 'EPSG:4326', mx.ravel().tolist(), my.ravel().tolist())
        pts = np.column_stack([plon, plat])
        tri = Delaunay(np.column_stack([lon[keep], lat[keep]]))
        simplex = tri.find_simplex(pts)
        inside = simplex >= 0
        t = tri.transform[simplex[inside]]
        b = np.einsum('ijk,ik->ij', t[:, :2], pts[inside] - t[:, 2])
        self.weights = np.column_stack([b, 1 - b.sum(axis=1)]).astype(np.float32)
        self.cells = keep[tri.simplices[simplex[inside]]]
        self.inside, self.shape, self.ncells = inside, (h, w), lat.size

    def __call__(self, vals):
        if vals.size != self.ncells:
            raise ValueError('Field and coordinates come from different grids')
        out = np.full(self.shape[0] * self.shape[1], np.nan, dtype=np.float32)
        out[self.inside] = (vals[self.cells] * self.weights).sum(axis=1)
        return out.reshape(self.shape)


def render(rate, clouds):
    """Clouds (total cover %) as translucent grey, precipitation rate (mm/h) coloured on top."""
    h, w = rate.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    cc = np.nan_to_num(clouds, nan=0.0)
    alpha = np.clip((cc - 20) / 80, 0, 1) * 170
    # Slate grey: visible over the light IGN base map without hiding it.
    rgba[..., 0] = 112; rgba[..., 1] = 122; rgba[..., 2] = 138
    rgba[..., 3] = alpha.astype(np.uint8)
    r = np.nan_to_num(rate, nan=0.0)
    wet = r >= RATE_STOPS[0]
    lr = np.log(np.clip(r, RATE_STOPS[0], RATE_STOPS[-1]))
    for ch in range(3):
        rgba[..., ch] = np.where(wet, np.interp(lr, np.log(RATE_STOPS), RATE_COLORS[:, ch]), rgba[..., ch]).astype(np.uint8)
    rgba[..., 3] = np.where(wet, 245, rgba[..., 3])
    return rgba, int(np.count_nonzero(wet))


def atomic_png(target, array):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix='.png', dir=target.parent, delete=False) as fh:
        temp = Path(fh.name)
    try:
        # A 96-colour palette (alpha kept) cuts each frame ~8x with no visible change on this colour scale.
        Image.fromarray(array).quantize(colors=96, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE).save(temp, format='PNG', optimize=True)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def atomic_json(target, value):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=target.parent, delete=False) as fh:
        json.dump(value, fh, ensure_ascii=False, separators=(',', ':')); temp = Path(fh.name)
    os.replace(temp, target)


def rates(totals):
    """Accumulated precipitation per step -> mean rate (mm/h) over the interval ending at each step."""
    out, prev_step, prev = {}, None, None
    for step in sorted(totals):
        if prev is not None:
            out[step] = np.clip(totals[step] - prev, 0, None) / (step - prev_step)
        prev_step, prev = step, totals[step]
    return out


def process(s, run, output, base):
    stamp = run.strftime('%Y%m%d%H')
    lat, grid = decode(fetch(s, step_url('CLAT', run, 0)))
    lon, grid_lon = decode(fetch(s, step_url('CLON', run, 0)))
    if grid != grid_lon:
        raise ValueError('CLAT and CLON describe different grids')
    regrid = Regridder(lat, lon)
    totals, clouds = {}, {}
    for step in STEPS:
        for var, store in (('TOT_PREC', totals), ('CLCT', clouds)):
            if var == 'CLCT' and step == 0:
                continue
            vals, uuid = decode(fetch(s, step_url(var, run, step)))
            if grid and uuid and uuid != grid:
                raise ValueError(f'{var} +{step} h is not on the grid of CLAT/CLON')
            store[step] = regrid(vals)
    frames = []
    for step, rate in rates(totals).items():
        valid = run + dt.timedelta(hours=step)
        rgba, wet = render(rate, clouds[step])
        name = f'{stamp}-{step:03d}.png'
        atomic_png(output / name, rgba)
        frames.append({'id': valid.strftime('%Y%m%dT%H%M%SZ'), 'time': iso(valid), 'step': step,
                       'intervalHours': 1 if step <= 78 else 3, 'image': f'{base}/model/{name}', 'wetPixels': wet})
    return frames


def manifest(run, frames, now):
    return {'version': 1, 'renderVersion': RENDER_VERSION, 'product': 'ICON-EU', 'quantity': 'precipitation_rate', 'unit': 'mm/h', 'projection': 'EPSG:3857',
            'bounds': list(BOUNDS), 'run': iso(run), 'generatedAt': iso(now), 'frames': frames,
            'source': 'Deutscher Wetterdienst (DWD), modelo ICON-EU', 'license': 'DL-DE-BY-2.0 / GeoNutzV',
            'sourceUrl': 'https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/',
            'processing': 'Recorte de Peninsula y Baleares, interpolacion lineal desde la rejilla nativa de ICON a Web Mercator, tasa media por intervalo y escala de color de TiempoEn.'}


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', default=os.environ.get('RADAR_DATA_DIR', str(Path(__file__).resolve().parents[1] / 'data/radar')))
    p.add_argument('--public-base', default=os.environ.get('RADAR_PUBLIC_BASE_URL', '/radar-data'))
    args = p.parse_args()
    out = Path(args.output) / 'model'; out.mkdir(parents=True, exist_ok=True)
    s = session(); now = dt.datetime.now(UTC)
    runs = complete_runs(s)
    if not runs:
        LOG.warning('No complete ICON-EU run listed; keeping the previous forecast'); return 0
    run = runs[-1]
    current = out / 'manifest.json'
    previous = json.loads(current.read_text()) if current.exists() else {}
    if previous.get('run') == iso(run) and previous.get('renderVersion') == RENDER_VERSION:
        LOG.info('ICON-EU %s already processed', iso(run)); return 0
    stage = Path(tempfile.mkdtemp(dir=out.parent, prefix='model-'))
    try:
        frames = process(s, run, stage, args.public_base.rstrip('/'))
        if len(frames) < 80:
            raise RuntimeError(f'Only {len(frames)} frames processed')
        # Swap in the new run: images first, manifest last; then drop the previous run's images.
        for f in stage.glob('*.png'):
            os.replace(f, out / f.name)
        atomic_json(current, manifest(run, frames, now))
        keep = {Path(f['image']).name for f in frames}
        for f in out.glob('*.png'):
            if f.name not in keep:
                f.unlink(missing_ok=True)
        LOG.info('ICON-EU %s published: %s frames to %s', iso(run), len(frames), frames[-1]['time'])
        return 0
    except Exception as exc:
        LOG.error('ICON-EU %s failed (%s: %s); previous forecast kept', iso(run), type(exc).__name__, exc)
        return 1
    finally:
        shutil.rmtree(stage, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
