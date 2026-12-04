"""Paired traffic-volume study with early customers and bounded bus waiting."""
import argparse
from collections import defaultdict
import csv
from itertools import product
import json
import math
from pathlib import Path
import random
import statistics
import subprocess
import sys

from hamilton_gtfs import ROOT
from run_weekly import digest, publish_json, source_hashes


def expand_matrix(config, pilot=False):
    names=['traffic_multipliers','arrival_leads_seconds','stop_wait_caps_seconds',
           'trip_wait_budgets_seconds','seeds']
    floors=[0,120,10,60,0]
    axes=[]
    for name,floor in zip(names,floors):
        values=config.get(name)
        if not isinstance(values,list) or not values:raise ValueError(f'{name} must be a nonempty list')
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v)
               or v<floor or (name=='traffic_multipliers' and v==0) for v in values):
            raise ValueError(f'Invalid {name}; minimum is {floor}')
        if name=='seeds' and any(type(v) is not int or v>=2**31 for v in values):
            raise ValueError('Seeds must be integers in [0, 2**31)')
        if name in ('stop_wait_caps_seconds','trip_wait_budgets_seconds') and any(not float(v).is_integer() for v in values):
            raise ValueError('Waiting limits must be whole seconds for the one-second SUMO timestep')
        if len(set(values))!=len(values):raise ValueError(f'Duplicate {name}')
        axes.append(sorted(values))
    if pilot:axes=[axes[0]]+[v[:1] for v in axes[1:]]
    variants=[]
    # Complete all traffic levels for the minimum-policy pilot before expanding
    # timing limits; paired outcomes remain registered in the same full grid.
    for lead,stop,trip,seed,volume in product(*axes[1:],axes[0]):
        identifier=f'v{volume:g}_early{lead:g}_stop{stop:g}_trip{trip:g}_seed{seed}'
        variants.append(dict(id=identifier,traffic_volume_multiplier=volume,
            customer_min_arrival_lead_seconds=lead,stop_customer_wait_seconds=stop,
            trip_customer_wait_budget_seconds=trip,replication_seed=seed))
    if len({v['id'] for v in variants})!=len(variants):
        raise ValueError('Grid values are too close to distinguish in variant IDs')
    return variants


def pair_metrics(record):
    if record is None:return dict(status='pending')
    if not record['comparison']['comparable']:
        return dict(status='failed',issues='; '.join(record['comparison'].get('issues',[])))
    a,b=record['baseline'],record['locker']
    ca=a['environmental']['traffic']['groups']['background']
    cb=b['environmental']['traffic']['groups']['background']
    if ca['vehicles']!=cb['vehicles']:return dict(status='failed',issues='Different background populations')
    result=dict(status='passed',background_vehicles=ca['vehicles'])
    for field,label in [('duration_seconds','duration'),('time_loss_seconds','time_loss'),
                         ('waiting_seconds','waiting'),('departure_delay_seconds','departure_delay')]:
        result[f'added_car_{label}_seconds']=(cb[field]-ca[field])/ca['vehicles'] if ca['vehicles'] else None
        result[f'baseline_car_{label}_seconds']=ca[field]/ca['vehicles'] if ca['vehicles'] else None
    for field,label in [('mean_bus_trip_seconds','bus_trip_seconds'),('mean_bus_lateness_seconds','bus_lateness_seconds'),
                         ('mean_passenger_wait_seconds','passenger_wait_seconds'),
                         ('passengers_missed_bus','passenger_misses'),('passengers_denied_capacity','passenger_denials')]:
        result['added_'+label]=b[field]-a[field]
    env=b['environmental'];n=env['requested']
    result.update(requested=n,delivered=env['bus_delivered'],
        pickup_success_rate=env['bus_delivered']/n if n else None,
        bus_customer_wait_seconds=b.get('total_customer_wait_hold_seconds',0),
        successful_customer_queue_seconds=b['mean_customer_queue_seconds'])
    return result


def customer_metrics(folder):
    """Include unsuccessful attendees; distinguish predicted and realized lead."""
    with (folder/'customers.csv').open() as f:customers=list(csv.DictReader(f))
    with (folder/'bus_stops.csv').open() as f:
        stops={(r['bus'],r['visit_index']):r for r in csv.DictReader(f)}
    waits=[];leads=[];early=0
    for c in customers:
        if c['arrived']:
            if c['released']:waits.append(max(0,float(c['released'])-float(c['arrived'])))
            stop=stops.get((c['bus'],c['visit_index']))
            if stop:
                lead=float(stop['arrival'])-float(c['arrived']);leads.append(lead)
                early+=lead>=120
    return dict(customer_assignments=len(customers),
        infeasible_arrival_targets=sum(c.get('arrival_target_feasible')=='False' for c in customers),
        observed_customer_leads=len(leads),customers_actually_two_minutes_early=early,
        actual_two_minute_early_rate=early/len(leads) if leads else None,
        mean_actual_customer_lead_seconds=statistics.mean(leads) if leads else None,
        mean_all_attendee_wait_seconds=statistics.mean(waits) if waits else None)


def bootstrap_interval(values):
    if len(values)<3:return None
    rng=random.Random(18011);n=len(values)
    means=sorted(statistics.mean(rng.choices(values,k=n)) for _ in range(2000))
    return [means[49],means[1949]]


def summarize(output,manifest):
    from run_environmental import completed
    from environmental.study import compare
    rows=[]
    for variant in manifest['variants']:
        folder=output/variant['id']
        for date,level in product(manifest['dates'],manifest['levels']):
            case=f'{level}/{date}';record=None
            if all(completed(folder/'cases'/case,m) for m in ('baseline','locker')):
                audits={m:json.loads((folder/'cases'/case/f'{m}_complete.json').read_text())
                        for m in ('baseline','locker')}
                if not all(a['passed'] for a in audits.values()):
                    record=dict(comparison=dict(comparable=False,issues=[
                        f'{m}: {issue}' for m,a in audits.items() for issue in a['issues']]))
                else:
                    results={m:json.loads((folder/'cases'/case/m/'metrics.json').read_text())
                             for m in ('baseline','locker')}
                    record=dict(**results,comparison=compare(results['baseline'],results['locker']))
            row=dict(**variant,case=case,**pair_metrics(record))
            if row['status']=='passed':row.update(customer_metrics(folder/'cases'/case/'locker'))
            rows.append(row)
    groups=defaultdict(list)
    dimensions=['traffic_volume_multiplier','customer_min_arrival_lead_seconds',
                'stop_customer_wait_seconds','trip_customer_wait_budget_seconds','case']
    for row in rows:groups[tuple(row[k] for k in dimensions)].append(row)
    aggregated=[]
    for key,replicates in groups.items():
        valid=[r for r in replicates if r['status']=='passed']
        item=dict(zip(dimensions,key));item.update(expected=len(replicates),audited=len(valid))
        complete=len(valid)==len(replicates)
        item['status']='complete' if complete else 'incomplete'
        for metric in ['added_car_time_loss_seconds','added_car_duration_seconds','added_car_waiting_seconds',
                       'added_car_departure_delay_seconds','added_bus_trip_seconds','added_bus_lateness_seconds',
                       'added_passenger_wait_seconds','pickup_success_rate']:
            values=[r[metric] for r in valid if r[metric] is not None]
            item[metric]=statistics.mean(values) if values and complete else None
            item[metric+'_ci95']=bootstrap_interval(values) if complete else None
        interval=item['added_car_time_loss_seconds_ci95']
        item['traffic_evidence']=('incomplete' if not complete else 'pilot_only' if interval is None else
            'additional_time_loss' if interval[0]>0 else 'reduced_time_loss' if interval[1]<0 else 'inconclusive')
        aggregated.append(item)
    publish_json(output/'traffic_summary.json',dict(rows=rows,groups=aggregated,
        sign='locker minus ordinary bus; positive delay is additional burden',
        uncertainty='95% percentile bootstrap over paired seeds, conditional on archived date/demand; >=3 seeds required. Inconclusive does not mean congestion-neutral.'))
    for name,records in [('traffic_pairs.csv',rows),('traffic_groups.csv',aggregated)]:
        fields=list(dict.fromkeys(k for r in records for k in r))
        with (output/name).open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(records)
    passed=sum(r['status']=='passed' for r in rows)
    lines=['# Traffic volume and bus-locker burden','',f'{passed}/{len(rows)} pairs audited successfully. ',
        'Positive differences mean extra burden from lockers relative to ordinary buses at the same traffic volume.',
        'Parcel demand, passenger demand and bus schedules are held fixed within each archived date.','',
        '| Variant | Case | Audit | Added car time loss s/car | Added bus trip s | Pickup success |',
        '|---|---|---|---:|---:|---:|']
    def show(x):return 'undefined' if x is None else f'{x:.3f}'
    for r in rows:
        values=[show(r.get(k)) if r['status']=='passed' else 'withheld'
                for k in ('added_car_time_loss_seconds','added_bus_trip_seconds','pickup_success_rate')]
        lines.append(f'| {r["id"]} | {r["case"]} | {r["status"]} | '+ ' | '.join(values)+' |')
    lines+=['','Results: [paired CSV](traffic_pairs.csv), [seed summaries](traffic_groups.csv), '
        '[full JSON](traffic_summary.json), [design and hashes](matrix_manifest.json).','',
        'Car time loss, stopped waiting, departure delay and total duration are separate outputs. '
        'Bus positive lateness, trip time and passenger effects are separate from car congestion. '
        'Waiting caps limit extra absent-customer holding, not handling or all route delay. '
        'Actual two-minute-early compliance and notification infeasibility are reported; the alert uses no future arrival information.','',
        'Three or more seeds enable an exploratory paired-seed bootstrap, conditional on frozen demand. '
        'No interval is published for incomplete groups. An interval crossing zero is inconclusive, not proof of no burden. '
        'At very high volumes, unfinished/failed simulations remain visible and cannot support a neutrality claim. '
        'Traffic multipliers are synthetic stress scenarios, not calibrated Hamilton traffic counts.','']
    (output/'README.md').write_text('\n'.join(lines))
    return rows


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'configs/traffic_volume_study.json')
    parser.add_argument('--source',type=Path,default=ROOT/'data/processed/survey_week_inputs')
    parser.add_argument('--output',type=Path)
    parser.add_argument('--workers',type=int,default=2)
    parser.add_argument('--pilot',action='store_true',help='All traffic levels; smallest early/wait limits and first seed')
    parser.add_argument('--plan-only',action='store_true',help='Print the matrix without preparing or running SUMO')
    parser.add_argument('--prepare-only',action='store_true')
    parser.add_argument('--summarize-only',action='store_true')
    args=parser.parse_args()
    if not 1<=args.workers<=6:parser.error('Use 1–6 workers')
    config=json.loads(args.config.read_text());variants=expand_matrix(config,args.pilot)
    dates=config['dates'];levels=config['parcel_levels']
    if not dates or not levels:parser.error('dates and parcel_levels must be nonempty')
    pairs=len(variants)*len(dates)*len(levels)
    if args.plan_only:
        print(json.dumps(dict(variants=len(variants),paired_cases=pairs,sumo_runs=2*pairs,
            dates=dates,parcel_levels=levels,grid=variants),indent=2));return
    if args.output is None:parser.error('--output is required except with --plan-only')
    output=args.output.resolve();output.mkdir(parents=True,exist_ok=True)
    base=ROOT/config['base_config'];settings=json.loads(base.read_text())
    if settings.get('scope')!='bus_only':parser.error('Traffic study requires an ordinary-bus baseline')
    signature=dict(config=config,base_config_sha256=digest(base),source=str(args.source.resolve()),
        source_manifest_sha256=digest(args.source/'manifest.json'),source_sha256=source_hashes(),
        variants=variants,dates=dates,levels=levels)
    marker=output/'matrix_manifest.json'
    if marker.exists():
        if json.loads(marker.read_text())!=signature:raise ValueError('Changed matrix/source/inputs: use a new output directory')
    else:publish_json(marker,signature)
    if args.summarize_only:summarize(output,signature);return
    configs=output/'configs';configs.mkdir(exist_ok=True)
    failures=[]
    print(f'{pairs} matched pairs / {2*pairs} SUMO runs; report: {output / "README.md"}',flush=True)
    summarize(output,signature)
    for variant in variants:
        overrides={k:v for k,v in variant.items() if k!='id'}
        current=dict(settings,**config.get('policy_settings',{}),**overrides)
        current.update(recipient_arrival_buffer_seconds=0,customer_checkin_mode='automatic',customer_wait_policy='bounded')
        config_path=configs/(variant['id']+'.json');publish_json(config_path,current)
        command=[sys.executable,str(ROOT/'src/run_environmental.py'),'--config',str(config_path),
            '--source',str(args.source.resolve()),'--output',str(output/variant['id']),
            '--workers',str(args.workers),'--dates',*dates,'--levels',*levels]
        if args.prepare_only:command.append('--prepare-only')
        print(f'Preparing {variant["id"]}' if args.prepare_only else f'Running {variant["id"]}',flush=True)
        result=subprocess.run(command)
        if result.returncode:failures.append(variant['id'])
        summarize(output,signature)
    publish_json(output/'matrix_failures.json',failures)
    if failures:raise SystemExit('Some variants failed; see matrix_failures.json and per-variant logs')


if __name__=='__main__':main()
