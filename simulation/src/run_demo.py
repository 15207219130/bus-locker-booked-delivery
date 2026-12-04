"""Run the campus demo: python simulation/run_demo.py --compare [--gui]."""
import argparse
from collections import Counter
import csv
from dataclasses import asdict
import json
from pathlib import Path
import statistics
import sys
import xml.etree.ElementTree as ET

import traci

from lockers import LockerSystem, Order
from scenario import ROOT, DATA, STOPS, binary, build


def write_csv(path, rows, fields):
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def read_orders(path):
    rows = json.loads(path.read_text(encoding='utf-8'))
    orders = [Order(**row) for row in rows]
    indices = {s[0]: i for i, s in enumerate(STOPS)}
    for o in orders:
        if o.bus not in ('bus_01', 'bus_02'):
            raise ValueError(f'{o.id}: unknown bus {o.bus}')
        if o.origin not in indices or o.destination not in indices:
            raise ValueError(f'{o.id}: unknown stop')
        if indices[o.origin] >= indices[o.destination] or o.destination == 'depot_return':
            raise ValueError(f'{o.id}: destination must be a downstream customer stop')
        if o.service not in ('instant', 'scheduled') or (o.service == 'scheduled') != (o.origin == 'depot'):
            raise ValueError(f'{o.id}: scheduled orders load at depot; instant orders at customer stops')
        if o.status != 'waiting' or o.loaded_at is not None or o.delivered_at is not None:
            raise ValueError(f'{o.id}: order must start waiting')
    return orders


def run(args, mode):
    output = args.output / mode
    output.mkdir(parents=True, exist_ok=True)
    orders = read_orders(args.orders) if mode == 'locker' else []
    lockers = LockerSystem(orders, args.capacity, args.load_seconds, args.collect_seconds)
    gui = args.gui and mode == 'locker'
    command = [binary('sumo-gui' if gui else 'sumo'), '-c', str(DATA / 'campus.sumocfg'),
               '--seed', str(args.seed), '--tripinfo-output', str(output / 'tripinfo.xml'),
               '--stop-output', str(output / 'sumo_stops.xml'), '--no-step-log', 'true',
               '--duration-log.disable', 'true', '--time-to-teleport', '-1',
               '--collision.action', 'warn', '--error-log', str(output / 'sumo.log')]
    if gui:
        command += ['--start', '--quit-on-end', '--delay', str(args.delay),
                    '--window-size', '1400,950', '--window-pos', '40,40']
    current, visits, samples, departed, finished = {}, [], [], {}, {}
    teleports = collisions = 0
    traci.start(command)
    try:
        if gui:
            for bus in ('bus_01', 'bus_02'):
                for i in range(args.capacity):
                    traci.poi.add(f'{bus}_cell_{i+1}', 0, 0, (180, 180, 180, 255),
                                  width=5, height=5, layer=20)
        while traci.simulation.getMinExpectedNumber() > 0:
            traci.simulationStep()
            # SUMO stop-output timestamps refer to the start of the completed step.
            now = traci.simulation.getTime() - traci.simulation.getDeltaT()
            if now > 2400:
                raise RuntimeError('Simulation exceeded 2400 seconds; inspect traffic and stops')
            teleports += traci.simulation.getStartingTeleportNumber()
            collisions += traci.simulation.getCollidingVehiclesNumber()
            lockers.advance(now)
            for bus in traci.simulation.getDepartedIDList():
                if bus.startswith('bus_'):
                    departed[bus] = now
            for bus in traci.simulation.getArrivedIDList():
                if bus.startswith('bus_'):
                    finished[bus] = now
                    if gui:
                        for i in range(args.capacity):
                            traci.poi.remove(f'{bus}_cell_{i+1}')
            for bus in sorted(b for b in traci.vehicle.getIDList() if b.startswith('bus_')):
                stopped = traci.vehicle.isAtBusStop(bus)
                sid = None
                if stopped:
                    stops = traci.vehicle.getStops(bus)
                    if not stops:
                        raise RuntimeError(f'{bus}: stop state without stop data')
                    sid = stops[0].stoppingPlaceID
                previous = current.get(bus)
                if previous and sid != previous['stop']:
                    previous['departure'] = now
                    visits.append(previous)
                    del current[bus]
                if sid and bus not in current:
                    handling = lockers.visit(bus, sid, now)
                    traci.vehicle.setBusStop(bus, sid, duration=15 + handling)
                    current[bus] = dict(bus=bus, stop=sid, arrival=now,
                                        departure=None, handling_seconds=handling)
                count = lockers.occupancy(bus)
                traci.vehicle.setParameter(bus, 'locker.occupied', str(count))
                traci.vehicle.setParameter(bus, 'locker.capacity', str(args.capacity))
                traci.vehicle.setColor(bus, (125 + int(100 * count / args.capacity),
                                            30 + int(100 * (1 - count / args.capacity)), 60, 255))
                x, y = traci.vehicle.getPosition(bus)
                if gui:
                    for i in range(args.capacity):
                        pid = f'{bus}_cell_{i+1}'
                        traci.poi.setPosition(pid, x + (i - args.capacity / 2) * 6, y + 16)
                        traci.poi.setColor(pid, (237, 169, 43, 255) if i < count else (190, 202, 209, 255))
                samples.append(dict(time=now, bus=bus, x=round(x, 2), y=round(y, 2),
                                    speed=round(traci.vehicle.getSpeed(bus), 3), occupied=count,
                                    stop=sid or '', parcels=';'.join(sorted(lockers.cells.get(bus, [])))))
        lockers.advance(traci.simulation.getTime())
    finally:
        traci.close()
    if len(finished) != 2 or current or lockers.pending:
        raise RuntimeError('Incomplete bus trips or unfinished handovers')
    if any(lockers.occupancy(bus) for bus in finished):
        raise RuntimeError('Parcels remained onboard after depot return')
    if any(o.status in ('waiting', 'loading', 'onboard', 'missed_pickup') for o in orders):
        raise RuntimeError('An order has no final outcome')
    events = sorted(lockers.events, key=lambda row: row['time'])
    write_csv(output / 'events.csv', events, ['time', 'bus', 'order', 'service', 'event', 'stop', 'occupied', 'reason'])
    write_csv(output / 'orders.csv', [asdict(o) for o in orders], list(Order.__dataclass_fields__))
    write_csv(output / 'samples.csv', samples, ['time', 'bus', 'x', 'y', 'speed', 'occupied', 'stop', 'parcels'])
    write_csv(output / 'stops.csv', visits, ['bus', 'stop', 'arrival', 'departure', 'handling_seconds'])
    trips = [t for t in ET.parse(output / 'tripinfo.xml').getroot()
             if t.tag == 'tripinfo' and t.get('id', '').startswith('bus_')]
    durations = {t.get('id'): float(t.get('duration')) for t in trips}
    loaded = {e['order']: e['time'] for e in events if e['event'] == 'loaded'}
    occupied_cell_seconds = sum(e['time'] - loaded[e['order']] for e in events
                                if e['event'] in ('delivered', 'returned'))
    status = Counter(o.status for o in orders)
    result = dict(buses_completed=len(trips), orders=len(orders),
                  delivered=status['delivered'], returned=status['returned'],
                  rejected_capacity=status['rejected_capacity'], missed_loading=status['missed_loading'],
                  missed_pickups=sum(e['event'] == 'missed_pickup' for e in events),
                  late_deliveries=sum(o.lateness > 0 for o in orders),
                  mean_delivery_lateness_seconds=round(statistics.mean(
                      [o.lateness for o in orders if o.status == 'delivered']) if status['delivered'] else 0, 2),
                  peak_occupied=max((s['occupied'] for s in samples), default=0),
                  occupied_cell_seconds=round(occupied_cell_seconds, 6),
                  time_weighted_locker_utilization=round(occupied_cell_seconds /
                                                        (sum(durations.values()) * args.capacity), 4),
                  total_handling_seconds=sum(s['handling_seconds'] for s in visits),
                  trip_seconds=durations, teleports=teleports, collisions=collisions)
    (output / 'metrics.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    return result


def main():
    parser = argparse.ArgumentParser(description='McMaster campus SUMO bus-locker demonstration')
    parser.add_argument('--gui', action='store_true', help='show buses and moving locker-cell markers')
    parser.add_argument('--compare', action='store_true', help='also run identical traffic without parcels')
    parser.add_argument('--capacity', type=int, default=4, help='locker cells per bus')
    parser.add_argument('--load-seconds', type=float, default=8)
    parser.add_argument('--collect-seconds', type=float, default=12)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--delay', type=int, default=60, help='GUI milliseconds per simulated second')
    parser.add_argument('--output', type=Path, default=ROOT / 'results/output')
    parser.add_argument('--orders', type=Path, default=DATA / 'orders.json')
    parser.add_argument('--rebuild', action='store_true', help='rebuild network from bundled OSM snapshot')
    args = parser.parse_args()
    args.output = args.output.resolve()
    if args.capacity < 1 or args.delay < 0:
        parser.error('capacity must be positive and delay must be non-negative')
    LockerSystem([], args.capacity, args.load_seconds, args.collect_seconds)
    read_orders(args.orders)
    scenario = build(args.rebuild)
    results = dict(scenario=scenario['label'], seed=args.seed, capacity=args.capacity,
                   load_seconds=args.load_seconds, collect_seconds=args.collect_seconds)
    if args.compare:
        results['baseline'] = run(args, 'baseline')
    results['locker'] = run(args, 'locker')
    if args.compare:
        added = {bus: duration - results['baseline']['trip_seconds'][bus]
                 for bus, duration in results['locker']['trip_seconds'].items()}
        results['comparison'] = dict(added_trip_seconds=added,
                                     mean_added_trip_seconds=round(statistics.mean(added.values()), 2))
    (args.output / 'summary.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
    from render_result import render
    render(args.output, scenario, results)
    print(json.dumps(results, indent=2))
    print(f'Outputs: {args.output}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
