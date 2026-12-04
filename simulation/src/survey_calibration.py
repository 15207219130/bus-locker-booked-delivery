"""Aggregate the 2022 survey into traceable demand inputs, without changing SUMO runs.

Reads the original XLSX using the standard library. No individual records are
exported. Delivery events, parcels, households and individual respondents are
distinct units. Numerical category conversions and adoption are assumptions.
"""
import argparse
from collections import Counter
import csv
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import posixpath
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SHEET = 'National e-commerce survey'
NS = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
FIELDS = {'A': 'response_id', 'B': 'submitted', 'P': 'region', 'AM': 'unit', 'AT': 'shopping_preference',
          'CB': 'frequency', 'DP': 'package_size', 'DT': 'delivery_time',
          'DX': 'home_delivery_failure', 'EE': 'fixed_locker_interest',
          'FL': 'discount', 'FM': 'wait', 'FN': 'distance', 'FO': 'weather'}
WEEKS_PER_YEAR = 365.25 / 7
NEVER = 'Never shops online (structural zero)'
# Each tuple is a lower / central / higher numerical coding scenario, NOT a CI
# or statistical bound. The open-ended categories cannot identify an exact mean.
RATES = {
    NEVER: (0, 0, 0),
    'More than once a week': (1.5, 2, 3),
    'Once a week': (1, 1, 1),
    'Once in 2 weeks': (.5, .5, .5),
    'Once a month': (12 / WEEKS_PER_YEAR,) * 3,
    'Once in 2 to 3 months': tuple(n / WEEKS_PER_YEAR for n in (4, 4.8, 6)),
    'Less than once in 3 months/ or only at specific times such as Christmas':
        tuple(n / WEEKS_PER_YEAR for n in (0, 2, 4)),
}
CODINGS = ('lower', 'central', 'higher')
WAIT_SECONDS = {'30 seconds': 30, '1 minute': 60, '3 minutes': 180, '5 minutes': 300}
DISTANCE_BANDS = {'Less than 50 m': [0, 50], '50-100 m': [50, 100],
                  '100-200 m': [100, 200], '200-500 m': [200, 500]}


def read_survey(path):
    """Read only required columns, validate their headers, and reject duplicate IDs."""
    with zipfile.ZipFile(path) as book:
        strings = [''.join(t.itertext()) for t in
                   ET.fromstring(book.read('xl/sharedStrings.xml')).findall('s:si', NS)]
        relations = {r.get('Id'): r.get('Target') for r in
                     ET.fromstring(book.read('xl/_rels/workbook.xml.rels'))}
        sheets = ET.fromstring(book.read('xl/workbook.xml')).find('s:sheets', NS)
        sheet = next(s for s in sheets if s.get('name') == SHEET)
        target = relations[sheet.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')]
        target = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)
        data = []
        for row in ET.fromstring(book.read(target)).findall('s:sheetData/s:row', NS):
            cells = {}
            for cell in row:
                column = ''.join(c for c in cell.get('r') if c.isalpha())
                if column not in FIELDS:
                    continue
                value = cell.find('s:v', NS)
                value = value.text if value is not None else ''.join(cell.itertext())
                cells[FIELDS[column]] = strings[int(value)] if cell.get('t') == 's' else (value or '')
            data.append(cells)
    headers, rows = data[0], [r for r in data[1:] if r.get('response_id')]
    expected = {'frequency': 'How often do you get an online order delivered?',
                'wait': 'How much time are you willing to wait for your parcel at the bus stop?',
                'distance': 'What is the farthest distance of the bus stop that is acceptable to you?'}
    for key, label in expected.items():
        if headers.get(key) != label:
            raise ValueError(f'Survey schema changed: {key}')
    if 'SE07' not in headers.get('unit', '') or 'HamU' not in headers.get('region', ''):
        raise ValueError('Survey reporting-unit/geography columns changed')
    if len({r['response_id'] for r in rows}) != len(rows):
        raise ValueError('Duplicate response IDs; resolve before calibration')
    if any(r.get('unit') not in ('A1', 'A2') for r in rows):
        raise ValueError('Unknown household/individual reporting unit')
    return rows


def frequency_summary(rows):
    counts, missing = Counter(), 0
    for row in rows:
        frequency = row.get('frequency', '')
        never = row.get('shopping_preference') == 'I never shop online'
        if never and frequency:
            raise ValueError('Contradictory never-online and delivery-frequency answers')
        if not frequency:
            if never:
                counts[NEVER] += 1
            else:
                missing += 1
            continue
        if frequency not in RATES:
            raise ValueError(f'Unmapped delivery-frequency category: {frequency}')
        counts[frequency] += 1
    n = sum(counts.values())
    means = {coding: sum(count * RATES[label][i] for label, count in counts.items()) / n if n else None
             for i, coding in enumerate(CODINGS)}
    return dict(sample_n=len(rows), usable_n=n, item_missing_n=missing,
                structural_zero_n=counts[NEVER], category_counts=dict(counts),
                weekly_delivery_events_per_reporting_unit=means)


def distribution(rows, field):
    counts = Counter(row.get(field, '') for row in rows)
    missing = counts.pop('', 0)
    n = sum(counts.values())
    return dict(sample_n=len(rows), answered_n=n, missing_n=missing,
                distribution=[dict(label=label, count=count, probability_given_answer=count / n)
                              for label, count in sorted(counts.items())])


def preference_summary(rows):
    result = {key: distribution(rows, key) for key in
              ('wait', 'distance', 'discount', 'weather', 'delivery_time', 'package_size', 'home_delivery_failure')}
    for field, mapping in [('wait', WAIT_SECONDS), ('distance', DISTANCE_BANDS)]:
        for item in result[field]['distribution']:
            if item['label'] not in mapping:
                raise ValueError(f'Unmapped {field} response: {item["label"]}')
            item['seconds' if field == 'wait' else 'band_m'] = mapping[item['label']]
    pairs = Counter((r.get('wait'), r.get('distance')) for r in rows if r.get('wait') and r.get('distance'))
    n = sum(pairs.values())
    result['joint_wait_distance'] = dict(sample_n=len(rows), answered_n=n, missing_n=len(rows) - n,
        distribution=[dict(wait_seconds=WAIT_SECONDS[w], distance_band_m=DISTANCE_BANDS[d],
                           count=count, probability_given_answer=count / n)
                      for (w, d), count in sorted(pairs.items())])
    return result


def build_profiles(rows):
    profiles = {}
    for name, selected in [('national', rows), ('hamilton', [r for r in rows if r.get('region') in ('HamR', 'HamS', 'HamU')])]:
        profiles[name] = dict(sample_n=len(selected), region_counts=dict(Counter(r['region'] for r in selected)),
            household=frequency_summary([r for r in selected if r['unit'] == 'A1']),
            individual=frequency_summary([r for r in selected if r['unit'] == 'A2']),
            preferences=preference_summary(selected))
    return profiles


def weekly_parcels(rate, *, households, adoption, parcels_per_event, growth, demand_multiplier):
    values = [rate, households, adoption, parcels_per_event, growth, demand_multiplier]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in values):
        raise ValueError('Volume scaling requires explicit finite nonnegative inputs')
    if adoption > 1:
        raise ValueError('Adoption must be a fraction between zero and one')
    return rate * households * adoption * parcels_per_event * growth * demand_multiplier


def write_csv(path, rows):
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def calibrate(source, output):
    source, output = Path(source), Path(output)
    output.mkdir(parents=True, exist_ok=True)
    records = read_survey(source)
    profiles = build_profiles(records)
    dates = [datetime.fromisoformat(r['submitted']).date().isoformat() for r in records if r.get('submitted')]
    payload = dict(source_file=source.name, source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        source_sheet=SHEET, source_columns=FIELDS, survey_vintage='December 2022',
        collection_dates=dict(first=min(dates) if dates else None, last=max(dates) if dates else None,
                              answered_n=len(dates)),
        weighting='Unweighted sample; no survey-weight column identified',
        geography='Hamilton means workbook codes HamR/HamS/HamU, not the catchment of routes 5B/51/1',
        rate_unit='Delivery events per reporting unit per week, not measured parcels',
        weeks_per_year=WEEKS_PER_YEAR,
        category_weekly_rate_assumptions={label: dict(zip(CODINGS, values)) for label, values in RATES.items()},
        uncertainty='Coding sensitivity only; not confidence bounds, representative population estimates or 2026 forecasts',
        profiles=profiles)
    (output / 'profiles.json').write_text(json.dumps(payload, indent=2) + '\n')
    frequencies, preferences = [], []
    for region, profile in profiles.items():
        for unit in ('household', 'individual'):
            summary = profile[unit]
            for label, count in summary['category_counts'].items():
                frequencies.append(dict(region=region, reporting_unit=unit, category=label, count=count,
                    sample_n=summary['sample_n'], usable_n=summary['usable_n'], item_missing_n=summary['item_missing_n'],
                    probability=count / summary['usable_n']))
        for field, summary in profile['preferences'].items():
            if field == 'joint_wait_distance':
                continue
            for item in summary['distribution']:
                preferences.append(dict(region=region, field=field, category=item['label'], count=item['count'],
                    sample_n=summary['sample_n'], answered_n=summary['answered_n'], missing_n=summary['missing_n'],
                    probability_given_answer=item['probability_given_answer']))
    write_csv(output / 'delivery_frequencies.csv', frequencies)
    write_csv(output / 'pickup_preferences.csv', preferences)
    volumes = []
    for region, profile in profiles.items():
        for adoption in (.1, .25, .5):
            for multiplier in (.5, 1, 2):
                row = dict(region=region, households=1000, assumed_adoption=adoption,
                           assumed_parcels_per_delivery_event=1, assumed_growth_since_survey=1, demand_multiplier=multiplier)
                for coding, rate in profile['household']['weekly_delivery_events_per_reporting_unit'].items():
                    row['expected_weekly_parcels_' + coding] = weekly_parcels(rate, households=1000, adoption=adoption,
                        parcels_per_event=1, growth=1, demand_multiplier=multiplier)
                volumes.append(row)
    write_csv(output / 'volume_sensitivity.csv', volumes)
    h = profiles['hamilton']; rates = h['household']['weekly_delivery_events_per_reporting_unit']
    lines = ['# Survey-informed demand calibration', '',
        f'Source: `{source.name}`, sheet `{SHEET}`. SHA-256: `{payload["source_sha256"]}`.', '',
        f'Submission dates: {payload["collection_dates"]["first"]}–{payload["collection_dates"]["last"]}. '
        'Only the primary respondent sheet is used. Auxiliary subsets and summary sheets are not stacked as additional respondents.', '',
        f'The source has {profiles["national"]["sample_n"]:,} respondents. Hamilton-coded respondents number {h["sample_n"]}: '
        f'{h["household"]["sample_n"]} household reports and {h["individual"]["sample_n"]} individual reports. These units are analyzed separately.', '',
        '## Delivery frequency', '',
        f'The Hamilton household mean is **{rates["central"]:.4f} delivery events per household per week** under the central category coding, '
        f'or **{1000*rates["central"]:.1f} per 1,000 households before bus-locker adoption**. '
        f'Alternative category codings give {1000*rates["lower"]:.1f}–{1000*rates["higher"]:.1f} events per 1,000 households per week. This range is sensitivity to assumptions, not a confidence interval.', '',
        f'The denominator includes {h["household"]["structural_zero_n"]} Hamilton household respondents who never shop online, coded as structural zero. '
        'Other missing delivery-frequency answers would be excluded and counted as item nonresponse. The supplied workbook has no such additional missing frequency answers. No weighting or pooling of household and individual reports is applied.', '',
        '“More than once a week” is coded as 1.5 / 2 / 3 events per week in the lower / central / higher scenarios. '
        '“Once in 2 to 3 months” uses 4 / 4.8 / 6 events per year; the rare/seasonal category uses 0 / 2 / 4 per year. '
        'Monthly answers use 12 events per 365.25-day year. Exact rates in the open-ended categories are not identified by the survey.', '',
        '## Normalized bus-locker scenarios', '',
        'Expected weekly parcels = households × weekly delivery-event rate × adoption × parcels per event × growth factor × demand multiplier.', '',
        'The following illustrations use 1,000 households, one parcel per delivery event, no growth since the survey and multiplier 1. '
        'These are explicit assumptions, not observed adoption or Hamilton route totals.', '',
        '| Assumed adoption | Expected parcels/week |', '|---|---:|']
    for adoption in (.1, .25, .5):
        lines.append(f'| {adoption:.0%} | {1000*rates["central"]*adoption:.1f} |')
    lines += ['', 'The CSV also provides 0.5× / 1× / 2× demand scenarios and a national-sample comparison. '
        'Do not multiply the sum across overlapping route catchments: households must be counted once.', '',
        '## Pickup preferences', '',
        f'Hamilton waiting-time answers: {h["preferences"]["wait"]["answered_n"]}/{h["sample_n"]}; '
        f'distance answers: {h["preferences"]["distance"]["answered_n"]}/{h["sample_n"]}; '
        f'complete wait–distance pairs: {h["preferences"]["joint_wait_distance"]["answered_n"]}. '
        'Marginals retain their own denominators. The joint distribution preserves observed pairs among complete cases; it does not impute missing answers. '
        'Stated waiting choices map to 30, 60, 180 and 300 seconds. Distance responses remain intervals, not measured point distances. '
        'These respondent-level stated preferences are not observations of actual waiting, no-shows or household parcel counts.', '',
        '## Mapping to the simulation', '',
        '| Survey measure | Intended model use | Additional identification needed |',
        '|---|---|---|',
        '| Delivered-order frequency (CB), household unit (AM) | Area-wide weekly arrival intensity | Catchment households, adoption, parcels/event, growth and scheduled/instant booking split |',
        '| Bus-stop waiting tolerance (FM) | Customer pickup patience | Arrival/notification behavior; this is not the bus dwell or extra-wait budget |',
        '| Acceptable bus-stop distance (FN) | Spatial eligibility for pickup | Household locations, walking-network distances and treatment of interval-valued answers |',
        '| Usual home-delivery time (DT) | Descriptive timing evidence | It does not identify the time bus-locker requests are placed |',
        '| Typical package size (DP) | Descriptive size mix | Physical dimensions and number of parcels per order |', '',
        'The current generator in `src/dispatch.py` creates a fixed scheduled count per bus trip and uniform-rate instant requests. '
        'An area-level household delivery rate should not be substituted directly for either parameter: doing so would couple demand to bus supply or treat all orders as instant bookings. '
        'The opt-in survey generator in `src/survey_demand.py` draws total area demand first, then applies an explicit booking split and spatial assignment. '
        'The current 7,200-second customer waiting stage in `src/campus_operations.py` is separate from bus dwell limits; the survey waiting distribution can inform a dedicated customer-patience model.', '',
        '## What remains an assumption', '',
        '- Number of households in the union of the three route catchments and actual bus-locker adoption.',
        '- Parcels per delivery event, parcel dimensions, changes between the survey and the simulation year, and seasonal/day-of-week effects.',
        '- Scheduled versus instant booking share, request release times, stop-level OD distributions and locker no-show probability.',
        '- Home delivery time of day describes completed home deliveries, not bus-locker booking times. Fixed automated-locker interest is not bus-locker adoption. Qualitative home-delivery failures are not numerical bus-locker no-show rates.', '',
        'The 2022 sample is unweighted and the Hamilton subgroup is small. It is a calibration starting point, not a representative estimate for routes 5B/51/1 or current-year demand. '
        'The original workbook, previous synthetic configuration and week_03 outputs are unchanged. '
        'Select `configs/hamilton_survey_week.json` in the weekly runner to generate and use survey-derived orders. '
        'Its 1,000 households, 25% adoption and 80% scheduled booking share are reference assumptions. '
        'Small native SUMO/Gurobi integration tests exercise this input path; generated demand is not a new seven-day delivery result.', '',
        '## Files', '',
        '- `profiles.json`: source hash, column mapping, units, numerical assumptions, separate sample profiles and joint pickup preferences.',
        '- `delivery_frequencies.csv`: frequency categories with sample and usable denominators.',
        '- `pickup_preferences.csv`: response distributions with answered and missing counts.',
        '- `volume_sensitivity.csv`: explicitly assumed adoption, category coding and demand-multiplier combinations.', '',
        'Rebuild from the project root:', '', '```sh',
        '.venv/bin/python simulation/src/survey_calibration.py', '```', '']
    (output / 'README.md').write_text('\n'.join(lines))
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT / 'data/Nationalwide_survey_results_completes_Dec2022.xlsx')
    parser.add_argument('--output', type=Path, default=ROOT / 'data/processed/survey_2022')
    args = parser.parse_args()
    calibrate(args.source, args.output)
    print('Saved aggregate calibration profiles:', args.output)


if __name__ == '__main__':
    main()
