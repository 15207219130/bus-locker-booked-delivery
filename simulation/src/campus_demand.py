"""Build mixed traffic from an archived HSR timetable and explicit demand scenarios."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
import csv
from datetime import datetime
import io
import json
from pathlib import Path
import random
import xml.etree.ElementTree as ET
import zipfile

import sumolib
import sumolib.route
import traci
from scenario import ROOT, save_xml, binary
from operations import OperationSettings, DutySchedule

AREA = ROOT / 'data/networks/campus'
BEGIN, END = 28800, 32400
SERVICE_DATE = '20261106'
DEMAND = {
    'low': dict(cars=180, walkers=120, passengers_per_bus=2),
    'medium': dict(cars=600, walkers=600, passengers_per_bus=8),
    'high': dict(cars=1200, walkers=1800, passengers_per_bus=20),
}


def seconds(value):
    h, m, s = map(int, value.strip().split(':'))
    return h * 3600 + m * 60 + s


def gtfs_data():
    with zipfile.ZipFile(ROOT / 'data/raw/hsr_gtfs.zip') as z:
        def read(name):
            return list(csv.DictReader(io.StringIO(z.read(name).decode('utf-8-sig'))))
        calendar, exceptions = read('calendar.txt'), read('calendar_dates.txt')
        weekday = datetime.strptime(SERVICE_DATE, '%Y%m%d').strftime('%A').lower()
        active = {r['service_id'] for r in calendar if r['start_date'] <= SERVICE_DATE <= r['end_date']
                  and r[weekday] == '1'}
        for row in exceptions:
            if row['date'] == SERVICE_DATE:
                if row['exception_type'] == '1':
                    active.add(row['service_id'])
                else:
                    active.discard(row['service_id'])
        trips = {t['trip_id']: t for t in read('trips.txt') if t['service_id'] in active}
        stop_times = defaultdict(list)
        for row in read('stop_times.txt'):
            if row['trip_id'] in trips:
                stop_times[row['trip_id']].append(row)
        for rows in stop_times.values():
            rows.sort(key=lambda r: int(r['stop_sequence']))
        return trips, stop_times, {s['stop_id']: s for s in read('stops.txt')}


def build_scenario(folder, demand='medium', seed=42, cars=None, walkers=None, passengers=None, operations=None):
    operations = (operations or OperationSettings()).validate()
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    settings = dict(DEMAND[demand])
    for key, value in [('cars', cars), ('walkers', walkers), ('passengers_per_bus', passengers)]:
        if value is not None:
            if value < 0:
                raise ValueError('demand counts cannot be negative')
            settings[key] = value
    rng = random.Random(seed)
    net = sumolib.net.readNet(str(AREA / 'area.net.xml'))
    imported = ET.parse(AREA / 'hsr.rou.xml').getroot()
    used_routes = {v.get('route') for v in imported.findall('vehicle')}
    patterns = {r.get('id'): r for r in imported.findall('route') if r.get('id') in used_routes}
    additional = ET.parse(AREA / 'hsr.add.xml').getroot()
    used_stops = {s.get('busStop') for p in patterns.values() for s in p.findall('stop')}
    for s in list(additional):
        if s.tag == 'busStop' and s.get('id') not in used_stops:
            additional.remove(s)
    stops = {s.get('id'): s for s in additional.findall('busStop')}
    trips, timetable, gtfs_stops = gtfs_data()
    expected = {}
    for tid, rows in timetable.items():
        hits = [r for r in rows if BEGIN <= seconds(r['departure_time']) <= END
                and -79.932 <= float(gtfs_stops[r['stop_id']]['stop_lon']) <= -79.908
                and 43.253 <= float(gtfs_stops[r['stop_id']]['stop_lat']) <= 43.269]
        if hits:
            expected[tid] = hits
    imported_ids = {v.get('id').rsplit('.', 1)[0] for v in imported.findall('vehicle')}
    # gtfs2pt omits traces with only one in-window stop, including B-Line express
    # services. Map their published GTFS shapes so those buses remain in traffic.
    with zipfile.ZipFile(ROOT / 'data/raw/hsr_gtfs.zip') as z:
        route_names = {r['route_id']: r['route_short_name'] for r in
                       csv.DictReader(io.StringIO(z.read('routes.txt').decode('utf-8-sig')))}
        shape_rows = defaultdict(list)
        wanted = {trips[tid]['shape_id'] for tid in set(expected) - imported_ids}
        for r in csv.DictReader(io.StringIO(z.read('shapes.txt').decode('utf-8-sig'))):
            if r['shape_id'] in wanted:
                shape_rows[r['shape_id']].append(r)
    shape_cache, supplemental = {}, []
    for tid in sorted(set(expected) - imported_ids):
        shape_id = trips[tid]['shape_id']
        if shape_id not in shape_cache:
            coords = [(float(r['shape_pt_lon']), float(r['shape_pt_lat'])) for r in
                      sorted(shape_rows[shape_id], key=lambda r: int(r['shape_pt_sequence']))]
            trace = [net.convertLonLat2XY(x, y) for x, y in coords
                     if -79.932 <= x <= -79.908 and 43.253 <= y <= 43.269]
            shape_cache[shape_id] = sumolib.route.mapTrace(trace, net, 50, vClass='bus', fillGaps=1000)
        mapped = shape_cache[shape_id]
        if not mapped:
            raise RuntimeError(f'Unable to map single-stop GTFS shape {tid}')
        pattern = ET.Element('route', id=tid, edges=' '.join(e.getID() for e in mapped))
        for source in expected[tid]:
            raw_sid = source['stop_id']
            sid = f'gtfs_{raw_sid}#shape{shape_id}'
            if sid not in stops:
                src = gtfs_stops[raw_sid]
                point = net.convertLonLat2XY(float(src['stop_lon']), float(src['stop_lat']))
                candidates = [(sumolib.geomhelper.distancePointToPolygon(point, lane.getShape()), lane)
                              for e in mapped for lane in e.getLanes()
                              if lane.allows('bus') and lane.getLength() >= 20]
                distance, lane = min(candidates, key=lambda item: item[0])
                if distance > 100:
                    raise RuntimeError(f'GTFS stop too far from matched shape: {tid}')
                pos = sumolib.geomhelper.polygonOffsetWithMinimumDistanceToPoint(point, lane.getShape())
                end = min(lane.getLength() - 1, max(16, pos))
                stops[sid] = ET.SubElement(additional, 'busStop', id=sid, lane=lane.getID(),
                                          startPos=str(end - 15), endPos=str(end), name=src['stop_name'])
            ET.SubElement(pattern, 'stop', busStop=sid)
        patterns[tid] = pattern
        v = ET.SubElement(imported, 'vehicle', id=tid + '.0', route=tid)
        ET.SubElement(v, 'param', key='gtfs.route_name', value=route_names[trips[tid]['route_id']])
        supplemental.append(tid)
    # The importer can place stops on tiny junction fragments. Use a nearby long
    # lane shared by every affected route, keeping the mapped direction intact.
    relocations = []
    for sid, stop in stops.items():
        lane = net.getLane(stop.get('lane'))
        if lane.getLength() < 16:
            affected = [p for p in patterns.values() if any(s.get('busStop') == sid for s in p.findall('stop'))]
            # A trace with one mapped stop has no approach road. It inherits the
            # stop's replacement edge below, rather than constraining placement.
            common = set.intersection(*(set(p.get('edges').split()) for p in affected
                                        if len(p.get('edges').split()) > 1))
            src = gtfs_stops[sid.removeprefix('gtfs_').split('#')[0]]
            point = net.convertLonLat2XY(float(src['stop_lon']), float(src['stop_lat']))
            candidates = []
            for eid in common:
                e = net.getEdge(eid)
                for candidate in e.getLanes():
                    if candidate.allows('bus') and candidate.getLength() >= 20:
                        dist = sumolib.geomhelper.distancePointToPolygon(point, candidate.getShape())
                        candidates.append((dist, candidate))
            dist, lane = min(candidates, key=lambda item: item[0])
            if dist > 100:
                raise RuntimeError(f'No physically suitable lane near {sid}')
            offset = sumolib.geomhelper.polygonOffsetWithMinimumDistanceToPoint(point, lane.getShape())
            end = min(lane.getLength() - 1, max(16, offset))
            relocations.append(dict(stop=sid, from_lane=stop.get('lane'), to_lane=lane.getID(), distance_m=round(dist, 2)))
            stop.set('lane', lane.getID())
            stop.set('startPos', str(end - 15))
            stop.set('endPos', str(end))
            for p in affected:
                if len(p.get('edges').split()) == 1:
                    p.set('edges', lane.getEdge().getID())
        stop.set('personCapacity', '100')
    osm = ET.parse(AREA / 'area.osm.xml').getroot()
    osm_nodes = {n.get('id'): (float(n.get('lon')), float(n.get('lat'))) for n in osm.findall('node')}
    for way in osm.findall('way'):
        tags = {t.get('k'): t.get('v') for t in way.findall('tag')}
        if 'building' not in tags:
            continue
        points = [osm_nodes[n.get('ref')] for n in way.findall('nd') if n.get('ref') in osm_nodes]
        if len(points) < 3 or not all(-79.924 < x < -79.915 and 43.259 < y < 43.266 for x, y in points):
            continue
        shape = ' '.join(f'{x:.2f},{y:.2f}' for x, y in (net.convertLonLat2XY(*p) for p in points))
        ET.SubElement(additional, 'poly', id='building_' + way.get('id'), type=tags.get('name', 'building'),
                      shape=shape, color='0.81,0.80,0.75', fill='true', layer='-2')
    save_xml(additional, folder / 'stops.add.xml')
    routes = ET.Element('routes')
    bus_type = ET.SubElement(routes, 'vType', id='hsr_bus', vClass='bus', guiShape='bus', length='12',
                  maxSpeed='22.22', personCapacity=str(operations.passenger_capacity), boardingDuration='3', loadingDuration='2',
                  color='0.48,0.06,0.20')
    ET.SubElement(routes, 'vType', **dict(bus_type.attrib, id='hsr_locker_bus',
                  personCapacity=str(operations.passenger_capacity - operations.displaced_capacity)))
    ET.SubElement(routes, 'vType', id='private_car', vClass='passenger', guiShape='passenger',
                  sigma='0.5', color='0.25,0.45,0.65')
    ET.SubElement(routes, 'vType', id='walker', vClass='pedestrian', maxSpeed='1.4',
                  color='0.1,0.65,0.35')
    ET.SubElement(routes, 'vType', id='rider', vClass='pedestrian', maxSpeed='1.3',
                  color='0.95,0.65,0.1')
    ET.SubElement(routes, 'vType', id='customer', vClass='pedestrian', maxSpeed='1.3',
                  color='0.65,0.1,0.85')
    elements, buses, audit, passenger_manifest = [], {}, [], {}
    for vehicle in imported.findall('vehicle'):
        tid = vehicle.get('id').rsplit('.', 1)[0]
        if tid not in trips:
            raise RuntimeError(f'Inactive GTFS service: {tid}')
        pattern = patterns[vehicle.get('route')]
        selected = []
        cursor = 0
        for mapped in pattern.findall('stop'):
            sid = mapped.get('busStop')
            match = next((i for i in range(cursor, len(timetable[tid]))
                          if timetable[tid][i]['stop_id'] == sid.removeprefix('gtfs_').split('#')[0]
                          and BEGIN <= seconds(timetable[tid][i]['departure_time']) <= END), None)
            if match is None:
                raise RuntimeError(f'Cannot match imported stop to published timetable: {tid}/{sid}')
            source = timetable[tid][match]
            cursor = match + 1
            selected.append(dict(id=sid, arrival=seconds(source['arrival_time']),
                                 departure=seconds(source['departure_time'])))
        if not selected:
            raise RuntimeError(f'Bus {tid} has no mapped stops')
        bid = 'hsr_' + tid
        first = stops[selected[0]['id']]
        first_edge = net.getLane(first.get('lane')).getEdge().getID()
        edge_ids = pattern.get('edges').split()
        edge_ids = edge_ids[edge_ids.index(first_edge):]
        last = stops[selected[-1]['id']]
        last_edge = net.getLane(last.get('lane')).getEdge().getID()
        edge_ids = edge_ids[:len(edge_ids) - edge_ids[::-1].index(last_edge)]
        depart = selected[0]['departure'] - 10
        for s in selected:
            audit.append(dict(bus=bid, stop=s['id'], mapped_departure=s['departure'],
                              gtfs_departure=s['departure']))
        # The controller inserts each trip only when its physical bus is available.
        line = next(p.get('value') for p in vehicle.findall('param') if p.get('key') == 'gtfs.route_name')
        buses[bid] = dict(trip_id=tid, block_id=trips[tid].get('block_id') or bid,
                         line=line, depart=depart, stops=selected, edges=edge_ids,
                         depart_pos=float(first.get('endPos')),
                         arrival_pos=min(net.getEdge(last_edge).getLength() - .1,
                                         float(last.get('endPos')) + 1), upstream_delay=0)
        for i in range(operations.initial_passengers):
            pid = f'initial_{tid}_{i}'
            dest = rng.choice(selected)
            passenger_manifest[pid] = dict(bus=bid, origin='upstream', destination=dest['id'], initial=True)
        if len(selected) >= 2:
            for i in range(settings['passengers_per_bus']):
                oi = rng.randrange(len(selected) - 1)
                origin, dest = selected[oi], rng.choice(selected[oi + 1:])
                lane = net.getLane(stops[origin['id']].get('lane'))
                edge = lane.getEdge().getID()
                pid = f'passenger_{tid}_{i}'
                t = origin['departure'] - rng.randint(35, 110)
                person = ET.Element('person', id=pid, type='rider', depart=str(t),
                                    departPos=stops[origin['id']].get('startPos'))
                ET.SubElement(person, 'walk', **{'from': edge, 'busStop': origin['id']})
                ET.SubElement(person, 'ride', busStop=dest['id'], lines=bid)
                elements.append((t, person))
                passenger_manifest[pid] = dict(bus=bid, origin=origin['id'], destination=dest['id'], initial=False)
    duty = DutySchedule(buses, operations.recovery_seconds)
    delay_rng = random.Random(seed + 101)
    for bid in sorted(buses):
        if bid not in duty.predecessor:
            buses[bid]['upstream_delay'] = round(delay_rng.uniform(0, operations.upstream_delay_max))
    # Seeded car OD demand on surrounding public streets; SUMO passenger permissions
    # prevent private cars from using the bus-only University Avenue core.
    gateways = ['197566130#1', '-499593768#0', '156268076#5', '-156268076#5',
                '-23122267#11', '23122267#10', '-23122342#1', '23122342#0',
                '-5190990#4', '5190990#4', '150872235', '150872234#0']
    gateways = [net.getEdge(e) for e in gateways if net.hasEdge(e) and net.getEdge(e).allows('passenger')]
    car_paths = []
    for a in gateways:
        for b in gateways:
            if a == b:
                continue
            path, length = net.getShortestPath(a, b, vClass='passenger')
            if path and 350 < length < 5000:
                car_paths.append(' '.join(e.getID() for e in path))
    if not car_paths:
        raise RuntimeError('No legal private-car routes')
    for i in range(settings['cars']):
        t = BEGIN + rng.uniform(0, 3600)
        car = ET.Element('vehicle', id=f'car_{i}', type='private_car', depart=f'{t:.2f}',
                         departLane='best', departSpeed='max')
        ET.SubElement(car, 'route', edges=rng.choice(car_paths))
        elements.append((t, car))
    # Select walk OD pairs inside campus. Pedestrians use SUMO walkingareas and
    # crossing links; class-change pulses are deliberately scenario inputs.
    foot_edges = []
    for e in net.getEdges():
        if e.allows('pedestrian') and e.getLength() > 15:
            lon, lat = net.convertXY2LonLat(*e.getShape()[len(e.getShape()) // 2])
            if -79.923 < lon < -79.915 and 43.259 < lat < 43.265:
                foot_edges.append(e)
    walk_paths = []
    # Verify each OD with SUMO's actual pedestrian router, which understands
    # two-way walking, sidewalk access, crossings and walkingarea connections.
    traci.start([binary('sumo'), '-n', str(AREA / 'area.net.xml'), '--no-step-log', 'true',
                 '--duration-log.disable', 'true', '--error-log', str(folder / 'pedestrian_routing.log')],
                label='pedestrian_router')
    connection = traci.getConnection('pedestrian_router')
    rejected_walk_pairs = 0
    try:
        for _ in range(1200):
            a, b = rng.sample(foot_edges, 2)
            ax, ay = a.getShape()[0]
            bx, by = b.getShape()[0]
            distance = ((ax - bx) ** 2 + (ay - by) ** 2) ** .5
            if 80 < distance < 450:
                stages = connection.simulation.findIntermodalRoute(
                    a.getID(), b.getID(), modes='', pType='DEFAULT_PEDTYPE')
                if stages:
                    walk_paths.append((a.getID(), b.getID()))
                else:
                    rejected_walk_pairs += 1
            if len(walk_paths) >= 80:
                break
    finally:
        connection.close()
    if not walk_paths:
        raise RuntimeError('No connected campus pedestrian paths')
    for i in range(settings['walkers']):
        if rng.random() < .6:
            t = BEGIN + rng.choice([0, 1800]) + rng.uniform(0, 300)
        else:
            t = BEGIN + rng.uniform(0, 3600)
        person = ET.Element('person', id=f'walk_{i}', type='walker', depart=f'{t:.2f}')
        a, b = rng.choice(walk_paths)
        ET.SubElement(person, 'walk', **{'from': a, 'to': b})
        elements.append((t, person))
    for _, element in sorted(elements, key=lambda item: item[0]):
        routes.append(element)
    save_xml(routes, folder / 'traffic.rou.xml')
    gui = ET.Element('viewsettings')
    scheme = ET.SubElement(gui, 'scheme', name='campus_multimodal')
    ET.SubElement(scheme, 'background', backgroundColor='245,244,239')
    ET.SubElement(scheme, 'vehicles', vehicleMode='0', vehicleQuality='2', vehicle_exaggeration='1.5')
    ET.SubElement(scheme, 'persons', personMode='0', personQuality='2', person_exaggeration='3', person_minSize='2')
    ET.SubElement(gui, 'viewport', zoom='300', x=str(net.convertLonLat2XY(-79.9186, 43.2608)[0]),
                  y=str(net.convertLonLat2XY(-79.9186, 43.2608)[1]))
    save_xml(gui, folder / 'view.xml')
    cfg = ET.Element('configuration')
    inputs = ET.SubElement(cfg, 'input')
    ET.SubElement(inputs, 'net-file', value=str((AREA / 'area.net.xml').resolve()))
    ET.SubElement(inputs, 'route-files', value='traffic.rou.xml')
    ET.SubElement(inputs, 'additional-files', value='stops.add.xml')
    timing = ET.SubElement(cfg, 'time')
    ET.SubElement(timing, 'begin', value=str(BEGIN - 300))
    ET.SubElement(timing, 'step-length', value='1')
    guisettings = ET.SubElement(cfg, 'gui_only')
    ET.SubElement(guisettings, 'gui-settings-file', value='view.xml')
    save_xml(cfg, folder / 'campus.sumocfg')
    crossings = sum(e.get('function') == 'crossing' for e in ET.parse(AREA / 'area.net.xml').getroot().findall('edge'))
    metadata = dict(service_date='2026-11-06', period='08:00–09:00 America/Toronto',
                    timetable_source='https://opendata.hamilton.ca/GTFS-Static/google_transit.zip',
                    feed_version='2026 Fall_20261001', scheduled_buses=len(buses),
                    routes=sorted({b['line'] for b in buses.values()}),
                    expected_gtfs_trips=len(expected), shape_mapped_single_stop_trips=supplemental,
                    unmapped_trips=sorted(set(expected) - {b['trip_id'] for b in buses.values()}),
                    private_vehicles=settings['cars'], walking_pedestrians=settings['walkers'],
                    transit_passengers=len(passenger_manifest), demand_profile=demand, demand=settings,
                    initial_passengers=sum(p['initial'] for p in passenger_manifest.values()),
                    physical_buses=len({b['block_id'] for b in buses.values()}),
                    continuing_trips=len(duty.predecessor), operations=asdict(operations),
                    stop_geometry={sid: dict(edge=net.getLane(s.get('lane')).getEdge().getID(),
                                            start=float(s.get('startPos')), end=float(s.get('endPos')))
                                   for sid, s in stops.items()},
                    seed=seed, crossings=crossings, stop_relocations=relocations,
                    rejected_disconnected_walk_pairs=rejected_walk_pairs,
                    schedule_audit=audit, buses=buses, passenger_manifest=passenger_manifest,
                    assumptions=dict(demand='Scenario counts, not observed counts',
                        boarding='Synthetic OD pairs across modeled stops, plus initial onboard riders; 3 seconds boarding, configurable alighting time and capacity displaced by lockers',
                        bus_boundary='GTFS block continuity across campus segments; seeded initial upstream delay; outside-area travel approximated by timetable gap less configurable recovery, not microsimulated',
                        routing='SUMO GTFS mapper routes between stops; road alignment is not field-validated',
                        crossings='OSM crossings plus SUMO-inferred crossings/sidewalks; signals are uncalibrated',
                        pedestrian_model='SUMO striping; 34% oncoming reservation on paths and 50% at junctions',
                        operator='HSR only; GO Transit and McMaster shuttles are not imported',
                        parcel='Synthetic orders; physical customer walks and arrival queues; configurable shared or separate passenger access, with bounded waiting for late customers',
                        traffic='Private cars on legal approach-road OD paths; parking search and pickup/drop-off are not modeled'))
    (folder / 'scenario.json').write_text(json.dumps(metadata, indent=2), encoding='utf-8')
    return metadata
