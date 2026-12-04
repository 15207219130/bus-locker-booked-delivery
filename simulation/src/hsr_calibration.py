"""Provisional terminal-lateness calibration from archived HSR GPS observations.

This does not identify free-flow speed, dwell, traffic flow or parcel demand.
The stationary-origin/moving-position brackets are GPS proxies, not AVL events.
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import statistics

from hamilton_gtfs import ROOT, GTFS, read_tables, seconds
from hsr_observations import distance, service_epoch, sha, write_json
from operations import DutySchedule

DEFAULTS = dict(origin_radius_m=40, stationary_m=10, exit_radius_m=60,
                max_exit_m=500, max_gap_seconds=90, max_schedule_offset_seconds=900,
                shape_tolerance_m=60, max_speed_mps=30)
PARAMETER = 'first_modeled_trip_terminal_lateness_seconds'


def _origin_path_match(point, origin, shape):
    """Nearest distance/progress on a static shape, in local metric coordinates."""
    lat, lon = map(float, origin)
    scale_x = math.cos(math.radians(lat))*6371000*math.pi/180
    scale_y = 6371000*math.pi/180
    xy = lambda p: ((float(p[1])-lon)*scale_x, (float(p[0])-lat)*scale_y)
    px, py = xy(point); best = (float('inf'), 0.0); progress = 0.0
    for aa, bb in zip(shape, shape[1:]):
        ax, ay = xy(aa); bx, by = xy(bb)
        dx, dy = bx-ax, by-ay; length = math.hypot(dx, dy)
        if not length: continue
        fraction = min(1, max(0, ((px-ax)*dx+(py-ay)*dy)/length**2))
        candidate = (math.hypot(px-ax-fraction*dx, py-ay-fraction*dy), progress+fraction*length)
        best = min(best, candidate)
        progress += length
    return best


def terminal_departures(rows, tables, parameters=None):
    """Return at most one departure proxy per trip/vehicle/date and exclusion counts.

Two consecutive positions must show a stationary vehicle near its first stop;
the next must be moving away along the trip's initial shape. Duplicated polls
do not count as additional stationary observations. Conflicts reject the group.
"""
    p = dict(DEFAULTS, **(parameters or {})); audit = Counter(); groups = defaultdict(dict)
    conflicts = set()
    for raw in rows:
        row = dict(raw); row['timestamp'] = int(row['timestamp'])
        key = tuple(row[k] for k in ('static_sha256', 'service_date', 'trip_id', 'vehicle_id'))
        old = groups[key].get(row['timestamp'])
        if old is not None:
            audit['duplicates_removed'] += 1
            if any(str(old[k]) != str(row[k]) for k in ('latitude', 'longitude', 'route', 'direction')):
                conflicts.add(key)
        else: groups[key][row['timestamp']] = row
    trips = {r['trip_id']: r for r in tables['trips.txt']}
    stops = {r['stop_id']: r for r in tables['stops.txt']}
    first = {}
    for r in tables['stop_times.txt']:
        if r['trip_id'] not in first or int(r['stop_sequence']) < int(first[r['trip_id']]['stop_sequence']):
            first[r['trip_id']] = r
    shapes = defaultdict(list)
    for r in tables.get('shapes.txt', []): shapes[r['shape_id']].append(r)
    shapes = {k: [(float(r['shape_pt_lat']), float(r['shape_pt_lon']))
                  for r in sorted(v, key=lambda r: int(r['shape_pt_sequence']))] for k, v in shapes.items()}
    result = []
    for key, bytime in sorted(groups.items()):
        digest, date, tid, vehicle = key
        if key in conflicts:
            audit['conflicting_timestamp_groups'] += 1; continue
        visit = first[tid]; stop = stops[visit['stop_id']]
        origin = (float(stop['stop_lat']), float(stop['stop_lon']))
        shape = shapes.get(trips[tid].get('shape_id'), [])
        origin_lateral, origin_progress = _origin_path_match(origin, origin, shape)
        if len(shape) < 2 or origin_lateral > p['shape_tolerance_m']:
            audit['missing_or_displaced_origin_shape'] += 1; continue
        scheduled = service_epoch(date, seconds(visit['departure_time']))
        ordered = sorted(bytime.values(), key=lambda r: r['timestamp'])
        found = False
        for a, b, c in zip(ordered, ordered[1:], ordered[2:]):
            ta, tb, tc = (r['timestamp'] for r in (a, b, c))
            if max(tb-ta, tc-tb) > p['max_gap_seconds']: continue
            aa, bb, cc = [(r['latitude'], r['longitude']) for r in (a, b, c)]
            if max(distance(aa, origin), distance(bb, origin)) > p['origin_radius_m']: continue
            if distance(aa, bb) > p['stationary_m']: continue
            if not p['exit_radius_m'] < distance(cc, origin) <= p['max_exit_m']: continue
            if abs(tc-scheduled) > p['max_schedule_offset_seconds']:
                audit['departure_window_excluded'] += 1; continue
            lateral, progress = _origin_path_match(cc, origin, shape)
            if lateral > p['shape_tolerance_m'] or not p['exit_radius_m'] < progress-origin_progress <= 1000:
                audit['wrong_origin_corridor'] += 1; continue
            if distance(bb, cc)/(tc-tb) > p['max_speed_mps']:
                audit['implausible_jump'] += 1; continue
            lower, upper = tb-scheduled, tc-scheduled
            result.append(dict(static_sha256=digest, service_date=date, trip_id=tid, vehicle_id=vehicle,
                               route=c['route'], direction=c['direction'], origin_stop=visit['stop_id'],
                               scheduled_departure_epoch=scheduled, earliest_proxy_epoch=tb, latest_proxy_epoch=tc,
                               delay_lower_seconds=lower, delay_upper_seconds=upper,
                               uncertainty_seconds=tc-tb, lateness_midpoint_seconds=max(0, (lower+upper)/2),
                               exit_distance_m=round(distance(cc, origin), 2),
                               shape_distance_m=round(lateral, 2), measurement='stationary_origin_departure_proxy'))
            found = True; break
        if not found: audit['no_qualifying_departure_groups'] += 1
    audit['trip_vehicle_groups'] = len(groups); audit['departure_proxies'] = len(result)
    return result, dict(audit)


def training_samples(records, train_dates, validation_dates):
    """Never use held-out observations to fit the empirical distribution."""
    if not train_dates or not validation_dates or set(train_dates) & set(validation_dates):
        raise ValueError('Nonempty disjoint fitting and validation dates are required')
    if max(train_dates) >= min(validation_dates):
        raise ValueError('Validation must be later than fitting dates')
    return [r['lateness_midpoint_seconds'] for r in records if r['service_date'] in train_dates]


def empirical_crps(samples, observation):
    """CRPS in seconds; lower is better. Uses the exact empirical CDF."""
    return (statistics.mean(abs(x-observation) for x in samples)
            - sum(abs(x-y) for x in samples for y in samples)/(2*len(samples)**2))


def uniform_crps(observation, maximum=120):
    """Exact CRPS for the legacy Uniform(0, maximum) entry-delay assumption."""
    y = observation
    absolute = maximum/2-y if y < 0 else y-maximum/2 if y > maximum else (y*y+(maximum-y)**2)/(2*maximum)
    return absolute-maximum/6


def apply_profile(meta, profile, gtfs_sha256):
    """Sample only initial duty entries, identically for ordinary/locker arms.

The profile describes nonnegative terminal lateness, used as an entry-delay
proxy given the existing ten-second terminal setup. Native insertion/service
can add time; a profile is not an exact departure-time override.
"""
    samples = profile.get('samples_seconds', [])
    if (profile.get('schema_version') != 1 or profile.get('parameter') != PARAMETER
        or profile.get('status') != 'provisional' or not samples
        or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or x < 0 for x in samples)):
        raise ValueError('Invalid provisional terminal-delay profile')
    if profile.get('gtfs_sha256') != gtfs_sha256: raise ValueError('Calibration timetable does not match simulation timetable')
    duty = DutySchedule(meta['buses']); applied = []
    for bid, bus in sorted(meta['buses'].items()):
        if bid in duty.predecessor: continue
        rng = random.Random(f"hsr-terminal:{meta['seed']}:{bid}")
        bus['upstream_delay'] = round(rng.choice(samples), 3)
        applied.append(bid)
    meta['terminal_delay_calibration'] = dict(profile=profile, applied_to=applied,
        interpretation='Provisional initial-duty entry delay proxy; subsequent duty propagation, terminal holds and physical service remain binding.')
    meta.setdefault('assumptions', {})['initial_bus_delay'] = (
        'Pooled empirical terminal-lateness proxy from GPS, clipped to nonnegative values; only first modeled trips per block. '
        'Not route-specific, full-day or weekend validation; no calibration of speed, dwell or traffic demand.')


RUNNING_PARAMETER = 'bus_running_time_and_dispatch_calibration'
HOUR_BLOCK_WIDTH = 3


def hour_block(depart_seconds, width=HOUR_BLOCK_WIDTH):
    """Local service-day hour block of a departure ('0', '3', ..., '21')."""
    return str(int((depart_seconds // 3600) % 24 // width * width))


def apply_running_profile(meta, profile, gtfs_sha256):
    """Per-trip speed factor and dispatch delay from a provisional calibration profile.

Strata are route/direction and 3-hour departure block. The speed factor scales
every speed limit the bus obeys (SUMO speedFactor); the dispatch delay is the
seconds added to the scheduled release of every trip, so late running still
propagates through blocks on top of it. Both are sampled deterministically per
bus so ordinary and locker arms receive identical draws.
"""
    if (profile.get('schema_version') != 2 or profile.get('parameter') != RUNNING_PARAMETER
            or profile.get('status') != 'provisional' or not isinstance(profile.get('speed_factor'), dict)):
        raise ValueError('Invalid provisional bus running-time profile')
    if profile.get('gtfs_sha256') != gtfs_sha256: raise ValueError('Calibration timetable does not match simulation timetable')
    low, high = profile.get('speed_factor_bounds', [0.4, 1.3])
    if not 0 < low <= high: raise ValueError('speed_factor_bounds must be increasing and positive')
    strata = profile['speed_factor']; dispatch = profile.get('dispatch_delay_seconds') or {}
    for spec in strata.values():
        if not isinstance(spec.get('by_hour_block'), dict) or not spec['by_hour_block']: raise ValueError('speed_factor strata need by_hour_block')
        if any(not isinstance(v, (int, float)) or not low <= v <= high for v in spec['by_hour_block'].values()):
            raise ValueError('speed_factor values must lie within speed_factor_bounds')
        if not 0 <= spec.get('lognormal_sigma', 0) <= 1: raise ValueError('lognormal_sigma must lie in [0, 1]')
    for spec in dispatch.values():
        samples = spec.get('samples_seconds')
        if not samples or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or x < 0 for x in samples):
            raise ValueError('dispatch_delay_seconds samples must be nonnegative finite numbers')
    applied = []
    for bid, bus in sorted(meta['buses'].items()):
        rng = random.Random(f"hsr-running:{meta['seed']}:{bid}")
        key = f"{bus['line']}/{bus['direction_id']}"
        spec = strata.get(key) or strata.get('default')
        if spec is None: raise ValueError(f'No speed_factor stratum for {key}')
        block = hour_block(bus['depart'])
        blocks = spec['by_hour_block']
        median = blocks.get(block)
        if median is None:
            # Nearest declared block, so sparse night strata inherit their neighbour.
            median = blocks[min(blocks, key=lambda b: min(abs(int(b) - int(block)), 24 - abs(int(b) - int(block))))]
        sigma = spec.get('lognormal_sigma', 0)
        factor = median * math.exp(rng.gauss(0, sigma)) if sigma > 0 else median
        bus['speed_factor'] = round(min(max(factor, low), high), 4)
        record = dict(bus=bid, stratum=key, hour_block=block, speed_factor=bus['speed_factor'])
        if dispatch:
            samples = (dispatch.get(key) or dispatch.get(bus['line']) or dispatch.get('default') or {}).get('samples_seconds')
            if samples is None: raise ValueError(f'No dispatch delay samples for route {bus["line"]}')
            bus['upstream_delay'] = round(rng.choice(samples), 3)
            record['upstream_delay'] = bus['upstream_delay']
        applied.append(record)
    meta['bus_calibration'] = dict(profile={k: v for k, v in profile.items() if k != 'dispatch_delay_seconds'},
        dispatch_delay_sample_counts={k: len(v['samples_seconds']) for k, v in dispatch.items()},
        applied=applied,
        interpretation='Provisional per-trip speed factor and dispatch delay; timetable holds, duty propagation and physical service remain binding.')
    meta.setdefault('assumptions', {})['bus_running_time'] = (
        'Speed factors by route/direction and 3-hour block and per-route dispatch delays fitted to archived HSR GPS '
        'observations on weekday fitting dates; not a calibration of signals, demand or dwell.')
    return applied


def apply_configured_running_profile(meta, settings):
    path = ROOT/Path(settings['bus_calibration_profile'])
    data = path.read_bytes(); profile = json.loads(data)
    apply_running_profile(meta, profile, sha(GTFS.read_bytes()))
    meta['bus_calibration'].update(profile_path=str(path.resolve()), profile_sha256=sha(data))


def apply_configured_profile(meta, settings):
    """Load an explicitly selected profile relative to the simulation directory."""
    if settings.get('terminal_delay_profile'):
        path = ROOT/Path(settings['terminal_delay_profile'])
        data = path.read_bytes(); profile = json.loads(data)
        apply_profile(meta, profile, sha(GTFS.read_bytes()))
        meta['terminal_delay_calibration'].update(profile_path=str(path.resolve()), profile_sha256=sha(data))


def calibrate(campaign, output, train_dates, validation_dates):
    """Extract, fit and temporally validate; preserve raw inputs and all evidence."""
    campaign, output = Path(campaign), Path(output)
    output.mkdir(parents=True, exist_ok=False)
    rows = []; inputs = {}
    for path in sorted((campaign/'positions').glob('*.csv')):
        inputs[str(path.resolve())] = sha(path.read_bytes())
        with path.open() as stream: rows.extend(csv.DictReader(stream))
    digests = {r['static_sha256'] for r in rows}
    if len(digests) != 1: raise ValueError('Fit each static GTFS version separately')
    digest = digests.pop(); static = campaign/'objects'/f'{digest}.zip'
    if sha(static.read_bytes()) != digest: raise ValueError('Static GTFS integrity failure')
    inputs[str(static.resolve())] = digest
    tables = read_tables(static)
    records, audit = terminal_departures(rows, tables)
    samples = training_samples(records, train_dates, validation_dates)
    validation = [r for r in records if r['service_date'] in validation_dates]
    if len(samples) < 20 or len(validation) < 20:
        raise ValueError('At least 20 departure proxies in each date split are required for this provisional pooled fit')
    median = statistics.median(samples)
    for r in validation:
        y = r['lateness_midpoint_seconds']
        r.update(baseline_crps_seconds=uniform_crps(y), calibrated_crps_seconds=empirical_crps(samples, y),
                 baseline_median_absolute_error_seconds=abs(y-60), calibrated_median_absolute_error_seconds=abs(y-median))
    def scores(subset):
        return dict(n=len(subset), **{k: statistics.mean(r[k] for r in subset) for k in (
            'baseline_crps_seconds', 'calibrated_crps_seconds',
            'baseline_median_absolute_error_seconds', 'calibrated_median_absolute_error_seconds')})
    metrics = scores(validation)
    # Resample whole vehicles: successive trips by a vehicle are not IID rows.
    clusters = defaultdict(list)
    for r in validation: clusters[r['vehicle_id']].append(r['calibrated_crps_seconds']-r['baseline_crps_seconds'])
    rng = random.Random(20261111); keys = sorted(clusters); bootstrap = []
    for _ in range(2000):
        values = [v for key in rng.choices(keys, k=len(keys)) for v in clusters[key]]
        bootstrap.append(statistics.mean(values))
    bootstrap.sort()
    metrics.update(vehicle_clusters=len(keys), crps_delta_vehicle_bootstrap_95pct=[bootstrap[49], bootstrap[1949]],
                   crps_improvement_percent=100*(1-metrics['calibrated_crps_seconds']/metrics['baseline_crps_seconds']))
    # Measurement sensitivity: move every bracket to its lower/upper endpoint.
    endpoints = {}
    for name, field in [('lower', 'delay_lower_seconds'), ('upper', 'delay_upper_seconds')]:
        fit = [max(0,r[field]) for r in records if r['service_date'] in train_dates]
        endpoints[name] = dict(baseline_crps_seconds=statistics.mean(uniform_crps(max(0,r[field])) for r in validation),
                               calibrated_crps_seconds=statistics.mean(empirical_crps(fit,max(0,r[field])) for r in validation))
    sensitivity = {}
    for radius in (30, 50):
        recs, counts = terminal_departures(rows, tables, dict(origin_radius_m=radius))
        fit = training_samples(recs,train_dates,validation_dates); val = [r for r in recs if r['service_date'] in validation_dates]
        sensitivity[str(radius)] = dict(audit=counts, training_n=len(fit), validation_n=len(val),
            baseline_crps_seconds=statistics.mean(uniform_crps(r['lateness_midpoint_seconds']) for r in val) if val else None,
            calibrated_crps_seconds=statistics.mean(empirical_crps(fit,r['lateness_midpoint_seconds']) for r in val) if fit and val else None)
    profile = dict(schema_version=1, parameter=PARAMETER, status='provisional', gtfs_sha256=digest,
                   pooling='all routes/directions; too few independent training departures for stratified fits',
                   train_dates=train_dates, validation_dates=validation_dates, samples_seconds=samples,
                   training_departures=len(samples), validation_departures=len(validation),
                   extraction_parameters=DEFAULTS, input_sha256=inputs,
                   source_sha256={p.name: sha(p.read_bytes()) for p in (Path(__file__), Path(__file__).with_name('hsr_observations.py'), Path(__file__).with_name('hamilton_gtfs.py'))})
    report = dict(generated_utc=datetime.now(timezone.utc).isoformat(), audit=audit, metrics=metrics,
                  by_route={route: scores([r for r in validation if r['route']==route]) for route in sorted({r['route'] for r in validation})},
                  training_counts_by_route=dict(Counter(r['route'] for r in records if r['service_date'] in train_dates)),
                  median_training_lateness_seconds=median, mean_training_lateness_seconds=statistics.mean(samples),
                  proxy_uncertainty_median_seconds=statistics.median(r['uncertainty_seconds'] for r in records),
                  wholly_early_proxy_count=sum(r['delay_upper_seconds']<0 for r in records),
                  endpoint_sensitivity=endpoints, origin_radius_sensitivity=sensitivity,
                  candidate_improves_holdout_crps=metrics['calibrated_crps_seconds']<metrics['baseline_crps_seconds'],
                  fully_calibrated_simulation=False)
    for name, data in [('terminal_delay_profile.json',profile), ('validation.json',report)]: write_json(output/name,data)
    for name, data in [('terminal_departure_proxies.csv',records), ('heldout_predictions.csv',validation)]:
        fields=list(dict.fromkeys(k for r in data for k in r))
        with (output/name).open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(data)
    write_json(output/'manifest.json', dict(input_sha256=inputs, source_sha256=profile['source_sha256'],
        outputs_sha256={p.name:sha(p.read_bytes()) for p in output.iterdir() if p.is_file()}))
    return report


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--train-dates',nargs='+',required=True)
    parser.add_argument('--validation-dates',nargs='+',required=True)
    args=parser.parse_args()
    print(json.dumps(calibrate(args.campaign,args.output,args.train_dates,args.validation_dates),indent=2))
