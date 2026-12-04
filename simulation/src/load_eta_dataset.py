"""Load model inputs without accidentally including outcome or run-ID columns."""
import json
from pathlib import Path
import pandas as pd


def read_split(folder, split, schema=None):
    """Full split frame with string features typed as strings and numeric features as float32."""
    if split not in ('train', 'validation', 'test'):
        raise ValueError('split must be train, validation or test')
    folder = Path(folder)
    schema = schema or json.loads((folder / 'schema.json').read_text())
    types = {k: ('string' if spec['dtype'] == 'string' else 'float32') for k, spec in schema['features'].items()}
    types.update({k: 'string' for k in ('run_id', 'study', 'date', 'day_type', 'hourly_profile', 'arm', 'split', 'period', 'bus',
                                         'physical_bus')})
    types.update(traffic_cars_per_hour='float64')
    types.update(seed='int64', target_stop_index='int64', evaluation_horizon_min='int64')
    return pd.read_csv(folder / f'{split}.csv.gz', dtype=types)


def load_split(folder, split='train', feature_set='all'):
    """Return X (declared features of the set only), y, the date grouping and the event weights."""
    folder = Path(folder)
    schema = json.loads((folder / 'schema.json').read_text())
    if feature_set not in schema['feature_sets']:
        raise ValueError(f'Unknown feature set {feature_set}; choose from {sorted(schema["feature_sets"])}')
    data = read_split(folder, split, schema)
    columns = schema['feature_sets'][feature_set]
    forbidden = set(schema['metadata_columns']) | set(schema['target_columns'])
    if forbidden & set(columns):
        raise ValueError('Feature set contains metadata or outcome columns')
    X = data[columns].copy()
    y = data[schema['primary_target']].copy()
    groups = data['date'].copy()
    weights = data[schema['weight_column']].copy()
    return X, y, groups, weights
