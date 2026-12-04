"""Predict seconds to arrival from a CSV of forecast-time snapshot features with a saved model."""
import argparse
import pandas as pd
from eta_model import ArrivalPredictor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', required=True, help='model folder holding model.cbm and schema.json')
    parser.add_argument('--input', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--scenario', help='scenario.json of the run; needed by field-set models when the input lacks their nominal columns')
    args = parser.parse_args()
    import json
    from pathlib import Path
    predictor = ArrivalPredictor(args.model, json.loads(Path(args.scenario).read_text()) if args.scenario else None)
    types = {k: 'string' for k, v in predictor.schema['features'].items() if v['dtype'] == 'string'}
    frame = pd.read_csv(args.input, dtype=types)
    keep = [c for c in ('run_id', 'bus', 'target_stop_index', 'target_stop', 'snapshot_time', 'scheduled_arrival') if c in frame]
    output = frame[keep].copy()
    output['predicted_eta_seconds'] = predictor.predict(frame)
    if 'snapshot_time' in output:
        output['predicted_arrival_time'] = output['snapshot_time'] + output['predicted_eta_seconds']
    output.to_csv(args.output, index=False)


if __name__ == '__main__':
    main()
