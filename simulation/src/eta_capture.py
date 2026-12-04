"""Forecast-time snapshots of every bus for the stops within its horizon.

A snapshot pairs one bus at one forecast time with one target stop. Rows hold
only what is observable at the forecast time; the realized arrival is attached
from SUMO's stop output after the simulation ends. The timetable (TT) and the
timetable shifted by the current delay (TD) are computed from snapshot columns.
"""
from collections import Counter
import csv
import hashlib
import json
import math
import time
import xml.etree.ElementTree as ET

import sumolib
import traci

DATA_LAYER = 'data_layer'          # AVL, timetable and map, stop cameras, locker and plan state
SIMULATION_ONLY = 'simulation_only'  # network-wide vehicle counts and signal controller state
FEATURE_SPEC = {}


def feature(name, unit, group, source, description, dtype='float'):
    if source not in (DATA_LAYER, SIMULATION_ONLY):
        raise ValueError('feature source must be data_layer or simulation_only')
    FEATURE_SPEC[name] = dict(dtype=dtype, unit=unit, group=group, source=source, description=description)


for name, unit, description in [
    ('time_of_day_s', 's', 'Snapshot clock in seconds after midnight of the service date'),
    ('scheduled_remaining_s', 's', 'Scheduled arrival at the target minus snapshot time; negative once the bus is late'),
    ('distance_to_target_m', 'm', 'Driving distance along the trip route to the target stop'),
    ('intermediate_stops', 'count', 'Unarrived stops strictly between the bus and the target'),
    ('target_stop_sequence', 'count', 'One-based position of the target stop in the trip'),
    ('trip_stops_total', 'count', 'Number of stops in the trip'),
    ('trip_elapsed_s', 's', 'Seconds since the bus entered the network'),
    ('entry_delay_s', 's', 'Network entry time minus scheduled trip departure'),
    ('last_observed_delay_s', 's', 'Arrival delay at the current stop when stopped, else departure delay at the last visited stop, else the entry delay'),
    ('current_delay_s', 's', 'Larger of the last observed delay and snapshot time minus the scheduled time of the next reference point (departure of the current stop or arrival at the next stop); TD adds its nonnegative part to the timetable'),
    ('current_stop_elapsed_s', 's', 'Elapsed time at the current stop, zero when moving'),
    ('scheduled_hold_remaining_s', 's', 'Remaining scheduled hold at the current stop, clipped at zero'),
    ('at_stop', 'binary', 'Bus currently serving a stop'),
    ('speed_mps', 'm/s', 'Current bus speed'),
    ('acceleration_mps2', 'm/s2', 'Current bus acceleration'),
    ('allowed_speed_mps', 'm/s', 'Speed limit of the current lane'),
    ('waiting_last_100s', 's', 'Time at speed below 0.1 m/s during the previous 100 s'),
    ('onboard_passengers', 'count', 'Riders currently aboard'),
    ('passenger_capacity', 'count', 'Passenger places of this bus'),
]:
    feature(name, unit, 'trip_state', DATA_LAYER, description)
feature('route_line', 'category', 'trip_state', DATA_LAYER, 'HSR route number', 'string')
feature('route_direction', 'category', 'trip_state', DATA_LAYER, 'GTFS direction of the trip', 'string')
feature('target_stop', 'category', 'trip_state', DATA_LAYER, 'Mapped HSR stop ID of the target', 'string')
feature('network_buses', 'count', 'traffic_state', DATA_LAYER, 'Buses currently in the modelled network')
feature('network_cars', 'count', 'traffic_state', SIMULATION_ONLY, 'Cars currently in the modelled network')
for name, unit, description in [
    ('corridor_vehicles', 'count', 'Vehicles on the route edges from the bus to the target'),
    ('corridor_cars', 'count', 'Private cars on those edges'),
    ('corridor_halting_vehicles', 'count', 'Vehicles below 0.1 m/s on those edges'),
    ('corridor_mean_speed_mps', 'm/s', 'Vehicle-weighted mean speed on those edges; zero if empty'),
    ('corridor_vehicle_density_per_km', 'vehicles/km', 'Vehicles divided by corridor length'),
]:
    feature(name, unit, 'traffic_state', SIMULATION_ONLY, description)
feature('corridor_length_m', 'm', 'traffic_state', DATA_LAYER, 'Total length of the route edges from the bus to the target')
feature('signals_before_target', 'count', 'traffic_state', DATA_LAYER, 'Traffic signals on the route before the target')
feature('next_signal_distance_m', 'm', 'traffic_state', DATA_LAYER, 'Distance to the next signal before the target; -1 if none')
feature('next_signal_state', 'category', 'traffic_state', SIMULATION_ONLY, 'Current state of the link at the next signal; none if no signal before the target', 'string')
feature('next_signal_switch_remaining_s', 's', 'traffic_state', SIMULATION_ONLY, 'Seconds until the next signal changes phase; -1 if none')
for name, unit, description in [
    ('people_near_bus', 'count', 'People outside vehicles within 100 m of the bus'),
    ('customers_near_bus', 'count', 'Parcel customers outside vehicles within 100 m of the bus'),
    ('people_near_target', 'count', 'People outside vehicles within 100 m of the target stop'),
    ('target_waiting_people', 'count', 'People waiting at the target stop'),
]:
    feature(name, unit, 'stop_area', DATA_LAYER, description)
for name, unit, description in [
    ('locker_enabled', 'binary', 'Whether this run offers parcel service'),
    ('locker_capacity', 'cells', 'Installed locker cells'),
    ('locker_occupied', 'cells', 'Occupied cells of this physical bus, including parcels kept after a missed collection'),
    ('load_seconds', 's', 'Handling time of one loading'),
    ('collect_seconds', 's', 'Handling time of one collection'),
    ('policy_extra_dwell_s', 's', 'Extra dwell the handover policy allows per stop'),
    ('active_handover_remaining_s', 's', 'Remaining time of a handover already under way'),
    ('known_assigned_orders', 'count', 'Unfinished parcels assigned to this trip under the current plan'),
    ('planned_loads_before_target', 'count', 'Planned loadings at the current and intermediate stops'),
    ('planned_collections_before_target', 'count', 'Planned collections at the current and intermediate stops'),
    ('planned_handover_stops_before_target', 'count', 'Current and intermediate stops with a planned handover'),
    ('planned_loads_at_target', 'count', 'Planned loadings at the target'),
    ('planned_collections_at_target', 'count', 'Planned collections at the target'),
    ('planned_service_before_target_s', 's', 'Handling time of the planned handovers before the target'),
    ('planned_service_at_target_s', 's', 'Handling time of the planned handovers at the target'),
    ('min_collection_window_slack_s', 's', 'Smallest slack to a collection window among parcels aboard or planned; zero when none'),
]:
    feature(name, unit, 'locker_plan', DATA_LAYER, description)

METADATA_COLUMNS = ['bus', 'physical_bus', 'target_stop_index', 'snapshot_time', 'scheduled_arrival', 'horizon_seconds']
LABEL_COLUMNS = ['arrival_time', 'eta_seconds', 'arrival_delay_seconds']
SNAPSHOT_COLUMNS = METADATA_COLUMNS + list(FEATURE_SPEC)
PERIODS = {'06-09': (6, 9), '09-15': (9, 15), '15-18': (15, 18)}


def feature_columns(source=None):
    return [k for k, spec in FEATURE_SPEC.items() if source is None or spec['source'] == source]


def feature_spec_digest():
    return hashlib.sha256(json.dumps(FEATURE_SPEC, sort_keys=True).encode()).hexdigest()


def period_of_day(seconds):
    hour = (float(seconds) / 3600) % 24
    for name, (start, end) in PERIODS.items():
        if start <= hour < end:
            return name
    return 'other'


def current_delay(last_observed_delay, now, reference_scheduled_time):
    """Delay known at the snapshot: the last observed delay or the lateness already accrued."""
    return max(float(last_observed_delay), float(now) - float(reference_scheduled_time))


def baseline_forecasts(scheduled_remaining, current_delay_s):
    """TT and TD seconds to arrival from snapshot columns (array-like or scalar)."""
    import numpy as np
    remaining = np.asarray(scheduled_remaining, dtype=float)
    delay = np.asarray(current_delay_s, dtype=float)
    return np.maximum(0, remaining), np.maximum(0, remaining + np.maximum(0, delay))


def targets_within_horizon(scheduled_arrivals, now, horizon_seconds):
    """Indices of upcoming stops, in route order, whose scheduled arrival is at most the horizon away."""
    selected = []
    for position, scheduled in enumerate(scheduled_arrivals):
        if scheduled - now > horizon_seconds:
            break
        selected.append(position)
    return selected


def plan_features(lockers, bus, before_stops, target, now):
    active = [o for o in lockers.orders if o.bus == bus
              and (o.service == 'scheduled' or o.release <= now)
              and o.status in ('waiting', 'loading', 'onboard', 'collecting', 'missed_pickup', 'return_pending')]
    loads = lambda sid: sum(o.origin == sid and o.status == 'waiting' for o in active)
    collections = lambda sid: sum(o.destination == sid and o.status in ('waiting', 'loading', 'onboard') for o in active)
    per_stop = [(loads(s), collections(s)) for s in before_stops]
    nload, ncollect = sum(p[0] for p in per_stop), sum(p[1] for p in per_stop)
    tload, tcollect = loads(target), collections(target)
    slack = [o.deadline - now for o in active if o.status in ('waiting', 'loading', 'onboard')]
    return dict(known_assigned_orders=len(active), planned_loads_before_target=nload,
                planned_collections_before_target=ncollect,
                planned_handover_stops_before_target=sum(l + c > 0 for l, c in per_stop),
                planned_loads_at_target=tload, planned_collections_at_target=tcollect,
                planned_service_before_target_s=nload * lockers.load_seconds + ncollect * lockers.collect_seconds,
                planned_service_at_target_s=tload * lockers.load_seconds + tcollect * lockers.collect_seconds,
                min_collection_window_slack_s=min(slack, default=0))


def label_snapshots(rows, stops_path):
    """Attach realized arrivals; rows are matched to SUMO stop records by bus and stop ID."""
    arrivals, repeated = {}, 0
    for stop in ET.parse(stops_path).getroot().findall('stopinfo'):
        key = (stop.get('id'), stop.get('busStop'))
        if key in arrivals:
            repeated += 1
            continue
        arrivals[key] = float(stop.get('started'))
    excluded = Counter()
    if repeated:
        excluded['repeated_stop_records'] = repeated
    for row in rows:
        arrival = arrivals.get((row['bus'], row['target_stop']))
        snapshot = float(row['snapshot_time'])
        if arrival is None or arrival < 0:
            excluded['unobserved_arrival'] += 1
        elif arrival <= snapshot:
            excluded['non_future_arrival'] += 1
        else:
            yield dict(row, arrival_time=arrival, eta_seconds=arrival - snapshot,
                       arrival_delay_seconds=arrival - float(row['scheduled_arrival']))
    yield dict(excluded)


class EtaCapture:
    def __init__(self, meta, operations, interval=60, horizon_seconds=2100, folder=None):
        if type(interval) is not int or interval < 1:
            raise ValueError('ETA interval must be a positive integer number of seconds')
        if isinstance(horizon_seconds, bool) or not isinstance(horizon_seconds, (int, float)) \
                or not math.isfinite(horizon_seconds) or horizon_seconds <= 0:
            raise ValueError('ETA horizon must be a positive number of seconds')
        self.meta, self.operations = meta, operations
        self.interval, self.horizon = interval, float(horizon_seconds)
        self.bus_ids = set(meta['buses'])
        self.net = sumolib.net.readNet(str(meta['network_file']))
        self.stop_indices, self.route_indices, self.stop_positions = {}, {}, {}
        for bid, bus in meta['buses'].items():
            if len({s['id'] for s in bus['stops']}) != len(bus['stops']):
                raise ValueError('ETA capture requires unique stop IDs within each trip')
            cursor, previous_end = 0, -1
            for index, stop in enumerate(bus['stops']):
                sid = stop['id']
                g = meta['stop_geometry'][sid]
                start = cursor + (g['end'] <= previous_end and bus['edges'][cursor] == g['edge'])
                cursor = bus['edges'].index(g['edge'], start)
                previous_end = g['end']
                self.stop_indices[(bid, sid)] = index
                self.route_indices[(bid, sid)] = cursor
                if sid not in self.stop_positions:
                    edge = self.net.getEdge(g['edge'])
                    self.stop_positions[sid] = sumolib.geomhelper.positionAtShapeOffset(edge.getShape(), min(g['end'], edge.getLength()))
        self.edge_lengths = {}
        self.entries, self.entry_cursor = {}, 0
        self.snapshots = self.unreachable = 0
        self.buses_seen = set()
        self.capture_seconds = 0.0
        self.rows, self.spool, self.writer = [], None, None
        if folder is not None:
            self.spool_path = folder / 'eta_snapshots.partial.csv'
            self.spool = self.spool_path.open('w', newline='', encoding='utf-8')
            self.writer = csv.DictWriter(self.spool, fieldnames=SNAPSHOT_COLUMNS, extrasaction='raise')
            self.writer.writeheader()

    def _entry(self, bid):
        records = self.operations.entry_records
        for record in records[self.entry_cursor:]:
            self.entries[record['bus']] = record
        self.entry_cursor = len(records)
        return self.entries[bid]

    def _length(self, eid):
        if eid not in self.edge_lengths:
            self.edge_lengths[eid] = self.net.getEdge(eid).getLength()
        return self.edge_lengths[eid]

    def _emit(self, row):
        if self.writer is not None:
            self.writer.writerow(row)
        else:
            self.rows.append(row)
        self.snapshots += 1

    def capture(self, now):
        if int(now) % self.interval:
            return
        started = time.perf_counter()
        buses = sorted(set(traci.vehicle.getIDList()) & self.bus_ids)
        if not buses:
            return
        context = self._context(buses)
        for bid in buses:
            stops = self.meta['buses'][bid]['stops']
            upcoming = self._upcoming(bid)
            targets = [upcoming[k] for k in targets_within_horizon([stops[i]['arrival'] for i in upcoming], now, self.horizon)]
            for row in self._bus_rows(now, bid, upcoming, targets, context):
                self._emit(row)
        self.capture_seconds += time.perf_counter() - started

    def forecast_rows(self, now, wanted):
        """Feature rows for chosen (bus, stop index) pairs, for buses in the network, without recording them.

        `wanted` maps a bus to the stop indices to forecast; indices the bus has already reached are
        omitted. Rows are identical to captured snapshots so a model trained on them applies as is.
        """
        buses = sorted(set(traci.vehicle.getIDList()) & self.bus_ids)
        asked = [b for b in buses if b in wanted]
        if not asked:
            return []
        context = self._context(buses)
        rows = []
        for bid in asked:
            upcoming = self._upcoming(bid)
            targets = [i for i in upcoming if i in wanted[bid]]
            rows.extend(self._bus_rows(now, bid, upcoming, targets, context))
        return rows

    def _upcoming(self, bid):
        """Indices of the stops still ahead of the bus, excluding one it is serving now."""
        active = self.operations.active.get(bid)
        remaining = list(traci.vehicle.getStops(bid))
        if active and remaining and remaining[0].stoppingPlaceID == active['stop']:
            remaining = remaining[1:]
        return [self.stop_indices[(bid, s.stoppingPlaceID)] for s in remaining]

    def _context(self, buses):
        vehicles = set(traci.vehicle.getIDList())
        onboard = {b: traci.vehicle.getPersonIDList(b) for b in buses}
        riding = {p for people in onboard.values() for p in people}
        positions = [(p, traci.person.getPosition(p)) for p in traci.person.getIDList() if p not in riding]
        return dict(network_cars=sum(v.startswith('car_') for v in vehicles), network_buses=len(buses),
                    onboard=onboard, positions=positions, edge_cache={}, stop_cache={}, tls_cache={})

    def _bus_rows(self, now, bid, upcoming, targets, context):
        if not targets:
            return
        op = self.operations
        positions, edge_cache, stop_cache, tls_cache = (context[k] for k in ('positions', 'edge_cache', 'stop_cache', 'tls_cache'))

        def nearby(point, customers=False):
            return sum((not customers or p.startswith('customer_')) and
                       (xy[0] - point[0]) ** 2 + (xy[1] - point[1]) ** 2 <= 10000 for p, xy in positions)

        def edge_state(eid):
            if eid not in edge_cache:
                ids = traci.edge.getLastStepVehicleIDs(eid)
                edge_cache[eid] = (len(ids), sum(v.startswith('car_') for v in ids),
                                   traci.edge.getLastStepHaltingNumber(eid), traci.edge.getLastStepMeanSpeed(eid),
                                   self._length(eid))
            return edge_cache[eid]

        is_locker = op.mode == 'locker'
        data = self.meta['buses'][bid]
        stops = data['stops']
        active = op.active.get(bid)
        self.buses_seen.add(bid)
        entry = self._entry(bid)
        entry_delay = entry['entered'] - entry['scheduled_entry']
        if active:
            visit = active['visit_index']
            last_delay = active['arrival'] - stops[visit - 1]['arrival']
            reference = stops[visit - 1]['departure']
        elif bid in op.completed_visits:
            last_delay = op.last_departures[bid] - stops[op.completed_visits[bid] - 1]['departure']
            reference = stops[upcoming[0]]['arrival']
        else:
            last_delay = entry_delay
            reference = stops[upcoming[0]]['arrival']
        point = traci.vehicle.getPosition(bid)
        current_index = max(0, traci.vehicle.getRouteIndex(bid))
        onboard = context['onboard'][bid]
        common = dict(bus=bid, physical_bus=data['block_id'], snapshot_time=now,
                      time_of_day_s=now, route_line=data['line'], route_direction=str(data.get('direction_id', '')),
                      trip_stops_total=len(stops), trip_elapsed_s=now - entry['entered'], entry_delay_s=entry_delay,
                      last_observed_delay_s=last_delay, current_delay_s=current_delay(last_delay, now, reference),
                      current_stop_elapsed_s=now - active['arrival'] if active else 0,
                      scheduled_hold_remaining_s=max(0, active['scheduled_departure'] - now) if active else 0,
                      at_stop=int(bool(active)),
                      speed_mps=traci.vehicle.getSpeed(bid), acceleration_mps2=traci.vehicle.getAcceleration(bid),
                      allowed_speed_mps=traci.vehicle.getAllowedSpeed(bid),
                      waiting_last_100s=traci.vehicle.getAccumulatedWaitingTime(bid),
                      onboard_passengers=len(onboard), passenger_capacity=traci.vehicle.getPersonCapacity(bid),
                      network_cars=context['network_cars'], network_buses=context['network_buses'],
                      people_near_bus=nearby(point), customers_near_bus=nearby(point, True),
                      locker_enabled=int(is_locker), locker_capacity=op.lockers.capacity if is_locker else 0,
                      locker_occupied=op.lockers.occupancy(bid),
                      load_seconds=op.lockers.load_seconds if is_locker else 0,
                      collect_seconds=op.lockers.collect_seconds if is_locker else 0,
                      policy_extra_dwell_s=op.parcel_settings.max_extra_dwell if is_locker else 0,
                      active_handover_remaining_s=max(0, active['handler'].finish - now) if active else 0)
        next_tls = traci.vehicle.getNextTLS(bid)
        before = [active['stop']] if active else []
        # Corridor state accumulates along the route so each edge is read once per bus; every
        # upcoming stop up to the last target is walked so that intermediate counts and the plan
        # features see the stops between the bus and the target.
        acc = [0, 0, 0, 0.0, 0.0]
        seen, cursor = set(), current_index
        wanted = set(targets)
        for order, index in enumerate(upcoming[:upcoming.index(targets[-1]) + 1]):
            sid = stops[index]['id']
            g = self.meta['stop_geometry'][sid]
            distance = traci.vehicle.getDrivingDistance(bid, g['edge'], g['end'])
            if distance < 0 or not math.isfinite(distance):
                if index in wanted:
                    self.unreachable += 1
                before.append(sid)
                continue
            end = self.route_indices[(bid, sid)] + 1
            for eid in data['edges'][cursor:end]:
                if eid in seen:
                    continue
                seen.add(eid)
                n, cars, halting, speed, length = edge_state(eid)
                acc[0] += n; acc[1] += cars; acc[2] += halting; acc[3] += n * speed; acc[4] += length
            cursor = max(cursor, end)
            if index not in wanted:
                before.append(sid)
                continue
            signals = [t for t in next_tls if 0 <= t[2] <= distance]
            signal_distance, signal_state, timer = -1, 'none', -1
            if signals:
                tid, _, signal_distance, signal_state = signals[0]
                if tid not in tls_cache:
                    tls_cache[tid] = max(0, traci.trafficlight.getNextSwitch(tid) - now)
                timer = tls_cache[tid]
            if sid not in stop_cache:
                stop_cache[sid] = (nearby(self.stop_positions[sid]), traci.busstop.getPersonCount(sid))
            scheduled = stops[index]['arrival']
            row = dict(common, target_stop_index=index, target_stop=sid, scheduled_arrival=scheduled,
                       horizon_seconds=scheduled - now, scheduled_remaining_s=scheduled - now,
                       distance_to_target_m=distance, intermediate_stops=order, target_stop_sequence=index + 1,
                       people_near_target=stop_cache[sid][0], target_waiting_people=stop_cache[sid][1],
                       corridor_vehicles=acc[0], corridor_cars=acc[1], corridor_halting_vehicles=acc[2],
                       corridor_mean_speed_mps=acc[3] / acc[0] if acc[0] else 0, corridor_length_m=acc[4],
                       corridor_vehicle_density_per_km=1000 * acc[0] / acc[4] if acc[4] else 0,
                       signals_before_target=len(signals), next_signal_distance_m=signal_distance,
                       next_signal_state=signal_state, next_signal_switch_remaining_s=timer)
            row.update(plan_features(op.lockers, bid, before, sid, now))
            yield row
            before.append(sid)

    def finish(self, folder):
        if self.spool is not None:
            self.spool.close()
            source = self.spool_path.open(newline='', encoding='utf-8')
            rows = csv.DictReader(source)
        else:
            source, rows = None, self.rows
        labelled = 0
        try:
            with (folder / 'eta_observations.csv').open('w', newline='', encoding='utf-8') as out:
                writer = csv.DictWriter(out, fieldnames=SNAPSHOT_COLUMNS + LABEL_COLUMNS, extrasaction='raise')
                writer.writeheader()
                excluded = {}
                for item in label_snapshots(rows, folder / 'stops.xml'):
                    if 'bus' in item:
                        writer.writerow(item)
                        labelled += 1
                    else:
                        excluded = item
        finally:
            if source is not None:
                source.close()
                self.spool_path.unlink()
        if not labelled:
            raise RuntimeError('ETA capture produced no labelled rows')
        audit = dict(snapshots=self.snapshots, labelled=labelled, excluded=excluded,
                     unreachable_targets=self.unreachable, buses_observed=len(self.buses_seen),
                     interval_seconds=self.interval, horizon_seconds=self.horizon,
                     capture_cpu_seconds=round(self.capture_seconds, 1),
                     columns=dict(metadata=METADATA_COLUMNS, features=list(FEATURE_SPEC), labels=LABEL_COLUMNS),
                     feature_spec_sha256=feature_spec_digest(),
                     label='arrival_time is the start of the SUMO stop record for the target; for stops passed without stopping it is the passage time')
        (folder / 'eta_capture.json').write_text(json.dumps(audit, indent=2), encoding='utf-8')
        return audit
