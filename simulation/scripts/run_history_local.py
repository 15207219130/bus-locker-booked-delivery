"""History runs of the multi-window design on one machine, with a global cap on simulation workers.

Prepares the four history input sets (capped/uncapped traffic x replications 301/401, level x1, seven
dates) with `run_weekly --prepare-only`, registers one `run_environmental` study per set (prebuilt
signal network copied in, as in the smoke tests), then runs every ordinary and locker arm through the
standard `run_environmental` worker with at most `--workers` simulations at a time, longest days first.
Each run is audited and hashed by the worker as usual; a failed run is recorded, never reseeded. Status
is written to `<output>/status.json` after every run. Resumable: completed, audited runs are skipped.

    PYTHONPATH=simulation/src nohup .venv/bin/python simulation/scripts/run_history_local.py \\
        --output simulation/results/hamilton/history_dro_20261127 --workers 3 > history.log 2>&1 &
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TRAFFIC = ('capped', 'uncapped')
DEFAULT_SEEDS = (301, 401)
DATES = [f'202611{d:02d}' for d in range(6, 13)]


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def run(command, log):
    with open(log, 'a') as stream:
        stream.write(f'\n# {now()} {" ".join(map(str, command))}\n')
        stream.flush()
        return subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, cwd=ROOT).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=3)
    parser.add_argument('--max-workers', type=int, default=3,
                        help='host ceiling on parallel simulations (3 on the Mac; 6 on the 48 GB cloud host)')
    parser.add_argument('--traffic', nargs='+', default=list(DEFAULT_TRAFFIC),
                        help='traffic labels; week configs are configs/hamilton_history_week_<traffic>_seed<seed>_<stamp>.json')
    parser.add_argument('--seeds', type=int, nargs='+', default=list(DEFAULT_SEEDS))
    parser.add_argument('--config-stamp', default='20261127')
    parser.add_argument('--env-stamp', default='20261127', help='stamp of configs/bus_only_history_seed<seed>_<stamp>.json')
    parser.add_argument('--dates', nargs='+', default=DATES)
    parser.add_argument('--prebuilt-network', type=Path,
                        default=ROOT / 'results/hamilton/booked_lf_q95_20261125/network.net.xml')
    parser.add_argument('--optimization-config', type=Path, default=ROOT / 'configs/gurobi_dayahead_dro_20261127.json')
    args = parser.parse_args()
    if not 1 <= args.workers <= args.max_workers:
        parser.error(f'Use 1-{args.max_workers} workers on this host (a locker run holds several GB)')
    SETS = [(traffic, seed) for seed in args.seeds for traffic in args.traffic]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    status = dict(started_at=now(), workers=args.workers, sets={}, runs={})
    lock = threading.Lock()

    def save():
        with lock:
            (output / 'status.json').write_text(json.dumps(status, indent=2) + '\n')

    studies = {}
    for traffic, seed in SETS:
        name = f'{traffic}_seed{seed}'
        week = ROOT / f'configs/hamilton_history_week_{traffic}_seed{seed}_{args.config_stamp}.json'
        env = ROOT / f'configs/bus_only_history_seed{seed}_{args.env_stamp}.json'
        inputs, study = output / f'inputs_{name}', output / name
        status['sets'][name] = dict(week_config=str(week.relative_to(ROOT)), env_config=str(env.relative_to(ROOT)),
                                    inputs=str(inputs), study=str(study), state='preparing')
        save()
        code = run([python, 'src/run_weekly.py', '--config', week, '--optimization-config', args.optimization_config,
                    '--output', inputs, '--prepare-only'], output / f'prepare_{name}.log')
        if code:
            status['sets'][name]['state'] = 'input preparation failed'
            save()
            raise SystemExit(f'{name}: input preparation failed (see prepare_{name}.log)')
        study.mkdir(exist_ok=True)
        if not (study / 'network.net.xml').exists():
            shutil.copy2(args.prebuilt_network, study / 'network.net.xml')
        code = run([python, 'src/run_environmental.py', '--source', inputs, '--config', env, '--output', study,
                    '--dates', *args.dates, '--levels', 'x1', '--prepare-only'], output / f'prepare_{name}.log')
        if code:
            status['sets'][name]['state'] = 'study registration failed'
            save()
            raise SystemExit(f'{name}: study registration failed (see prepare_{name}.log)')
        status['sets'][name]['state'] = 'registered'
        studies[name] = (study, env, inputs)
        save()

    from run_environmental import completed
    calendar = json.loads((next(iter(studies.values()))[2] / 'manifest.json').read_text())['calendar']
    trips = {d['date']: d['trips'] for d in calendar}
    jobs = [(name, f'x1/{date}', mode) for date in sorted(args.dates, key=lambda d: -trips[d]) for name in studies
            for mode in ('locker', 'baseline')]

    def launch(name, case, mode):
        study = studies[name][0]
        key = f'{name}/{case}/{mode}'
        if completed(study / 'cases' / case, mode):
            status['runs'][key] = dict(state='cached')
            save()
            return key, 'cached'
        folder = study / 'cases' / case / mode
        if folder.exists():
            target = study / 'failed_attempts' / case / f'{mode}_{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")}'
            target.parent.mkdir(parents=True, exist_ok=True)
            folder.rename(target)
        folder.mkdir(parents=True)
        status['runs'][key] = dict(state='running', started_at=now())
        save()
        began = time.time()
        with (folder / 'worker.log').open('w') as log:
            code = subprocess.run([python, str(ROOT / 'src/run_environmental.py'), '--output', str(study),
                                   '--worker-case', case, '--worker-mode', mode], stdout=log, stderr=subprocess.STDOUT,
                                  cwd=ROOT).returncode
        marker = study / 'cases' / case / f'{mode}_complete.json'
        audit = json.loads(marker.read_text()) if marker.exists() else None
        size = sum(p.stat().st_size for p in folder.rglob('*') if p.is_file())
        state = 'crashed' if code else ('passed' if audit and audit['passed'] else 'failed audit')
        status['runs'][key] = dict(state=state, started_at=status['runs'][key]['started_at'], finished_at=now(),
                                   minutes=round((time.time() - began) / 60, 1), megabytes=round(size / 1e6, 1),
                                   issues=audit['issues'] if audit else None)
        save()
        return key, state

    status['jobs'] = len(jobs)
    save()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(launch, *job) for job in jobs]
        for future in as_completed(futures):
            try:
                key, state = future.result()
                print(now(), key, state, flush=True)
            except Exception as exc:
                print(now(), 'error', exc, flush=True)
    for name, (study, env, inputs) in studies.items():
        run([python, 'src/run_environmental.py', '--source', inputs, '--config', env, '--output', study,
             '--dates', *args.dates, '--levels', 'x1', '--summarize-only'], output / f'summarize_{name}.log')
    status['finished_at'] = now()
    save()
    print(now(), 'history runs finished', flush=True)


if __name__ == '__main__':
    main()
