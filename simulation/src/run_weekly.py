"""Seven dated full-service SUMO days at three parcel-demand intensities.

Days are independent service-day runs with calendar-specific GTFS blocks.
All intensity levels use identical background traffic and seeds for each date.
Weekly totals are withheld unless every registered day passes its audit.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor,as_completed
import csv
from dataclasses import asdict
from datetime import datetime,timezone
import hashlib
import importlib.metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

from dispatch import ParcelSettings
from hamilton_demand import build_scenario
from hamilton_gtfs import ROOT,load_routes_config,network_directory
from run_demo import write_csv
from run_hamilton import quality_issues,stop_issues
from run_multimodal import run
from weekly_inputs import prepare_week


def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for part in iter(lambda:stream.read(1024*1024),b''): h.update(part)
    return h.hexdigest()


def source_hashes():
    files=sorted((ROOT/'src').rglob('*.py'))+[ROOT/'requirements.txt',ROOT/'requirements-optimization.txt']
    return {str(p.relative_to(ROOT)):digest(p) for p in files}


def publish_json(path,data):
    path=Path(path);temporary=path.with_name(path.name+'.tmp')
    temporary.write_text(json.dumps(data,indent=2)+'\n')
    temporary.replace(path)


def aggregate_level(rows,days):
    complete=len(rows)==days and all(r['passed'] for r in rows)
    fields={'bus_delivered':'bus_delivered','courier_delivered':'courier_delivered','requested':'requested',
        'on_time':'on_time','unavailable':'unavailable','cancelled':'cancelled','held':'held','unresolved':'unresolved',
        'scheduled_requested':'scheduled_requested','instant_requested':'instant_requested',
        'scheduled_bus':'scheduled_bus','instant_bus':'instant_bus'}
    result=dict(complete=complete,days_recorded=len(rows),days_passed=sum(r['passed'] for r in rows))
    result.update({'weekly_'+key:sum(r[value] for r in rows) if complete else None for key,value in fields.items()})
    result['weekly_total_delivered']=result['weekly_bus_delivered']+result['weekly_courier_delivered'] if complete else None
    return result


def window_hours(begin,end,profiles,kind):
    """Profile-weighted hours of [begin, end): the full-day hourly rate times this gives the window's volume."""
    total,t=0.0,begin
    while t<end:
        step=min(end,(int(t//3600)+1)*3600)-t
        total+=float(profiles[kind][str(int(t//3600)%24)])*step/3600;t+=step
    return total


def prepare(output,config,optimization):
    # Optional `routes_config` in the week config selects the route set and its network folder.
    NETWORK=network_directory(load_routes_config(config.get('routes_config')))
    from signal_plans import ensure_hamilton_signals
    ensure_hamilton_signals(NETWORK/'network.net.xml',NETWORK/'roads.osm.xml',ROOT/'configs/hamilton_junctions.nod.xml')
    fingerprint=dict(config=config,optimization=optimization,source_sha256=source_hashes(),
        network_sha256=digest(NETWORK/'network.net.xml'),gtfs_sha256=digest(ROOT/'data/raw/hsr_gtfs.zip'))
    profile_path=None
    if 'survey_demand' in config:
        profile_path=ROOT/config['survey_demand']['profile']
        fingerprint['survey_profile_sha256']=digest(profile_path)
    if config.get('terminal_delay_profile'):
        fingerprint['terminal_delay_profile_sha256']=digest(ROOT/config['terminal_delay_profile'])
    if config.get('hourly_profiles'):
        fingerprint['hourly_profiles_sha256']=digest(ROOT/config['hourly_profiles'])
    if config.get('routes_config'):
        fingerprint['routes_config_sha256']=digest(ROOT/config['routes_config'])
    demand=config.get('survey_demand',{})
    if 'geography' in demand:
        # Multi-window booking design: frozen recipient geography and planning arrival moments.
        fingerprint['geography_sha256']=digest(ROOT/demand['geography'])
        fingerprint['planning_moments_sha256']=digest(ROOT/demand['planning_moments'])
        from optimization.planning import check_moments_profile,check_moments_volume,traffic_volume
        moments_data=json.loads((ROOT/demand['planning_moments']).read_text())
        check_moments_profile(moments_data,
            json.loads((ROOT/config['hourly_profiles']).read_text()) if config.get('hourly_profiles') else None,
            demand.get('provisional_moments_profile_mismatch',False))
        # v2 moments record the background volume of their sources; refuse another volume unless declared.
        check_moments_volume(moments_data,traffic_volume(config),demand.get('provisional_moments_volume_mismatch',False))
    marker=output/'preparation.json'
    if marker.exists():
        if json.loads(marker.read_text())!=fingerprint:
            raise ValueError('Preparation inputs/source changed; choose a new output directory')
    elif (output/'daily_inputs').exists():
        raise ValueError('Unverified partial daily inputs; choose a new output directory')
    else: marker.write_text(json.dumps(fingerprint,indent=2)+'\n')
    if profile_path:
        (output/'calibration').mkdir(exist_ok=True)
        shutil.copy2(profile_path,output/'calibration/profiles.json')
    if config.get('terminal_delay_profile'):
        (output/'calibration').mkdir(exist_ok=True)
        shutil.copy2(ROOT/config['terminal_delay_profile'],output/'calibration/terminal_delay_profile.json')
    if 'geography' in demand:
        (output/'calibration').mkdir(exist_ok=True)
        shutil.copy2(ROOT/demand['geography'],output/'calibration/recipient_geography_blocks.csv')
        shutil.copy2(ROOT/demand['planning_moments'],output/'calibration/planning_arrival_moments.json')
    networks=output/'networks'
    calendar=prepare_week(networks,config['start_date'],config['days'],config.get('routes_config'),
                          **({'service_window':config['service_window']} if 'service_window' in config else {}))
    for index,day in enumerate(calendar):
        date=day['date'];folder=output/'daily_inputs'/date
        if (folder/'scenario.json').exists(): continue
        scenario=json.loads((networks/date/'service.json').read_text())['config']
        hours=(scenario['end']-scenario['begin'])/3600
        cars,walkers=round(hours*config['cars_per_hour']),round(hours*config['walkers_per_hour'])
        if config.get('window_consistent_volume'):
            # A short service window keeps the hourly density the full day would have in it.
            profiles=json.loads((ROOT/config['hourly_profiles']).read_text())
            cars=round(config['cars_per_hour']*window_hours(scenario['begin'],scenario['end'],profiles,'cars'))
            walkers=round(config['walkers_per_hour']*window_hours(scenario['begin'],scenario['end'],profiles,'passengers'))
        scenario.update(network_directory=str(networks/date),optimization=optimization,
            empty_stop_dwell_seconds=config.get('empty_stop_dwell_seconds',10),
            customer_checkin_mode=config.get('customer_checkin_mode','legacy'),
            recipient_arrival_buffer_seconds=config.get('recipient_arrival_buffer_seconds',0),
            clearance_seconds=config.get('clearance_seconds',21600),
            demand={'fixed':dict(cars=cars,walkers=walkers,
                                passengers_per_bus=config['passengers_per_trip'])})
        if config.get('terminal_delay_profile'):
            scenario['terminal_delay_profile']=config['terminal_delay_profile']
        if config.get('hourly_profiles'):
            # Time-of-day weights for background cars and transit passengers (TTS-derived).
            scenario['hourly_profiles']=json.loads((ROOT/config['hourly_profiles']).read_text())
        print(f'Preparing {date}: {day["trips"]} trips, {hours:.2f} operating hours',flush=True)
        meta=build_scenario(folder,'fixed',config['first_seed']+index,scenario)
        meta['assumptions']['scope']='Full selected-route GTFS service day; independent daily initialization, no overnight parcel carryover'
        (folder/'scenario.json').write_text(json.dumps(meta,indent=2)+'\n')
    if profile_path:
        from survey_demand import write_demand_inputs
        write_demand_inputs(output/'parcel_inputs',output/'daily_inputs',config,
            json.loads((output/'calibration/profiles.json').read_text()),optimization)
    files={str(p.relative_to(output)):digest(p) for base in
           (output/'daily_inputs',networks,output/'calibration',output/'parcel_inputs')
           for p in base.rglob('*') if p.is_file() and p.name!='network.net.xml'}
    return dict(config=config,optimization=optimization,calendar=calendar,source_sha256=source_hashes(),
        inputs_sha256=files,network_sha256=digest(NETWORK/'network.net.xml'),
        versions={p:importlib.metadata.version(p) for p in ('gurobipy','eclipse-sumo','traci','sumolib')},
        python=sys.version,created_at=datetime.now(timezone.utc).isoformat(),
        design='One full service-day run per date/intensity; calendar days are not independent replications of one stationary scenario')


def verify_sources(manifest):
    if source_hashes()!=manifest['source_sha256']: raise ValueError('Source changed; use a new experiment directory')


def verify_inputs(output,manifest):
    for name,value in manifest['inputs_sha256'].items():
        if digest(output/name)!=value: raise ValueError(f'Input changed: {name}')
    for day in manifest['calendar']:
        if digest(output/'networks'/day['date']/'network.net.xml')!=manifest['network_sha256']:
            raise ValueError('Network changed')


def verified(folder,manifest):
    marker=folder/'complete.json'
    if not marker.exists(): return False
    data=json.loads(marker.read_text())
    if data['source_sha256']!=manifest['source_sha256']: raise ValueError('Cached source mismatch')
    return bool(data['files_sha256']) and all((folder/name).is_file() and digest(folder/name)==value
        for name,value in data['files_sha256'].items())


def parcel_metadata(output,manifest,level,date):
    """Use frozen survey orders when configured, otherwise retain the legacy grid."""
    config=manifest['config'];intensity=config['levels'][level]
    if 'survey_demand' in config:
        path=output/'parcel_inputs'/level/date/'scenario.json'
        relative=str(path.relative_to(output))
        if digest(path)!=manifest['inputs_sha256'].get(relative):
            raise ValueError(f'Frozen survey demand changed: {relative}')
        return json.loads(path.read_text())
    meta=json.loads((output/'daily_inputs'/date/'scenario.json').read_text())
    meta.update(scheduled_parcels_per_trip=intensity['scheduled_parcels_per_trip'],
        scheduled_no_show_probability=config['scheduled_no_show_probability'],optimization=manifest['optimization'])
    meta['parcel_settings']=asdict(ParcelSettings(policy='balanced',dynamic_orders_per_hour=intensity['instant_orders_per_hour'],
        max_bus_lateness=1e12,reserved_cells=0,max_extra_dwell=manifest['optimization']['dwell_budget_seconds']).validate())
    meta['assumptions']['parcels']=f'{intensity["scheduled_parcels_per_trip"]} scheduled per trip, {intensity["instant_orders_per_hour"]} instant/hour, independent synthetic forecast'
    return meta


def worker(output,level,date):
    manifest=json.loads((output/'manifest.json').read_text());verify_sources(manifest)
    folder=output/'runs'/level/date
    if verified(folder,manifest): return
    config=manifest['config'];intensity=config['levels'][level]
    source=output/'daily_inputs'/date;inputs=folder/'inputs';inputs.mkdir(parents=True,exist_ok=True)
    for path in source.iterdir():
        if path.is_file(): shutil.copy2(path,inputs/path.name)
    meta=parcel_metadata(output,manifest,level,date)
    (inputs/'scenario.json').write_text(json.dumps(meta,indent=2)+'\n')
    args=SimpleNamespace(output=folder,gui=False,delay=0,seed=meta['seed'],capacity=4,load_seconds=8,collect_seconds=12,capture_eta=False)
    print(f'Starting {date}/{level}: {meta["scheduled_buses"]} full trips',flush=True)
    metrics=run(args,meta,'locker')
    issues=quality_issues(metrics,meta)
    with (folder/'locker/bus_stops.csv').open() as f: stops=list(csv.DictReader(f))
    issues+=stop_issues(stops,meta)
    with (folder/'locker/parcel_events.csv').open() as f:
        if any(not 0<=int(e['occupied'])<=args.capacity for e in csv.DictReader(f)):
            issues.append('Physical locker capacity violated')
    from optimization.audit import admission_issues
    issues+=admission_issues(folder/'locker/optimization')
    with (folder/'locker/orders.csv').open() as f: orders=list(csv.DictReader(f))
    row=dict(date=date,level=level,seed=meta['seed'],multiplier=intensity['multiplier'],passed=not issues,
        scheduled_trips=meta['scheduled_buses'],completed_trips=metrics['buses_completed'],stop_visits=len(stops),
        requested=len(orders),scheduled_requested=sum(o['service']=='scheduled' for o in orders),
        instant_requested=sum(o['service']=='instant' for o in orders),bus_delivered=metrics['parcels_delivered'],
        scheduled_bus=sum(o['service']=='scheduled' and o['status']=='delivered' for o in orders),
        instant_bus=sum(o['service']=='instant' and o['status']=='delivered' for o in orders),
        courier_delivered=metrics['parcels_delivered_courier'],on_time=metrics['parcels_on_time'],
        unavailable=metrics['parcels_unavailable'],cancelled=metrics['parcels_cancelled'],held=metrics['parcels_held_at_centre'],
        unresolved=len(orders)-metrics['parcels_resolved'],mean_lateness_seconds=metrics['mean_parcel_lateness_seconds'],
        mean_bus_trip_seconds=metrics['mean_bus_trip_seconds'],issues='; '.join(issues))
    publish_json(folder/'daily_summary.json',row)
    verify_sources(manifest)
    if issues: raise RuntimeError(f'Quality audit failed: {issues}')
    files={str(p.relative_to(folder)):digest(p) for p in folder.rglob('*') if p.is_file() and p.name not in ('complete.json','worker.log')}
    publish_json(folder/'complete.json',dict(source_sha256=manifest['source_sha256'],files_sha256=files))
    print(f'Completed {date}/{level}: {row["bus_delivered"]} bus, {row["courier_delivered"]} courier deliveries',flush=True)


def summarize(output,manifest):
    rows=[]
    for level in manifest['config']['levels']:
        for day in manifest['calendar']:
            folder=output/'runs'/level/day['date'];path=folder/'daily_summary.json'
            if not path.exists(): continue
            row=json.loads(path.read_text())
            if row['passed'] and not verified(folder,manifest):
                row.update(passed=False,issues='Completion hashes missing or changed')
            rows.append(row)
    output.joinpath('tables').mkdir(exist_ok=True)
    if rows: write_csv(output/'tables/daily_results.csv',rows,list(rows[0]))
    totals=[dict(level=level,multiplier=options['multiplier'],**aggregate_level([r for r in rows if r['level']==level],manifest['config']['days']))
        for level,options in manifest['config']['levels'].items()]
    write_csv(output/'tables/weekly_totals.csv',totals,list(totals[0]))
    (output/'summary.json').write_text(json.dumps(dict(daily=rows,weekly=totals),indent=2)+'\n')
    from render_weekly import render
    render(output,manifest,rows,totals)
    return totals


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'configs/hamilton_week.json')
    parser.add_argument('--optimization-config',type=Path,default=ROOT/'configs/gurobi_week.json')
    parser.add_argument('--output',type=Path,default=ROOT/'results/hamilton/week_01')
    parser.add_argument('--workers',type=int,default=2)
    parser.add_argument('--worker-level');parser.add_argument('--worker-date')
    parser.add_argument('--prepare-only',action='store_true');parser.add_argument('--summarize-only',action='store_true')
    args=parser.parse_args();output=args.output.resolve();output.mkdir(parents=True,exist_ok=True)
    if args.worker_level: worker(output,args.worker_level,args.worker_date);return
    if not 1<=args.workers<=6: parser.error('Use 1–6 workers; each full-day SUMO process needs about 1 GB plus optimizer memory')
    config=json.loads(args.config.read_text());optimization=json.loads(args.optimization_config.read_text())
    path=output/'manifest.json'
    if path.exists():
        manifest=json.loads(path.read_text())
        if manifest['config']!=config or manifest['optimization']!=optimization: raise ValueError('Configuration changed; choose a new output directory')
        verify_sources(manifest);verify_inputs(output,manifest)
    else:
        manifest=prepare(output,config,optimization);path.write_text(json.dumps(manifest,indent=2)+'\n')
    if args.prepare_only: return
    failures=[]
    if not args.summarize_only:
        def launch(level,date):
            folder=output/'runs'/level/date
            if verified(folder,manifest): return f'{date}/{level}: verified cached result'
            if folder.exists() and any(folder.iterdir()):
                destination=output/'failed_attempts'/level/date/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
                destination.parent.mkdir(parents=True,exist_ok=True);folder.rename(destination)
            folder.mkdir(parents=True,exist_ok=True)
            with (folder/'worker.log').open('w') as log:
                process=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--output',str(output),
                    '--worker-level',level,'--worker-date',date],stdout=log,stderr=subprocess.STDOUT)
            if process.returncode: raise RuntimeError(f'{date}/{level}: failed (see worker.log)')
            return f'{date}/{level}: completed'
        # Start with the smaller weekend days, preserving all preregistered dates.
        jobs=[(level,d['date']) for d in sorted(manifest['calendar'],key=lambda d:d['trips']) for level in config['levels']]
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures=[pool.submit(launch,*job) for job in jobs]
            for future in as_completed(futures):
                try: print(future.result(),flush=True)
                except Exception as exc: failures.append(str(exc));print(exc,flush=True)
                summarize(output,manifest)
    (output/'failures.json').write_text(json.dumps(failures,indent=2)+'\n')
    totals=summarize(output,manifest)
    if not all(t['complete'] for t in totals): raise RuntimeError('Incomplete or failed service days; full-week totals withheld')
    print('Seven-day experiment complete:',output,flush=True)


if __name__=='__main__': main()
