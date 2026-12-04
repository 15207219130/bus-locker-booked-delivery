"""Build the arrival-forecast dataset from audited Hamilton study runs, split by service date.

Reads `run_environmental` study folders whose runs captured forecast snapshots
(`eta_observations.csv`), keeps only runs whose completion marker passed its
audit and still matches the files on disk, weights each snapshot by the inverse
number of snapshots of its arrival event, and exports train/validation/test
files split by date, never by row. The four nominal inputs of the `field` feature
set (eta_field) are computed per run from its scenario, post hoc, so runs captured
before that set existed need no rerun. Studies may differ in their registered
inputs (replication seed) but not in simulation source, bus calibration, levels or
settings other than the replication seed; studies of different background traffic
(volume or hourly profile) are refused unless --allow-mixed-traffic is given, and
every row then carries its traffic level and profile.

The 23 Nov dataset used the default splits. The 28 Nov dataset (capped x1 and cars x1.5
history runs, a weekend day in train and in test) is built with explicit splits:

    PYTHONPATH=simulation/src .venv/bin/python simulation/src/build_hamilton_eta_dataset.py \\
        --studies simulation/results/hamilton/history_dro_20261127/capped_seed301 \\
                  simulation/results/hamilton/history_dro_20261127/capped_seed401 \\
                  simulation/results/hamilton/history_cars150_20261128/cars150_seed301 \\
                  simulation/results/hamilton/history_cars150_20261128/cars150_seed401 \\
        --train-dates 20261106 20261107 20261109 --validation-dates 20261110 \\
        --test-dates 20261108 20261111 20261112 --allow-mixed-traffic \\
        --output simulation/data/processed/eta_dataset_20261128
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

from eta_capture import (FEATURE_SPEC, METADATA_COLUMNS, LABEL_COLUMNS, DATA_LAYER, feature_columns,
                         feature_spec_digest, period_of_day, PERIODS)
import eta_field
from eta_field import FIELD, FIELD_FEATURE_SPEC, FIELD_SOURCES, NominalContext, add_field_features, field_feature_columns
from optimization.planning import day_type, traffic_volume
from run_environmental import completed, eta_capture_settings
from run_weekly import ROOT, digest, publish_json

DEFAULT_SPLITS = dict(train=['20261106', '20261107', '20261108', '20261109'], validation=['20261110'],
                      test=['20261111', '20261112'])
HORIZONS_MIN = (5, 10, 20, 30)
EVENT_KEY = ['run_id', 'bus', 'target_stop_index']
RUN_METADATA = ['run_id', 'study', 'date', 'day_type', 'traffic_cars_per_hour', 'hourly_profile', 'seed', 'arm', 'split',
                'period', 'evaluation_horizon_min']
EXPORT_FEATURES = list(FEATURE_SPEC) + list(FIELD_FEATURE_SPEC)
EXPORT_METADATA = RUN_METADATA + METADATA_COLUMNS + ['stop_event_weight']
STRING_TYPES = {k: 'string' for k, spec in FEATURE_SPEC.items() if spec['dtype'] == 'string'}


def split_of(date, splits):
    """The single split a date belongs to; dates outside every split are an error, not a default."""
    found = [name for name, dates in splits.items() if date in dates]
    if len(found) != 1:
        raise ValueError(f'Date {date} must belong to exactly one split, found {found}')
    return found[0]


def check_splits(splits):
    names = ('train', 'validation', 'test')
    if set(splits) != set(names) or any(not splits[n] for n in names):
        raise ValueError('Splits must name non-empty train, validation and test date lists')
    seen = Counter(d for dates in splits.values() for d in dates)
    overlap = sorted(d for d, n in seen.items() if n > 1)
    if overlap:
        raise ValueError(f'Dates in more than one split: {overlap}')
    return {n: sorted(splits[n]) for n in names}


def evaluation_horizons(frame, interval_seconds, horizons_min=HORIZONS_MIN):
    """Per arrival event and horizon, flag the snapshot nearest to h minutes before the realized arrival.

    A snapshot is flagged only within half the capture interval of the horizon, so
    every flagged row is one bus, one stop and one forecast made h ± interval/2
    before the bus arrived. Rows not nearest to any horizon get 0.
    """
    flags = pd.Series(0, index=frame.index, dtype='int64')
    eta = frame['eta_seconds'].to_numpy(dtype=float)
    event = frame.groupby(EVENT_KEY, sort=False).ngroup().to_numpy()
    for minutes in horizons_min:
        gap = np.abs(eta - 60 * minutes)
        within = gap <= interval_seconds / 2
        if not within.any():
            continue
        candidates = pd.DataFrame(dict(event=event[within], gap=gap[within]), index=frame.index[within])
        chosen = candidates.sort_values('gap', kind='stable').groupby('event', sort=False).head(1).index
        if (flags.loc[chosen] != 0).any():
            raise ValueError('A snapshot is nearest to two evaluation horizons; shorten the interval or spread the horizons')
        flags.loc[chosen] = minutes
    return flags


def event_weights(frame):
    return 1.0 / frame.groupby(EVENT_KEY, sort=False)['eta_seconds'].transform('size').to_numpy()


def study_traffic(study, manifest):
    """Background traffic of a study: week-config volume times the study's car multiplier, and the hourly profile."""
    source = manifest.get('source_directory')
    inputs = Path(source) / 'manifest.json' if source else None
    if inputs is None or not inputs.is_file():
        raise ValueError(f'{Path(study).name}: registered inputs (source_directory) not readable; traffic level unknown')
    config = json.loads(inputs.read_text()).get('config', {})
    volume = traffic_volume(config, manifest['settings'].get('traffic_volume_multiplier', 1))
    return dict(volume=volume, cars_per_hour=float(volume['cars_per_hour']) * float(volume['traffic_volume_multiplier']),
                hourly_profile=config.get('hourly_profiles') or 'none')


def study_manifests(studies, allow_mixed_traffic=False, allowed_source_drift=()):
    manifests = {}
    for study in studies:
        study = Path(study).resolve()
        manifest = json.loads((study / 'manifest.json').read_text())
        if eta_capture_settings(manifest['settings']) is None:
            raise ValueError(f'{study.name}: study did not capture forecast snapshots')
        if 'replication_seed' not in manifest['settings']:
            raise ValueError(f'{study.name}: study has no replication seed')
        manifests[study] = manifest
    # The registered inputs (including the source network), the simulation source and the calibration
    # profile must agree. The study-level network is rebuilt by netconvert for the signal layout and is
    # not byte-reproducible (roundabout grouping differs between builds), so its hash is recorded, not compared.
    # Registered inputs may differ (history replications have their own seeds and traffic levels); each
    # study's source manifest is recorded in the summary.
    for key in ('bus_calibration_profile_sha256', 'levels'):
        values = {json.dumps(m.get(key), sort_keys=True) for m in manifests.values()}
        if len(values) != 1:
            raise ValueError(f'Studies differ in {key}; build the dataset from one platform only')
    # Simulation source: every file must agree, except files named on purpose (--allow-source-drift) because
    # they are not executed by the captured runs (input preparation, estimation, forecaster code); the drift
    # is recorded per study in the summary.
    allowed = set(allowed_source_drift)
    sources = [m.get('source_sha256') or {} for m in manifests.values()]
    files = set().union(*sources)
    drift = sorted(f for f in files if len({s.get(f) for s in sources}) != 1)
    unexpected = [f for f in drift if f not in allowed]
    if unexpected:
        raise ValueError(f'Studies differ in source_sha256 ({unexpected}); build the dataset from one platform only, '
                         'or name files that the captured runs do not execute with --allow-source-drift')
    for manifest in manifests.values():
        manifest['_source_drift'] = {f: (manifest.get('source_sha256') or {}).get(f) for f in drift}
    ignored = {'replication_seed', 'purpose', 'traffic_volume_multiplier'}
    settings = {json.dumps({k: v for k, v in m['settings'].items() if k not in ignored}, sort_keys=True) for m in manifests.values()}
    if len(settings) != 1:
        raise ValueError('Studies differ in settings other than the replication seed')
    for study, manifest in manifests.items():
        manifest['_traffic'] = study_traffic(study, manifest)
    levels = {json.dumps(dict(m['_traffic']['volume'], hourly_profile=m['_traffic']['hourly_profile']), sort_keys=True)
              for m in manifests.values()}
    if len(levels) != 1 and not allow_mixed_traffic:
        raise ValueError(f'Studies differ in background traffic {sorted(levels)}; pass --allow-mixed-traffic to pool them on purpose')
    return manifests


def run_records(manifests, splits):
    """One record per registered run with its audit state; nothing is read from unaudited runs."""
    records, capture = [], None
    for study, manifest in manifests.items():
        traffic = manifest.get('_traffic') or study_traffic(study, manifest)
        for case in manifest['cases']:
            folder = study / 'cases' / case
            level, date = case.split('/')
            meta_seed = json.loads((folder / 'inputs/scenario.json').read_text())['seed']
            for mode in ('baseline', 'locker'):
                record = dict(run_id=f'{study.name}/{case}/{mode}', study=study.name, case=case, level=level, date=date,
                              seed=meta_seed, arm=mode, split=split_of(date, splits),
                              traffic_cars_per_hour=traffic['cars_per_hour'],
                              hourly_profile=traffic['hourly_profile'], marker_present=False, passed=False,
                              files_verified=False, issues='', included=False, exclusion='')
                marker = folder / f'{mode}_complete.json'
                if not marker.exists():
                    record['exclusion'] = 'no completion marker'
                    records.append(record)
                    continue
                mark = json.loads(marker.read_text())
                record.update(marker_present=True, passed=bool(mark['passed']), issues='; '.join(mark['issues']),
                              files_verified=completed(folder, mode), marker_sha256=digest(marker))
                metrics = json.loads((folder / mode / 'metrics.json').read_text())
                record.update(buses_completed=metrics['buses_completed'], scheduled_buses=metrics['scheduled_buses'],
                              vehicle_teleports=metrics['vehicle_teleports'], collisions=metrics['collisions'])
                audit_path = folder / mode / 'eta_capture.json'
                if audit_path.exists():
                    audit = json.loads(audit_path.read_text())
                    record.update(snapshots=audit['snapshots'], labelled=audit['labelled'],
                                  excluded_unobserved=audit['excluded'].get('unobserved_arrival', 0),
                                  excluded_non_future=audit['excluded'].get('non_future_arrival', 0),
                                  unreachable_targets=audit['unreachable_targets'],
                                  interval_seconds=audit['interval_seconds'], horizon_seconds=audit['horizon_seconds'],
                                  feature_spec_sha256=audit['feature_spec_sha256'],
                                  observations_sha256=mark['files_sha256'].get('eta_observations.csv'))
                    if audit['feature_spec_sha256'] != feature_spec_digest():
                        raise ValueError(f'{record["run_id"]}: captured with a different feature specification')
                    this = (audit['interval_seconds'], audit['horizon_seconds'])
                    if capture not in (None, this):
                        raise ValueError('Runs differ in capture interval or horizon')
                    capture = this
                if not record['passed']:
                    record['exclusion'] = 'audit failed'
                elif not record['files_verified']:
                    record['exclusion'] = 'files changed since completion'
                elif not audit_path.exists():
                    record['exclusion'] = 'no capture audit'
                else:
                    record['included'] = True
                records.append(record)
    return records, capture


def load_run(study_root, record):
    folder = study_root / 'cases' / record['case'] / record['arm']
    data = pd.read_csv(folder / 'eta_observations.csv', dtype=STRING_TYPES)
    expected = METADATA_COLUMNS + list(FEATURE_SPEC) + LABEL_COLUMNS
    if list(data.columns) != expected:
        raise ValueError(f'{record["run_id"]}: unexpected columns')
    if data[list(FEATURE_SPEC) + LABEL_COLUMNS].isna().any().any():
        raise ValueError(f'{record["run_id"]}: missing values')
    numeric = [k for k, spec in FEATURE_SPEC.items() if spec['dtype'] != 'string']
    if not np.isfinite(data[numeric].to_numpy(dtype=float)).all():
        raise ValueError(f'{record["run_id"]}: nonfinite feature')
    if not (data['eta_seconds'] > 0).all():
        raise ValueError(f'{record["run_id"]}: non-future label')
    if data.duplicated(['bus', 'snapshot_time', 'target_stop_index']).any():
        raise ValueError(f'{record["run_id"]}: duplicate snapshots')
    meta = json.loads((study_root / 'cases' / record['case'] / 'inputs/scenario.json').read_text())
    data = add_field_features(data, meta, NominalContext(meta))
    for key in ('run_id', 'study', 'date', 'seed', 'arm', 'split'):
        data[key] = record[key]
    data['day_type'] = day_type(record['date'])
    data['traffic_cars_per_hour'] = record['traffic_cars_per_hour']
    data['hourly_profile'] = record['hourly_profile']
    data['period'] = [period_of_day(t) for t in data['snapshot_time']]
    data['evaluation_horizon_min'] = evaluation_horizons(data, record['interval_seconds'])
    data['stop_event_weight'] = event_weights(data)
    return data[EXPORT_METADATA + EXPORT_FEATURES + LABEL_COLUMNS]


def schema(capture):
    interval, horizon = capture
    return dict(primary_target='eta_seconds',
                target_definition='Seconds from the snapshot to the start of the SUMO stop record of the target (passage time for stops passed without stopping)',
                features=dict(FEATURE_SPEC, **FIELD_FEATURE_SPEC), feature_columns=EXPORT_FEATURES,
                data_layer_feature_columns=feature_columns(DATA_LAYER),
                feature_sets={'all': list(FEATURE_SPEC), 'data_layer': feature_columns(DATA_LAYER),
                              FIELD: field_feature_columns(feature_columns(DATA_LAYER))},
                feature_set_sources={'all': 'every captured feature, including simulation_only network sensing',
                                     'data_layer': 'AVL, timetable and map, stop cameras/counters, locker plan',
                                     FIELD: FIELD_SOURCES},
                metadata_columns=EXPORT_METADATA, target_columns=LABEL_COLUMNS, weight_column='stop_event_weight',
                weight_definition='Inverse number of snapshots of the arrival event (run, trip, target stop), so every arrival counts once',
                event_key=EVENT_KEY,
                baselines=dict(TT='max(0, scheduled_remaining_s)',
                               TD='max(0, scheduled_remaining_s + max(0, current_delay_s))'),
                capture=dict(interval_seconds=interval, horizon_seconds=horizon,
                             rule='Every unarrived stop whose scheduled arrival is within the horizon of the snapshot time'),
                evaluation_horizons=dict(column='evaluation_horizon_min', minutes=list(HORIZONS_MIN),
                                         rule=f'Per arrival event, the snapshot nearest to h minutes before the realized arrival, within {interval / 2:g} s; 0 otherwise'),
                periods=dict(column='period', bins={k: f'{a:02d}:00-{b:02d}:00' for k, (a, b) in PERIODS.items()}, other='other'),
                day_types=dict(column='day_type', rule='weekday Monday-Friday, weekend Saturday-Sunday, from the service date'),
                traffic=dict(columns=['traffic_cars_per_hour', 'hourly_profile'],
                             rule='Background cars per hour of the week config times the study car multiplier, and the hourly profile file'),
                field_code_sha256=eta_field.code_sha256(),
                split_rule='By service date: both arms and all seeds of a date are in the same split; the test dates are used once',
                sentinels={'next_signal_distance_m': -1, 'next_signal_switch_remaining_s': -1, 'next_signal_state': 'none',
                           'min_collection_window_slack_s': '0 when no parcel is aboard or planned'},
                excluded_from_features=['run, date, seed, arm and split identifiers', 'all label columns',
                                        'per-trip calibration draws (speed factor, dispatch delay)', 'customer no-show flags',
                                        'realized handovers and future passenger demand'])


def export(studies, output, splits=None, horizons_min=HORIZONS_MIN, allow_mixed_traffic=False, allowed_source_drift=()):
    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f'{output} is not empty; choose a new dataset directory')
    splits = check_splits(dict(DEFAULT_SPLITS if splits is None else splits))
    manifests = study_manifests(studies, allow_mixed_traffic, allowed_source_drift)
    for manifest in manifests.values():
        for case in manifest['cases']:
            split_of(case.split('/')[1], splits)
    records, capture = run_records(manifests, splits)
    included = [r for r in records if r['included']]
    if capture is None or not included:
        raise RuntimeError('No audited run with forecast snapshots')
    if {r['split'] for r in included} != set(splits):
        raise RuntimeError('Audit exclusions emptied a split')
    output.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(records).to_csv(output / 'run_quality.csv', index=False)
    files = {s: output / f'{s}.csv.gz' for s in splits}
    written = {s: False for s in splits}
    stats = {s: dict(rows=0, runs=0, events=0, dates=set(), seeds=set(), arms=Counter(),
                     rows_by_evaluation_horizon=Counter(), rows_by_period=Counter(), rows_by_day_type=Counter(),
                     rows_by_traffic=Counter(), eta=[]) for s in splits}
    sources = []
    roots = {s.name: s for s in manifests}
    for record in sorted(included, key=lambda r: (r['split'], r['date'], r['study'], r['arm'])):
        data = load_run(roots[record['study']], record)
        split = record['split']
        data.to_csv(files[split], index=False, mode='a', header=not written[split], compression='gzip')
        written[split] = True
        s = stats[split]
        s['rows'] += len(data); s['runs'] += 1
        s['events'] += data.groupby(EVENT_KEY, sort=False).ngroups
        s['dates'].add(record['date']); s['seeds'].add(record['seed']); s['arms'][record['arm']] += len(data)
        s['rows_by_evaluation_horizon'].update(data['evaluation_horizon_min'].value_counts().to_dict())
        s['rows_by_period'].update(data['period'].value_counts().to_dict())
        s['rows_by_day_type'].update(data['day_type'].value_counts().to_dict())
        s['rows_by_traffic'][f'{record["traffic_cars_per_hour"]:g} cars/h, {record["hourly_profile"]}'] += len(data)
        s['eta'].append(data['eta_seconds'].to_numpy(dtype='float32'))
        if split == 'train' and not (output / 'preview.csv').exists():
            data.head(200).to_csv(output / 'preview.csv', index=False)
        sources.append(dict(run_id=record['run_id'], study=record['study'], case=record['case'], arm=record['arm'],
                            date=record['date'], seed=record['seed'], split=split, rows=len(data),
                            eta_observations_sha256=record['observations_sha256'], completion_marker_sha256=record['marker_sha256']))
        print(f'{record["run_id"]}: {len(data)} rows -> {split}', flush=True)
    publish_json(output / 'schema.json', schema(capture))
    summaries = {}
    for split, s in stats.items():
        eta = np.concatenate(s['eta'])
        summaries[split] = dict(rows=s['rows'], runs=s['runs'], arrival_events=s['events'], dates=sorted(s['dates']),
                                seeds=sorted(s['seeds']), rows_by_arm=dict(s['arms']),
                                rows_by_evaluation_horizon_min={str(k): int(v) for k, v in sorted(s['rows_by_evaluation_horizon'].items())},
                                rows_by_period=dict(s['rows_by_period']), rows_by_day_type=dict(s['rows_by_day_type']),
                                rows_by_traffic=dict(s['rows_by_traffic']),
                                eta_quantiles_seconds={str(q): float(np.quantile(eta, q)) for q in (0, .1, .5, .9, 1)})
    reference = next(iter(manifests.values()))
    summary = dict(total_rows=sum(s['rows'] for s in stats.values()), feature_count=len(FEATURE_SPEC),
                   data_layer_feature_count=len(feature_columns(DATA_LAYER)),
                   field_feature_count=len(field_feature_columns(feature_columns(DATA_LAYER))), splits=summaries, split_dates=splits,
                   capture=dict(interval_seconds=capture[0], horizon_seconds=capture[1]),
                   evaluation_horizons_min=list(horizons_min),
                   runs_registered=len(records), runs_included=len(included),
                   runs_excluded=[dict(run_id=r['run_id'], reason=r['exclusion'], issues=r['issues']) for r in records if not r['included']],
                   studies={s.name: dict(path=str(s), manifest_sha256=digest(s / 'manifest.json'), study_network_sha256=m['network_sha256'],
                                         source_directory=m['source_directory'], source_manifest_sha256=m.get('source_manifest_sha256'),
                                         traffic=m['_traffic'],
                                         replication_seed=m['settings']['replication_seed'],
                                         source_drift=m.get('_source_drift') or {},
                                         replication_seed_offset_by_date=bool(m['settings'].get('replication_seed_offset_by_date')),
                                         created_at=m['created_at']) for s, m in manifests.items()},
                   platform=dict(source_directory=reference['source_directory'], source_manifest_sha256=reference['source_manifest_sha256'],
                                 source_network_sha256=json.loads((Path(reference['source_directory']) / 'manifest.json').read_text()).get('network_sha256')
                                 if (Path(reference['source_directory']) / 'manifest.json').exists() else None,
                                 bus_calibration_profile_sha256=reference.get('bus_calibration_profile_sha256'),
                                 simulation_source_sha256=hashlib.sha256(json.dumps(reference['source_sha256'], sort_keys=True).encode()).hexdigest(),
                                 settings={k: v for k, v in reference['settings'].items() if k not in ('replication_seed', 'purpose', '_traffic')}),
                   sources=sources, feature_spec_sha256=feature_spec_digest(),
                   builder_sha256=digest(Path(__file__)), allow_mixed_traffic=bool(allow_mixed_traffic),
                   allowed_source_drift=sorted(allowed_source_drift),
                   source_drift_files=sorted(next(iter(manifests.values())).get('_source_drift') or {}),
                   code_sha256=dict(eta_field.code_sha256(), **{'build_hamilton_eta_dataset.py': digest(Path(__file__)),
                                                                'eta_capture.py': digest(Path(__file__).with_name('eta_capture.py'))}),
                   versions=dict(python=sys.version, **{p: importlib.metadata.version(p) for p in ('pandas', 'numpy')}),
                   limitations=['Simulated arrivals on the calibrated Hamilton platform, not observed bus arrival data',
                                'One week of timetables; 6, 9, 10, 11 and 12 November share one timetable with different seeds and demand',
                                'Rows of one arrival event are near copies; the weight column makes each event count once',
                                'The simulation_only features assume network-wide sensing; a field model uses the data_layer set',
                                'Both arms of a date share a seed and are correlated; they are always in the same split',
                                'Each study rebuilds its network for the signal layout with netconvert, whose roundabout grouping is not reproducible between builds; study network hashes therefore differ, as they do between the experiment studies'],
                   files_sha256={})
    summary['files_sha256'] = {name: digest(output / name) for name in [f'{s}.csv.gz' for s in splits] + ['schema.json', 'run_quality.csv']}
    publish_json(output / 'dataset_summary.json', summary)
    (output / 'README.md').write_text(readme(summary), encoding='utf-8')
    return summary


def readme(summary):
    lines = ['# Arrival-forecast dataset (Hamilton platform)', '',
             f'{summary["runs_included"]} of {summary["runs_registered"]} registered full-day runs passed their audit and are included; '
             f'{summary["total_rows"]} snapshots in total. Capture every {summary["capture"]["interval_seconds"]} s for every unarrived stop '
             f'scheduled within {summary["capture"]["horizon_seconds"] / 60:g} min. Split by service date, never by row.', '',
             '| Split | Dates | Seeds | Runs | Snapshots | Arrival events | Rows at 5/10/20/30 min |', '|---|---|---|---:|---:|---:|---|']
    for split, s in summary['splits'].items():
        h = s['rows_by_evaluation_horizon_min']
        lines.append(f'| {split} | {", ".join(s["dates"])} | {", ".join(map(str, s["seeds"]))} | {s["runs"]} | {s["rows"]} | {s["arrival_events"]} | '
                     f'{"/".join(str(h.get(str(k), 0)) for k in summary["evaluation_horizons_min"])} |')
    if summary['runs_excluded']:
        lines += ['', '## Excluded runs', ''] + [f'- `{r["run_id"]}`: {r["reason"]}' + (f' ({r["issues"]})' if r['issues'] else '') for r in summary['runs_excluded']]
    lines += ['', '## Files', '',
              '- `train.csv.gz`, `validation.csv.gz`, `test.csv.gz`: metadata, features and labels; `schema.json` names the columns, feature groups and sources, the baselines TT and TD, and the horizon and period definitions.',
              '- `run_quality.csv`: every registered run with its audit outcome and capture counts.',
              '- `dataset_summary.json`: hashes of every source run and export file, platform provenance and split summary.',
              '', 'Features tagged `data_layer` are observable from AVL, timetable and map, stop cameras and the locker plan; '
              '`simulation_only` features need network-wide vehicle counts or signal controller state. Labels are never features; '
              '`load_eta_dataset.load_split` exposes only the feature columns.', '',
              f'Feature set `field` ({summary["field_feature_count"]} inputs) drops the live people counts that need stop sensing '
              '(people near the bus, people near the target, people waiting at the target) and adds four nominal inputs computed '
              'from the run scenario (`eta_field`): expected boardings at the target and at the intermediate stops, the weekend '
              f'flag and the expected car departures in the snapshot hour. Sources: {FIELD_SOURCES}.', '',
              'Rows by day type: ' + '; '.join(f'{k}: {s.get("rows_by_day_type", {})}' for k, s in summary['splits'].items()), '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--studies', nargs='+', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--train-dates', nargs='+', default=DEFAULT_SPLITS['train'])
    parser.add_argument('--validation-dates', nargs='+', default=DEFAULT_SPLITS['validation'])
    parser.add_argument('--test-dates', nargs='+', default=DEFAULT_SPLITS['test'])
    parser.add_argument('--allow-mixed-traffic', action='store_true',
                        help='pool studies of different background traffic on purpose (rows carry their level)')
    parser.add_argument('--allow-source-drift', nargs='+', default=[], metavar='FILE',
                        help='src-relative files (e.g. src/run_weekly.py) allowed to differ between studies because the '
                             'captured runs do not execute them; recorded per study in the summary')
    args = parser.parse_args()
    summary = export(args.studies, args.output, dict(train=args.train_dates, validation=args.validation_dates, test=args.test_dates),
                     allow_mixed_traffic=args.allow_mixed_traffic, allowed_source_drift=args.allow_source_drift)
    print(json.dumps({k: v for k, v in summary.items() if k not in ('sources',)}, indent=2))


if __name__ == '__main__':
    main()
