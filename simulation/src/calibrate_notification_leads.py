"""Lead times for the quantile notification rule from the validation date of the forecast dataset.

For a target miss rate 1-q the lead L is the q-quantile of forecast minus realized arrival (a
recipient told to be at the stop L before the forecast misses the bus only when the forecast was
more than L late). Quantiles are computed per forecaster (TT, TD, LF on data-layer inputs) and per
evaluation horizon on the validation split, which the models never saw, and written with provenance
to a new output folder. Run from the repository root:
    PYTHONPATH=simulation/src .venv/bin/python simulation/src/calibrate_notification_leads.py \\
        --dataset simulation/data/processed/eta_dataset_20261123 --model simulation/results/eta_model_20261123/data_layer \\
        --output simulation/results/notification_leads_<yyyymmdd>
"""
import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np

from eta_model import ArrivalPredictor, baseline_predictions
from load_eta_dataset import read_split
from run_weekly import digest, publish_json

QUANTILES = (0.5, 0.8, 0.9, 0.95)
HORIZONS = (5, 10, 20, 30)


def lead_table(frame, predictor, quantiles=QUANTILES, horizons=HORIZONS):
    """{forecaster: {horizon: {q: lead}}} and the rows per horizon, from flagged validation rows."""
    flagged = frame[frame['evaluation_horizon_min'] > 0]
    forecasts = dict(baseline_predictions(flagged))
    forecasts['LF'] = predictor.predict(flagged)
    table, counts = {}, {}
    for name, forecast in forecasts.items():
        error = np.asarray(forecast, dtype=float) - flagged['eta_seconds'].to_numpy(dtype=float)
        table[name] = {}
        for h in horizons:
            mask = (flagged['evaluation_horizon_min'] == h).to_numpy()
            counts[str(h)] = int(mask.sum())
            table[name][str(h)] = {f'{q:g}': float(np.quantile(error[mask], q)) for q in quantiles}
    return table, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--model', type=Path, required=True, help='learned forecaster folder (model.cbm, schema.json)')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--split', default='validation')
    args = parser.parse_args()
    if args.output.exists() and any(args.output.iterdir()):
        raise FileExistsError(f'{args.output} is not empty; choose a new output directory')
    frame = read_split(args.dataset, args.split)
    predictor = ArrivalPredictor(args.model)
    table, counts = lead_table(frame, predictor)
    args.output.mkdir(parents=True, exist_ok=True)
    rows = [dict(forecaster=f, horizon_min=h, quantile=q, lead_seconds=round(v, 1), lead_floored_seconds=round(max(0, v), 1))
            for f, by_h in table.items() for h, by_q in by_h.items() for q, v in by_q.items()]
    with (args.output / 'leads.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    leads = dict(created_at=datetime.now(timezone.utc).isoformat(timespec='seconds'), split=args.split,
                 definition='q-quantile of forecast minus realized arrival (s) on the flagged rows of the split; '
                            'the lead used is max(0, value)',
                 rows_per_horizon=counts, quantiles=table,
                 dataset=str(args.dataset), dataset_sha256={name: digest(args.dataset / name) for name in (f'{args.split}.csv.gz', 'schema.json')},
                 model=str(args.model), model_sha256={name: digest(args.model / name) for name in ('model.cbm', 'schema.json')},
                 script_sha256=digest(__file__))
    publish_json(args.output / 'leads.json', leads)
    for f, by_h in table.items():
        print(f, {h: {q: round(v) for q, v in by_q.items()} for h, by_q in by_h.items()})
    print('wrote', args.output)


if __name__ == '__main__':
    main()
