"""Build a hypothetical campus shuttle on the bundled OpenStreetMap network."""
from pathlib import Path
import json
import subprocess
import xml.etree.ElementTree as ET

import sumo
import sumolib

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data/networks/demo'
STOPS = [
    ('depot', 'Demo depot / College Crescent', '259698065'),
    ('engineering', 'Engineering / College Crescent', '499593772#1'),
    ('health', 'Health Sciences / University Avenue', '498469725'),
    ('student_centre', 'Student Centre / Scholars Road', '23122368'),
    ('west_campus', 'West campus / Scholars Road', '23122391#2'),
    ('depot_return', 'Return to demo depot', '259698065'),
]


def binary(name):
    path = Path(sumo.SUMO_HOME) / 'bin' / (name + '.exe')
    return str(path if path.exists() else Path(sumo.SUMO_HOME) / 'bin' / name)


def save_xml(root, path):
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)


def build(rebuild=False):
    if rebuild or not (DATA / 'campus.net.xml').exists():
        subprocess.run([binary('netconvert'), '--osm-files', str(DATA / 'campus.osm.xml'),
                        '--type-files', str(DATA / 'campus.typ.xml'),
                        '--output-file', str(DATA / 'campus.net.xml'),
                        '--keep-edges.by-vclass', 'bus,delivery', '--remove-edges.isolated',
                        '--geometry.remove', '--junctions.join', '--tls.discard-simple',
                        '--output.street-names', 'true', '--no-warnings', 'true'], check=True)
    net = sumolib.net.readNet(str(DATA / 'campus.net.xml'))
    route = [net.getEdge(STOPS[0][2])]
    for _, _, eid in STOPS[1:]:
        path, _ = net.getShortestPath(route[-1], net.getEdge(eid), vClass='bus')
        if not path:
            raise RuntimeError(f'No campus bus path to {eid}')
        route.extend(path[1:])
    additional = ET.Element('additional')
    for i, edge in enumerate(route):
        shape = ' '.join(f'{x:.2f},{y:.2f}' for x, y in edge.getShape())
        ET.SubElement(additional, 'poly', id=f'route_{i}', shape=shape,
                      color='0.08,0.49,0.50', fill='false', lineWidth='1.5', layer='1')
    stop_info = []
    for i, (sid, name, eid) in enumerate(STOPS):
        edge = net.getEdge(eid)
        lane = next(l for l in edge.getLanes() if l.allows('bus'))
        end = max(20, min(edge.getLength() - 2, edge.getLength() * .72))
        ET.SubElement(additional, 'busStop', id=sid, name=name, lane=lane.getID(),
                      startPos=f'{end - 16:.2f}', endPos=f'{end:.2f}',
                      color='0.15,0.65,0.58', lines='CAMPUS-DEMO')
        x, y = sumolib.geomhelper.positionAtShapeOffset(lane.getShape(), end)
        stop_info.append(dict(id=sid, name=name, edge=eid, x=x, y=y, end=end))
        if sid != 'depot_return':
            short_name = ['Depot', 'Engineering', 'Health Sciences', 'Student Centre', 'West campus'][i]
            ET.SubElement(additional, 'poi', id=f'label_{sid}', type=f'{i + 1}. {short_name}', x=str(x + 9),
                          y=str(y + 9), color='0.48,0.06,0.20', layer='10', width='5', height='5')
    osm = ET.parse(DATA / 'campus.osm.xml').getroot()
    nodes = {n.get('id'): (float(n.get('lon')), float(n.get('lat')))
             for n in osm.findall('node')}
    for way in osm.findall('way'):
        tags = {tag.get('k'): tag.get('v') for tag in way.findall('tag')}
        if 'building' not in tags:
            continue
        points = [nodes[n.get('ref')] for n in way.findall('nd') if n.get('ref') in nodes]
        if len(points) < 3 or not all(-79.924 < x < -79.915 and 43.259 < y < 43.266 for x, y in points):
            continue
        shape = ' '.join(f'{x:.2f},{y:.2f}' for x, y in
                         (net.convertLonLat2XY(*p) for p in points))
        ET.SubElement(additional, 'poly', id='building_' + way.get('id'),
                      type=tags.get('name', 'building'), shape=shape,
                      color='0.79,0.78,0.73', fill='true', layer='-2')
    save_xml(additional, DATA / 'campus.add.xml')
    routes = ET.Element('routes')
    ET.SubElement(routes, 'vType', id='campus_bus', vClass='bus', guiShape='bus',
                  length='10', maxSpeed='8.33', accel='1.2', decel='3', sigma='0',
                  personCapacity='45', color='0.48,0.06,0.20')
    ET.SubElement(routes, 'vType', id='service_vehicle', vClass='delivery',
                  guiShape='delivery', maxSpeed='7', sigma='0', color='0.65,0.7,0.75')
    ET.SubElement(routes, 'route', id='campus_loop', edges=' '.join(e.getID() for e in route))
    departures = [(0, 'bus_01', 'campus_bus'), (60, 'bus_02', 'campus_bus')]
    departures += [(t, f'service_{t:03d}', 'service_vehicle') for t in range(20, 300, 25)]
    for depart, vid, kind in sorted(departures):
        vehicle = ET.SubElement(routes, 'vehicle', id=vid, type=kind, route='campus_loop',
                                depart=str(depart), departSpeed='0', departLane='best')
        if kind == 'campus_bus':
            for sid, _, _ in STOPS:
                ET.SubElement(vehicle, 'stop', busStop=sid, duration='15')
    save_xml(routes, DATA / 'campus.rou.xml')
    gui = ET.Element('viewsettings')
    scheme = ET.SubElement(gui, 'scheme', name='campus_demo')
    ET.SubElement(scheme, 'background', backgroundColor='245,244,239')
    ET.SubElement(scheme, 'vehicles', vehicleMode='0', vehicleQuality='2',
                  vehicleExaggeration='1.5', vehicleName_show='false')
    ET.SubElement(scheme, 'pois', poiType_show='true', poiType_size='100',
                  poiType_constantSize='true', poiType_color='95,20,45',
                  poiType_bgColor='255,255,255,210', poiName_show='false')
    ET.SubElement(scheme, 'polys', polyName_show='false')
    ET.SubElement(gui, 'delay', value='60')
    route_points = [p for e in route for p in e.getShape()]
    ET.SubElement(gui, 'viewport', zoom='260',
                  x=str((min(p[0] for p in route_points) + max(p[0] for p in route_points)) / 2),
                  y=str((min(p[1] for p in route_points) + max(p[1] for p in route_points)) / 2))
    save_xml(gui, DATA / 'campus.gui.xml')
    cfg = ET.Element('configuration')
    inp = ET.SubElement(cfg, 'input')
    for tag, value in [('net-file', 'campus.net.xml'), ('route-files', 'campus.rou.xml'),
                       ('additional-files', 'campus.add.xml')]:
        ET.SubElement(inp, tag, value=value)
    time = ET.SubElement(cfg, 'time')
    ET.SubElement(time, 'step-length', value='1')
    settings = ET.SubElement(cfg, 'gui_only')
    ET.SubElement(settings, 'gui-settings-file', value='campus.gui.xml')
    save_xml(cfg, DATA / 'campus.sumocfg')
    metadata = dict(label='Hypothetical McMaster campus bus-locker demo',
                    map_source='https://www.openstreetmap.org/copyright',
                    map_download_date='2026-11-06',
                    map_bbox=[-79.925, 43.258, -79.912, 43.267],
                    campus_reference='https://discover.mcmaster.ca/map/',
                    operating_inputs='Synthetic stops, depot, timetable, demand and handling times',
                    service_road_access='Demo shuttle permitted on campus service roads in simulation',
                    passenger_service='Fixed 15-second base dwell; individual passengers not simulated',
                    handling='Serial handovers added to base dwell; no-show causes no extra waiting',
                    recovery='Missed parcels return to depot; no courier dispatch in this demo',
                    base_dwell_seconds=15, stops=stop_info,
                    route=[e.getID() for e in route],
                    route_length_m=round(sum(e.getLength() for e in route), 1))
    (DATA / 'scenario.json').write_text(json.dumps(metadata, indent=2), encoding='utf-8')
    return metadata


if __name__ == '__main__':
    print(json.dumps(build(rebuild=True), indent=2))
