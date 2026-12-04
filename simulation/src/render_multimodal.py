"""Render a compact map and matched-scenario comparison from SUMO outputs."""
from html import escape
import json
import xml.etree.ElementTree as ET

import resvg_py
import sumolib
from campus_demand import AREA


def render(folder, meta, summary):
    net = sumolib.net.readNet(str(AREA / 'area.net.xml'))
    xmin, ymin = net.convertLonLat2XY(-79.925, 43.256)
    xmax, ymax = net.convertLonLat2XY(-79.911, 43.265)
    scale = min(710 / (xmax - xmin), 535 / (ymax - ymin))
    def xy(point):
        x, y = point
        return 60 + (x - xmin) * scale, 145 + (ymax - y) * scale
    height = 1370 if 'policies' in summary else 1190
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="{height}">',
           f'<rect width="1280" height="{height}" fill="#f5f4ef"/>',
           '<style>text{font-family:Segoe UI,Arial,sans-serif;fill:#25323a}.muted{fill:#65717a}</style>']
    def text(x, y, value, size=16, color='#25323a', bold=False):
        svg.append(f'<text x="{x}" y="{y}" font-size="{size}" style="fill:{color};font-weight:{700 if bold else 400}">{escape(str(value))}</text>')
    def line(points, color, width):
        shape = ' '.join(f'{x:.1f},{y:.1f}' for x, y in points)
        svg.append(f'<polyline points="{shape}" fill="none" stroke="{color}" stroke-width="{width}"/>')
    text(40, 45, 'McMaster | Mixed traffic and bus lockers', 29, bold=True)
    text(40, 76, f"Published HSR timetable · {meta['service_date']} · 08:00–09:00 · {meta['demand_profile']} demand scenario", 16, '#65717a')
    svg.append('<rect x="35" y="105" width="760" height="575" rx="18" fill="white"/>')
    svg.append('<defs><clipPath id="map"><rect x="45" y="115" width="740" height="545" rx="12"/></clipPath></defs><g clip-path="url(#map)">')
    for edge in net.getEdges():
        points = [xy(p) for p in edge.getShape()]
        if edge.allows('bus') or edge.allows('passenger'):
            line(points, '#d9dfe2', 2.2)
        elif edge.allows('pedestrian'):
            line(points, '#c7dfcf', .8)
    used = set(e for b in meta['buses'].values() for e in b['edges'])
    for eid in used:
        line([xy(p) for p in net.getEdge(eid).getShape()], '#7a1538', 2.5)
    for stop in ET.parse(folder / 'inputs' / 'stops.add.xml').getroot().findall('busStop'):
        lane = net.getLane(stop.get('lane'))
        point = sumolib.geomhelper.positionAtShapeOffset(lane.getShape(), float(stop.get('endPos')))
        x, y = xy(point)
        svg.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="#e4a33a" stroke="white"/>')
    for lon, lat, label in [(-79.9205,43.263,'McMaster campus'),(-79.916,43.2627,'Sterling St'),
                            (-79.918,43.2583,'Main St W')]:
        x, y = xy(net.convertLonLat2XY(lon, lat))
        text(x, y, label, 14, '#53626b', True)
    svg.append('</g>')
    text(55, 655, 'Roads/pathways: © OpenStreetMap contributors | HSR routes mapped to SUMO', 12, '#65717a')
    text(825, 133, 'INPUTS FOR THE HOUR', 14, '#65717a', True)
    counts = [(meta['scheduled_buses'], 'Published bus trips: 01 / 05 / 10 / 51'),
              (meta['private_vehicles'], 'Private-car departures'),
              (meta['walking_pedestrians'], 'Walking-only pedestrians'),
              (meta['transit_passengers'], 'Passenger journeys, including initial riders')]
    for i, (number, label) in enumerate(counts):
        y = 178 + 83 * i
        text(825, y, number, 32, bold=True)
        text(825, y + 25, label, 13, '#65717a')
    m = summary['locker']
    text(825, 518, 'PARCEL OUTCOMES', 14, '#65717a', True)
    text(825, 552, f"{m['parcels_delivered']} / {m['parcels']} delivered by bus", 23, bold=True)
    text(825, 581, f"{m.get('parcels_delivered_courier', 0)} delivered by outside-area courier", 15)
    text(825, 608, f"{m.get('parcels_on_time', 0)} completed within the order deadline", 15)
    text(825, 635, f"{m.get('parcel_backlog', 0)} orders still in progress", 15)
    text(45, 721, 'Same timetable and traffic demand, with and without parcel handling', 20, bold=True)
    text(45, 756, 'Measure', 15, '#65717a', True)
    text(600, 756, 'Without lockers', 15, '#65717a', True)
    text(840, 756, 'With lockers', 15, '#65717a', True)
    text(1080, 756, 'Difference', 15, '#65717a', True)
    a = summary.get('baseline')
    rows = [('Mean bus stop departure delay', 'mean_bus_departure_delay_seconds'),
            ('Mean private-car time loss', 'mean_car_time_loss_seconds'),
            ('Mean passenger waiting time', 'mean_passenger_wait_seconds'),
            ('Mean walking time loss', 'mean_walking_time_loss_seconds')]
    for i, (label, key) in enumerate(rows):
        y = 789 + 31 * i
        text(45, y, label, 15)
        text(600, y, f'{a[key]:.1f} s' if a else '—', 15)
        text(840, y, f'{m[key]:.1f} s', 15)
        text(1080, y, f'{m[key]-a[key]:+.1f} s' if a else '—', 15)
    text(45, 925, 'Published input: HSR schedule. Scenario inputs: traffic demand, passenger demand, handling times and signals.', 12, '#65717a')
    text(45, 945, 'One seed per comparison. These are demonstration results, not calibrated estimates of campus performance.', 12, '#65717a')
    text(45, 985, f"Access: {m['access_layout']} | Passenger capacity: {m['passenger_capacity']} | "
         f"Physical buses: {m['physical_buses']} | Continuing trips: {m['continuing_trips']}", 17, bold=True)
    text(45, 1017, f"Customer walks completed: {m['customer_walks_completed']} | Handovers: {m['handovers_completed']} | "
         f"Mean customer queue: {m['mean_customer_queue_seconds']:.1f} s", 16)
    text(45, 1049, f"Trips carrying earlier delay: {m['trips_with_carried_delay']} | "
         f"Trips inheriting occupied cells: {m['trips_with_inherited_parcels']} | "
         f"Passengers denied capacity: {m['passengers_denied_capacity']}", 16)
    text(45, 1080, 'Upstream delays, customer arrival times, passenger OD and capacity loss are adjustable scenario assumptions.', 12, '#65717a')
    policy = m.get('parcel_policy', {})
    text(45, 1115, f"Policy: {policy.get('policy', 'balanced')} | Dynamic requests: {m.get('dynamic_requests', 0)} | "
         f"Retried orders: {m.get('orders_retried', 0)} | Recovered by bus: {m.get('recovered_by_bus', 0)}", 17, bold=True)
    text(45, 1146, f"Policy deferrals: {m.get('policy_deferrals', 0)} | Depot returns: {m.get('parcels_returned_to_depot', 0)} | "
         f"Extra stop-time limit: {policy.get('max_extra_dwell', 0):g} s", 16)
    text(45, 1176, 'Courier fallback and depot handling use configurable times outside the road simulation; no courier traffic is claimed.', 12, '#65717a')
    if 'policies' in summary:
        text(45, 1215, 'Same requests and background demand across operating policies', 19, bold=True)
        for x, label in [(45, 'Policy'), (285, 'Bus deliveries'), (495, 'Courier'), (665, 'On time'), (845, 'Bus stop delay'), (1065, 'Passenger wait')]:
            text(x, 1248, label, 14, '#65717a', True)
        for index, (name, result) in enumerate(summary['policies'].items()):
            y = 1280 + index * 30
            for x, value in [(45, name), (285, result['parcels_delivered']), (495, result['parcels_delivered_courier']),
                             (665, result['parcels_on_time']), (845, f"{result['mean_bus_departure_delay_seconds']:.1f} s"),
                             (1065, f"{result['mean_passenger_wait_seconds']:.1f} s")]:
                text(x, y, value, 15)
    svg.append('</svg>')
    data = '\n'.join(svg)
    (folder / 'summary.svg').write_text(data, encoding='utf-8')
    (folder / 'summary.png').write_bytes(resvg_py.svg_to_bytes(svg_string=data))
