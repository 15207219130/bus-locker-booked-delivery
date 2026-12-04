"""Map GTFS shapes onto the SUMO network so simulated buses follow the published paths.

The SUMO GTFS importer joins consecutive stops by fastest paths. On the
Hamilton network this produced detours of up to 250 m from the GTFS shapes,
U-turns to serve stops matched to the opposite carriageway, and a 650 m loop
into the downtown terminal. Real vehicles follow the shapes, and the
calibration estimators measure positions along those shapes, so simulated
trajectories must stay on them.

Each distinct shape is densified and map-matched with sumolib's
direction-constrained trace mapper, restricted to bus-permitted edges. Stops
are then placed on the matched path at their GTFS shape distance. Every
result is audited: consecutive edges must be legal for buses, every edge must
lie within ``max_route_deviation_m`` of the shape, every shape point must have
a route edge within ``max_shape_gap_m``, and every stop must be within
``max_stop_displacement_m`` of its GTFS coordinate. Violations raise.
"""
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys
import zipfile
import xml.etree.ElementTree as ET

import sumo
sys.path.insert(0, os.path.join(sumo.SUMO_HOME, 'tools'))
import sumolib  # noqa: E402
from sumolib import geomhelper  # noqa: E402

from scenario import save_xml  # noqa: E402

POLICY = dict(
    version=1,
    trace_step_m=15,
    match_radius_m=40,
    fill_gaps_m=300,
    gap_penalty=5000.0,
    reversal_penalty=1000.0,
    direction_constrained=True,
    vehicle_class='bus',
    max_route_deviation_m=60,
    max_shape_gap_m=40,
    stop_window_m=80,
    max_detour_edges=8,
    max_stop_displacement_m=60,
    short_lane_penalty_m=25,
    stop_length_m=13,
    stop_duration_s=10,
    rule='GTFS shapes are map-matched to bus-permitted edges; stops are placed on the matched path at their GTFS shape distance',
)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def seconds(value):
    h, m, s = map(int, value.split(':'))
    return h * 3600 + m * 60 + s


def read_feed(path):
    with zipfile.ZipFile(path) as archive:
        tables = {name: list(csv.DictReader(io.StringIO(archive.read(name).decode('utf-8-sig'))))
                  for name in archive.namelist() if name.endswith('.txt')}
    shapes = {}
    for row in tables['shapes.txt']:
        shapes.setdefault(row['shape_id'], []).append(
            (int(row['shape_pt_sequence']), float(row['shape_pt_lon']), float(row['shape_pt_lat'])))
    for points in shapes.values():
        points.sort()
    trips = {row['trip_id']: row for row in tables['trips.txt']}
    routes = {row['route_id']: row for row in tables['routes.txt']}
    stops = {row['stop_id']: row for row in tables['stops.txt']}
    visits = {}
    for row in tables['stop_times.txt']:
        if row['trip_id'] in trips:
            visits.setdefault(row['trip_id'], []).append(row)
    for rows in visits.values():
        rows.sort(key=lambda r: int(r['stop_sequence']))
    return dict(shapes=shapes, trips=trips, routes=routes, stops=stops, visits=visits)


def densify(points, step):
    """Insert points so consecutive samples are at most ``step`` apart; return points and progress."""
    out = [points[0]]
    progress = [0.0]
    for a, b in zip(points, points[1:]):
        length = math.dist(a, b)
        pieces = max(1, int(math.ceil(length / step)))
        for i in range(1, pieces + 1):
            out.append((a[0] + (b[0] - a[0]) * i / pieces, a[1] + (b[1] - a[1]) * i / pieces))
            progress.append(progress[-1] + length / pieces)
    return out, progress


def point_to_segment(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))


def point_to_polyline(p, polyline):
    return min(point_to_segment(p, polyline[i], polyline[i + 1]) for i in range(len(polyline) - 1))


def shape_progress(points, xy, minimum=0.0):
    """Distance along the shape of the projection of ``xy``, not before ``minimum``."""
    best = None
    cumulative = 0.0
    for a, b in zip(points, points[1:]):
        length = math.dist(a, b)
        dx, dy = b[0] - a[0], b[1] - a[1]
        t = 0.0 if length == 0 else max(0.0, min(1.0, ((xy[0] - a[0]) * dx + (xy[1] - a[1]) * dy) / (length * length)))
        candidate = cumulative + t * length
        if candidate >= minimum - 1e-6:
            distance = math.hypot(xy[0] - (a[0] + t * dx), xy[1] - (a[1] + t * dy))
            if best is None or distance < best[0]:
                best = (distance, candidate)
        cumulative += length
    if best is None:
        raise ValueError('Stop lies before the end of the already served shape')
    return best[1], best[0]


def match_shape(net, points, policy=POLICY):
    """Map a shape polyline (network XY) to a connected sequence of bus edges.

    Returns the edge list and, for every edge index, the shape progress values
    of the trace points matched to it.
    """
    trace, progress = densify(points, policy['trace_step_m'])
    indices = []
    edges = list(sumolib.route.mapTrace(
        trace, net, policy['match_radius_m'], fillGaps=policy['fill_gaps_m'], gapPenalty=policy['gap_penalty'],
        vClass=policy['vehicle_class'], reversalPenalty=policy['reversal_penalty'],
        direction=policy['direction_constrained'], resultIndices=indices))
    if not edges:
        raise ValueError('Shape could not be mapped to any edge')
    by_edge = [[] for _ in edges]
    for index, s in zip(indices, progress):
        if index is not None and 0 <= index < len(edges):
            by_edge[index].append(s)
    edges, by_edge = remove_detours(edges, by_edge, trace, progress, policy)
    # Trace points matched to no edge inherit the nearest matched neighbour so
    # every edge keeps a progress range for stop placement.
    for i, values in enumerate(by_edge):
        if not values:
            for j in list(range(i - 1, -1, -1)) + list(range(i + 1, len(edges))):
                if by_edge[j]:
                    by_edge[i] = [min(by_edge[j]), max(by_edge[j])]
                    break
    return edges, by_edge


def remove_detours(edges, by_edge, trace, progress, policy):
    """Drop short out-and-back detours (closed sub-paths) that the shape does not need.

    The greedy trace mapper occasionally serves a shape point from the opposite
    carriageway or an adjacent block and returns to the same junction. A
    sub-path that starts and ends at one node is removed when the neighbouring
    edges connect directly and every shape point matched to the detour stays
    within ``max_shape_gap_m`` of those neighbours. Terminal loops that the
    shape actually follows fail that test and are kept.
    """
    vclass = policy['vehicle_class']
    gap = policy['max_shape_gap_m']
    edges = list(edges)
    by_edge = [list(v) for v in by_edge]
    at = {round(s, 6): p for s, p in zip(progress, trace)}
    changed = True
    while changed:
        changed = False
        for i in range(1, len(edges) - 1):
            node = edges[i].getFromNode()
            for j in range(i, min(len(edges) - 1, i + policy['max_detour_edges'])):
                if edges[j].getToNode() != node:
                    continue
                before, after = edges[i - 1], edges[j + 1]
                if after not in before.getAllowedOutgoing(vclass):
                    continue
                shapes = (before.getShape(), after.getShape(), [before.getShape()[-1], after.getShape()[0]])
                points = [at[round(s, 6)] for k in range(i, j + 1) for s in by_edge[k] if round(s, 6) in at]
                if all(min(point_to_polyline(q, sh) for sh in shapes) <= gap for q in points):
                    moved = [s for k in range(i, j + 1) for s in by_edge[k]]
                    del edges[i:j + 1]
                    del by_edge[i:j + 1]
                    by_edge[i - 1].extend(moved)
                    changed = True
                break
            if changed:
                break
    return edges, by_edge


def audit_match(net, edges, points, policy=POLICY):
    """Check connectivity, permissions, route-to-shape deviation and shape coverage."""
    vclass = policy['vehicle_class']
    for a, b in zip(edges, edges[1:]):
        if b not in a.getAllowedOutgoing(vclass):
            raise ValueError(f'Matched route is not connected for {vclass}: {a.getID()} -> {b.getID()}')
    forbidden = [e.getID() for e in edges if not e.allows(vclass)]
    if forbidden:
        raise ValueError(f'Matched route uses edges closed to {vclass}: {forbidden[:5]}')
    worst = 0.0
    worst_edge = None
    for edge in edges:
        for p in edge.getShape():
            d = point_to_polyline(p, points)
            if d > worst:
                worst, worst_edge = d, edge.getID()
    if worst > policy['max_route_deviation_m']:
        raise ValueError(f'Route leaves the GTFS shape by {worst:.1f} m at {worst_edge}')
    # Junction interiors are not part of edge geometry; bridge consecutive edges.
    shapes = [e.getShape() for e in edges] + [[a.getShape()[-1], b.getShape()[0]] for a, b in zip(edges, edges[1:])]
    trace, _ = densify(points, policy['trace_step_m'])
    gaps = sum(1 for p in trace if min(point_to_polyline(p, s) for s in shapes) > policy['max_shape_gap_m'])
    if gaps:
        raise ValueError(f'{gaps} shape points have no route edge within {policy["max_shape_gap_m"]} m')
    return dict(edges=len(edges), route_length_m=round(sum(e.getLength() for e in edges), 1),
                shape_length_m=round(sum(math.dist(a, b) for a, b in zip(points, points[1:])), 1),
                max_route_to_shape_m=round(worst, 1), max_route_to_shape_edge=worst_edge,
                shape_points=len(trace), shape_points_without_route_edge=gaps)


def bus_lane(edge, vclass):
    """Rightmost lane open to the vehicle class."""
    for lane in edge.getLanes():
        if lane.allows(vclass):
            return lane
    return None


class StopPlacer:
    """Place GTFS stops on matched routes; one busStop definition per physical placement."""

    def __init__(self, net, policy=POLICY):
        self.net = net
        self.policy = policy
        self.placements = {}  # stop_id -> list of dict(id, lane, start, end, edge)
        self.records = []

    def candidates(self, edges, by_edge, progress, first_index):
        window = self.policy['stop_window_m']
        result = []
        for i in range(first_index, len(edges)):
            values = by_edge[i]
            if values and min(values) - window <= progress <= max(values) + window:
                result.append(i)
        return result

    def score(self, edge, xy):
        lane = bus_lane(edge, self.policy['vehicle_class'])
        if lane is None:
            return None
        distance = geomhelper.distancePointToPolygon(xy, lane.getShape())
        penalty = self.policy['short_lane_penalty_m'] if lane.getLength() < self.policy['stop_length_m'] + 1 else 0
        return distance + penalty, distance, lane

    def place(self, trip_id, stop_id, xy, progress, edges, by_edge, first_index, previous_end):
        candidates = self.candidates(edges, by_edge, progress, first_index)
        if not candidates:
            raise ValueError(f'{trip_id}: no route edge near shape distance {progress:.0f} m for stop {stop_id}')
        edge_ids = {edges[i].getID(): i for i in candidates}
        limit = self.policy['max_stop_displacement_m']
        # Prefer an existing placement of the same stop on this path.
        reusable = [(math.dist(xy, p['xy']), p) for p in self.placements.get(stop_id, []) if p['edge'] in edge_ids]
        reusable = [(d, p) for d, p in reusable if d <= limit + 1e-6]
        if reusable:
            _, placement = min(reusable, key=lambda item: item[0])
            index = edge_ids[placement['edge']]
            if not (index > first_index or placement['end'] > previous_end):
                reusable = []
            else:
                return placement, index
        best = None
        for i in candidates:
            scored = self.score(edges[i], xy)
            if scored is None:
                continue
            cost, distance, lane = scored
            offset = geomhelper.polygonOffsetWithMinimumDistanceToPoint(xy, lane.getShape())
            end = min(lane.getLength(), max(min(self.policy['stop_length_m'], lane.getLength()),
                                            offset + self.policy['stop_length_m'] / 2))
            if i == first_index and end <= previous_end:
                continue
            if best is None or cost < best[0]:
                best = (cost, distance, lane, end, i)
        if best is None:
            raise ValueError(f'{trip_id}: stop {stop_id} cannot be placed after the previous stop')
        cost, distance, lane, end, index = best
        if distance > limit:
            raise ValueError(f'{trip_id}: stop {stop_id} is {distance:.1f} m from the matched path (limit {limit} m)')
        existing = self.placements.setdefault(stop_id, [])
        identifier = f'gtfs_{stop_id}' + (f'#{len(existing) + 1}' if existing else '')
        placement = dict(id=identifier, lane=lane.getID(), edge=lane.getEdge().getID(),
                         start=round(max(0.0, end - self.policy['stop_length_m']), 2), end=round(end, 2),
                         xy=xy, displacement_m=round(distance, 2))
        existing.append(placement)
        return placement, index


def map_service(network_path, feed_path, service, output_dir, policy=POLICY):
    """Write transit.rou.xml, stops.add.xml, types.xml and shape_audit.json for the selected trips."""
    output_dir = Path(output_dir)
    net = sumolib.net.readNet(str(network_path))
    feed = read_feed(feed_path)
    trips = {tid: feed['trips'][tid] for tid in service['trips']}
    matched = {}
    audit = dict(policy=policy, shapes={}, stops={}, inputs_sha256=dict(network=sha256(network_path), gtfs=sha256(feed_path)))
    for shape_id in sorted({t['shape_id'] for t in trips.values()}):
        points = [net.convertLonLat2XY(lon, lat) for _, lon, lat in feed['shapes'][shape_id]]
        edges, by_edge = match_shape(net, points, policy)
        matched[shape_id] = (edges, by_edge, points)
        audit['shapes'][shape_id] = audit_match(net, edges, points, policy)
    placer = StopPlacer(net, policy)
    routes = ET.Element('routes')
    stop_elements = {}
    duration = policy['stop_duration_s']
    for tid in sorted(trips, key=lambda t: (seconds(feed['visits'][t][0]['departure_time']), t)):
        trip = trips[tid]
        edges, by_edge, points = matched[trip['shape_id']]
        visits = feed['visits'][tid]
        route = ET.SubElement(routes, 'route', id=tid, edges=' '.join(e.getID() for e in edges))
        index = 0
        previous_end = -1.0
        previous_progress = -1.0
        origin = seconds(visits[0]['departure_time'])
        for visit in visits:
            stop = feed['stops'][visit['stop_id']]
            xy = net.convertLonLat2XY(float(stop['stop_lon']), float(stop['stop_lat']))
            if visit.get('shape_dist_traveled', '').strip():
                progress = float(visit['shape_dist_traveled']) * 1000
            else:
                # HSR leaves the first stop's distance empty; project onto the shape.
                progress, _ = shape_progress(points, xy, max(0.0, previous_progress))
            if progress < previous_progress - 1e-6:
                raise ValueError(f'{tid}: shape distance decreases at stop {visit["stop_id"]}')
            placement, index = placer.place(tid, visit['stop_id'], xy, progress, edges, by_edge, index, previous_end)
            previous_end = placement['end']
            previous_progress = progress
            arrival = seconds(visit['arrival_time'])
            until = seconds(visit['departure_time'])
            ET.SubElement(route, 'stop', busStop=placement['id'],
                          arrival=str(max(0, min(arrival - origin, until - origin - duration))),
                          duration=str(duration), until=str(until - origin))
            stop_elements.setdefault(placement['id'], (placement, stop['stop_name']))
        line = feed['routes'][trip['route_id']]['route_short_name'].lstrip('0')
        vehicle = ET.SubElement(routes, 'vehicle', id=f'{tid}.0', route=tid, type='bus',
                                depart=str(origin - duration), line=f'{line}_{trip["direction_id"]}')
        for key, value in (('gtfs.route_name', line), ('gtfs.trip_headsign', trip['trip_headsign']),
                           ('gtfs.shape_id', trip['shape_id']),
                           ('gtfs.origin_stop', feed['stops'][visits[0]['stop_id']]['stop_name']),
                           ('gtfs.origin_depart', str(origin)),
                           ('gtfs.destination_stop', feed['stops'][visits[-1]['stop_id']]['stop_name']),
                           ('gtfs.destination_arrival', visits[-1]['arrival_time'].strip())):
            ET.SubElement(vehicle, 'param', key=key, value=value)
    additional = ET.Element('additional')
    for identifier, (placement, name) in stop_elements.items():
        ET.SubElement(additional, 'busStop', id=identifier, lane=placement['lane'], startPos=f'{placement["start"]:.2f}',
                      endPos=f'{placement["end"]:.2f}', friendlyPos='true', name=name)
    types = ET.Element('additional')
    ET.SubElement(types, 'vType', id='bus', vClass='bus')
    save_xml(routes, output_dir / 'transit.rou.xml')
    save_xml(additional, output_dir / 'stops.add.xml')
    save_xml(types, output_dir / 'types.xml')
    displacements = [p['displacement_m'] for ps in placer.placements.values() for p in ps]
    audit['stops'] = dict(gtfs_stops=len(placer.placements), bus_stop_definitions=len(stop_elements),
                          split_stops={sid: [p['id'] for p in ps] for sid, ps in placer.placements.items() if len(ps) > 1},
                          max_displacement_m=max(displacements), mean_displacement_m=round(sum(displacements) / len(displacements), 2),
                          placements={p['id']: dict(stop_id=sid, lane=p['lane'], startPos=p['start'], endPos=p['end'], displacement_m=p['displacement_m'])
                                      for sid, ps in placer.placements.items() for p in ps})
    audit['trips'] = len(trips)
    audit['outputs_sha256'] = {name: sha256(output_dir / name) for name in ('transit.rou.xml', 'stops.add.xml', 'types.xml')}
    (output_dir / 'shape_audit.json').write_text(json.dumps(audit, indent=2) + '\n')
    return audit


def main():
    import argparse
    from hamilton_gtfs import NETWORK
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--network', type=Path, default=NETWORK / 'network.net.xml')
    parser.add_argument('--gtfs', type=Path, default=NETWORK / 'selected_gtfs.zip')
    parser.add_argument('--service', type=Path, default=NETWORK / 'service.json')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if any(args.output.iterdir()):
        raise SystemExit(f'Refusing to overwrite non-empty {args.output}')
    audit = map_service(args.network, args.gtfs, json.loads(args.service.read_text()), args.output)
    print(json.dumps({k: v for k, v in audit.items() if k in ('shapes', 'trips')}, indent=2))


if __name__ == '__main__':
    main()
