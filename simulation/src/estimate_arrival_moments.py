"""Planning arrival moments from the stop records of ordinary-bus runs (multi-window design, step 3).

Each run folder is a `run_environmental` ordinary-arm folder (`cases/<level>/<date>/baseline`) holding
`bus_stops.csv` (one row per visit: actual arrival) next to `../inputs/scenario.json` (the timetable);
only runs whose audit passed (`../baseline_complete.json`, with a matching bus_stops.csv hash) are accepted.
The arrival delay of a visit is its arrival minus the timetable arrival; visits passed on demand count
at their passage time, teleported and bypassed visits are excluded. Moments are kept per
(route, direction, stop, hour of the timetable arrival), per three-hour block and per
(route, direction, stop), each once per day type (weekday Mon-Fri, weekend Sat-Sun, from the service
date) and once pooled over both; `optimization.planning.MomentTable` uses the day-type hourly cell when
it holds at least `min_count` arrivals, else the day-type block, else the day-type stop overall, then the
same three pooled cells, else zero mean and the route-direction median standard deviation. All sources
must share one hourly profile and one background traffic volume (cars and walkers per hour, riders per
trip, window options, read from the week config of the study's registered inputs, and the study's
background-car multiplier), recorded in the output. Run folders
are read only.

    .venv/bin/python simulation/src/estimate_arrival_moments.py \\
        simulation/results/hamilton/eta_runs_seed301_20261123/cases/medium/*/baseline \\
        --output simulation/data/processed/arrival_moments_<name>/moments.json
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics

from hamilton_gtfs import ROOT
from optimization.planning import (MOMENTS_SCHEMA, DEFAULT_MIN_COUNT, VOLUME_KEYS, MomentTable, block_of, day_type, hour_of,
                                   profile_content_sha256, traffic_volume)

USED_STATES = ('stopped', 'skipped')


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def run_volume(folder, meta):
    """Traffic volume behind an arm folder: the week config of the study's registered inputs, times the
    study's background-car multiplier (cross-checked against the multiplier the scenario records).

    No guessing: a study without a readable source_directory manifest holding the volume keys is refused.
    """
    study = Path(folder).resolve().parents[3]
    manifest_path = study / 'manifest.json'
    if not manifest_path.is_file():
        raise ValueError(f'{folder}: no study manifest; the traffic volume of the run is unknown')
    manifest = json.loads(manifest_path.read_text())
    source = manifest.get('source_directory')
    inputs = Path(source) / 'manifest.json' if source else None
    if inputs is None or not inputs.is_file():
        raise ValueError(f'{folder}: the study names no readable registered inputs (source_directory); traffic volume unknown')
    config = json.loads(inputs.read_text()).get('config', {})
    multiplier = manifest.get('settings', {}).get('traffic_volume_multiplier', 1)
    recorded = (meta.get('traffic_volume') or {}).get('multiplier', 1)
    if float(recorded) != float(multiplier):
        raise ValueError(f'{folder}: scenario records car multiplier {recorded}, the study settings {multiplier}')
    return dict(traffic_volume(config, multiplier), source='week_config', source_manifest=str(inputs))


def run_delays(folder):
    """[(route, direction, stop, hour, delay)] of one arm folder, and a source record."""
    folder = Path(folder)
    scenario = folder.parent / 'inputs' / 'scenario.json'
    if folder.name != 'baseline':
        raise ValueError(f'{folder}: only ordinary-arm (baseline) folders estimate planning moments')
    if not (folder / 'bus_stops.csv').is_file() or not scenario.is_file():
        raise ValueError(f'{folder}: needs bus_stops.csv and ../inputs/scenario.json')
    marker = folder.parent / 'baseline_complete.json'
    if not marker.is_file():
        raise ValueError(f'{folder}: no run audit (baseline_complete.json)')
    audit = json.loads(marker.read_text())
    if not audit.get('passed'):
        raise ValueError(f'{folder}: run audit failed: {audit.get("issues")}')
    if audit.get('files_sha256', {}).get('bus_stops.csv') != digest(folder / 'bus_stops.csv'):
        raise ValueError(f'{folder}: bus_stops.csv does not match its audited hash')
    meta = json.loads(scenario.read_text())
    day = day_type(meta.get('service_date'))
    records, excluded = [], Counter()
    with (folder / 'bus_stops.csv').open(newline='') as stream:
        for row in csv.DictReader(stream):
            if row['stop_state'] not in USED_STATES:
                excluded[row['stop_state']] += 1
                continue
            bus = meta['buses'][row['bus']]
            stop = bus['stops'][int(row['visit_index']) - 1]
            if stop['id'] != row['stop']:
                raise ValueError(f'{folder}: visit {row["bus"]}/{row["visit_index"]} does not match the timetable')
            scheduled = stop.get('arrival', stop['departure'])
            records.append((bus['line'], str(bus.get('direction_id', '')), stop['id'], hour_of(scheduled),
                            float(row['arrival']) - scheduled, day))
    source = dict(folder=str(folder), bus_stops_sha256=digest(folder / 'bus_stops.csv'),
                  scenario_sha256=digest(scenario), service_date=meta.get('service_date'), day_type=day, seed=meta.get('seed'),
                  traffic_volume=run_volume(folder, meta),
                  hourly_profiles_file=meta.get('hourly_profiles_file'),
                  hourly_profiles_content_sha256=profile_content_sha256(meta.get('hourly_profiles')), visits_used=len(records),
                  visits_excluded=dict(excluded))
    cells = {(day, bus['line'], str(bus.get('direction_id', '')), s['id'], hour_of(s.get('arrival', s['departure'])))
             for bus in meta['buses'].values() for s in bus['stops']}
    return records, source, cells


def moments(values):
    n = len(values)
    return dict(n=n, mean=round(statistics.fmean(values), 3), sd=round(statistics.stdev(values), 3) if n > 1 else 0.0)


def estimate(folders, min_count=DEFAULT_MIN_COUNT, provisional=False, note=''):
    hourly, block, overall = defaultdict(list), defaultdict(list), defaultdict(list)
    day_hourly, day_block, day_overall = defaultdict(list), defaultdict(list), defaultdict(list)
    sources, timetable_cells = [], set()
    resolved_folders = [Path(f).resolve() for f in folders]
    if len(set(resolved_folders)) != len(resolved_folders):
        raise ValueError('Duplicate source folders')
    for folder in folders:
        records, source, cells = run_delays(folder)
        sources.append(source)
        timetable_cells |= cells
        for route, direction, stop, hour, delay, day in records:
            hourly[route, direction, stop, hour].append(delay)
            block[route, direction, stop, block_of(hour)].append(delay)
            overall[route, direction, stop].append(delay)
            day_hourly[day, route, direction, stop, hour].append(delay)
            day_block[day, route, direction, stop, block_of(hour)].append(delay)
            day_overall[day, route, direction, stop].append(delay)
    profiles = {src['hourly_profiles_content_sha256'] for src in sources}
    if len(profiles) != 1:
        raise ValueError(f'Sources were run under different hourly profiles: {sorted(map(str, profiles))}')
    content = profiles.pop()
    volumes = {json.dumps({k: src['traffic_volume'][k] for k in VOLUME_KEYS}, sort_keys=True) for src in sources}
    if len(volumes) != 1:
        raise ValueError(f'Sources were run under different traffic volumes: {sorted(volumes)}')
    volume = json.loads(volumes.pop())
    profile_file = next((src['hourly_profiles_file'] for src in sources if src['hourly_profiles_file']), None)
    if profile_file is None and content is not None:
        # Older inputs embed the profile without naming its file: identify it among the configs.
        for path in sorted((ROOT / 'configs').glob('hamilton_hourly_profiles*.json')):
            if profile_content_sha256(json.loads(path.read_text())) == content:
                profile_file = str(path.relative_to(ROOT))
                break
    rows = lambda table, names: [dict(zip(names, key), **moments(v)) for key, v in sorted(table.items())]
    data = dict(schema=MOMENTS_SCHEMA, created_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                provisional=provisional, note=note, min_count=min_count,
                hourly_profiles_file=profile_file, hourly_profiles_content_sha256=content,
                hourly_profiles_sha256=digest(ROOT / profile_file) if profile_file else None,
                traffic_volume=volume, day_types=dict(Counter(src['day_type'] for src in sources)),
                delay_definition='actual arrival (SUMO stop start, or passage time of a stop passed on demand) minus timetable arrival, seconds; teleported and bypassed visits excluded',
                key_definition='route, GTFS direction_id, simulated stop id, hour of day of the timetable arrival (block = hour // 3); day_type tables add weekday (Mon-Fri) or weekend (Sat-Sun) of the service date',
                fallback_rule=f'day-type hour, day-type 3-hour block, day-type route-direction-stop overall, then pooled hour, block, overall, each if n >= {min_count}; else mean 0 and the route-direction median sd',
                sources=sources,
                hourly=rows(hourly, ('route', 'direction', 'stop', 'hour')),
                block=rows(block, ('route', 'direction', 'stop', 'block')),
                overall=rows(overall, ('route', 'direction', 'stop')),
                day_type=dict(hourly=rows(day_hourly, ('day_type', 'route', 'direction', 'stop', 'hour')),
                              block=rows(day_block, ('day_type', 'route', 'direction', 'stop', 'block')),
                              overall=rows(day_overall, ('day_type', 'route', 'direction', 'stop'))))
    by_route = defaultdict(list)
    for r in data['overall']:
        if r['n'] >= min_count:
            by_route[f'{r["route"]}|{r["direction"]}'].append(r['sd'])
    data['route_direction_median_sd'] = {k: round(statistics.median(v), 3) for k, v in sorted(by_route.items())}
    every = [sd for v in by_route.values() for sd in v]
    data['global_median_sd'] = round(statistics.median(every), 3) if every else 0.0
    table = MomentTable(data)
    resolved = [dict(day_type=day, route=r, direction=d, stop=s, hour=h,
                     **dict(zip(('mean', 'sd', 'n', 'level'), table.lookup(r, d, s, h, day))))
                for day, r, d, s, h in sorted(timetable_cells)]
    data['resolved'] = resolved
    data['resolved_levels'] = dict(Counter(r['level'] for r in resolved))
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('runs', type=Path, nargs='+', help='ordinary-arm folders (cases/<level>/<date>/baseline)')
    parser.add_argument('--output', type=Path, required=True, help='new moments JSON file (never overwritten)')
    parser.add_argument('--min-count', type=int, default=DEFAULT_MIN_COUNT)
    parser.add_argument('--provisional', action='store_true', help='mark the file as provisional')
    parser.add_argument('--note', default='')
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f'{args.output} exists; choose a new name')
    data = estimate(args.runs, args.min_count, args.provisional, args.note)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, indent=1) + '\n')
    print(json.dumps(dict(output=str(args.output), runs=len(data['sources']),
                          visits=sum(s['visits_used'] for s in data['sources']),
                          hourly_cells=len(data['hourly']), resolved_levels=data['resolved_levels'],
                          global_median_sd=data['global_median_sd']), indent=2))


if __name__ == '__main__':
    main()
