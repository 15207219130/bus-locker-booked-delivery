"""Recipient geography: census blocks within walking distance of the simulated route stops.

For every dissemination block of Hamilton with occupied dwellings whose representative point lies
within the walking limit of at least one simulated stop, record the block, its dwellings and every
such stop with its walking distance (nearest first). The walking distance is the straight access leg
from the block point to the nearest pedestrian edge connected to a stop, plus the shortest path on a
graph of pedestrian lane ends: along an edge the geometric lane length, across a junction the straight
line between the lane ends meeting there. Motorways are not walkable. A block whose nearest edge lies
on an isolated piece of network snaps to the nearest connected edge; a stop beyond the bounded search
or the limit is too far. No straight-line fallback is used.

    .venv/bin/python simulation/src/build_recipient_geography.py \\
        --blocks "<path>/blocks_model_inputs.csv" \\
        --scenarios simulation/data/processed/booked_week_inputs_v4_20261122/daily_inputs/*/scenario.json \\
        --output simulation/data/processed/recipient_geography_20261127
"""
import argparse
from collections import defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import heapq
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET

from hamilton_gtfs import ROOT, load_routes_config, network_directory

WALK_LIMIT_M = 400.0
EXCLUDED_TYPES = ('highway.motorway', 'highway.motorway_link')  # no walking on motorways, whatever the lane permissions
SEARCH_RADIUS_M = 3 * WALK_LIMIT_M  # bounded Dijkstra; a finite distance beyond the limit is 'too far', not a failure
CELL = 100.0


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def allows_pedestrian(allow, disallow):
    if allow is not None:
        names = set(allow.split())
        return 'pedestrian' in names or 'all' in names
    if disallow is None:
        return True
    names = set(disallow.split())
    return 'all' not in names and 'pedestrian' not in names


def parse_shape(text):
    return [tuple(float(v) for v in p.split(',')[:2]) for p in text.split()]


def polyline_length(shape):
    return sum(math.dist(p, q) for p, q in zip(shape, shape[1:]))


def read_pedestrian_network(path):
    """Projection and pedestrian edges {edge: (from, to, length, shape, lane_length)} of a SUMO net, streamed.

    `length` is the geometric length of the pedestrian lane shape (used for walking); `lane_length` is
    SUMO's lane length, the unit of stop positions on the lane.
    """
    location, edges = None, {}
    for _, element in ET.iterparse(path, events=('end',)):
        tag = element.tag
        if tag == 'location':
            location = dict(element.attrib)
        elif tag == 'edge':
            if (element.get('function') in (None, '') and not element.get('id', '').startswith(':')
                    and element.get('type') not in EXCLUDED_TYPES):
                for lane in element.findall('lane'):
                    if allows_pedestrian(lane.get('allow'), lane.get('disallow')):
                        shape = parse_shape(lane.get('shape'))
                        edges[element.get('id')] = (element.get('from'), element.get('to'), polyline_length(shape),
                                                    shape, float(lane.get('length')))
                        break
            element.clear()
        elif tag in ('junction', 'connection', 'tlLogic', 'roundabout', 'type', 'request'):
            element.clear()
    if location is None:
        raise ValueError('Network has no location element')
    return location, edges


def projector(location):
    import pyproj
    proj = pyproj.Proj(location['projParameter'])
    dx, dy = (float(v) for v in location['netOffset'].split(','))

    def convert(lon, lat):
        x, y = proj(lon, lat)
        return x + dx, y + dy
    return convert


def project_on_polyline(point, shape):
    """(distance to polyline, offset along it) of the closest point."""
    best, travelled = (float('inf'), 0.0), 0.0
    px, py = point
    for (ax, ay), (bx, by) in zip(shape, shape[1:]):
        dx, dy = bx - ax, by - ay
        length = math.hypot(dx, dy)
        t = 0.0 if length == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length ** 2))
        distance = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if distance < best[0]:
            best = (distance, travelled + t * length)
        travelled += length
    return best


class EdgeIndex:
    """Grid of pedestrian edge segments for nearest-edge queries."""

    def __init__(self, edges):
        self.edges, self.grid = edges, defaultdict(set)
        for eid, (_, _, _, shape, _) in edges.items():
            for (ax, ay), (bx, by) in zip(shape, shape[1:]):
                for i in range(int(min(ax, bx) // CELL), int(max(ax, bx) // CELL) + 1):
                    for j in range(int(min(ay, by) // CELL), int(max(ay, by) // CELL) + 1):
                        self.grid[i, j].add(eid)

    def nearest(self, point, radius, allowed=None):
        ci, cj, reach = int(point[0] // CELL), int(point[1] // CELL), int(math.ceil(radius / CELL))
        candidates = set()
        for i in range(ci - reach, ci + reach + 1):
            for j in range(cj - reach, cj + reach + 1):
                candidates |= self.grid.get((i, j), set())
        best = None
        for eid in sorted(candidates):
            if allowed is not None and not allowed(eid):
                continue
            distance, offset = project_on_polyline(point, self.edges[eid][3])
            if distance <= radius and (best is None or distance < best[0]):
                best = (distance, eid, offset)
        return best


def node_graph(edges):
    """Pedestrian graph on lane ends: node (edge, 0) is the start of an edge's pedestrian lane, (edge, 1)
    its end. The two ends of an edge are joined by the lane's geometric length; all lane ends meeting at
    a junction are joined pairwise by their straight-line distance (walking across the junction).
    Every link is at least the straight-line distance between its ends, so no path is shorter than the
    straight line between its end points."""
    graph, ends = defaultdict(list), defaultdict(list)
    for eid, (a, b, length, shape, _) in edges.items():
        graph[eid, 0].append(((eid, 1), length))
        graph[eid, 1].append(((eid, 0), length))
        ends[a].append(((eid, 0), shape[0]))
        ends[b].append(((eid, 1), shape[-1]))
    for members in ends.values():
        for i, (u, pu) in enumerate(members):
            for v, pv in members[i + 1:]:
                w = math.dist(pu, pv)
                graph[u].append((v, w))
                graph[v].append((u, w))
    return graph


def components(graph, edges):
    """Connected component id of every pedestrian edge (union-find over lane ends)."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for node, links in graph.items():
        for other, _ in links:
            a, b = find(node), find(other)
            if a != b:
                parent[a] = b
    return {eid: find((eid, 0)) for eid in edges}


def stop_node_distances(graph, edges, stop_edge, position, limit):
    """Dijkstra from a stop at geometric `position` on `stop_edge` to every lane end within `limit` metres."""
    length = edges[stop_edge][2]
    dist, heap = {}, [(position, (stop_edge, 0)), (max(0.0, length - position), (stop_edge, 1))]
    while heap:
        d, node = heapq.heappop(heap)
        if node in dist or d > limit:
            continue
        dist[node] = d
        for other, w in graph[node]:
            if other not in dist:
                heapq.heappush(heap, (d + w, other))
    return dist


def walking_distance(edge, offset, stop, edges, distances):
    """Network distance from a point at geometric `offset` on pedestrian `edge` to `stop`."""
    length = edges[edge][2]
    table = distances[stop['id']]
    best = min(offset + table.get((edge, 0), float('inf')), max(0.0, length - offset) + table.get((edge, 1), float('inf')))
    if edge == stop['edge']:
        best = min(best, abs(offset - stop['position']))
    return best


def point_at(shape, offset):
    travelled = 0.0
    for p, q in zip(shape, shape[1:]):
        step = math.dist(p, q)
        if travelled + step >= offset:
            t = 0.0 if step == 0 else max(0.0, min(1.0, (offset - travelled) / step))
            return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))
        travelled += step
    return shape[-1]


def simulated_stops(scenarios):
    stops = {}
    for path in scenarios:
        meta = json.loads(Path(path).read_text())
        for sid in meta.get('handover_stops', meta['stop_geometry']):
            g = meta['stop_geometry'][sid]
            record = dict(id=sid, edge=g['edge'], position=(g['start'] + g['end']) / 2)
            if stops.setdefault(sid, record) != record:
                raise ValueError(f'{sid}: stop geometry differs between scenarios')
    return stops


def build(blocks_path, scenarios, network_file, output, region='Hamilton'):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    location, edges = read_pedestrian_network(network_file)
    convert = projector(location)
    stops = simulated_stops(scenarios)
    missing = sorted(s for s, g in stops.items() if g['edge'] not in edges)
    if missing:
        raise ValueError(f'Stops on edges without a pedestrian lane: {missing[:5]}')
    for stop in stops.values():
        _, _, length, shape, lane_length = edges[stop['edge']]
        stop['position'] = stop['position'] * length / lane_length if lane_length else 0.0  # lane units -> metres along the shape
        stop['xy'] = point_at(shape, stop['position'])
    index, graph = EdgeIndex(edges), node_graph(edges)
    component = components(graph, edges)
    served = {component[s['edge']] for s in stops.values()}  # components that hold a simulated stop
    on_served = lambda eid: component[eid] in served
    distances = {sid: stop_node_distances(graph, edges, s['edge'], s['position'], SEARCH_RADIUS_M)
                 for sid, s in sorted(stops.items())}
    stop_grid = defaultdict(list)
    for sid, s in stops.items():
        stop_grid[int(s['xy'][0] // WALK_LIMIT_M), int(s['xy'][1] // WALK_LIMIT_M)].append(sid)
    rows, counts = [], defaultdict(int)
    with Path(blocks_path).open(newline='') as stream:
        for record in csv.DictReader(stream):
            if record['region'] != region:
                continue
            counts['region_blocks'] += 1
            dwellings = float(record['db_dwellings_occupied'] or 0)
            if not dwellings > 0:
                continue
            counts['blocks_with_dwellings'] += 1
            point = convert(float(record['rep_lon']), float(record['rep_lat']))
            ci, cj = int(point[0] // WALK_LIMIT_M), int(point[1] // WALK_LIMIT_M)
            near = sorted((math.dist(point, stops[sid]['xy']), sid) for i in (ci - 1, ci, ci + 1)
                          for j in (cj - 1, cj, cj + 1) for sid in stop_grid.get((i, j), ()))
            near = [(d, sid) for d, sid in near if d <= WALK_LIMIT_M]  # walking is never shorter than straight
            if not near:
                continue
            counts['blocks_within_straight_limit'] += 1
            nearest = index.nearest(point, WALK_LIMIT_M)
            access = index.nearest(point, WALK_LIMIT_M, allowed=on_served)
            if access is None:
                counts['unroutable'] += 1  # no edge of a stop's component within reach: would need a fallback
                continue
            leg, edge, offset = access
            method = 'network'
            if nearest is not None and not on_served(nearest[1]):
                # Nearest edge on a small isolated piece of network: snap to the nearest connected edge.
                method = 'network_snapped'
            routed = [(leg + walking_distance(edge, offset, stops[sid], edges, distances), sid, d) for d, sid in near]
            # Beyond the bounded search (inf) or the limit, a stop is too far to walk to.
            candidates = [r for r in routed if math.isfinite(r[0])]
            for walk, sid, straight in candidates:
                if walk < straight - 1e-6:
                    raise AssertionError(f'{record["DBUID"]}/{sid}: walking {walk:.2f} m below straight line {straight:.2f} m')
            kept = sorted(c for c in candidates if c[0] <= WALK_LIMIT_M)
            if not kept:
                counts['too_far_on_network'] += 1
                continue
            counts[method] += 1
            rows.append(dict(dbuid=record['DBUID'], dwellings=dwellings, n_stops=len(kept),
                             stops=';'.join(f'{sid}:{walk:.1f}' for walk, sid, _ in kept),
                             straight_m=';'.join(f'{sid}:{straight:.1f}' for _, sid, straight in kept),
                             access_m=round(leg, 1), routing=method,
                             rep_lon=record['rep_lon'], rep_lat=record['rep_lat']))
    fields = ['dbuid', 'dwellings', 'n_stops', 'stops', 'straight_m', 'access_m', 'routing', 'rep_lon', 'rep_lat']
    with (output / 'blocks.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    snapped = [r['dbuid'] for r in rows if r['routing'] == 'network_snapped']
    ratios = [float(w.split(':')[1]) / float(d.split(':')[1]) for r in rows
              for w, d in zip(r['stops'].split(';'), r['straight_m'].split(';')) if float(d.split(':')[1]) > 0]
    q = lambda p: round(sorted(ratios)[min(len(ratios) - 1, int(p * len(ratios)))], 3) if ratios else None
    distribution = defaultdict(int)
    for r in rows:
        distribution[min(r['n_stops'], 10)] += 1
    summary = dict(created_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                   source=str(blocks_path), source_sha256=digest(blocks_path), region=region,
                   network_file=str(network_file), network_sha256=digest(network_file),
                   scenarios={str(p): digest(p) for p in scenarios}, walk_limit_m=WALK_LIMIT_M,
                   simulated_stops=len(stops), pedestrian_edges=len(edges), excluded_edge_types=list(EXCLUDED_TYPES),
                   pedestrian_components=len(set(component.values())), stop_components=len(served),
                   graph='lane ends; edge ends joined by geometric lane length, lane ends at a junction joined pairwise by straight-line distance',
                   counts=dict(counts, blocks_kept=len(rows), snapped=len(snapped), fallback=0,
                               unroutable=counts.get('unroutable', 0),
                               dwellings_kept=sum(r['dwellings'] for r in rows),
                               block_stop_entries=sum(r['n_stops'] for r in rows),
                               stops_used=len({e.split(':')[0] for r in rows for e in r['stops'].split(';')}),
                               by_stop_count={(str(k) if k < 10 else '10+'): v for k, v in sorted(distribution.items())},
                               mean_stops_per_block=sum(r['n_stops'] for r in rows) / len(rows) if rows else None),
                   walking_over_straight=dict(entries=len(ratios), min=round(min(ratios), 4) if ratios else None,
                                              p10=q(.1), median=q(.5), p90=q(.9), max=round(max(ratios), 3) if ratios else None,
                                              below_straight=sum(x < 1 - 1e-6 for x in ratios)),
                   snapped_blocks=snapped, blocks_sha256=digest(output / 'blocks.csv'))
    (output / 'provenance.json').write_text(json.dumps(summary, indent=2) + '\n')
    c, w = summary['counts'], summary['walking_over_straight']
    (output / 'README.md').write_text('\n'.join([
        '# Recipient geography (27 November 2026)', '',
        'Census dissemination blocks of Hamilton with occupied dwellings whose representative point lies within '
        f'{WALK_LIMIT_M:g} m walking of at least one stop of the simulated routes 1, 5B and 51. Column `stops` lists every '
        'such stop with its walking distance in metres (`id:metres`, nearest first), `straight_m` the straight-line distance '
        'in the same order. Bookings draw a block with probability proportional to its occupied dwellings and take the nearest '
        'three of its stops that are served on the day (`survey_demand.geography`).', '',
        '## Provenance', '',
        f'- Source: `{blocks_path}` (columns DBUID, region, rep_lon, rep_lat, db_dwellings_occupied; region == "{region}", dwellings > 0)',
        f'- Source sha256: `{summary["source_sha256"]}`',
        f'- Network: `{network_file}` (sha256 `{summary["network_sha256"]}`), {len(edges)} pedestrian-allowed edges '
        f'(motorways and motorway links excluded), {summary["pedestrian_components"]} connected pieces, {len(served)} of them holding stops',
        f'- Stops: {len(stops)} simulated stops, geometry from the registered daily scenarios listed in `provenance.json`',
        '- Walking distance: straight access leg from the block point to the nearest pedestrian edge, plus the shortest '
        'path on a graph of pedestrian lane ends (along an edge: the geometric lane length; across a junction: the straight '
        'line between the lane ends meeting there) to the stop position on its edge. Every link is at least the straight '
        'line between its ends, so no walking distance is below the straight line (checked for every entry).',
        f'- Access: the nearest pedestrian edge within {WALK_LIMIT_M:g} m that is connected to a stop; when the nearest edge lies '
        'on an isolated piece of network the block snaps to the nearest connected edge (`routing` = network_snapped). '
        'A stop beyond the bounded search (1,200 m) or beyond the limit is too far and dropped. No straight-line fallback '
        f'is used: blocks with no connected edge within reach ({counts.get("unroutable", 0)}) are dropped.', '',
        '## Counts', '',
        f'- Hamilton blocks: {c["region_blocks"]}; with occupied dwellings: {c["blocks_with_dwellings"]}',
        f'- Within {WALK_LIMIT_M:g} m straight line of a stop: {c["blocks_within_straight_limit"]}',
        f'- Kept (within {WALK_LIMIT_M:g} m walking): {c["blocks_kept"]} blocks, {c["dwellings_kept"]:.0f} occupied dwellings, '
        f'{c["block_stop_entries"]} block-stop entries, {c["stops_used"]} stops used',
        f'- Stops per block: {c["by_stop_count"]} (mean {c["mean_stops_per_block"]:.2f})',
        f'- Snapped from an isolated piece of network: {c["snapped"]} blocks (ids in `provenance.json`); '
        f'dropped as too far on the network: {c.get("too_far_on_network", 0)}; unroutable: {c["unroutable"]}',
        f'- Walking / straight line over {w["entries"]} entries: min {w["min"]}, p10 {w["p10"]}, median {w["median"]}, '
        f'p90 {w["p90"]}, max {w["max"]}; below 1: {w["below_straight"]}',
        '',
        'This folder is self-contained: the cloud copy does not need the source CSV.', '']))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--blocks', type=Path, required=True)
    parser.add_argument('--scenarios', type=Path, nargs='+', required=True,
                        help='registered daily scenario.json files whose stop geometry the simulation uses')
    parser.add_argument('--routes-config', type=Path, default=None,
                        help='route-set config naming the network folder (default configs/hamilton_routes.json)')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    network = network_directory(load_routes_config(args.routes_config)) / 'network.net.xml'
    summary = build(args.blocks, args.scenarios, network, args.output)
    print(json.dumps(summary['counts'], indent=2))


if __name__ == '__main__':
    main()
