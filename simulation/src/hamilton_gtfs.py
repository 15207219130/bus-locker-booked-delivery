"""Select complete, calendar-valid HSR trips, distinguishing branch 5B from 5/5A.

The simulated route set is a parameter: `routes` in a route-set config
(configs/hamilton_routes.json for routes 1/5B/51, configs/hamilton_routes_r10.json
for routes 1/10/51). A config may name its own `network_directory`; without one
the historical data/networks/hamilton is used, so old studies reproduce unchanged.
"""
import csv
from datetime import datetime
import io
import json
from pathlib import Path
import zipfile
from collections import defaultdict

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / 'configs/hamilton_routes.json'
GTFS = ROOT / 'data/raw/hsr_gtfs.zip'
NETWORK = ROOT / 'data/networks/hamilton'
# Route labels known to route_label(); a study selects a subset through its config.
KNOWN_ROUTES = ('1', '5B', '10', '51')


def load_routes_config(path=None):
    """Route-set config; the default reproduces the historical 1/5B/51 study."""
    path = Path(path) if path else CONFIG
    if not path.is_absolute(): path = ROOT / path
    return json.loads(path.read_text())


def network_directory(config=None):
    """Prepared network folder of a route-set config (historical folder when unset)."""
    value = (config or {}).get('network_directory')
    if not value: return NETWORK
    value = Path(value)
    return value if value.is_absolute() else ROOT / value


def route_label(short_name, headsign):
    route = short_name.lstrip('0')
    if route == '5':
        return '5B' if headsign.startswith('5B -') else None
    if route == '1':
        return None if headsign.startswith('1A') else '1'
    if route == '10':
        return '10'
    return '51' if route == '51' else None


def seconds(value):
    h, m, s = map(int, value.split(':'))
    return h * 3600 + m * 60 + s


def read_tables(path=GTFS):
    with zipfile.ZipFile(path) as archive:
        return {name: list(csv.DictReader(io.StringIO(archive.read(name).decode('utf-8-sig'))))
                for name in archive.namelist() if name.endswith('.txt')}


def terminal_layovers(buses, date, tables=None):
    """Prove consecutive same-terminal links using the complete active GTFS feed.

    Selected-route adjacency alone is insufficient: an omitted trip may occupy
    the same bus during the gap. Unknown/transfer links keep the legacy rule.
    """
    tables=read_tables() if tables is None else tables
    weekday=datetime.strptime(date,'%Y%m%d').strftime('%A').lower()
    active={r['service_id'] for r in tables.get('calendar.txt',[])
            if r['start_date']<=date<=r['end_date'] and r.get(weekday)=='1'}
    for row in tables.get('calendar_dates.txt',[]):
        if row['date']==date:
            if row['exception_type']=='1': active.add(row['service_id'])
            else: active.discard(row['service_id'])
    selected={b['trip_id']:k for k,b in buses.items()}
    block_ids={b['block_id'] for b in buses.values()}
    trips={t['trip_id']:t for t in tables['trips.txt'] if t['service_id'] in active and t['block_id'] in block_ids}
    visits=defaultdict(list)
    for row in tables['stop_times.txt']:
        if row['trip_id'] in trips: visits[row['trip_id']].append(row)
    blocks=defaultdict(list)
    for tid,t in trips.items():
        visits[tid].sort(key=lambda r:int(r['stop_sequence']))
        if visits[tid]: blocks[t['block_id']].append(tid)
    for tid,k in selected.items():
        if tid not in trips or not visits[tid]: raise ValueError(f'No active GTFS duty evidence for {tid}')
        if buses[k]['block_id']!=trips[tid]['block_id']:
            raise ValueError(f'GTFS duty block differs from scenario for {tid}')
        times=[seconds(r['departure_time']) for r in visits[tid]]
        if times[0]!=buses[k]['stops'][0]['departure'] or times[-1]!=buses[k]['stops'][-1]['departure']:
            raise ValueError(f'GTFS duty times differ from scenario for {tid}')
        for scenario_stop,gtfs_stop in [(buses[k]['stops'][0],visits[tid][0]),(buses[k]['stops'][-1],visits[tid][-1])]:
            if 'id' in scenario_stop and scenario_stop['id'].removeprefix('gtfs_').split('#')[0]!=gtfs_stop['stop_id']:
                raise ValueError(f'GTFS duty terminal differs from scenario for {tid}')
    links={}
    for tids in blocks.values():
        tids.sort(key=lambda tid:seconds(visits[tid][0]['departure_time']))
        for previous,current in zip(tids,tids[1:]):
            if previous in selected and current in selected and visits[previous][-1]['stop_id']==visits[current][0]['stop_id']:
                links[selected[current]]=selected[previous]
    return links


def select_service(config=None, tables=None):
    config = config or json.loads(CONFIG.read_text())
    tables = tables or read_tables()
    date = config['service_date']
    weekday = datetime.strptime(date, '%Y%m%d').strftime('%A').lower()
    active = {r['service_id'] for r in tables.get('calendar.txt', [])
              if r['start_date'] <= date <= r['end_date'] and r[weekday] == '1'}
    for r in tables.get('calendar_dates.txt', []):
        if r['date'] == date:
            if r['exception_type'] == '1': active.add(r['service_id'])
            else: active.discard(r['service_id'])
    routes = {r['route_id']: r for r in tables['routes.txt']}
    stops = {s['stop_id']: s for s in tables['stops.txt']}
    candidates = {}
    for trip in tables['trips.txt']:
        line = route_label(routes[trip['route_id']]['route_short_name'], trip['trip_headsign'])
        if trip['service_id'] in active and line in config['routes']:
            candidates[trip['trip_id']] = dict(trip, line=line, stops=[])
    for row in tables['stop_times.txt']:
        if row['trip_id'] in candidates:
            candidates[row['trip_id']]['stops'].append(dict(id=row['stop_id'], sequence=int(row['stop_sequence']),
                arrival=seconds(row['arrival_time']), departure=seconds(row['departure_time']),
                **({'timepoint':row['timepoint']=='1'} if row.get('timepoint') in ('0','1') else {})))
    trips = {}
    for tid, trip in candidates.items():
        trip['stops'].sort(key=lambda s:s['sequence'])
        if trip['stops'] and config['begin'] <= trip['stops'][0]['departure'] < config['end']:
            trips[tid] = trip
    if not trips or set(t['line'] for t in trips.values()) != set(config['routes']):
        raise ValueError('No full departure cohort for every requested route')
    selected_stops = {s['id'] for t in trips.values() for s in t['stops']}
    return dict(config=config, trips=trips, stops={s:stops[s] for s in sorted(selected_stops)})


def write_selected_feed(path, service):
    """Keep only the chosen full trips; importer time bounds cannot add other branches."""
    tables = read_tables()
    tids=set(service['trips'])
    rids={t['route_id'] for t in service['trips'].values()}
    shapes={t['shape_id'] for t in service['trips'].values()}
    filters={'trips.txt':lambda r:r['trip_id'] in tids,
             'stop_times.txt':lambda r:r['trip_id'] in tids,
             'routes.txt':lambda r:r['route_id'] in rids,
             'stops.txt':lambda r:r['stop_id'] in service['stops'],
             'shapes.txt':lambda r:r['shape_id'] in shapes}
    with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as archive:
        for name, rows in tables.items():
            if not rows: continue
            stream=io.StringIO()
            writer=csv.DictWriter(stream,fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(r for r in rows if filters.get(name,lambda r:True)(r))
            archive.writestr(name,stream.getvalue())
