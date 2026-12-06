# Source guide

All Python entry points can be run from the repository root with
`.venv/bin/python simulation/src/<script>.py --help`. Modules remain together
so the existing direct imports and command-line tools work without installation.
Paths to data/results are resolved relative to `simulation/`, not the current
working directory.

| Area | Modules | Responsibility |
|---|---|---|
| Hamilton input | `hamilton_gtfs.py`, `prepare_hamilton.py`, `hamilton_shapes.py` | Calendar/branch selection, cached OSM extraction, SUMO network, GTFS shapes map-matched to bus edges with stop placement audit |
| Hamilton scenarios | `hamilton_demand.py` | Complete stop sequences, mapping audit, passengers, cars and walkers |
| Hamilton experiments | `run_hamilton.py`, `run_experiments.py`, `render_hamilton.py` | Paired runs, checks, resumable batch, statistics, maps and charts |
| Seven-day experiments | `weekly_inputs.py`, `run_weekly.py`, `render_weekly.py` | Full calendar-specific service, parcel-intensity scenarios, audited daily/weekly counts |
| Survey calibration | `survey_calibration.py` | Separate household/person delivery frequencies, pickup preferences and normalized adoption scenarios from the local 2022 survey |
| GPS calibration | `hsr_calibration.py` | Screen stationary-origin departure proxies, fit provisional initial-duty delays, validate on a later service date, and load explicit profiles into Hamilton scenarios |
| Survey simulation inputs | `survey_demand.py` | Area-level parcel arrivals, frozen order CSV/JSON files and expected instant demand for Gurobi; used by the survey weekly configuration |
| Emissions and traffic | `run_environmental.py`, `environmental/` | Paired corridor study, physical courier tours, vehicle-class emissions/traffic totals and audit-gated differences |
| Shared controller | `campus_operations.py`, `operations.py`, `dispatch.py`, `lockers.py` | TraCI bus/customer control, duty continuity, queues, parcel state and fallback |
| Gurobi models | `optimization/models.py` | Manuscript CP/AP formulations, incumbent checks, LP/MPS exports and IIS diagnostics |
| Optimization inputs | `optimization/inputs.py`, `optimization/provenance.py` | Synthetic independent forecast scenarios, booking adapters, exact source/input snapshots |
| Optimized controller | `optimization/controller.py` | CP protection limits, rolling AP commitments, FCFS admission, confirmations and returns |
| Campus testbed | `campus_demand.py`, `prepare_multimodal.py`, `run_multimodal.py`, `render_multimodal.py` | Original campus scenario; `run_multimodal.run` is also the shared simulation engine |
| Small demo | `scenario.py`, `run_demo.py`, `render_result.py` | Hypothetical campus shuttle; XML/CSV helpers and SUMO binary resolution |
| ETA data | `eta_capture.py`, `build_hamilton_eta_dataset.py`, `load_eta_dataset.py` | Forecast-time snapshots of every bus for all stops scheduled within a horizon, written by every `run_environmental` run whose study config carries `eta_capture` (features tagged `data_layer` or `simulation_only`; TT and TD computable from the columns); the builder reads audited study folders and splits by service date, and adds the four nominal inputs of the `field` set (`eta_field.py`: data_layer without the live people counts, plus expected boardings at and before the target, a weekend flag and the expected car departures in the hour), computed post hoc from each run's scenario and again at prediction time from the live scenario. Current dataset: `data/processed/eta_dataset_20261123` from `results/hamilton/eta_runs_seed{301,401}_20261123`; see [docs/eta-dataset-and-model.md](../docs/eta-dataset-and-model.md). |
| Recipient notification | `notification.py`, `calibrate_notification_leads.py`, `run_promise_study.py` | Live notification rule of manuscript Section 4.3 inside the controller (`OperationSettings.notification_*`): forecaster TT, TD or LF from the running simulation, lead time fixed or set to a validation-date quantile of the forecast error (`results/notification_leads_20261124`), first notice at a horizon and refresh beyond a tolerance; the factorial runner prepares one `run_environmental` sub-study per policy with the experiment-pair seeds and runs the locker arm. Report: `scripts/report_promise_experiment.py`; see [docs/promise-experiment.md](../docs/promise-experiment.md). |
| ETA models | `eta_model.py`, `train_eta_model.py`, `predict_eta.py` | CatBoost forecasters on all features and on data-layer features only, validation-based depth and early stopping, 80 % intervals from validation residuals; evaluation of TT, TD and the learned models by horizon, period of day and arm. Current models and `evaluation.csv/json`: `results/eta_model_20261123`; figure and LaTeX tables by `paper/figures/make_forecast_figure.py` (`paper/figures/forecast_errors.*`, `paper/tables/forecast_accuracy.tex`). |
| ETA on observed buses | `build_feed_eta_dataset.py` | Snapshots in the format of the simulated dataset from the HSR vehicle-position archive of routes 1 and 51: each ping matched to its trip shape (`hsr_events`) times each later stop within 35 min, labelled with the observed passage between the two bracketing pings; inputs from the timetable and the feed only (`feed` set), the agency's TripUpdates prediction as a benchmark column. Train with `train_eta_model.py --feature-sets feed`. |

The historical `campus_operations` name is retained because the same controller
serves both study areas. Network geometry, handover stops and stop times come
from scenario metadata; it does not impose campus-only geography.

`../scripts/report_hamilton_audit.py` reports completed batches even when a
quality audit fails. It includes all failures and excludes an entire demand
level from comparative statistics if any configured paired seed is invalid.
