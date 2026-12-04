# Booked parcel delivery through bus-mounted lockers

Source code for the paper *Operating booked parcel delivery through bus-mounted lockers: delivery promises and their costs*. It covers:
- the SUMO simulation of the bus routes with locker handovers;
- the operating policy: the booking check, the day-ahead assignment under a promise standard, live notification and recovery;
- the arrival forecaster.

The data are not included. The bus position records and the consumer survey responses were collected by the authors; they, the prepared inputs and the outputs of the runs are available from the corresponding author on request.

## Contents

| Path | What it holds |
|---|---|
| `simulation/src/optimization/` | Booking check and day-ahead assignment (mixed-integer program, SCIP or Gurobi). The worst-case expected miss and the promise standard are in `planning.py`. |
| `simulation/src/run_environmental.py` | Paired ordinary and locker runs of one study. |
| `simulation/src/run_promise_study.py` | Forecaster × notification-lead factorial. |
| `simulation/src/run_weekly.py`, `survey_demand.py` | Preparation of the seven service days and the bookings. |
| `simulation/src/estimate_arrival_moments.py` | Arrival means and spreads used by the day-ahead problem. |
| `simulation/src/build_hamilton_eta_dataset.py`, `train_eta_model.py`, `calibrate_notification_leads.py` | Forecaster data, training and notification leads. |
| `simulation/src/prepare_hamilton.py`, `hsr_observations.py` | Network from OpenStreetMap and the HSR GTFS; collection of bus positions from the open real-time feed. |
| `simulation/scripts/` | Pair-booking input derivation and the history runs. |
| `simulation/configs/` | Study and scenario configurations. |

`simulation/src/README.md` gives a module-by-module guide. Each script documents its arguments in its docstring (`--help`).

## Setup

Use Python 3.12.

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r simulation/requirements-optimization.txt -r simulation/requirements-ml.txt
```

This installs SUMO 1.28 (`eclipse-sumo`), SCIP (`pyscipopt`) and CatBoost. `gurobipy` is optional and needs its own license. Run the scripts from the repository root with `PYTHONPATH=simulation/src`.

## License

MIT (see `LICENSE`).
