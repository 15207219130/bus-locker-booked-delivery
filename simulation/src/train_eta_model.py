"""Train arrival forecasters on the date-split dataset, then evaluate once on the test dates.

One CatBoost model is fitted per requested feature set (default: all features and
data-layer features; `--feature-sets field` trains only the field set, without stop
sensing, see eta_field). Depth is chosen on the validation dates, trees by early
stopping, and 80 % intervals are calibrated from validation residuals per
evaluation horizon. The test split is read only after the models are frozen.
TT (timetable) and TD (timetable plus current nonnegative delay) are evaluated
on the same rows.
"""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys
import time

import numpy as np
import pandas as pd
from catboost import CatBoostRegressor, Pool

import eta_capture
import eta_field
import eta_model
import load_eta_dataset
from eta_model import (prepare_features, score_predictions, select_candidate, event_weights, baseline_predictions,
                       interval_offsets, ArrivalPredictor)
from load_eta_dataset import read_split

ROOT = Path(__file__).resolve().parents[1]
LEARNED = {'all': 'LF_all', 'data_layer': 'LF_data_layer', 'field': 'LF_field', 'feed': 'LF_feed'}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_disjoint(frames):
    dates = {name: set(frame['date'].astype(str).unique()) for name, frame in frames.items()}
    names = list(dates)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if dates[a] & dates[b]:
                raise RuntimeError(f'{a} and {b} share service dates: {sorted(dates[a] & dates[b])}')
    return {k: sorted(v) for k, v in dates.items()}


def fit_candidates(train, validation, schema, columns, parameters, depths, early_stopping, log):
    cats = [c for c in columns if schema['features'][c]['dtype'] == 'string']
    X_train, X_validation = prepare_features(train, schema, columns), prepare_features(validation, schema, columns)
    train_pool = Pool(X_train, label=train['eta_seconds'].to_numpy(dtype=float), cat_features=cats, weight=event_weights(train))
    validation_pool = Pool(X_validation, label=validation['eta_seconds'].to_numpy(dtype=float), cat_features=cats,
                           weight=event_weights(validation))
    results, models = [], {}
    for depth in depths:
        name = f'catboost_depth_{depth}'
        log(f'  fitting {name} on {len(train)} rows, {len(columns)} features')
        model = CatBoostRegressor(**parameters, depth=depth)
        model.fit(train_pool, eval_set=validation_pool, early_stopping_rounds=early_stopping, use_best_model=True, verbose=200)
        prediction = np.maximum(0, model.predict(X_validation))
        score = score_predictions(validation, prediction)
        results.append(dict(name=name, depth=depth, trees=model.tree_count_, validation_event_mae=score['event_mae_seconds'],
                            validation_mae=score['mae_seconds'], validation_rmse=score['rmse_seconds'],
                            validation_within_1min=score['within_1min_share']))
        models[name] = model
        log('  ' + json.dumps(results[-1]))
    chosen = select_candidate(results)
    return chosen, models[chosen['name']], results


def calibrate_intervals(validation, predictions):
    """Residual 10/90 % offsets per forecaster, overall and per evaluation horizon, from validation rows."""
    offsets = {}
    horizons = sorted(h for h in validation['evaluation_horizon_min'].unique() if h > 0)
    for model, prediction in predictions.items():
        offsets[model] = {'all': interval_offsets(validation['eta_seconds'], prediction)}
        for h in horizons:
            mask = (validation['evaluation_horizon_min'] == h).to_numpy()
            offsets[model][str(int(h))] = interval_offsets(validation['eta_seconds'][mask], prediction[mask])
    return offsets


def evaluate(test, predictions, offsets):
    """Rows of evaluation.csv: forecaster x horizon x (all | period | arm), on the horizon-flagged test rows."""
    rows = []
    horizons = sorted(int(h) for h in test['evaluation_horizon_min'].unique() if h > 0)
    for model, prediction in predictions.items():
        rows.append(dict(model=model, horizon_min='all_snapshots', stratum='all', value='all',
                         **score_predictions(test, prediction, offsets[model]['all'])))
        for h in horizons:
            at = (test['evaluation_horizon_min'] == h).to_numpy()
            offset = offsets[model][str(h)]
            rows.append(dict(model=model, horizon_min=h, stratum='all', value='all',
                             **score_predictions(test[at], prediction[at], offset)))
            strata = [('period', 'period'), ('arm', 'arm')] + [(c, s) for c, s in (('day_type', 'day_type'),
                      ('traffic_cars_per_hour', 'traffic_volume')) if c in test]
            for column, stratum in strata:
                for value in sorted(test.loc[at, column].unique()):
                    mask = at & (test[column] == value).to_numpy()
                    rows.append(dict(model=model, horizon_min=h, stratum=stratum, value=str(value),
                                     **score_predictions(test[mask], prediction[mask], offset)))
    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--iterations', type=int, default=2000)
    parser.add_argument('--learning-rate', type=float, default=0.08)
    parser.add_argument('--depths', type=int, nargs='+', default=[6, 8])
    parser.add_argument('--early-stopping', type=int, default=100)
    parser.add_argument('--threads', type=int, default=8)
    parser.add_argument('--feature-sets', nargs='+', default=['all', 'data_layer'])
    args = parser.parse_args()
    dataset, output = args.dataset.resolve(), args.output.resolve()
    if output.exists() and any(output.iterdir()):
        raise RuntimeError(f'{output} is not empty; use a new output folder for a new experiment')
    if args.iterations < 1 or args.threads < 1 or args.learning_rate <= 0 or not args.depths:
        parser.error('iterations, threads, learning rate and depths must be positive')
    output.mkdir(parents=True, exist_ok=True)
    log_file = (output / 'training.log').open('a', encoding='utf-8')

    def log(message):
        print(message, flush=True)
        log_file.write(message + '\n')
        log_file.flush()

    started = time.time()
    summary = json.loads((dataset / 'dataset_summary.json').read_text())
    for name, expected in summary['files_sha256'].items():
        if digest(dataset / name) != expected:
            raise RuntimeError(f'Dataset checksum failed: {name}')
    schema = json.loads((dataset / 'schema.json').read_text())
    for feature_set in args.feature_sets:
        if feature_set not in schema['feature_sets']:
            parser.error(f'Unknown feature set {feature_set}')
    log(f'Loading train and validation from {dataset}')
    train, validation = read_split(dataset, 'train', schema), read_split(dataset, 'validation', schema)
    check_disjoint(dict(train=train, validation=validation))
    parameters = dict(iterations=args.iterations, learning_rate=args.learning_rate, l2_leaf_reg=5,
                      loss_function='MAE', eval_metric='MAE', random_seed=20261123, max_ctr_complexity=1,
                      thread_count=args.threads, allow_writing_files=False)
    plan = dict(feature_sets={s: schema['feature_sets'][s] for s in args.feature_sets},
                candidates=[dict(parameters, depth=d) for d in args.depths],
                selection_metric='Validation event-weighted MAE with nonnegative forecasts; ties to the shallower tree',
                early_stopping_rounds=args.early_stopping,
                training_weight='Inverse number of snapshots of the arrival event',
                interval='80 % interval from validation residual 10/90 % quantiles per forecaster and evaluation horizon',
                test_use='Test split read only after both models are frozen and intervals calibrated',
                dataset_sha256=summary['files_sha256'], split_dates=summary['split_dates'])
    (output / 'training_plan.json').write_text(json.dumps(plan, indent=2), encoding='utf-8')
    models, candidates, validation_predictions = {}, {}, baseline_predictions(validation)
    for feature_set in args.feature_sets:
        log(f'Feature set {feature_set}: {len(schema["feature_sets"][feature_set])} features')
        chosen, model, results = fit_candidates(train, validation, schema, schema['feature_sets'][feature_set], parameters,
                                                args.depths, args.early_stopping, log)
        folder = output / feature_set
        folder.mkdir()
        model.save_model(str(folder / 'model.cbm'))
        model_schema = dict(schema, feature_columns=schema['feature_sets'][feature_set], feature_set=feature_set)
        (folder / 'schema.json').write_text(json.dumps(model_schema, indent=2), encoding='utf-8')
        (folder / 'selection.json').write_text(json.dumps(chosen, indent=2), encoding='utf-8')
        pd.DataFrame(results).to_csv(folder / 'validation_candidates.csv', index=False)
        pd.DataFrame(dict(feature=schema['feature_sets'][feature_set], importance=model.get_feature_importance())) \
            .sort_values('importance', ascending=False).to_csv(folder / 'feature_importance.csv', index=False)
        models[feature_set], candidates[feature_set] = model, chosen
        validation_predictions[LEARNED[feature_set]] = np.maximum(0, model.predict(prepare_features(validation, schema, schema['feature_sets'][feature_set])))
    offsets = calibrate_intervals(validation, validation_predictions)
    (output / 'intervals.json').write_text(json.dumps(offsets, indent=2), encoding='utf-8')
    log('Models frozen and intervals calibrated; reading the test split.')
    del train
    test = read_split(dataset, 'test', schema)
    dates = check_disjoint(dict(validation=validation, test=test))
    dates['train'] = summary['split_dates']['train']
    if set(dates['test']) & set(dates['train']):
        raise RuntimeError('Test dates overlap training dates')
    predictions = baseline_predictions(test)
    for feature_set, model in models.items():
        restored = ArrivalPredictor(output / feature_set)
        prediction = restored.predict(test)
        direct = np.maximum(0, model.predict(prepare_features(test, schema, schema['feature_sets'][feature_set])))
        np.testing.assert_allclose(prediction, direct, rtol=0, atol=1e-6)
        predictions[LEARNED[feature_set]] = prediction
    evaluation = evaluate(test, predictions, offsets)
    evaluation.to_csv(output / 'evaluation.csv', index=False)
    flagged = (test['evaluation_horizon_min'] > 0).to_numpy()
    columns = ['run_id', 'date'] + [c for c in ('day_type', 'traffic_cars_per_hour', 'hourly_profile') if c in test] + [
               'seed', 'arm', 'period', 'evaluation_horizon_min', 'bus', 'target_stop_index', 'target_stop',
               'route_line', 'snapshot_time', 'scheduled_arrival', 'eta_seconds', 'arrival_delay_seconds']
    predictions_out = test.loc[flagged, columns].copy()
    for model, prediction in predictions.items():
        predictions_out[f'{model}_eta_seconds'] = prediction[flagged]
    predictions_out.to_csv(output / 'test_predictions.csv.gz', index=False, compression='gzip')

    def table(metric):
        part = evaluation[(evaluation['stratum'] == 'all') & (evaluation['horizon_min'] != 'all_snapshots')]
        return {model: {str(int(r['horizon_min'])): round(float(r[metric]), 2) for _, r in part[part['model'] == model].iterrows()}
                for model in predictions}

    report = dict(models={s: dict(chosen=candidates[s], features=len(schema['feature_sets'][s]), model_sha256=digest(output / s / 'model.cbm'))
                          for s in models},
                  forecasters=dict(TT='timetable', TD='timetable plus current nonnegative delay',
                                   **{LEARNED[s]: f'CatBoost on the {s} feature set' for s in models}),
                  split_rows=dict(train=int(summary['splits']['train']['rows']), validation=len(validation), test=len(test)),
                  split_dates=dates, test_rows_by_horizon={str(int(h)): int(((test['evaluation_horizon_min'] == h)).sum())
                                                            for h in sorted(test['evaluation_horizon_min'].unique()) if h > 0},
                  mae_seconds_by_horizon=table('mae_seconds'), within_1min_share_by_horizon=table('within_1min_share'),
                  within_2min_share_by_horizon=table('within_2min_share'), interval80_coverage_by_horizon=table('interval80_coverage'),
                  evaluation_rows='evaluation.csv: forecaster x horizon x (all, period, arm, and day_type and traffic_volume when the dataset has them) on the test rows flagged at 5/10/20/30 min before arrival; all_snapshots rows use every test snapshot',
                  metric_definitions=dict(mae_seconds='Mean absolute error over the rows of the stratum (one row per arrival event at a horizon)',
                                          event_mae_seconds='Absolute error weighted so each arrival event counts once',
                                          within_1min_share='Share of forecasts within 60 s of the realized arrival',
                                          within_2min_share='Share within 120 s',
                                          interval80_coverage='Share of realized arrivals inside forecast plus the validation residual 10/90 % quantiles of that forecaster and horizon'),
                  negative_eta_rule='Learned forecasts clipped at zero before evaluation; TT and TD likewise',
                  versions={p: importlib.metadata.version(p) for p in ('catboost', 'numpy', 'pandas')}, python=sys.version,
                  elapsed_seconds=round(time.time() - started, 1), dataset_path=str(dataset), dataset_sha256=summary['files_sha256'],
                  source_sha256=dict({Path(m.__file__).name: digest(m.__file__) for m in (sys.modules[__name__], eta_model, load_eta_dataset, eta_capture)},
                                     **eta_field.code_sha256()),
                  limitations=[(f'Observed-feed evaluation on the held-out service dates {", ".join(dates["test"])}; labels are passages interpolated between pings about a minute apart'
                                if 'feed' in models else
                                f'Simulation-only evaluation on the held-out service dates {", ".join(dates["test"])} of one week; not a field accuracy estimate'),
                               'Rows at one horizon are one per arrival event, but events of one trip and of the two arms of a date are correlated',
                               'Intervals are residual quantiles from one validation date, not quantile regression',
                               'Feature importance describes the fitted model, not causal effects'])
    (output / 'evaluation.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    log(json.dumps(dict(mae_seconds_by_horizon=report['mae_seconds_by_horizon'], elapsed_seconds=report['elapsed_seconds']), indent=2))
    log_file.close()


if __name__ == '__main__':
    main()
