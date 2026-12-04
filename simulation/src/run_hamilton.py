"""Run one paired full-route Hamilton scenario and audit every trip and parcel."""
import argparse
import csv
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace

from hamilton_gtfs import CONFIG, ROOT
from hamilton_demand import build_scenario
from dispatch import ParcelSettings
from run_multimodal import run, average
from run_demo import write_csv
from operations import BAY_BLOCK_SECONDS


# Colliding vehicles tolerated per full-day run. SUMO logs a lane-change overlap of a few
# centimetres as a collision; with collision.action=warn the vehicles keep driving. Two such events
# (four vehicles) in a day are reported in the metrics but do not fail the physical audit.
COLLISION_TOLERANCE=4
# Vehicles moved past an obstruction after 600 s of standstill, tolerated per full-day run. They
# break the mutual blocking of joined junctions that otherwise locks a street for the rest of the
# day; the count is reported with every result.
TELEPORT_TOLERANCE=20


def quality_issues(metrics,meta):
    issues=[]
    expected={'buses_completed':meta['scheduled_buses'],'private_vehicles_completed':meta['private_vehicles'],
              'walking_pedestrians_completed':meta['walking_pedestrians']}
    for key,value in expected.items():
        if metrics[key]!=value: issues.append(f'{key}: {metrics[key]} != {value}')
    for key in ('person_teleports','uncompleted_persons','unfinished_customers','parcel_backlog','unfinished_vehicles'):
        if metrics[key]: issues.append(f'{key}: {metrics[key]}')
    if metrics['collisions']>COLLISION_TOLERANCE: issues.append(f'collisions: {metrics["collisions"]} > {COLLISION_TOLERANCE}')
    if metrics['vehicle_teleports']>TELEPORT_TOLERANCE: issues.append(f'vehicle_teleports: {metrics["vehicle_teleports"]} > {TELEPORT_TOLERANCE}')
    if metrics.get('controller') in ('gurobi_cp_ap','shared_fcfs'):
        if metrics['parcels_resolved']!=metrics['parcels']: issues.append('Not all requests reached an explicit terminal state')
    elif metrics['parcels_completed']!=metrics['parcels']: issues.append('Not all parcels reached a delivered terminal state')
    return issues


def stop_issues(records,meta,bypasses=None):
    """`bypasses`: rows of bay_bypasses.csv; a 'bypassed' visit is valid only with its recorded block."""
    issues=[]
    blocked={(b['bus'],int(b['visit_index'])) for b in (bypasses or []) if float(b['waited_seconds'])>=BAY_BLOCK_SECONDS}
    for bid,bus in meta['buses'].items():
        actual=[r for r in records if r['bus']==bid]
        if [r['stop'] for r in actual]!=[s['id'] for s in bus['stops']]:
            issues.append(f'{bid}: missing, duplicated or out-of-order stop visits')
        if any(float(r['arrival'])<0 or float(r['departure'])<float(r['arrival']) for r in actual):
            issues.append(f'{bid}: unfinished stop visit')
        for index,r in enumerate(actual,1):
            state=r.get('stop_state','stopped')
            if state=='bypassed':
                if ((bid,index) not in blocked or float(r['arrival'])!=float(r['departure'])
                    or float(r.get('handling_seconds',0))!=0 or float(r.get('dwell_floor_seconds',0))!=0
                    or r.get('service_required',False) in (True,'True','true','1')):
                    issues.append(f'{bid}: bypassed stop without a recorded bay block at visit {index}')
            elif state not in ('stopped','skipped'):
                issues.append(f'{bid}: unknown stop state')
            if state=='skipped':
                scheduled=bus['stops'][index-1] if index<=len(bus['stops']) else {}
                if (meta.get('operations',{}).get('stop_policy','mandatory')!='on_demand'
                    or index in (1,len(bus['stops'])) or scheduled.get('timepoint') in (True,1,'1')
                    or float(r['arrival'])!=float(r['departure'])
                    or float(r.get('handling_seconds',0))!=0 or float(r.get('dwell_floor_seconds',0))!=0
                    or r.get('service_required',False) in (True,'True','true','1')):
                    issues.append(f'{bid}: invalid skipped stop at visit {index}')
    if any(r['bus'] not in meta['buses'] for r in records): issues.append('Unexpected bus in stop output')
    return issues


def route_metrics(folder,meta):
    with (folder/'bus_stops.csv').open() as f: stops=list(csv.DictReader(f))
    with (folder/'orders.csv').open() as f: orders=list(csv.DictReader(f))
    metrics=json.loads((folder/'metrics.json').read_text())
    rows=[]
    for line in meta['routes']:
        buses={bid for bid,b in meta['buses'].items() if b['line']==line}
        visits=[s for s in stops if s['bus'] in buses]
        assigned=[o for o in orders if o['bus'] in buses]
        rows.append(dict(route=line,scheduled_trips=len(buses),completed_trips=len(buses&set(metrics['trip_seconds'])),
            stop_visits=len(visits),mean_trip_seconds=average([t for bid,t in metrics['trip_seconds'].items() if bid in buses]),
            mean_departure_delay_seconds=average([float(s['departure_delay_seconds']) for s in visits]),
            bus_deliveries=sum(o['status']=='delivered' for o in assigned),
            courier_after_assignment=sum(o['status']=='delivered_courier' for o in assigned)))
    write_csv(folder/'route_metrics.csv',rows,list(rows[0]))
    return rows


def run_pair(output,config,demand,seed,gui=False,delay=20,capture_eta=False):
    output=Path(output).resolve();output.mkdir(parents=True,exist_ok=True)
    meta=build_scenario(output/'inputs',demand,seed,config)
    overrides={}
    if config.get('optimization'):
        from optimization.inputs import settings_from_config
        optimization=settings_from_config(config['optimization'])
        meta['optimization']=config['optimization']
        overrides=dict(max_bus_lateness=1e12,reserved_cells=0,max_extra_dwell=optimization.dwell_budget_seconds)
    meta['parcel_settings']=asdict(ParcelSettings(policy=config['policy'],
        dynamic_orders_per_hour=config['instant_orders_per_hour'],**overrides).validate())
    (output/'inputs/scenario.json').write_text(json.dumps(meta,indent=2)+'\n')
    args=SimpleNamespace(output=output,gui=gui,delay=delay,seed=seed,capacity=config['capacity'],
        load_seconds=config['load_seconds'],collect_seconds=config['collect_seconds'],capture_eta=capture_eta,
        eta_interval=15,eta_horizon=3)
    result=dict(seed=seed,demand=demand,config=config,route_trip_counts=meta['route_trip_counts'],
                assumptions=meta['assumptions'],route_metrics={},quality={})
    for mode in ('baseline','locker'):
        print(f'{demand}/{seed}/{mode}: {meta["scheduled_buses"]} full trips',flush=True)
        metrics=run(args,meta,mode)
        result[mode]=metrics
        issues=quality_issues(metrics,meta)
        with (output/mode/'bus_stops.csv').open() as f: stops=list(csv.DictReader(f))
        issues.extend(stop_issues(stops,meta))
        with (output/mode/'parcel_events.csv').open() as f:
            if any(not 0<=int(row['occupied'])<=config['capacity'] for row in csv.DictReader(f)):
                issues.append('Locker occupancy outside capacity bounds')
        result['quality'][mode]=dict(passed=not issues,issues=issues,stop_visits=len(stops))
        result['route_metrics'][mode]=route_metrics(output/mode,meta)
        (output/'summary.json').write_text(json.dumps(result,indent=2)+'\n')
        if issues: raise RuntimeError(f'{mode} failed quality checks: {issues}')
    a,b=result['baseline'],result['locker']
    result['comparison']=dict(mean_added_bus_trip_seconds=average([b['trip_seconds'][bid]-a['trip_seconds'][bid] for bid in a['trip_seconds']]),
        mean_added_stop_departure_seconds=average([b['stop_departures'][sid]-a['stop_departures'][sid] for sid in a['stop_departures']]),
        added_passenger_wait_seconds=b['mean_passenger_wait_seconds']-a['mean_passenger_wait_seconds'],
        added_car_time_loss_seconds=b['mean_car_time_loss_seconds']-a['mean_car_time_loss_seconds'])
    (output/'summary.json').write_text(json.dumps(result,indent=2)+'\n')
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=CONFIG)
    parser.add_argument('--demand',choices=['low','medium','high'],default='medium')
    parser.add_argument('--seed',type=int,default=42)
    parser.add_argument('--output',type=Path,default=ROOT/'results/hamilton/single_run')
    parser.add_argument('--gui',action='store_true');parser.add_argument('--delay',type=int,default=20)
    parser.add_argument('--capture-eta',action='store_true')
    parser.add_argument('--optimization-config',type=Path,help='Enable manuscript CP/AP using a Gurobi configuration JSON')
    args=parser.parse_args()
    config=json.loads(args.config.read_text())
    if args.optimization_config: config['optimization']=json.loads(args.optimization_config.read_text())
    result=run_pair(args.output,config,args.demand,args.seed,args.gui,args.delay,args.capture_eta)
    print(json.dumps(result['comparison'],indent=2))
    print('Results:',args.output.resolve())


if __name__=='__main__': main()
