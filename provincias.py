"""Summary per province and day of the forecast of every municipality (provincias.json).

The site's weekend page answers "where will the weather be good?" for the whole country. It cannot read
8,100 files per visit, so municipios.py passes the forecasts it has just published and this module counts,
for each province and date, how many municipalities meet each condition. Nothing is estimated: a
municipality without rain probability or without sky for a day is left out of that day's counts.

Conditions (the page explains them to the reader, keep both in step):
- dry:  rain probability under DRY_BELOW % and no rain, snow or storm in AEMET's sky description;
- good: dry, and the sky is clear, slightly cloudy, high clouds or cloudy intervals (codes 11, 12, 13, 17);
- rain: rain probability of WET_FROM % or more;
- snow: AEMET's sky description for the day includes snow (codes 33-36 and 71-74).
"""
import re
from collections import Counter, defaultdict
from statistics import median

DRY_BELOW = 30
WET_FROM = 50
GOOD_SKY = {11, 12, 13, 17}
MIN_PROVINCES = 52


def sky_number(code):
    match = re.match(r'(\d{2})n?$', str(code or ''))
    return int(match.group(1)) if match else None


def day_flags(day):
    """Conditions of one municipality on one day, or None when AEMET gives no probability or no sky."""
    probability, sky = day.get('rainProbability'), sky_number(day.get('skyCode'))
    if probability is None or sky is None:
        return None
    precipitation = 20 <= sky <= 79
    dry = probability < DRY_BELOW and not precipitation
    return {'dry': dry, 'good': dry and sky in GOOD_SKY, 'rain': probability >= WET_FROM,
            'snow': 33 <= sky <= 36 or 71 <= sky <= 74}


def summary(result, fetched_at):
    """{version, generatedAt, issued, thresholds, days: {date: {province code: counts}}} from municipios.entries()."""
    groups = defaultdict(lambda: defaultdict(list))
    issued = []
    for code, entry in result.items():
        if entry['daily'].get('issued'):
            issued.append(entry['daily']['issued'])
        for day in entry['daily']['days']:
            flags = day_flags(day)
            if flags is not None:
                groups[day['date']][code[:2]].append((day, flags))
    days = {}
    for date in sorted(groups):
        provinces = {}
        for province, rows in sorted(groups[date].items()):
            highs = [day['max'] for day, _ in rows if day.get('max') is not None]
            lows = [day['min'] for day, _ in rows if day.get('min') is not None]
            provinces[province] = {
                'n': len(rows), **{name: sum(flags[name] for _, flags in rows) for name in ('dry', 'good', 'rain', 'snow')},
                'max': round(median(highs)) if highs else None, 'min': round(median(lows)) if lows else None,
                'sky': Counter(str(sky_number(day['skyCode'])) for day, _ in rows).most_common(1)[0][0]}
        # A date that does not cover every province (the edges of the bundle) would make a misleading ranking.
        if len(provinces) >= MIN_PROVINCES:
            days[date] = provinces
    return {'version': 1, 'generatedAt': fetched_at, 'issued': min(issued) if issued else None, 'source': 'AEMET OpenData',
            'thresholds': {'dryBelow': DRY_BELOW, 'wetFrom': WET_FROM}, 'days': days}
