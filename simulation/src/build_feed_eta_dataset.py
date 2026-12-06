"""Arrival-forecast dataset from the observed HSR feed (routes 1 and 51), in the format of the simulated one.

A snapshot pairs one observed bus position (a fresh GTFS-RT VehiclePositions ping, on its trip's shape)
with one later stop of the same trip whose scheduled time lies within 35 minutes. The label is the
observed passage of that stop, reconstructed by `hsr_events` between the two pings that bracket it; the
bracket is kept so that label noise can be reported. Only what is known at the ping enters the inputs:
the timetable, the trip's own earlier passages and position, and the count of buses reporting.

The agency's own TripUpdates prediction for the target (`agency_eta_seconds`, the latest poll retrieved
at or before the ping, with its age) is carried as a benchmark column, never as an input.

The output (`train/validation/test.csv.gz`, `schema.json`, `dataset_summary.json`) is read by
`train_eta_model.py --feature-sets feed` unchanged; TT and TD follow the simulated definitions.
"""
import argparse
from collections import Counter, defaultdict
import csv
import gzip
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
from google.transit import gtfs_realtime_pb2

from eta_capture import period_of_day
from build_hamilton_eta_dataset import evaluation_horizons, check_splits, split_of
from hamilton_gtfs import read_tables
from hsr_events import StaticGeometry, match_samples, WGS_TO_METRIC
from hsr_observations import service_epoch

ROOT = Path(__file__).resolve().parents[1]
CALIBRATION = ROOT / 'data/processed/hsr_calibration/final_20261120'
CAMPAIGN = ROOT / 'data/raw/hsr_realtime/server_final_20261120/campaign'
ROUTES = ('1', '51')
HORIZON_S = 2100
INTERVAL_S = 60          # pings refresh about once a minute; horizon flags within +-30 s, as in the simulation
STATIONARY_M = 10
DEFAULT_SPLITS = dict(train=['20261111', '20261112', '20261113', '20261114'], validation=['20261116'],
                      test=['20261115', '20261117', '20261118'])

FEATURES = {
    'time_of_day_s': ('float', 's', 'Ping time in seconds after the start of the service date'),
    'scheduled_remaining_s': ('float', 's', 'Scheduled time at the target minus ping time; negative once the bus is late'),
    'distance_to_target_m': ('float', 'm', 'Distance along the trip shape from the matched ping to the target'),
    'intermediate_stops': ('float', 'count', 'Stops of the trip strictly between the bus and the target'),
    'target_stop_sequence': ('float', 'count', 'GTFS stop sequence of the target'),
    'trip_stops_total': ('float', 'count', 'Number of stops in the trip'),
    'trip_elapsed_s': ('float', 's', 'Ping time minus the observed first-stop departure, else the scheduled one'),
    'entry_delay_s': ('float', 's', 'Observed first-stop departure delay once known at the ping, else the last observed delay'),
    'last_observed_delay_s': ('float', 's', 'Passage delay at the last stop whose passage bracket closed by the ping; 0 before the first'),
    'current_delay_s': ('float', 's', 'Larger of the last observed delay and the ping time minus the scheduled time of the next stop'),
    'speed_mps': ('float', 'm/s', 'Shape progress since the previous ping of the trip divided by the elapsed time; 0 for the first'),
    'stationary': ('float', 'binary', f'Moved less than {STATIONARY_M} m along the shape since the previous ping'),
    'network_buses': ('float', 'count', 'Vehicles on routes 1, 5B and 51 reporting in the 60 s up to the ping'),
    'weekend_day': ('float', 'binary', 'Saturday or Sunday service date'),
    'route_line': ('string', 'category', 'HSR route number'),
    'route_direction': ('string', 'category', 'GTFS direction of the trip'),
    'target_stop': ('string', 'category', 'GTFS stop ID of the target'),
}
METADATA = ['run_id', 'study', 'date', 'day_type', 'seed', 'arm', 'split', 'period', 'evaluation_horizon_min',
            'bus', 'physical_bus', 'target_stop_index', 'snapshot_time', 'scheduled_arrival', 'horizon_seconds',
            'stop_event_weight', 'label_lower_eta_seconds', 'label_upper_eta_seconds',
            'agency_eta_seconds', 'agency_feed_age_s']
LABELS = ['arrival_time', 'eta_seconds', 'arrival_delay_seconds']


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def agency_index(route_ids):
    """Per TripUpdates poll: retrieval time and {trip_id: sorted [(sequence, stop_id, time)]} for the routes."""
    polls = []
    for line in (CAMPAIGN / 'polls.jsonl').open():
        r = json.loads(line)
        if r['feed'] != 'predictions' or not r.get('file'):
            continue
        message = gtfs_realtime_pb2.FeedMessage()
        message.ParseFromString(gzip.open(CAMPAIGN / r['file']).read())
        trips = {}
        for entity in message.entity:
            tu = entity.trip_update
            if not entity.HasField('trip_update') or tu.trip.route_id not in route_ids:
                continue
            updates = []
            for u in tu.stop_time_update:
                t = u.arrival.time or u.departure.time
                if t:
                    updates.append((int(u.stop_sequence), u.stop_id, float(t)))
            if updates:
                trips[tu.trip.trip_id] = sorted(updates)
        polls.append((float(r['retrieved_at']), trips))
    polls.sort(key=lambda p: p[0])
    return np.array([p[0] for p in polls]), [p[1] for p in polls]


def agency_forecast(updates, sequence, scheduled_by_sequence):
    """Predicted time at a stop: its own update, else the last earlier update's delay carried forward."""
    earlier = [u for u in updates if u[0] <= sequence]
    if not earlier:
        return None
    seq, _, time = earlier[-1]
    if seq == sequence:
        return time
    return scheduled_by_sequence[sequence] + (time - scheduled_by_sequence[seq])


def build(output, splits):
    splits = check_splits(splits)
    obs_path = CALIBRATION / 'observations/observations.csv'
    events = CALIBRATION / 'events'
    observations = pd.read_csv(obs_path, dtype=str)
    observations['timestamp'] = observations['timestamp'].astype(float)
    quality = pd.read_csv(events / 'trip_quality.csv', dtype=str)
    processed = quality[(quality['reconstruction_status'] == 'processed') & quality['route'].isin(ROUTES)
                        & quality['service_date'].isin([d for v in splits.values() for d in v])]
    keys = ['static_sha256', 'service_date', 'trip_id', 'vehicle_id']
    passages = pd.read_csv(events / 'observed_stop_passages.csv', dtype={'service_date': str, 'trip_id': str, 'vehicle_id': str,
                                                                         'stop_id': str, 'route': str})
    departures = pd.read_csv(events / 'observed_terminal_departures.csv', dtype={'service_date': str, 'trip_id': str,
                                                                                 'vehicle_id': str})
    passage_groups = {k: g for k, g in passages.groupby(['service_date', 'trip_id', 'vehicle_id'])}
    departure_of = {(r.service_date, r.trip_id, r.vehicle_id): (float(r.latest_proxy_time), float(r.signed_delay_midpoint_seconds))
                    for r in departures.itertuples()}
    static_digests = sorted(processed['static_sha256'].unique())
    if len(static_digests) != 1:
        raise RuntimeError(f'Expected one static feed, found {static_digests}')
    static_path = CAMPAIGN / 'objects' / f'{static_digests[0]}.zip'
    tables = read_tables(static_path)
    geometry = StaticGeometry(tables)
    route_ids = {r['route_id']: r['route_short_name'].lstrip('0') for r in tables['routes.txt']}
    wanted_route_ids = {k for k, v in route_ids.items() if v in ROUTES}
    print('indexing agency TripUpdates', flush=True)
    poll_times, poll_trips = agency_index(wanted_route_ids)

    # Buses reporting: every fresh ping of the three modelled routes.
    reporting = np.sort(observations['timestamp'].to_numpy())
    obs_groups = {k: g for k, g in observations.groupby(['service_date', 'trip_id', 'vehicle_id'])}

    rows, audit = [], Counter()
    for group in processed.itertuples():
        date, tid, vid = group.service_date, group.trip_id, group.vehicle_id
        obs = obs_groups.get((date, tid, vid))
        if obs is None or obs.empty:
            audit['groups_without_observations'] += 1
            continue
        shape, stops = geometry.trip(tid, date)
        samples = []
        for r in obs.itertuples():
            x, y = WGS_TO_METRIC.transform(float(r.longitude), float(r.latitude))
            samples.append(dict(t=float(r.timestamp), x=x, y=y))
        match_audit = Counter()
        matched = [m for m in match_samples(shape, samples, match_audit) if not m.get('ambiguous') and m.get('s') is not None]
        audit['matched_pings'] += len(matched)
        p = passage_groups.get((date, tid, vid))
        if p is None or not matched:
            audit['groups_without_passages'] += 1
            continue
        located = [s for s in stops if s.get('s') is not None]
        seq_s = {s['sequence']: s['s'] for s in located}
        sched = {s['sequence']: float(s['scheduled_departure']) for s in stops}
        stop_id_of = {s['sequence']: s['stop_id'] for s in stops}
        pas = p.sort_values('sequence')
        pas_seq = pas['sequence'].to_numpy(int)
        pas_est = pas['time_estimate'].to_numpy(float)
        pas_lo, pas_hi = pas['time_lower'].to_numpy(float), pas['time_upper'].to_numpy(float)
        first_seq = min(sched)
        dep = departure_of.get((date, tid, vid))
        route = str(obs['route'].iloc[0])
        direction = str(obs['direction'].iloc[0])
        weekend = int(pd.Timestamp(date).day_of_week >= 5)
        day_start = service_epoch(date, 0)
        previous = None
        for m in sorted(matched, key=lambda m: m['t']):
            t, s_bus = m['t'], m['s']
            if previous is not None and 0 < t - previous['t'] <= 180:
                moved = s_bus - previous['s']
                speed, stationary = max(0.0, moved) / (t - previous['t']), int(abs(moved) < STATIONARY_M)
            else:
                speed, stationary = 0.0, 0
            previous = m
            closed = pas_hi <= t
            if closed.any():
                k = np.flatnonzero(closed)[np.argmax(pas_seq[closed])]
                last_delay = pas_est[k] - sched[pas_seq[k]]
            else:
                last_delay = 0.0
            dep_known = dep is not None and dep[0] <= t
            entry_delay = dep[1] if dep_known else last_delay
            started = dep[0] if dep_known else sched[first_seq]
            ahead = [q for q in sorted(seq_s) if seq_s[q] > s_bus + 1e-6]
            if not ahead:
                continue
            current_delay = max(last_delay, t - sched[ahead[0]])
            buses = int(np.searchsorted(reporting, t, 'right') - np.searchsorted(reporting, t - 60, 'left'))
            i = np.searchsorted(poll_times, t, 'right') - 1
            updates = poll_trips[i].get(tid) if i >= 0 else None
            for order, q in enumerate(ahead):
                if sched[q] - t > HORIZON_S:
                    break
                hit = np.flatnonzero(pas_seq == q)
                if not len(hit):
                    audit['targets_without_passage'] += 1
                    continue
                j = hit[0]
                if pas_lo[j] < t or pas_est[j] <= t:
                    audit['targets_bracket_open_at_ping'] += 1
                    continue
                agency = agency_forecast(updates, q, sched) if updates else None
                rows.append(dict(
                    run_id=f'feed_{date}', study='hsr_feed_20261120', date=date, day_type='weekend' if weekend else 'weekday',
                    seed=0, arm='observed', bus=f'{tid}_{vid}', physical_bus=vid, target_stop_index=q,
                    snapshot_time=t, scheduled_arrival=sched[q], horizon_seconds=sched[q] - t,
                    time_of_day_s=t - day_start, scheduled_remaining_s=sched[q] - t,
                    distance_to_target_m=seq_s[q] - s_bus, intermediate_stops=order, target_stop_sequence=q,
                    trip_stops_total=len(stops), trip_elapsed_s=t - started, entry_delay_s=entry_delay,
                    last_observed_delay_s=last_delay, current_delay_s=current_delay, speed_mps=speed,
                    stationary=stationary, network_buses=buses, weekend_day=weekend, route_line=route,
                    route_direction=direction, target_stop=stop_id_of[q],
                    arrival_time=pas_est[j], eta_seconds=pas_est[j] - t, arrival_delay_seconds=pas_est[j] - sched[q],
                    label_lower_eta_seconds=pas_lo[j] - t, label_upper_eta_seconds=pas_hi[j] - t,
                    agency_eta_seconds=max(0.0, agency - t) if agency is not None else np.nan,
                    agency_feed_age_s=t - poll_times[i] if agency is not None else np.nan))
        audit['groups_used'] += 1
    frame = pd.DataFrame(rows)
    frame['split'] = [split_of(d, splits) for d in frame['date']]
    frame['period'] = [period_of_day(x) for x in frame['time_of_day_s']]
    frame['evaluation_horizon_min'] = evaluation_horizons(frame, INTERVAL_S)
    frame['stop_event_weight'] = 1.0 / frame.groupby(['run_id', 'bus', 'target_stop_index'])['eta_seconds'].transform('size')
    output.mkdir(parents=True, exist_ok=False)
    columns = METADATA + list(FEATURES) + LABELS
    summaries = {}
    for name, dates in splits.items():
        part = frame[frame['date'].isin(dates)][columns]
        part.to_csv(output / f'{name}.csv.gz', index=False, compression='gzip')
        summaries[name] = dict(dates=dates, rows=len(part), arrival_events=int(part.groupby(['run_id', 'bus', 'target_stop_index']).ngroups),
                               rows_by_evaluation_horizon_min={str(k): int(v) for k, v in sorted(part['evaluation_horizon_min'].value_counts().items())},
                               agency_available_share=float(part['agency_eta_seconds'].notna().mean()))
    schema = dict(primary_target='eta_seconds',
                  target_definition='Seconds from the ping to the observed passage of the target, linearly interpolated between the two pings that bracket it (hsr_events)',
                  features={k: dict(dtype=d, unit=u, group='feed', source='feed', description=desc) for k, (d, u, desc) in FEATURES.items()},
                  feature_columns=list(FEATURES), feature_sets={'feed': list(FEATURES)},
                  feature_set_sources={'feed': 'GTFS timetable and shapes, GTFS-RT vehicle positions of the trip and of the other buses; no passenger, locker, traffic or stop sensing'},
                  metadata_columns=METADATA, target_columns=LABELS, weight_column='stop_event_weight',
                  event_key=['run_id', 'bus', 'target_stop_index'],
                  baselines=dict(TT='max(0, scheduled_remaining_s)', TD='max(0, scheduled_remaining_s + max(0, current_delay_s))',
                                 AG='agency TripUpdates prediction of the latest poll retrieved at or before the ping (benchmark column, not an input)'),
                  capture=dict(interval_seconds=INTERVAL_S, horizon_seconds=HORIZON_S,
                               rule='Every later located stop of the trip whose scheduled time is within the horizon of the ping and whose passage was observed'),
                  evaluation_horizons=dict(column='evaluation_horizon_min', minutes=[5, 10, 20, 30],
                                           rule=f'Per arrival event, the ping nearest to h minutes before the observed passage, within {INTERVAL_S / 2:g} s'),
                  split_rule='By service date; the test dates are read once, after the model is fixed')
    (output / 'schema.json').write_text(json.dumps(schema, indent=2))
    summary = dict(splits=summaries, split_dates=splits, audit=dict(audit), routes=list(ROUTES),
                   inputs={str(p.relative_to(ROOT)): digest(p) for p in (obs_path, events / 'observed_stop_passages.csv',
                                                                       events / 'observed_terminal_departures.csv',
                                                                       events / 'trip_quality.csv', static_path, CAMPAIGN / 'polls.jsonl')},
                   source_sha256={Path(__file__).name: digest(__file__)},
                   label_bracket_seconds=dict(zip(['p10', 'p50', 'p90'], np.percentile(frame['label_upper_eta_seconds'] - frame['label_lower_eta_seconds'], [10, 50, 90]).round(1).tolist())))
    summary['files_sha256'] = {n: digest(output / n) for n in [f'{s}.csv.gz' for s in splits] + ['schema.json']}
    (output / 'dataset_summary.json').write_text(json.dumps(summary, indent=2))
    print(json.dumps(dict(audit=dict(audit), splits={k: (v['rows'], v['arrival_events'], v['rows_by_evaluation_horizon_min']) for k, v in summaries.items()}), indent=1))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    build(parser.parse_args().output.resolve(), DEFAULT_SPLITS)
