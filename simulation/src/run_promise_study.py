"""Forecaster x lead-time factorial for the promise experiment (manuscript Section 7.1).

Every policy is a `run_environmental` sub-study (same registered inputs, calibration profile and
per-date seeds as the booked-week experiment pairs) whose locker arm runs with a live notification
rule: forecaster TT, TD or LF and either a fixed lead time or a lead set to a quantile of the
forecast error calibrated on the validation date (`calibrate_notification_leads.py`); `--forecasters plan`
runs the plan-time reference rule itself (base settings, same seeds) so that the reference row comes from
the same platform as the live policies. The ordinary arm
carries no recipients and is not rerun. Runs are audited and hashed by the usual worker; a failed audit
is recorded and excluded, never reseeded. Run from the repository root under nohup:
    LIBSUMO_AS_TRACI=quiet PYTHONPATH=simulation/src .venv/bin/python simulation/src/run_promise_study.py \\
        --source simulation/data/processed/booked_week_inputs_v4_20261122 --config simulation/configs/bus_only_calibrated.json \\
        --leads simulation/results/notification_leads_20261124/leads.json --model results/eta_model_20261123/data_layer \\
        --output simulation/results/hamilton/promise_<yyyymmdd> --workers 7
Registered inputs with other volume levels than `medium` (the 28 Nov multi-window design has x1, x2, x5)
take `--levels x1`; the level is recorded in the manifest.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys

from hamilton_gtfs import ROOT
from notification import lead_from_quantile, read_leads, FORECASTERS
from run_environmental import prepare, completed
from run_weekly import digest, publish_json

EXPERIMENT_SEEDS = {'20261106': 101, '20261107': 102, '20261108': 103, '20261109': 104, '20261110': 201,
                    '20261111': 106, '20261112': 107}


def policy_settings(base, forecaster, rule, value, leads, model, seeds, horizon, tolerance, interval):
    """Study settings of one policy; `rule` is 'fixed' (value in minutes) or 'quantile' (value q)."""
    if forecaster == 'plan':
        # The plan-time rule of the reference experiment pairs, run on the same platform and seeds as the live policies.
        settings = dict(base)
        settings.update(replication_seed=min(seeds.values()), replication_seed_by_date=dict(seeds),
                        purpose='Promise experiment reference: plan-time notice (timetable, day ahead) with the base '
                                'recipient buffer; experiment-pair seeds; locker arm only')
        return 'plan', settings
    if forecaster not in FORECASTERS:
        raise ValueError('forecaster must be plan, TT, TD or LF')
    if rule == 'fixed':
        lead, name = 60.0 * value, f'{forecaster}_L{value:g}'
    elif rule == 'quantile':
        lead, name = lead_from_quantile(leads, forecaster, value), f'{forecaster}_q{value:g}'
    else:
        raise ValueError('rule must be fixed or quantile')
    settings = dict(base)
    settings.update(replication_seed=min(seeds.values()), replication_seed_by_date=dict(seeds),
                    recipient_arrival_buffer_seconds=0, customer_min_arrival_lead_seconds=0,
                    notification_forecaster=forecaster, notification_lead_seconds=lead,
                    notification_horizon_seconds=horizon, notification_tolerance_seconds=tolerance,
                    notification_interval_seconds=interval, notification_rule=f'{rule}:{value:g}',
                    notification_model=model if forecaster == 'LF' else '',
                    purpose=f'Promise experiment policy {name}: live notification from {forecaster} with lead {lead:.0f} s '
                            f'({rule} {value:g}); experiment-pair seeds; locker arm only')
    return name, settings


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--leads', type=Path, required=True)
    parser.add_argument('--model', required=True, help='learned forecaster folder relative to the simulation root')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--dates', nargs='+', default=sorted(EXPERIMENT_SEEDS))
    parser.add_argument('--seeds', type=json.loads, default=None, help='JSON {date: seed}; default: the experiment-pair seeds')
    parser.add_argument('--forecasters', nargs='+', default=list(FORECASTERS),
                        help="TT, TD, LF, or 'plan' for the plan-time reference rule run on the same platform")
    parser.add_argument('--fixed-leads-min', nargs='*', type=float, default=[2, 4, 6, 8])
    parser.add_argument('--quantiles', nargs='*', type=float, default=[0.5, 0.8, 0.9, 0.95])
    parser.add_argument('--horizon-seconds', type=float, default=900)
    parser.add_argument('--tolerance-seconds', type=float, default=60)
    parser.add_argument('--interval-seconds', type=int, default=20)
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--only-policies', nargs='*', default=None, help='run only these policy names (manifest keeps the full design)')
    parser.add_argument('--only-dates', nargs='*', default=None, help='run only these dates now')
    parser.add_argument('--only-runs', nargs='*', default=None,
                        help='prepare and run only these policy/date runs (e.g. LF_q0.95/20261109); for a supplement study '
                             'that reruns named runs of an earlier study under a later platform; the manifest keeps the full design')
    parser.add_argument('--prebuilt-network', type=Path, default=None,
                        help='signal-layout network built earlier for this source; placed in every sub-study instead of a rebuild')
    parser.add_argument('--levels', nargs='+', default=['medium'],
                        help='volume levels of the registered inputs to run (default medium; x1 for the 28 Nov design)')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 32:
        parser.error('Use 1-32 workers')
    output = args.output.resolve()
    seeds = args.seeds or {d: EXPERIMENT_SEEDS[d] for d in args.dates}
    if set(seeds) != set(args.dates):
        raise ValueError('Seeds must cover exactly the requested dates')
    base = json.loads(args.config.read_text())
    leads = read_leads(args.leads)
    policies = {}
    for forecaster in args.forecasters:
        if forecaster == 'plan':
            name, settings = policy_settings(base, 'plan', None, None, leads, args.model, seeds, None, None, None)
            policies[name] = settings
            continue
        for minutes in args.fixed_leads_min:
            name, settings = policy_settings(base, forecaster, 'fixed', minutes, leads, args.model, seeds,
                                             args.horizon_seconds, args.tolerance_seconds, args.interval_seconds)
            policies[name] = settings
        for q in args.quantiles:
            name, settings = policy_settings(base, forecaster, 'quantile', q, leads, args.model, seeds,
                                             args.horizon_seconds, args.tolerance_seconds, args.interval_seconds)
            policies[name] = settings
    selected = {name: list(args.dates) for name in policies}
    if args.only_runs is not None:
        selected = {}
        for token in args.only_runs:
            name, date = token.split('/')
            if name not in policies or date not in args.dates:
                raise ValueError(f'Unknown run {token}')
            selected.setdefault(name, []).append(date)
        selected = {name: sorted(set(dates)) for name, dates in selected.items()}
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / 'manifest.json'
    manifest = dict(created_at=datetime.now(timezone.utc).isoformat(timespec='seconds'), source=str(args.source.resolve()),
                    base_config=str(args.config), base_config_sha256=digest(args.config), leads=str(args.leads),
                    leads_sha256=digest(args.leads), model=args.model,
                    model_sha256={n: digest(ROOT / args.model / n) for n in ('model.cbm', 'schema.json')},
                    dates=list(args.dates), seeds=seeds, policies={name: dict(forecaster=s.get('notification_forecaster', 'plan'),
                        rule=s.get('notification_rule', 'plan'), lead_seconds=s.get('notification_lead_seconds')) for name, s in policies.items()},
                    horizon_seconds=args.horizon_seconds, tolerance_seconds=args.tolerance_seconds,
                    interval_seconds=args.interval_seconds, reference='plan rule: booked_bus_only_v5_20261122 and _retry_seed201',
                    prebuilt_network=str(args.prebuilt_network) if args.prebuilt_network else None,
                    prebuilt_network_sha256=digest(args.prebuilt_network) if args.prebuilt_network else None,
                    only_runs=sorted(f'{name}/{date}' for name, dates in selected.items() for date in dates) if args.only_runs is not None else None,
                    levels=list(args.levels))
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text())
        for key in ('seeds', 'policies', 'leads_sha256', 'model_sha256', 'horizon_seconds', 'tolerance_seconds', 'interval_seconds', 'prebuilt_network_sha256', 'only_runs'):
            if previous.get(key) != manifest[key]:
                raise ValueError(f'Existing promise study differs in {key}; choose a new output directory')
    else:
        publish_json(manifest_path, manifest)
    jobs = []
    # Preparation rebuilds the signal network per sub-study (about two minutes each); several at a time.
    for name in selected:
        (output / name).mkdir(exist_ok=True)
        if args.prebuilt_network and not (output / name / 'network.net.xml').exists():
            shutil.copy2(args.prebuilt_network, output / name / 'network.net.xml')
    with ThreadPoolExecutor(max_workers=max(1, min(8, args.workers))) as pool:
        prepared = {name: pool.submit(prepare, output / name, args.source, policies[name], selected[name], list(args.levels))
                    for name in selected}
        manifests = {name: future.result() for name, future in prepared.items()}
    for name in selected:
        study = output / name
        sub = manifests[name]
        for case in sub['cases']:
            if args.only_policies is not None and name not in args.only_policies:
                continue
            if args.only_dates is not None and case.split('/')[1] not in args.only_dates:
                continue
            if not completed(study / 'cases' / case, 'locker'):
                jobs.append((name, study, case))
    print(f'{len(policies)} policies, {len(jobs)} locker runs to do', flush=True)
    if args.prepare_only:
        return

    def launch(name, study, case):
        folder = study / 'cases' / case / 'locker'
        if folder.exists():
            target = study / 'failed_attempts' / case / f'locker_{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")}'
            target.parent.mkdir(parents=True, exist_ok=True)
            folder.rename(target)
        folder.mkdir(parents=True)
        with (folder / 'worker.log').open('w') as log:
            result = subprocess.run([sys.executable, str(ROOT / 'src/run_environmental.py'), '--output', str(study),
                                     '--worker-case', case, '--worker-mode', 'locker'], stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError(f'{name}/{case} failed: inspect worker.log')
        mark = json.loads((study / 'cases' / case / 'locker_complete.json').read_text())
        return f'{name}/{case}: finished, audit={"passed" if mark["passed"] else "FAILED " + "; ".join(mark["issues"])}'

    failures = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(launch, *job): job for job in jobs}
        for future in as_completed(futures):
            try:
                print(datetime.now().strftime('%H:%M'), future.result(), flush=True)
            except Exception as exc:
                failures.append(str(exc))
                print(datetime.now().strftime('%H:%M'), exc, flush=True)
    status = {}
    for name in selected:
        for case in json.loads((output / name / 'manifest.json').read_text())['cases']:
            marker = output / name / 'cases' / case / 'locker_complete.json'
            mark = json.loads(marker.read_text()) if marker.exists() else None
            status[f'{name}/{case}'] = ('passed' if mark['passed'] else 'failed audit') if mark else 'missing'
    publish_json(output / 'completion.json', dict(finished_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                                                  runs=status, failures=failures))
    print('done:', sum(v == 'passed' for v in status.values()), 'passed of', len(status), flush=True)


if __name__ == '__main__':
    main()
