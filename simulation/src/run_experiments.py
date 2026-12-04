"""Run and summarize a reproducible, resumable 3×3 paired Hamilton experiment."""
import argparse
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys

from hamilton_gtfs import CONFIG, NETWORK, ROOT
from run_demo import write_csv
from run_hamilton import run_pair


def digest(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def estimate(values):
    n=len(values)
    if not n: raise ValueError('No independent replications')
    # Exact two-sided Student-t critical values for this pilot's 2/3 seeds.
    critical={2:12.7062047364,3:4.3026527299}
    if n>3: raise ValueError('This pilot supports at most three seeds; extend t quantiles before enlarging it')
    half=critical[n]*statistics.stdev(values)/math.sqrt(n) if n>1 else None
    mean=statistics.mean(values)
    return dict(replications=n,mean=mean,ci95_lower=mean-half if half is not None else None,
                ci95_upper=mean+half if half is not None else None)


def manifest(config):
    paths=list((ROOT/'src').rglob('*.py'))+[ROOT/'requirements.txt',ROOT/'configs/hamilton_junctions.nod.xml',ROOT/'data/raw/hsr_gtfs.zip']
    if config.get('optimization'): paths.append(ROOT/'requirements-optimization.txt')
    paths += [NETWORK/n for n in ('network.net.xml','transit.rou.xml','stops.add.xml','service.json')]
    dependencies=['eclipse-sumo','traci','sumolib','pandas','pyproj']+(['gurobipy'] if config.get('optimization') else [])
    return dict(config=config,files_sha256={str(p.relative_to(ROOT)):digest(p) for p in paths},
        versions={name:importlib.metadata.version(name) for name in dependencies},
        python=sys.version,design='Paired baseline/locker runs; independent seed is the replication unit')


def signature(design,demand,seed):
    return hashlib.sha256(json.dumps(dict(design=design,demand=demand,seed=seed),sort_keys=True).encode()).hexdigest()


def verify_complete(folder,sig):
    marker=folder/'complete.json'
    if not marker.exists(): return False
    data=json.loads(marker.read_text())
    if data['signature']!=sig: raise ValueError(f'{folder}: code/input signature changed; use a new experiment folder')
    return bool(data['files_sha256']) and all((folder/name).is_file() and digest(folder/name)==sha
            for name,sha in data['files_sha256'].items())


def assert_provenance(design):
    if manifest(design['config'])!=design:
        raise ValueError('Source, input or dependency provenance changed during experiment')


def archive_attempt(output,folder):
    timestamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    destination=output/'failed_attempts'/folder.relative_to(output/'runs')/timestamp
    destination.parent.mkdir(parents=True,exist_ok=True)
    folder.rename(destination)
    return destination


def worker(output,demand,seed):
    design=json.loads((output/'manifest.json').read_text())
    assert_provenance(design)
    folder=output/'runs'/demand/f'seed_{seed}'
    sig=signature(design,demand,seed)
    if verify_complete(folder,sig):
        print('Verified cached',folder,flush=True);return
    run_pair(folder,design['config'],demand,seed)
    assert_provenance(design)
    files={str(p.relative_to(folder)):digest(p) for p in folder.rglob('*') if p.is_file() and p.name not in ('complete.json','worker.log')}
    (folder/'complete.json').write_text(json.dumps(dict(signature=sig,files_sha256=files),indent=2)+'\n')


def summarize(output,design):
    rows=[];routes=[]
    for demand in design['config']['demand']:
        for seed in design['config']['seeds']:
            folder=output/'runs'/demand/f'seed_{seed}'
            if not verify_complete(folder,signature(design,demand,seed)):
                raise ValueError(f'{folder}: missing or modified outputs; aggregation refused')
            result=json.loads((folder/'summary.json').read_text());m=result['locker']
            row=dict(demand=demand,seed=seed,parcels=m['parcels'],bus_deliveries=m['parcels_delivered'],
                courier_deliveries=m['parcels_delivered_courier'],bus_delivery_percent=100*m['parcels_delivered']/m['parcels'],
                parcels_on_time=m['parcels_on_time'],mean_parcel_lateness_seconds=m['mean_parcel_lateness_seconds'],
                **result['comparison'])
            rows.append(row)
            for baseline,locker in zip(result['route_metrics']['baseline'],result['route_metrics']['locker']):
                assert baseline['route']==locker['route']
                routes.append(dict(demand=demand,seed=seed,**locker,
                    added_trip_seconds=locker['mean_trip_seconds']-baseline['mean_trip_seconds'],
                    added_departure_delay_seconds=locker['mean_departure_delay_seconds']-baseline['mean_departure_delay_seconds']))
    tables=output/'tables';tables.mkdir(exist_ok=True)
    write_csv(tables/'replications.csv',rows,list(rows[0]))
    write_csv(tables/'routes.csv',routes,list(routes[0]))
    aggregates=[]
    for demand in design['config']['demand']:
        for key in rows[0]:
            if key in ('demand','seed'):continue
            aggregates.append(dict(demand=demand,metric=key,**estimate([r[key] for r in rows if r['demand']==demand])))
    write_csv(tables/'summary.csv',aggregates,list(aggregates[0]))
    (output/'summary.json').write_text(json.dumps(dict(config=design['config'],paired_replications=len(rows),
        sumo_runs=2*len(rows),estimates=aggregates,route_rows=routes,quality='All runs passed completion/collision/teleport/capacity checks',
        limitations=['Three independent seeds per demand: exploratory precision',
            'Synthetic traffic and parcel demand; no field calibration',
            'Rule-based controller; manuscript optimization Models 1 and 2 not implemented',
            'Courier fallback is timed; other transit routes and pre-08:00 departures excluded']),indent=2)+'\n')
    return rows,aggregates


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=CONFIG)
    parser.add_argument('--output',type=Path,default=ROOT/'results/hamilton/experiment_05')
    parser.add_argument('--workers',type=int,default=1)
    parser.add_argument('--worker-demand');parser.add_argument('--worker-seed',type=int)
    parser.add_argument('--summarize-only',action='store_true')
    args=parser.parse_args();output=args.output.resolve();output.mkdir(parents=True,exist_ok=True)
    if args.worker_demand:
        worker(output,args.worker_demand,args.worker_seed);return
    if not 1<=args.workers<=4: parser.error('Use one to four separate SUMO processes')
    config=json.loads(args.config.read_text())
    if len(config['seeds'])!=len(set(config['seeds'])) or not 1<=len(config['seeds'])<=3:
        parser.error('Use one to three distinct independent seeds')
    # Upgrade shared inputs before recording their hashes or starting workers.
    from signal_plans import ensure_hamilton_signals
    ensure_hamilton_signals(NETWORK/'network.net.xml',NETWORK/'roads.osm.xml',
        ROOT/'configs/hamilton_junctions.nod.xml')
    design=manifest(config);path=output/'manifest.json'
    if path.exists() and json.loads(path.read_text())!=design:
        raise ValueError('Configuration/code/data changed; select a new experiment folder')
    path.write_text(json.dumps(design,indent=2)+'\n')
    jobs=[(d,s) for d in config['demand'] for s in config['seeds']]
    if not args.summarize_only:
        def launch(demand,seed):
            folder=output/'runs'/demand/f'seed_{seed}'
            if verify_complete(folder,signature(design,demand,seed)): return f'{demand}/{seed} cached'
            if folder.exists() and any(folder.iterdir()): archive_attempt(output,folder)
            folder.mkdir(parents=True,exist_ok=True)
            with (folder/'worker.log').open('w') as log:
                outcome=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--output',str(output),
                    '--worker-demand',demand,'--worker-seed',str(seed)],stdout=log,stderr=subprocess.STDOUT)
            if outcome.returncode: raise RuntimeError(f'{demand}/{seed}: failed; inspect {folder/"worker.log"}')
            return f'{demand}/{seed} complete'
        failures=[]
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures=[pool.submit(launch,*job) for job in jobs]
            for f in as_completed(futures):
                try: print(f.result(),flush=True)
                except Exception as exc: failures.append(str(exc));print(exc,flush=True)
        if failures:
            with (output/'failure_history.jsonl').open('a') as history:
                history.write(json.dumps(dict(time=datetime.now(timezone.utc).isoformat(),failures=failures))+'\n')
        (output/'failures.json').write_text(json.dumps(failures,indent=2)+'\n')
        if failures: raise RuntimeError('Some preregistered runs failed; no seeds were replaced. See failures.json')
    summarize(output,design)
    from render_hamilton import render
    render(output)
    print('Experiment complete:',output,flush=True)


if __name__=='__main__': main()
