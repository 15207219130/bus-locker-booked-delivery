"""Feature preparation, evaluation metrics, interval calibration and inference for the arrival model."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
from catboost import CatBoostRegressor

from eta_capture import baseline_forecasts

EVENT_KEY = ['run_id', 'bus', 'target_stop_index']


def prepare_features(frame, schema, columns=None):
    names = list(schema['feature_columns'] if columns is None else columns)
    forbidden = set(schema.get('metadata_columns', [])) | set(schema.get('target_columns', []))
    forbidden |= {'eta_seconds', 'arrival_time', 'arrival_delay_seconds', 'seed', 'run_id', 'date', 'split', 'arm'}
    if forbidden.intersection(names) or len(names) != len(set(names)) or set(names) - set(schema['features']):
        raise ValueError('Feature list contains outcomes, identifiers, duplicates or undeclared columns')
    missing = set(names) - set(frame.columns)
    if missing:
        raise ValueError(f'Missing input features: {sorted(missing)}')
    X = frame[names].copy()
    if X.isna().any().any():
        raise ValueError('Missing feature values are not supported by this model contract')
    for name in names:
        if schema['features'][name]['dtype'] == 'string':
            X[name] = X[name].astype(str).astype(object)
        else:
            X[name] = pd.to_numeric(X[name], errors='raise').astype('float32')
            if not np.isfinite(X[name].to_numpy()).all():
                raise ValueError(f'Nonfinite input feature: {name}')
    return X


def event_weights(frame):
    return 1.0 / frame.groupby(EVENT_KEY, sort=False)['eta_seconds'].transform('size').to_numpy()


def baseline_predictions(frame):
    tt, td = baseline_forecasts(frame['scheduled_remaining_s'], frame['current_delay_s'])
    return {'TT': tt, 'TD': td}


def interval_offsets(truth, predictions, level=0.8):
    """Residual quantiles from a calibration set: truth lies in [pred + lo, pred + hi] with the given level."""
    residual = np.asarray(truth, dtype=float) - np.asarray(predictions, dtype=float)
    if len(residual) == 0:
        raise ValueError('No residuals to calibrate an interval')
    tail = (1 - level) / 2
    return float(np.quantile(residual, tail)), float(np.quantile(residual, 1 - tail))


def coverage(truth, predictions, offsets):
    truth = np.asarray(truth, dtype=float)
    predictions = np.asarray(predictions, dtype=float)
    lo, hi = offsets
    return float(np.mean((truth >= predictions + lo) & (truth <= predictions + hi)))


def score_predictions(frame, predictions, offsets=None):
    truth = frame['eta_seconds'].to_numpy(dtype=float)
    predictions = np.asarray(predictions, dtype=float)
    if len(truth) == 0 or predictions.shape != truth.shape or not np.isfinite(predictions).all():
        raise ValueError('Prediction shape or values are invalid')
    errors = predictions - truth
    absolute = np.abs(errors)
    weights = event_weights(frame)
    result = dict(rows=len(frame), arrival_events=int(frame.groupby(EVENT_KEY, sort=False).ngroups),
                  mae_seconds=float(absolute.mean()), event_mae_seconds=float(np.average(absolute, weights=weights)),
                  rmse_seconds=float(np.sqrt(np.mean(errors ** 2))), bias_seconds=float(errors.mean()),
                  median_absolute_error_seconds=float(np.median(absolute)),
                  p90_absolute_error_seconds=float(np.quantile(absolute, .9)),
                  within_1min_share=float(np.mean(absolute <= 60)), within_2min_share=float(np.mean(absolute <= 120)))
    if offsets is not None:
        result.update(interval80_coverage=coverage(truth, predictions, offsets),
                      interval80_width_seconds=float(offsets[1] - offsets[0]))
    return result


def select_candidate(candidates):
    return min(candidates, key=lambda row: (row['validation_event_mae'], row['depth']))


class ArrivalPredictor:
    """A saved model. Models of the field set need the run's scenario (`meta`) to compute their nominal
    inputs (eta_field) when the frame does not carry them, as live snapshot rows do not."""

    def __init__(self, model_folder, meta=None):
        self.folder = Path(model_folder)
        self.schema = json.loads((self.folder / 'schema.json').read_text())
        self.model = CatBoostRegressor()
        self.model.load_model(str(self.folder / 'model.cbm'))
        from eta_field import FIELD_FEATURE_SPEC, NominalContext, code_sha256
        self.nominal = [c for c in self.schema['feature_columns'] if c in FIELD_FEATURE_SPEC]
        if self.nominal:
            # The nominal inputs are computed by eta_field at use time: refuse a model built with other field code.
            recorded = (self.schema.get('field_code_sha256') or {}).get('eta_field.py')
            if recorded != code_sha256()['eta_field.py']:
                raise ValueError(f'{self.folder}: field-set model was built with eta_field.py {recorded}, '
                                 f'the live file is {code_sha256()["eta_field.py"]}; rebuild the dataset and model')
        self.meta = meta
        self.context = NominalContext(meta) if self.nominal and meta is not None else None

    def predict(self, frame):
        if self.nominal and any(c not in frame.columns for c in self.nominal):
            if self.context is None:
                raise ValueError(f'{self.folder}: field-set model needs the scenario to compute {self.nominal}')
            from eta_field import add_field_features
            frame = add_field_features(frame, self.meta, self.context)
        # One thread: live use predicts single rows many times a day inside several worker processes.
        return np.maximum(0, self.model.predict(prepare_features(frame, self.schema), thread_count=1))
