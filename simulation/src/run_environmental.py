"""Paired bus-locker impacts; ordinary buses by default, couriers only if explicit."""
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import csv
from datetime import datetime,timezone
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

from environmental.study import prepare_vehicle_types,compare
from hamilton_gtfs import ROOT, GTFS, terminal_layovers, read_tables, load_routes_config, network_directory
from run_hamilton import quality_issues,stop_issues
from run_multimodal import run
from run_weekly import digest,source_hashes,publish_json
from scenario import save_xml
from operations import OperationSettings, waiting_issues


def locker_capacity(settings):
    capacity=settings.get('locker_capacity',4)
    if type(capacity) is not int or capacity<=0:
        raise ValueError('locker_capacity must be a positive integer')
    return capacity


def eta_capture_settings(settings):
    """Validated forecast-snapshot settings of a study, or None when capture is off."""
    capture=settings.get('eta_capture')
    if capture is None or capture is False: return None
    if not isinstance(capture,dict) or set(capture)-{'interval_seconds','horizon_minutes'}:
        raise ValueError('eta_capture takes interval_seconds and horizon_minutes')
    interval=capture.get('interval_seconds',60);horizon=capture.get('horizon_minutes',35)
    if type(interval) is not int or interval<1: raise ValueError('eta_capture.interval_seconds must be a positive integer')
    if isinstance(horizon,bool) or not isinstance(horizon,(int,float)) or not math.isfinite(horizon) or horizon<=0:
        raise ValueError('eta_capture.horizon_minutes must be a positive number')
    return dict(interval_seconds=interval,horizon_seconds=int(round(horizon*60)))


def replication_seed(settings,date,calendar):
    """Study seed for a date: one seed for both arms; offset by calendar index when requested.

    Without the offset every date shares one seed, and the calibrated per-trip draws (speed factors,
    dispatch delays) coincide on dates with the same timetable; with it the seeds follow the input
    convention of one seed per date (first seed plus calendar index).
    """
    seed=settings['replication_seed']
    if settings.get('replication_seed_offset_by_date'):
        seed+=[d['date'] for d in calendar].index(date)
    return settings.get('replication_seed_by_date',{}).get(date,seed)


def worker_arguments(folder,meta):
    capacity=locker_capacity(meta['environmental'])
    if meta.get('locker_capacity',capacity)!=capacity:
        raise ValueError('Scenario locker capacity differs from environmental configuration')
    capture=eta_capture_settings(meta['environmental'])
    return SimpleNamespace(output=folder,gui=False,delay=0,seed=meta['seed'],capacity=capacity,
                           load_seconds=8,collect_seconds=12,capture_eta=capture is not None,
                           eta_interval=capture['interval_seconds'] if capture else None,
                           eta_horizon_seconds=capture['horizon_seconds'] if capture else None)


def prepare(output,source,settings,dates,levels):
    bus_only=settings.get('scope')=='bus_only'
    capacity=locker_capacity(settings)
    operation_overrides={k:settings[k] for k in OperationSettings.__dataclass_fields__ if k in settings}
    if operation_overrides:OperationSettings(**operation_overrides).validate()
    if 'replication_seed' in settings and (type(settings['replication_seed']) is not int
            or not 0<=settings['replication_seed']<2**31):
        raise ValueError('replication_seed must be an integer in [0, 2**31)')
    if 'replication_seed_offset_by_date' in settings and (not isinstance(settings['replication_seed_offset_by_date'],bool)
            or 'replication_seed' not in settings):
        raise ValueError('replication_seed_offset_by_date must be boolean and requires replication_seed')
    if 'replication_seed_by_date' in settings:
        by_date=settings['replication_seed_by_date']
        if ('replication_seed' not in settings or not isinstance(by_date,dict) or not by_date
                or any(type(v) is not int or not 0<=v<2**31 for v in by_date.values())):
            raise ValueError('replication_seed_by_date maps dates to integer seeds and requires replication_seed')
    if settings.get('notification_model'):
        model=ROOT/settings['notification_model']
        if not (model/'model.cbm').exists() or not (model/'schema.json').exists():
            raise ValueError('notification_model must name a folder holding model.cbm and schema.json')
    for key in ('max_extra_dwell_seconds','max_bus_lateness_seconds'):
        if key in settings and (isinstance(settings[key],bool) or not isinstance(settings[key],(int,float))
                or not math.isfinite(settings[key]) or settings[key]<0):
            raise ValueError(f'{key} must be finite and nonnegative')
    if 'passenger_places_displaced' in settings:
        displaced=settings['passenger_places_displaced']
        if type(displaced) is not int or displaced<0:
            raise ValueError('passenger_places_displaced must be a nonnegative integer')
    if 'opportunistic_instant' in settings and not isinstance(settings['opportunistic_instant'],bool):
        raise ValueError('opportunistic_instant must be boolean')
    eta_capture_settings(settings)
    if 'stop_policy' in settings:
        OperationSettings(stop_policy=settings['stop_policy']).validate()
    if 'empty_stop_dwell_seconds' in settings:
        OperationSettings(empty_stop_dwell_seconds=settings['empty_stop_dwell_seconds']).validate()
    if 'customer_checkin_mode' in settings:
        OperationSettings(customer_checkin_mode=settings['customer_checkin_mode']).validate()
    if 'recipient_arrival_buffer_seconds' in settings:
        OperationSettings(recipient_arrival_buffer_seconds=settings['recipient_arrival_buffer_seconds']).validate()
    if bus_only and (not isinstance(settings.get('unserved_penalty'),(int,float)) or
                     not math.isfinite(settings['unserved_penalty']) or settings['unserved_penalty']<0):
        raise ValueError('Bus-only study requires an explicit finite nonnegative unserved penalty')
    source=source.resolve();registered=json.loads((source/'manifest.json').read_text())
    signature=dict(source_directory=str(source),source_manifest_sha256=digest(source/'manifest.json'),
        settings=settings,dates=dates,levels=levels,source_sha256=source_hashes(),
        duty_gtfs_sha256=digest(GTFS) if settings.get('terminal_layover_recovery',True) else None)
    if settings.get('terminal_delay_profile'):
        signature['terminal_delay_profile_sha256']=digest(ROOT/settings['terminal_delay_profile'])
    if settings.get('bus_calibration_profile'):
        signature['bus_calibration_profile_sha256']=digest(ROOT/settings['bus_calibration_profile'])
    if settings.get('notification_model'):
        model=ROOT/settings['notification_model']
        signature['notification_model_sha256']={name:digest(model/name) for name in ('model.cbm','schema.json')}
    if settings.get('signal_layout','legacy') not in ('legacy','opposites'):
        raise ValueError('signal_layout must be legacy or opposites')
    # Road extract of the source's route set (data/networks/hamilton unless its week config names a routes_config).
    roads=network_directory(load_routes_config(registered['config'].get('routes_config')))/'roads.osm.xml'
    if settings.get('signal_layout')=='opposites':
        signature['signal_inputs_sha256']={str(p.relative_to(ROOT)):digest(p) for p in
            [roads,ROOT/'configs/hamilton_junctions.nod.xml',
             ROOT/'configs/hamilton_signal_policy.json']}
    marker=output/'preparation.json'
    if marker.exists():
        if json.loads(marker.read_text())!=signature: raise ValueError('Changed study inputs/source: choose a new output directory')
    else: publish_json(marker,signature)
    manifest_file=output/'manifest.json'
    if manifest_file.exists():
        manifest=json.loads(manifest_file.read_text());verify(output,manifest);return manifest
    if not set(dates)<=set(d['date'] for d in registered['calendar']): raise ValueError('Date absent from registered survey inputs')
    if not set(levels)<=set(registered['config']['levels']): raise ValueError('Unknown demand level')
    network_source=source/'networks'/dates[0]/'network.net.xml'
    if digest(network_source)!=registered['network_sha256']: raise ValueError('Source network changed')
    network=output/'network.net.xml'
    if network.exists():
        # A network placed here beforehand (built earlier for the same source and layout, and recorded by
        # its hash below) is used as is; netconvert rebuilds are not reproducible across machines.
        pass
    elif settings.get('signal_layout')=='opposites':
        from signal_plans import rebuild
        rebuild(network_source,network,roads,ROOT/'configs/hamilton_junctions.nod.xml')
    else: shutil.copy2(network_source,network)
    cases=[]
    duty_tables=read_tables() if settings.get('terminal_layover_recovery',True) else None
    for date in dates:
        for level in levels:
            case=f'{level}/{date}';inputs=output/'cases'/case/'inputs';inputs.mkdir(parents=True,exist_ok=True)
            for path in (source/'daily_inputs'/date).iterdir():
                if not path.is_file(): continue
                relative=str(path.relative_to(source))
                if digest(path)!=registered['inputs_sha256'][relative]: raise ValueError(f'Changed source input: {relative}')
                shutil.copy2(path,inputs/path.name)
            original=source/'parcel_inputs'/level/date/'scenario.json'
            if digest(original)!=registered['inputs_sha256'][str(original.relative_to(source))]: raise ValueError('Changed survey orders')
            meta=json.loads(original.read_text())
            meta['operations'].update(operation_overrides)
            OperationSettings(**meta['operations']).validate()
            if 'replication_seed' in settings:meta['seed']=replication_seed(settings,date,registered['calendar'])
            for key,field in [('max_extra_dwell_seconds','max_extra_dwell'),('max_bus_lateness_seconds','max_bus_lateness')]:
                if key in settings:meta['parcel_settings'][field]=settings[key]
            meta.update(environmental=settings,physical_couriers=not bus_only,
                no_courier_service=bus_only,network_file=str(network),locker_capacity=capacity)
            if 'passenger_places_displaced' in settings:
                meta['operations']['displaced_capacity']=settings['passenger_places_displaced']
                OperationSettings(**meta['operations']).validate()
            meta['assumptions']['locker_capacity']=(f'{capacity} parcel compartments; '
                f'{meta["operations"]["displaced_capacity"]} passenger places displaced. '
                'Compartment count and physical footprint are separate scenario assumptions.')
            if 'dispatch_policy' in settings:
                meta['optimization']['dispatch_policy']=settings['dispatch_policy']
                if settings['dispatch_policy']=='shared_fcfs':
                    meta['parcel_settings']['reserved_cells']=0
                    meta['assumptions']['dispatch']='FCFS shared capacity; one rolling assignment model; no advance service quotas; fixed eligible stops'
                    meta['assumptions']['handovers']='Fixed eligible stops and shared handover budgets; one rolling assignment model for accepted scheduled parcels; on-demand pickup and collection on the same trip'
            if 'opportunistic_instant' in settings:
                meta['optimization']['opportunistic_instant']=settings['opportunistic_instant']
            if 'planning_objective' in settings:
                # Day-ahead objective of the multi-window design (dro_scarf: Scarf-sum bound; dro_exact: exact
                # worst case); the moments, windows and every other planning input stay those of the source.
                meta['optimization']['planning_objective']=settings['planning_objective']
                meta['assumptions']['day_ahead_objective']=('Exact worst-case expected miss over all arrival distributions with the planning mean and variance'
                    if settings['planning_objective']=='dro_exact' else
                    f'Promise standard: each recipient\'s worst-case expected miss at most {settings.get("promise_standard_seconds")} s, then minimum walking and dwell cost'
                    if settings['planning_objective']=='promise_standard' else 'Sum of one-sided Scarf bounds on the expected miss')
            if 'promise_standard_seconds' in settings:
                meta['optimization']['promise_standard_seconds']=settings['promise_standard_seconds']
            if settings.get('planning_spread','moments')!='moments':
                meta['optimization']['planning_spread']=settings['planning_spread']
                meta['assumptions']['day_ahead_spread']='Nominal: planning spread set to zero (mean-value plan)'
            if settings.get('terminal_delay_profile'):
                from hsr_calibration import apply_configured_profile
                apply_configured_profile(meta,settings)
            if settings.get('bus_calibration_profile'):
                from hsr_calibration import apply_configured_running_profile
                apply_configured_running_profile(meta,settings)
            if 'stop_policy' in settings:
                meta['operations']['stop_policy']=settings['stop_policy']
                meta['assumptions']['stopping']=(
                    'On-demand intermediate stops; native passenger demand and verified parcel customers request service before braking. Terminals and explicit timing points remain mandatory. Empty passages may be early.'
                    if settings['stop_policy']=='on_demand' else 'Every listed stop is mandatory.')
                if settings['stop_policy']=='on_demand':
                    meta['assumptions']['empty_stop_dwell']='The empty-stop floor applies only after a physical stop begins; a skipped intermediate stop has no stationary service dwell.'
            if 'empty_stop_dwell_seconds' in settings:
                meta['operations']['empty_stop_dwell_seconds']=settings['empty_stop_dwell_seconds']
                meta['assumptions']['empty_stop_dwell']='Shorter minimum only for empty intermediate stops; service and terminals retain 10 seconds, timetable holds and physical handling remain binding.'
            if 'customer_checkin_mode' in settings:
                meta['operations']['customer_checkin_mode']=settings['customer_checkin_mode']
                meta['assumptions']['customer_checkin']='Check-in and verified physical presence required by bus arrival; no absent-customer grace wait. Automatic mode simulates the button click at physical arrival; manual mode requires an event.'
            if 'recipient_arrival_buffer_seconds' in settings:
                buffer=settings['recipient_arrival_buffer_seconds']
                meta['operations']['recipient_arrival_buffer_seconds']=buffer
                meta['assumptions']['recipient_arrival']=f'Recipients shift the existing arrival-offset distribution {buffer:g} seconds earlier relative to the assignment-time bus ETA. Walking and notification time remain binding; no-shows unchanged. Scenario assumption, not calibrated behaviour.'
            if settings.get('customer_min_arrival_lead_seconds',0):
                meta['assumptions']['recipient_arrival']=(
                    f'All parcel customers target at least {settings["customer_min_arrival_lead_seconds"]:g} seconds before assignment-time predicted arrival; '
                    'one-sided early variation, physical walking and notification feasibility apply. No realized-arrival oracle.')
            if settings.get('customer_wait_policy')=='bounded':
                meta['assumptions']['customer_checkin']=(
                    'Physical check-in may occur during bounded waiting; waiting beyond passenger/timetable dwell '
                    'spends both a stop cap and a cumulative bus-trip budget. Handling is separate; no-show flags are hidden.')
                meta['assumptions']['stopping']='Assigned parcel stops are requested before braking while a waiting allowance remains; otherwise verified readiness and passenger/timing-point rules apply.'
            if duty_tables is not None:
                meta['terminal_layovers']=terminal_layovers(meta['buses'],date,duty_tables)
                meta['duty_gtfs_sha256']=signature['duty_gtfs_sha256']
                meta['assumptions']['duty_continuity']='Verified consecutive same-terminal GTFS trips absorb layover slack; minimum turnaround and physical unloading remain binding.'
            else:
                meta.pop('terminal_layovers',None)
                meta.pop('duty_gtfs_sha256',None)
            if bus_only:
                costs=meta['optimization'].setdefault('costs',{})
                costs.pop('courier',None)  # Migrate frozen pre-revision input spelling.
                costs['held_at_centre']=settings['unserved_penalty']
                meta['assumptions']['outside_option']='Unserved scheduled parcel penalty; no courier delivery or vehicle'
                meta['assumptions']['courier']='Disabled: no courier vehicles, courier delivery or avoided-van emissions credit'
            else:
                meta['assumptions']['courier']='Physical courier delivery tours and depot returns; simulated traffic, transport emissions and completion times in both comparison arms'
            config_file=inputs/meta['config_file'];cfg=ET.parse(config_file).getroot()
            cfg.find('input/net-file').set('value',str(network));save_xml(cfg,config_file)
            routes=inputs/cfg.find('input/route-files').get('value')
            prepare_vehicle_types(routes,settings)
            if 'traffic_volume_multiplier' in settings:
                from environmental.traffic_volume import scale_background_traffic
                volume=scale_background_traffic(routes,settings['traffic_volume_multiplier'],meta['seed'])
                meta['private_vehicles']=volume['vehicles']
                meta['traffic_volume']=volume
                meta['assumptions']['traffic_volume']='Only background-car demand is scaled; passenger demand, parcel requests and timetables remain fixed within a date/demand case.'
            publish_json(inputs/'scenario.json',meta)
            cases.append(case)
    archive=output/'provenance/source';archive.mkdir(parents=True,exist_ok=True)
    for name in signature['source_sha256']:
        target=archive/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(ROOT/name,target)
    shutil.copy2(source/'calibration/profiles.json',output/'provenance/survey_profiles.json')
    if settings.get('terminal_delay_profile'):
        shutil.copy2(ROOT/settings['terminal_delay_profile'],output/'provenance/terminal_delay_profile.json')
    if settings.get('bus_calibration_profile'):
        shutil.copy2(ROOT/settings['bus_calibration_profile'],output/'provenance/bus_calibration_profile.json')
    if settings.get('signal_layout')=='opposites':
        shutil.copy2(ROOT/'configs/hamilton_signal_policy.json',output/'provenance/signal_policy.json')
    if duty_tables is not None: shutil.copy2(GTFS,output/'provenance/duty_gtfs.zip')
    manifest=dict(**signature,cases=cases,created_at=datetime.now(timezone.utc).isoformat(),
        original_survey_config=registered['config'],versions=registered['versions'],
        network_sha256=digest(network),inputs_sha256={str(p.relative_to(output)):digest(p)
            for p in (output/'cases').glob('*/*/inputs/*') if p.is_file()},
        assumptions=['Synthetic van depot, fleet, capacity, dispatch interval and service time; not observed Hamilton courier data.',
            'Stop-area endpoints proxy parcel addresses; off-lane service unless parking=false.',
            'Bus inventory, bus feeder trips and transfers among loading sites are outside the modeled road boundary.',
            'Customer access is walking; motorized pickup, locker mass/manufacture, upstream fuel emissions are excluded.',
            'All requests receive bus delivery or physical courier fallback; no avoided demand counted as a benefit.',
            'Unlimited available vans, bounded parcels per tour, FIFO consolidation; not optimal commercial tour routing.',
            'Same realized background inputs/seeds; changing vehicle interactions can alter subsequent traffic realizations.'])
    if bus_only:
        manifest['assumptions']=[
            'Ordinary buses offer no parcel service; locker buses can add service for the same potential requests.',
            'No courier vehicles or courier deliveries; scheduled outside options become explicitly unserved parcels.',
            'Shared FCFS lexicographically preserves earlier accepted service before walking/handover cost; held parcels are service failures, not deliveries.',
            'No avoided-van emissions credit; report marginal operating effects and extra parcels served.',
            'Bus feeder/return transport, motorized customer access, locker mass/manufacture and upstream energy are excluded.',
            'Same traffic inputs and seeds; bus/car emission classes are synthetic fleet proxies.']
    publish_json(manifest_file,manifest);return manifest


def verify(output,manifest):
    if source_hashes()!=manifest['source_sha256']: raise ValueError('Source changed: choose a new study directory')
    if digest(output/'network.net.xml')!=manifest['network_sha256']: raise ValueError('Network changed')
    for name,sha in manifest['inputs_sha256'].items():
        if digest(output/name)!=sha: raise ValueError(f'Input changed: {name}')


def worker(output,case,mode):
    manifest=json.loads((output/'manifest.json').read_text());verify(output,manifest)
    folder=output/'cases'/case
    if case not in manifest['cases'] or mode not in ('baseline','locker'): raise ValueError('Unregistered case/mode')
    meta=json.loads((folder/'inputs/scenario.json').read_text())
    args=worker_arguments(folder,meta)
    print(f'Starting {case}/{mode}: {len(meta["parcel_orders"])} requests, {len(meta["buses"])} bus trips',flush=True)
    metrics=run(args,meta,mode)
    issues=quality_issues(metrics,meta)
    with (folder/mode/'bus_stops.csv').open() as stream: stops=list(csv.DictReader(stream))
    with (folder/mode/'bay_bypasses.csv').open() as stream: bypasses=list(csv.DictReader(stream))
    issues+=stop_issues(stops,meta,bypasses)
    issues+=waiting_issues(stops,meta,metrics.get('total_customer_wait_hold_seconds',0))
    env=metrics['environmental']
    if env.get('scope')=='bus_only':
        if env['unresolved']: issues.append('Unresolved bus-only parcel states')
        if env['courier_delivered'] or env['traffic']['groups']['courier']['vehicles']:
            issues.append('Courier service present in bus-only study')
    elif env['completed']!=env['requested']: issues.append('Physical parcel delivery incomplete')
    if env['unfinished_tours'] or env['traffic']['unfinished']: issues.append('Vehicles/courier returns unfinished')
    with (folder/mode/'parcel_events.csv').open() as stream:
        if any(not 0<=int(r['occupied'])<=args.capacity for r in csv.DictReader(stream)): issues.append('Locker capacity violation')
    if mode=='locker':
        from optimization.audit import admission_issues
        issues+=admission_issues(folder/mode/'optimization')
    verify(output,manifest)
    hashes={str(p.relative_to(folder/mode)):digest(p) for p in (folder/mode).rglob('*') if p.is_file() and p.name!='worker.log'}
    publish_json(folder/f'{mode}_complete.json',dict(passed=not issues,issues=issues,files_sha256=hashes))
    print(f'Finished {case}/{mode}; audit={not issues}, CO2={env["traffic"]["total"]["co2_kg"]:.3f} kg',flush=True)


def completed(folder,mode):
    path=folder/f'{mode}_complete.json'
    if not path.exists(): return False
    mark=json.loads(path.read_text())
    return bool(mark['files_sha256']) and all((folder/mode/name).exists() and digest(folder/mode/name)==sha for name,sha in mark['files_sha256'].items())


def summarize(output,manifest):
    records=[]
    for case in manifest['cases']:
        folder=output/'cases'/case
        if not all(completed(folder,m) for m in ('baseline','locker')): continue
        results={m:json.loads((folder/m/'metrics.json').read_text()) for m in ('baseline','locker')}
        comparison=compare(results['baseline'],results['locker'])
        audits={m:json.loads((folder/f'{m}_complete.json').read_text()) for m in results}
        if not all(a['passed'] for a in audits.values()):
            comparison.update(comparable=False,issues=comparison['issues']+[f'{m}: {issue}' for m,a in audits.items() for issue in a['issues']])
            for key in list(comparison):
                if key not in ('comparable','issues','sign','boundary'): comparison[key]=None
        record=dict(case=case,comparison=comparison,baseline=results['baseline'],locker=results['locker'])
        publish_json(folder/'comparison.json',record);records.append(record)
    publish_json(output/'summary.json',dict(expected_pairs=len(manifest['cases']),recorded_pairs=len(records),records=records))
    if manifest['settings'].get('scope')=='bus_only':
        from environmental.bus_only import report
        report(output,manifest,records)
        return records
    lines=['# Corridor emissions and traffic study','',f'{len(records)}/{len(manifest["cases"])} paired cases recorded. '
        'Synthetic courier/fleet assumptions; survey-derived household frequency. This is not a measured Hamilton emissions inventory.','',
        'Positive CO2 saving means courier-only minus lockers. The other differences are lockers minus courier-only. '
        'Failed/incomplete pairs have no published benefit estimate.','',
        '| Case | Audit | Courier-only CO2 kg | Locker CO2 kg | Saving kg | Change in vehicle-km | Added mean bus trip s |',
        '|---|---|---:|---:|---:|---:|---:|']
    for r in records:
        c=r['comparison'];a=r['baseline']['environmental'];b=r['locker']['environmental']
        if c['comparable']:
            lines.append(f'| {r["case"]} | Passed | {a["traffic"]["total"]["co2_kg"]:.3f} | {b["traffic"]["total"]["co2_kg"]:.3f} | {c["corridor_co2_saving_kg"]:.3f} | {c["total_delta"]["vehicle_km"]:.3f} | {c["added_mean_bus_trip_seconds"]:.3f} |')
        else: lines.append(f'| {r["case"]} | Failed | Withheld | Withheld | Withheld | Withheld | Withheld |')
    lines+=['','## Interpretation and files','',
        'The total includes buses, courier vans and background cars, including completed empty van returns. '
        'Bus departure delay, planned stop duration and traffic time loss are separate measures. '
        'Detailed class-specific CO2, NOx, PMx, distance and delay differences, passenger outcomes and fulfillment counts are in '
        '`cases/<level>/<date>/comparison.json`. Each arm retains SUMO trip emissions, tours and a physical parcel ledger.','',
        '**Boundary:** scheduled bus loading/feeder transport, loading-site transfers, motorized customer pickup, locker manufacture/weight, '
        'and upstream energy emissions are excluded. A positive corridor saving is only a budget for these omitted differences: '
        'additional net emissions above that budget erase the saving. HBEFA3 vehicle classes are scenario proxies, not an identified local fleet. '
        'These are tailpipe CO2 estimates, not lifecycle CO2e.','',
        'A single pilot supports no confidence interval. Calendar days are not independent replications of an identical scenario. '
        'Do not extrapolate a pilot to a typical week. Vary courier consolidation, dispatch interval, vehicle class, parking and depot before drawing a policy conclusion.','',
        'Assumptions and hashes: [manifest.json](manifest.json). Machine-readable results: [summary.json](summary.json). '
        'Measurement definitions: [SUMO TripInfo](https://sumo.dlr.de/docs/Simulation/Output/TripInfo.html); '
        '[HBEFA3 classes](https://sumo.dlr.de/docs/Models/Emissions/HBEFA3-based.html).','']
    (output/'README.md').write_text('\n'.join(lines))
    return records


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=ROOT/'data/processed/survey_week_inputs')
    parser.add_argument('--config',type=Path,default=ROOT/'configs/bus_only_environmental.json')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dates',nargs='+',default=[f'202611{n:02d}' for n in range(6,13)])
    parser.add_argument('--levels',nargs='+',default=['low','medium','high'])
    parser.add_argument('--workers',type=int,default=2)
    parser.add_argument('--prepare-only',action='store_true')
    parser.add_argument('--summarize-only',action='store_true')
    parser.add_argument('--worker-case');parser.add_argument('--worker-mode')
    args=parser.parse_args();output=args.output.resolve();output.mkdir(parents=True,exist_ok=True)
    if args.worker_case: worker(output,args.worker_case,args.worker_mode);return
    if not 1<=args.workers<=6: parser.error('Use 1–6 workers')
    settings=json.loads(args.config.read_text())
    manifest=prepare(output,args.source,settings,args.dates,args.levels)
    summarize(output,manifest)
    if args.prepare_only or args.summarize_only: return
    jobs=[(c,m) for c in manifest['cases'] for m in ('baseline','locker') if not completed(output/'cases'/c,m)]
    def launch(case,mode):
        folder=output/'cases'/case/mode
        if folder.exists():
            target=output/'failed_attempts'/case/f'{mode}_{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")}'
            target.parent.mkdir(parents=True,exist_ok=True);folder.rename(target)
        folder.mkdir(parents=True)
        with (folder/'worker.log').open('w') as log:
            result=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--output',str(output),'--worker-case',case,'--worker-mode',mode],stdout=log,stderr=subprocess.STDOUT)
        if result.returncode: raise RuntimeError(f'{case}/{mode} failed: inspect worker.log')
        return f'{case}/{mode}: finished'
    failures=[]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures={pool.submit(launch,c,m):(c,m) for c,m in jobs}
        for future in as_completed(futures):
            try: print(future.result(),flush=True)
            except Exception as exc: failures.append(str(exc));print(exc,flush=True)
            summarize(output,manifest)
    records=summarize(output,manifest)
    publish_json(output/'failures.json',failures)
    if failures or len(records)!=len(manifest['cases']) or not all(r['comparison']['comparable'] for r in records):
        raise SystemExit('Some pairs failed or are incomplete; benefit estimates are withheld')


if __name__=='__main__': main()
