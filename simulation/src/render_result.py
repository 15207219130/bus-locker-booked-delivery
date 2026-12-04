"""Export the SUMO route and measured locker occupancy as a standalone SVG."""
import csv
from html import escape
import xml.etree.ElementTree as ET

import sumolib
import resvg_py
from scenario import DATA


def render(output, scenario, results):
    net = sumolib.net.readNet(str(DATA / 'campus.net.xml'))
    route = [net.getEdge(e) for e in scenario['route']]
    points = [p for e in route for p in e.getShape()]
    xmin, xmax = min(x for x, y in points) - 90, max(x for x, y in points) + 90
    ymin, ymax = min(y for x, y in points) - 60, max(y for x, y in points) + 70
    scale = min(710 / (xmax - xmin), 495 / (ymax - ymin))

    def xy(point):
        x, y = point
        return 60 + (x - xmin) * scale, 145 + (ymax - y) * scale

    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="940" viewBox="0 0 1280 940">',
             '<rect width="1280" height="940" fill="#f5f4ef"/>',
             '<style>text{font-family:Segoe UI,Arial,sans-serif;fill:#25323a}.small{font-size:13px}.muted{fill:#64717b}.value{font-size:32px;font-weight:700}</style>']

    def text(x, y, value, size=15, css='', **attrs):
        attr = ' '.join(f'{k.replace("_", "-")}="{v}"' for k, v in attrs.items())
        parts.append(f'<text x="{x}" y="{y}" font-size="{size}" class="{css}" {attr}>{escape(str(value))}</text>')

    def line(coords, color, width=1):
        points_text = ' '.join(f'{x:.1f},{y:.1f}' for x, y in coords)
        parts.append(f'<polyline points="{points_text}" fill="none" stroke="{color}" stroke-width="{width}" stroke-linejoin="round"/>')

    text(40, 44, 'McMaster campus | Bus + locker demo', 28, font_weight='700')
    text(40, 74, 'SUMO road simulation · 2 buses · instant + scheduled parcels · hypothetical service', 15, 'muted')
    parts.append('<rect x="35" y="105" width="760" height="540" rx="18" fill="white"/>')
    parts.append('<defs><clipPath id="map"><rect x="45" y="115" width="740" height="520" rx="12"/></clipPath></defs><g clip-path="url(#map)">')
    for poly in ET.parse(DATA / 'campus.add.xml').getroot().findall('poly'):
        if not poly.get('id').startswith('building_'):
            continue
        coords = [xy(tuple(map(float, p.split(',')))) for p in poly.get('shape').split()]
        shape = ' '.join(f'{x:.1f},{y:.1f}' for x, y in coords)
        parts.append(f'<polygon points="{shape}" fill="#e7e5df" stroke="#d4d3cd" stroke-width="0.6"/>')
    for edge in net.getEdges():
        line([xy(p) for p in edge.getShape()], '#d6dce0', 3)
    for edge in route:
        line([xy(p) for p in edge.getShape()], '#147d80', 5)
    for i, stop in enumerate(scenario['stops'][:-1]):
        x, y = xy((stop['x'], stop['y']))
        parts.append(f'<circle cx="{x}" cy="{y}" r="13" fill="#7a1538" stroke="white" stroke-width="3"/>')
        text(x, y + 5, i + 1, 14, text_anchor='middle', style='fill:white;font-weight:700')
    parts.append('</g>')
    text(745, 140, 'N ↑', 17)
    text(55, 625, 'Roads/buildings: © OpenStreetMap contributors · Route: campus demo', 12, 'muted')
    text(825, 130, 'SIMULATION RESULTS', 14, 'muted', letter_spacing='2')
    metrics = results['locker']
    values = [(f"{metrics['delivered']} / {metrics['orders']}", 'Parcels delivered'),
              (f"{metrics['time_weighted_locker_utilization']:.1%}", 'Mean occupied cells / capacity'),
              (f"{results['comparison']['mean_added_trip_seconds']:+.0f} s" if 'comparison' in results else '—', 'Mean added bus trip time vs baseline')]
    for i, (value, label) in enumerate(values):
        y = 175 + 83 * i
        text(825, y, value, 32, 'value')
        text(825, y + 25, label, 14, 'muted')
    text(825, 417, f"{metrics['returned']} returned after missed pickups", 16)
    text(825, 445, f"{metrics['rejected_capacity']} rejected: no free cell", 16)
    text(825, 483, 'SERVICE POINTS', 13, 'muted', letter_spacing='2')
    for i, name in enumerate(['Demo depot / return', 'Engineering', 'Health Sciences', 'Student Centre', 'West campus']):
        text(825, 508 + 25 * i, f'{i+1}   {name}', 15)
    text(45, 690, 'Locker occupancy over time', 21, font_weight='700')
    with (output / 'locker' / 'samples.csv').open(encoding='utf-8') as f:
        samples = list(csv.DictReader(f))
    max_time = max(float(s['time']) for s in samples)
    chart_x, chart_y, width, height = 75, 730, 1120, 125
    for count in range(results['capacity'] + 1):
        y = chart_y + height - count / results['capacity'] * height
        line([(chart_x, y), (chart_x + width, y)], '#dce1e3')
        text(58, y + 4, count, 12, 'muted', text_anchor='end')
    for bus, color in [('bus_01', '#7a1538'), ('bus_02', '#147d80')]:
        rows = [s for s in samples if s['bus'] == bus]
        coords = [(chart_x + float(s['time']) / max_time * width,
                   chart_y + height - int(s['occupied']) / results['capacity'] * height) for s in rows]
        line(coords, color, 2.5)
    for i in range(7):
        t = max_time * i / 6
        text(chart_x + width * i / 6, 879, f'{t/60:.1f}', 12, 'muted', text_anchor='middle')
    text(635, 902, 'Simulation time (minutes)', 13, 'muted', text_anchor='middle')
    text(930, 692, '━ Bus 01', 15, style='fill:#7a1538')
    text(1065, 692, '━ Bus 02', 15, style='fill:#147d80')
    text(45, 928, 'Synthetic demand and dwell inputs. Baseline uses the same route, departures and service traffic, with no parcel handling.', 12, 'muted')
    parts.append('</svg>')
    svg = '\n'.join(parts)
    (output / 'demo_summary.svg').write_text(svg, encoding='utf-8')
    (output / 'demo_summary.png').write_bytes(resvg_py.svg_to_bytes(svg_string=svg))

