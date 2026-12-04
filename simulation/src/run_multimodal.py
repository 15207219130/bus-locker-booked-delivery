"""Run HSR timetable, pedestrian and private-car scenarios around McMaster."""
import argparse
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path
import statistics
import xml.etree.ElementTree as ET

import traci

from campus_demand import ROOT, BEGIN, END, build_scenario
from lockers import LockerSystem, Order
from run_demo import write_csv
from scenario import binary
from operations import OperationSettings
from campus_operations import CampusOperations
from dispatch import ParcelSettings, PRESETS, make_orders

CAMPUS_STOPS = {'gtfs_2185', 'gtfs_2186', 'gtfs_2189', 'gtfs_2190', 'gtfs_2661', 'gtfs_2663'}


def parcel_orders(meta):
    if 'parcel_orders' in meta:
        return [Order(**data) for data in meta['parcel_orders']]
    return make_orders(meta, ParcelSettings(**meta.get('parcel_settings', {})).validate())


def average(values):
    return round(statistics.mean(values), 3) if values else 0


def run(args, meta, mode, label=None):
    bus_only = meta.get('environmental', {}).get('scope') == 'bus_only'
    if meta.get('physical_couriers') and (not meta.get('environmental') or bus_only or meta.get('no_courier_service')):
        raise ValueError('Physical couriers require an explicit courier comparison without no_courier_service')
    if bus_only and not meta.get('no_courier_service'):
        raise ValueError('Bus-only measurement requires courier delivery to be disabled')
    if meta.get('environmental') and not bus_only and not meta.get('physical_couriers'):
        raise ValueError('Environmental courier comparisons require physical courier service')
    folder = args.output / (label or mode)
    folder.mkdir(parents=True, exist_ok=True)
    orders = parcel_orders(meta) if mode == 'locker' else []
    if mode == 'locker' and meta.get('optimization'):
        from optimization.provenance import snapshot
        snapshot(folder,meta,orders)
    lockers = LockerSystem(orders, args.capacity, args.load_seconds, args.collect_seconds,
                           carriers={bid: b['block_id'] for bid, b in meta['buses'].items()})
    runtime_meta = dict(meta, optimization_output=str(folder / 'optimization')) if meta.get('optimization') else meta
    operations = CampusOperations(runtime_meta, lockers, mode)
    couriers = None
    if meta.get('environmental') and not bus_only:
        from environmental.couriers import CourierTraffic
        couriers = CourierTraffic(meta, orders if mode == 'locker' else parcel_orders(meta), mode, folder, operations.dispatcher)
    capture = None
    if getattr(args, 'capture_eta', False):
        from eta_capture import EtaCapture
        capture = EtaCapture(meta, operations, getattr(args, 'eta_interval', None) or 60,
                             getattr(args, 'eta_horizon_seconds', None) or 2100, folder=folder)
    bus_ids = set(meta['buses'])
    gui = args.gui and mode == 'locker'
    command = [binary('sumo-gui' if gui else 'sumo'), '-c', str(args.output / 'inputs' / meta.get('config_file', 'campus.sumocfg')),
               '--seed', str(args.seed), '--no-step-log', 'true', '--duration-log.disable', 'true',
               # Last resort against the mutual blocking that the microscopic model produces in joined
               # junctions (Main Street East at Kenilworth, the Main Street West cluster): a vehicle
               # that cannot move for 600 s is moved past the obstruction. Such events are counted and
               # audited; the earlier junction-blocker release let queued cars drive through each other.
               '--time-to-teleport', '600', '--pedestrian.striping.jamtime', '100000',
               # A lane-change overlap of a few centimetres is logged as a collision but the vehicles
               # keep driving instead of being teleported; collisions are counted and audited.
               '--collision.action', 'warn',
               '--pedestrian.striping.reserve-oncoming', '0.34',
               '--pedestrian.striping.reserve-oncoming.junctions', '0.5',
               '--tripinfo-output', str(folder / 'trips.xml'), '--tripinfo-output.write-unfinished', 'true',
               '--stop-output', str(folder / 'stops.xml'), '--error-log', str(folder / 'sumo.log')]
    if meta.get('environmental'):
        command += ['--device.emissions.probability', '1', '--emissions.volumetric-fuel', 'false']
    if gui:
        command += ['--start', '--quit-on-end', '--window-size', '1400,950', '--delay', str(args.delay)]
    samples = []
    teleports = collisions = 0
    colliding = set()  # vehicles in a collision during the previous step; a new entry is a new event
    traci.start(command)
    try:
        if operations.settings.customer_wait_policy=='bounded' and traci.simulation.getDeltaT()!=1:
            raise ValueError('Bounded waiting requires a one-second SUMO simulation timestep')
        while traci.simulation.getMinExpectedNumber() > 0 or operations.has_pending() or (couriers and couriers.has_pending()):
            operations.before_step(traci.simulation.getTime())
            if couriers:
                couriers.before_step(traci.simulation.getTime())
            traci.simulationStep()
            now = traci.simulation.getTime() - traci.simulation.getDeltaT()
            teleports += traci.simulation.getStartingTeleportNumber()
            now_colliding = set(traci.simulation.getCollidingVehiclesIDList())
            collisions += len(now_colliding - colliding)
            colliding = now_colliding
            lockers.advance(now)
            operations.after_step(now)
            if couriers:
                couriers.after_step(traci.simulation.getTime())
            if capture:
                capture.capture(now)
            for bus in set(traci.vehicle.getIDList()) & bus_ids:
                sid = operations.active.get(bus, {}).get('stop')
                if int(now) % 5 == 0:
                    x, y = traci.vehicle.getPosition(bus)
                    occupied = lockers.occupancy(bus)
                    samples.append(dict(time=now, bus=bus, line=meta['buses'][bus]['line'],
                                        x=round(x, 2), y=round(y, 2), occupied=occupied,
                                        passengers=traci.vehicle.getPersonNumber(bus), stop=sid or ''))
                    if gui:
                        traci.vehicle.setParameter(bus, 'locker.cells', f'{occupied}/{args.capacity}')
                        traci.vehicle.setColor(bus, (220, 150, 35, 255) if occupied else (120, 20, 55, 255))
            if now >= meta.get('simulation_deadline', END + 3600):
                break
    finally:
        traci.close()
        if operations.optimized:
            operations.dispatcher.finish()
    # A vehicle can leave the network in the same step that its final stop ends.
    # Reconcile every visit to SUMO's authoritative record, including that case.
    stop_records = ET.parse(folder / 'stops.xml').getroot().findall('stopinfo')
    observed = {(v['bus'], v['visit_index']): v for v in operations.visits + list(operations.active.values())}
    native = {}
    for stop in stop_records:
        if stop.get('id') in bus_ids:
            native.setdefault(stop.get('id'), []).append(stop)
    visits = []
    teleported_stops = 0
    for bid in sorted(bus_ids, key=lambda b: meta['buses'][b]['depart']):
        records = native.get(bid, [])
        cursor = 0
        for index, scheduled in enumerate(meta['buses'][bid]['stops'], 1):
            key = (bid, index)
            if key not in observed:
                if cursor < len(records) and records[cursor].get('busStop') == scheduled['id']:
                    raise RuntimeError(f'Native stop record without a controller visit: {key}')
                continue
            record = observed[key]
            record.pop('handler', None)
            if record.get('stop_state') == 'bypassed':
                # The controller removed this stop from the plan (blocked bay, bay_bypasses.csv); SUMO wrote no record.
                if cursor < len(records) and records[cursor].get('busStop') == scheduled['id']:
                    raise RuntimeError(f'Native stop record for a bypassed stop: {key}')
                visits.append(record)
                continue
            if cursor >= len(records) or records[cursor].get('busStop') != scheduled['id']:
                # SUMO moved the bus past this stop (teleport after mutual blocking) and wrote no stop
                # record; the controller saw the passage. The visit is kept, marked, and fails the audit.
                if record.get('stop_state') != 'skipped':
                    raise RuntimeError(f'Native stop/passage state disagrees with controller: {key}')
                record['stop_state'] = 'teleported'
                record['arrival'] = record['departure']
                teleported_stops += 1
                visits.append(record)
                continue
            stop = records[cursor]
            cursor += 1
            native_skipped = stop.get('state') == 'skippedOnDemand'
            if native_skipped != (record.get('stop_state') == 'skipped'):
                raise RuntimeError(f'Native stop/passage state disagrees with controller: {key}')
            if native_skipped and any(int(stop.get(k, '0')) for k in ('loadedPersons', 'unloadedPersons', 'loadedContainers', 'unloadedContainers')):
                raise RuntimeError(f'Native service occurred at a skipped stop: {key}')
            record['arrival'] = float(stop.get('started'))
            record['departure'] = float(stop.get('ended'))
            if native_skipped:
                # A native moving waypoint may span a step; it is not stationary dwell.
                record['arrival'] = record['departure']
            record['departure_delay_seconds'] = record['departure'] - record['scheduled_departure']
            visits.append(record)
        if cursor != len(records):
            raise RuntimeError(f'Unmatched native stop records for {bid}')
    operations.final_orders()
    write_csv(folder / 'orders.csv', [asdict(o) for o in orders], list(Order.__dataclass_fields__))
    write_csv(folder / 'parcel_events.csv',
              [dict(e, physical_bus=meta['buses'].get(e['bus'], {}).get('block_id', ''))
               for e in sorted(lockers.events, key=lambda e: e['time'])],
              ['time', 'bus', 'physical_bus', 'order', 'service', 'event', 'stop', 'occupied', 'reason'])
    write_csv(folder / 'bus_stops.csv', visits, ['bus', 'stop', 'visit_index', 'arrival', 'departure',
              'scheduled_departure', 'handling_seconds', 'waiting_people', 'departure_delay_seconds',
              'passenger_busy_until', 'last_occupancy', 'passenger_capacity',
              'service_required', 'dwell_floor_seconds', 'stop_state',
              'customer_wait_seconds', 'trip_customer_wait_used_seconds'])
    write_csv(folder / 'bus_samples.csv', samples, ['time', 'bus', 'line', 'x', 'y', 'occupied', 'passengers', 'stop'])
    write_csv(folder / 'bus_entries.csv', operations.entry_records,
              ['bus', 'block', 'predecessor', 'scheduled_entry', 'upstream_delay', 'speed_factor', 'released', 'entered', 'carried_delay', 'inherited_cells'])
    write_csv(folder / 'customers.csv', list(operations.customers.values()),
              ['person', 'order', 'bus', 'role', 'stop', 'depart', 'start_pos', 'arrived', 'released', 'finished', 'no_show', 'inserted', 'close', 'cancelled', 'previous_person', 'visit_index','checked_in_at','checkin_source',
               'notified_at','predicted_bus_arrival','target_arrival','minimum_arrival_lead_seconds','arrival_target_feasible',
               'notifications','walking_seconds','arrival_offset','registered_at','last_notified_at'])
    if operations.live:
        write_csv(folder / 'notifications.csv', operations.notifications,
                  ['time', 'person', 'order', 'bus', 'stop', 'visit_index', 'forecaster', 'forecast_arrival', 'lead_seconds',
                   'leave_at', 'target_arrival', 'kind', 'notification_number'])
    write_csv(folder/'customer_checkins.csv',operations.checkin_events,
              ['time','person','order','role','stop','accepted','reason','source'])
    write_csv(folder / 'handovers.csv', operations.services,
              ['bus', 'stop', 'person', 'order', 'role', 'start', 'end', 'queue_seconds'])
    write_csv(folder / 'passenger_outcomes.csv', operations.passenger_outcomes,
              ['person', 'bus', 'stop', 'time', 'outcome'])
    write_csv(folder / 'dispatch_decisions.csv', operations.dispatcher.decisions,
              ['time', 'order', 'bus', 'previous_bus', 'action', 'reason', 'retry', 'policy'])
    write_csv(folder / 'handover_decisions.csv', operations.policy_decisions,
              ['time', 'order', 'bus', 'stop', 'reason'])
    write_csv(folder / 'bay_bypasses.csv', operations.bypasses,
              ['time', 'bus', 'stop', 'visit_index', 'waited_seconds', 'lane', 'stop_lane', 'position', 'riders_alighted'])
    root = ET.parse(folder / 'trips.xml').getroot()
    all_trips = root.findall('tripinfo')
    completed = [t for t in all_trips if float(t.get('arrival')) >= 0]
    buses = [t for t in completed if t.get('id') in bus_ids]
    cars = [t for t in completed if t.get('id').startswith('car_')]
    people = root.findall('personinfo')
    walkers = [p for p in people if p.get('id').startswith('walk_') and
               all(float(s.get('arrival', '-1')) >= 0 for s in p)]
    # Removing a denied passenger's plan gives its unstarted ride an arrival
    # timestamp in SUMO output. It is a completed ride only if it actually began.
    rides = [s for p in people for s in p.findall('ride')
             if float(s.get('arrival', '-1')) >= 0 and float(s.get('depart', '-1')) >= 0
             and s.get('vehicle') in bus_ids]
    campus_rides = [s for p in people if p.get('id').startswith('passenger_')
                    for s in p.findall('ride') if float(s.get('arrival', '-1')) >= 0
                    and float(s.get('depart', '-1')) >= 0 and s.get('vehicle') in bus_ids]
    stops_xml = ET.parse(folder / 'stops.xml').getroot().findall('stopinfo')
    statuses = Counter(o.status for o in orders)
    denied = sum(p['outcome'] == 'denied_capacity' for p in operations.passenger_outcomes)
    missed = sum(p['outcome'] == 'missed_bus' for p in operations.passenger_outcomes)
    customers = list(operations.customers.values())
    completed_orders = [o for o in orders if o.status in ('delivered', 'delivered_courier')]
    from manuscript_metrics import delivered_in_promised_window
    results = dict(buses_completed=len(buses), scheduled_buses=len(bus_ids),
                   parcel_policy=asdict(operations.parcel_settings),
                   dynamic_requests=sum(o.service == 'instant' for o in orders),
                   requests_accepted_on_bus=sum(o.service == 'instant' and o.assignment_count > 0 for o in orders),
                   orders_retried=sum(o.retry_count > 0 for o in orders),
                   recovered_by_bus=sum(o.retry_count > 0 and o.status == 'delivered' for o in orders),
                   parcels_delivered_courier=statuses['delivered_courier'],
                   parcels_completed=len(completed_orders),
                   parcels_on_time=(sum(delivered_in_promised_window(o, operations.dispatcher.promised) for o in completed_orders)
                                    if getattr(operations.dispatcher, 'dro', False)
                                    else sum(o.delivered_at <= o.deadline for o in completed_orders)),
                   mean_parcel_lateness_seconds=average([o.lateness for o in completed_orders]),
                   parcels_returned_to_depot=sum(o.returned_at is not None for o in orders),
                   policy_deferrals=sum(d['reason'] in ('dwell_budget', 'bus_lateness') for d in operations.policy_decisions),
                   parcel_backlog=sum(o.status in ('waiting', 'unassigned', 'scheduled_pending', 'unreleased', 'courier_pending', 'returning', 'return_pending', 'loading', 'collecting', 'onboard_at_exit') for o in orders),
                   physical_buses=meta['physical_buses'], continuing_trips=meta['continuing_trips'],
                   access_layout=meta['operations']['access'],
                   passenger_capacity=meta['operations']['passenger_capacity'] - (meta['operations']['displaced_capacity'] if mode == 'locker' else 0),
                   initial_passengers=meta['initial_passengers'],
                   passengers_denied_capacity=denied, passengers_missed_bus=missed,
                   customers_expected=len(customers), customers_no_show=sum(c['no_show'] for c in customers),
                   customer_walks_completed=sum(c['inserted'] and c['finished'] is not None for c in customers),
                   customers_cancelled=sum(c['cancelled'] for c in customers),
                   handovers_completed=len(operations.services),
                   notification_policy=dict(forecaster=operations.settings.notification_forecaster,
                       rule=operations.settings.notification_rule, lead_seconds=operations.settings.notification_lead_seconds,
                       horizon_seconds=operations.settings.notification_horizon_seconds,
                       tolerance_seconds=operations.settings.notification_tolerance_seconds),
                   notifications_sent=len(operations.notifications) if operations.live else sum(c['notifications'] for c in customers),
                   recipients_notified=sum(c['role'] == 'recipient' and c['notified_at'] is not None for c in customers),
                   recipients_never_notified=sum(c['role'] == 'recipient' and c['notified_at'] is None and not c['no_show'] for c in customers),
                   forecast_calls=operations.forecaster.calls if operations.live else 0,
                   customer_checkin_mode=operations.settings.customer_checkin_mode,
                   customer_checkins_accepted=sum(c.get('checked_in_at') is not None for c in customers),
                   handover_checkin_failures=sum(d['reason']=='not_checked_in_at_bus_arrival' for d in operations.policy_decisions),
                   mean_customer_queue_seconds=average([s['queue_seconds'] for s in operations.services]),
                   mean_entry_delay_seconds=average([r['entered'] - r['scheduled_entry'] for r in operations.entry_records if r['entered'] is not None]),
                   trips_with_carried_delay=sum(r['carried_delay'] > 0 for r in operations.entry_records),
                   trips_with_inherited_parcels=sum(r['inherited_cells'] > 0 for r in operations.entry_records),
                   private_vehicles_completed=len(cars), walking_pedestrians_completed=len(walkers),
                   passengers_boarded=sum(int(s.get('loadedPersons', '0')) for s in stops_xml),
                   passenger_rides_completed=len(rides),
                   mean_passenger_wait_seconds=average([float(s.get('waitingTime', '0')) for s in campus_rides]),
                   mean_car_time_loss_seconds=average([float(t.get('timeLoss')) for t in cars]),
                   mean_walking_time_loss_seconds=average([float(s.get('timeLoss', '0')) for p in walkers for s in p]),
                   mean_bus_departure_delay_seconds=average([s['departure_delay_seconds'] for s in visits]),
                   mean_bus_lateness_seconds=average([max(0,s['departure_delay_seconds']) for s in visits]),
                   mean_bus_earliness_seconds=average([max(0,-s['departure_delay_seconds']) for s in visits]),
                   bus_stops_skipped=sum(s.get('stop_state')=='skipped' for s in visits),
                   bus_stops_served=sum(s.get('stop_state') not in ('skipped', 'teleported', 'bypassed') for s in visits),
                   bus_stops_teleported=teleported_stops, bus_stops_bypassed=len(operations.bypasses),
                   mean_bus_trip_seconds=average([float(t.get('duration')) for t in buses]),
                   trip_seconds={t.get('id'): float(t.get('duration')) for t in buses},
                   stop_departures={s['bus'] + '/' + str(s['visit_index']) + '/' + s['stop']: s['departure'] for s in visits},
                   parcels=len(orders), parcels_delivered=statuses['delivered'],
                   parcels_onboard_at_exit=statuses['onboard_at_exit'],
                   parcels_rejected=statuses['rejected_capacity'],
                   parcel_statuses=dict(statuses),
                   total_handling_seconds=sum(v['handling_seconds'] for v in visits),
                   total_customer_wait_hold_seconds=sum(b.used for b in operations.wait_budgets.values()),
                   trip_customer_wait_seconds={bid:b.used for bid,b in operations.wait_budgets.items()},
                   vehicle_teleports=teleports, collisions=collisions,
                   person_teleports=(folder / 'sumo.log').read_text(encoding='utf-8').count('Teleporting person'),
                   unfinished_vehicles=[t.get('id') for t in all_trips if float(t.get('arrival')) < 0],
                   uncompleted_persons=meta['walking_pedestrians'] + meta['transit_passengers'] - len(walkers) - len(rides) - denied - missed,
                   unfinished_customers=sum(not c['no_show'] and not c['cancelled'] and c['finished'] is None for c in customers))
    results['controller'] = ('shared_fcfs' if meta.get('optimization',{}).get('dispatch_policy')=='shared_fcfs'
        else 'gurobi_cp_ap') if operations.optimized else 'rule_based'
    results['parcels_resolved'] = sum(statuses[s] for s in ('delivered','delivered_courier','cancelled','unavailable','held_at_centre'))
    results['parcels_unavailable'] = statuses['unavailable']
    results['parcels_cancelled'] = statuses['cancelled']
    results['parcels_held_at_centre'] = statuses['held_at_centre']
    for service in ('scheduled','instant'):
        results[service+'_held_at_centre'] = sum(o.service==service and o.status=='held_at_centre' for o in orders)
        results[service+'_mean_lateness_seconds'] = average([o.lateness for o in completed_orders if o.service==service])
    if operations.optimized and results['controller']=='shared_fcfs':
        results['optimization']=operations.dispatcher.metrics()
        results['optimization']['service_extension']='physical_courier_comparison' if couriers else 'none'
        from manuscript_metrics import service_metrics,cell_utilization
        results['manuscript_metrics']=dict(
            services=service_metrics(orders,operations.dispatcher.accepted_ids,
                operations.dispatcher.bookings,lockers.events,
                operations.dispatcher.promised if getattr(operations.dispatcher,'dro',False) else None),
            **cell_utilization(lockers.events,
                {t.get('id'):(float(t.get('depart')),float(t.get('arrival'))) for t in buses},args.capacity))
    elif operations.optimized:
        results['optimization'] = dict(model_schema='cp_ap_centre_holding_v1',outside_option='held_at_centre',
            instant_admission='planned_then_spare_capacity' if operations.dispatcher.optimization.opportunistic_instant else 'fixed_cp_allocations',
            planned_accepted=sum(operations.dispatcher.accepted.values()),
            opportunistic_accepted=sum(operations.dispatcher.opportunistic_accepted.values()),
            service_extension='physical_courier_comparison' if couriers else 'none',
            solves=len(operations.dispatcher.solves),
            open_stops=len(operations.dispatcher.plan.open_stops),
            instant_allocation=sum(operations.dispatcher.plan.allocations.values()),
            cp_objective=operations.dispatcher.plan.diagnostics['objective'])
    if meta.get('environmental'):
        from environmental.metrics import read_traffic
        if bus_only:
            from environmental.bus_only import service_summary
            results['environmental'] = service_summary(folder, meta, orders, mode)
            if 'manuscript_metrics' in results:
                results['environmental']['on_time']=sum(s['bus_completed_in_window']
                    for s in results['manuscript_metrics']['services'].values())
        else:
            results['environmental'] = couriers.finish()
        results['environmental']['traffic'] = read_traffic(folder / 'trips.xml', bus_ids)
    (folder / 'metrics.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
    if capture:
        capture.finish(folder)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--demand', choices=['low', 'medium', 'high'], default='medium')
    parser.add_argument('--cars', type=int, help='private-car departures during the hour')
    parser.add_argument('--walkers', type=int, help='walking-only pedestrians during the hour')
    parser.add_argument('--passengers', type=int, help='boarding passengers per HSR trip')
    parser.add_argument('--compare', action='store_true')
    parser.add_argument('--gui', action='store_true')
    parser.add_argument('--delay', type=int, default=5)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--capacity', type=int, default=4)
    parser.add_argument('--load-seconds', type=float, default=8)
    parser.add_argument('--collect-seconds', type=float, default=12)
    parser.add_argument('--access', choices=['shared', 'separate'], default='shared')
    parser.add_argument('--initial-passengers', type=int, default=12)
    parser.add_argument('--passenger-capacity', type=int, default=60)
    parser.add_argument('--displaced-capacity', type=int, default=4)
    parser.add_argument('--upstream-delay-max', type=float, default=120)
    parser.add_argument('--recovery-seconds', type=float, default=30)
    parser.add_argument('--minimum-terminal-turnaround-seconds', type=float, default=30)
    parser.add_argument('--empty-stop-dwell-seconds', type=float, default=10)
    parser.add_argument('--stop-policy', choices=('mandatory','on_demand'), default='mandatory')
    parser.add_argument('--customer-checkin-mode',choices=['legacy','automatic','manual'],default='legacy')
    parser.add_argument('--customer-grace', type=float, default=20)
    parser.add_argument('--customer-early', type=float, default=90)
    parser.add_argument('--customer-late', type=float, default=45)
    parser.add_argument('--recipient-arrival-buffer-seconds', type=float, default=0)
    parser.add_argument('--customer-min-arrival-lead-seconds', type=float, default=0)
    parser.add_argument('--customer-wait-policy', choices=['arrival_only','bounded'], default='arrival_only')
    parser.add_argument('--stop-customer-wait-seconds', type=float, default=0)
    parser.add_argument('--trip-customer-wait-budget-seconds', type=float, default=0)
    parser.add_argument('--alighting-seconds', type=float, default=2)
    parser.add_argument('--policy', choices=list(PRESETS), default='balanced')
    parser.add_argument('--dynamic-orders-per-hour', type=float, default=60)
    parser.add_argument('--order-ttl', type=float, default=900)
    parser.add_argument('--max-retries', type=int, default=1)
    parser.add_argument('--parcel-recovery', dest='recovery', choices=['retry-courier', 'return'], default='retry-courier')
    parser.add_argument('--courier-seconds', type=float, default=900)
    parser.add_argument('--depot-seconds', type=float, default=30)
    parser.add_argument('--preparation-seconds', type=float, default=60)
    parser.add_argument('--max-extra-dwell', type=float)
    parser.add_argument('--max-bus-lateness', type=float)
    parser.add_argument('--reserved-cells', type=int)
    parser.add_argument('--compare-policies', action='store_true')
    parser.add_argument('--capture-eta', action='store_true')
    parser.add_argument('--eta-interval', type=int, default=60, help='seconds between forecast snapshots')
    parser.add_argument('--eta-horizon-minutes', type=float, default=35,
                        help='snapshots cover every unarrived stop scheduled within this horizon')
    parser.add_argument('--output', type=Path, default=ROOT / 'results/multimodal_output')
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.eta_horizon_seconds = round(60 * args.eta_horizon_minutes)
    LockerSystem([], args.capacity, args.load_seconds, args.collect_seconds)
    settings = OperationSettings(**{k: getattr(args, k) for k in OperationSettings.__dataclass_fields__ if hasattr(args, k)}).validate()
    parcel_arguments = {k: getattr(args, k) for k in ParcelSettings.__dataclass_fields__}
    parcel_settings = ParcelSettings(**parcel_arguments).validate()
    meta = build_scenario(args.output / 'inputs', args.demand, args.seed, args.cars, args.walkers, args.passengers, settings)
    meta['parcel_settings'] = asdict(parcel_settings)
    meta['assumptions']['dispatch'] = 'Seeded Poisson requests released online; admission uses timetable plus observed delay and conservative whole-trip capacity reservations'
    meta['assumptions']['recovery'] = 'Bounded retries; loaded parcels remain on their bus block; depot returns and courier fallback are timed outside-area services, not simulated courier traffic; retry customers walk again after the previous walk finishes'
    meta['assumptions']['policy'] = 'Configurable parcel dwell and lateness limits protect passenger service; an exchange already started is completed'
    (args.output / 'inputs' / 'scenario.json').write_text(json.dumps(meta, indent=2), encoding='utf-8')
    summary = dict(service_date=meta['service_date'], period=meta['period'], demand=meta['demand'],
                   demand_profile=args.demand, assumptions=meta['assumptions'], seed=args.seed, operations=meta['operations'],
                   parcel_settings=meta['parcel_settings'])
    if args.compare:
        summary['baseline'] = run(args, meta, 'baseline')
    summary['locker'] = run(args, meta, 'locker')
    if args.compare_policies:
        summary['policies'] = {args.policy: summary['locker']}
        for policy in PRESETS:
            if policy == args.policy:
                continue
            variant = dict(meta, parcel_settings=asdict(ParcelSettings(**dict(parcel_arguments, policy=policy)).validate()))
            summary['policies'][policy] = run(args, variant, 'locker', label=policy)
        fields = ['policy', 'max_extra_dwell', 'max_bus_lateness', 'reserved_cells', 'parcels_delivered',
                  'parcels_delivered_courier', 'parcels_on_time', 'orders_retried', 'recovered_by_bus',
                  'policy_deferrals', 'mean_bus_departure_delay_seconds', 'mean_passenger_wait_seconds']
        rows = []
        for policy, metrics in summary['policies'].items():
            row = dict(policy=policy, **{k: metrics['parcel_policy'][k] for k in fields[1:4]})
            row.update({k: metrics[k] for k in fields[4:]})
            rows.append(row)
        write_csv(args.output / 'policy_comparison.csv', rows, fields)
    if args.compare:
        a, b = summary['baseline'], summary['locker']
        common = set(a['trip_seconds']) & set(b['trip_seconds'])
        stops = set(a['stop_departures']) & set(b['stop_departures'])
        summary['comparison'] = dict(matched_bus_trips=len(common),
            mean_added_bus_trip_seconds=average([b['trip_seconds'][k] - a['trip_seconds'][k] for k in common]),
            mean_added_stop_departure_seconds=average([b['stop_departures'][k] - a['stop_departures'][k] for k in stops]),
            added_mean_car_time_loss_seconds=round(b['mean_car_time_loss_seconds'] - a['mean_car_time_loss_seconds'], 3),
            added_mean_passenger_wait_seconds=round(b['mean_passenger_wait_seconds'] - a['mean_passenger_wait_seconds'], 3))
    (args.output / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    from render_multimodal import render
    render(args.output, meta, summary)
    print(json.dumps({k: v for k, v in summary.items() if k not in ('baseline', 'locker', 'assumptions', 'policies')}, indent=2))
    for mode in ('baseline', 'locker'):
        if mode in summary:
            print(mode, json.dumps({k: v for k, v in summary[mode].items() if k not in ('trip_seconds', 'stop_departures')}))
    print('Outputs:', args.output)


if __name__ == '__main__':
    main()
