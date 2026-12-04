"""Calendar-valid full service days on previously audited Hamilton route paths.

Every full-day stop sequence must match an exact contiguous subsequence of an
existing mapped trip of the same line. No absent service is fabricated and no
new route is guessed. Each date retains actual GTFS times and vehicle blocks.
"""
import argparse
from collections import Counter
import copy
from datetime import datetime,timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

from hamilton_gtfs import ROOT,load_routes_config,network_directory,read_tables,select_service
from scenario import save_xml


def week_services(start,days=7,base=None,service_window=None):
    """service_window=[begin, end] (seconds of the service day) keeps only trips whose first departure lies
    in [begin, end); the default keeps the full GTFS service day (smoke tests use a short window)."""
    if days<1: raise ValueError('days must be positive')
    begin,end=(0,108000) if service_window is None else service_window
    if not 0<=begin<end: raise ValueError('service_window must be [begin, end) with 0 <= begin < end')
    base=base or load_routes_config();tables=read_tables();result=[]
    for i in range(days):
        date=(datetime.strptime(start,'%Y%m%d')+timedelta(days=i)).strftime('%Y%m%d')
        service=select_service(dict(base,service_date=date,begin=begin,end=end),tables)
        service['config']['begin']=min(t['stops'][0]['departure'] for t in service['trips'].values())-10
        service['config']['end']=max(t['stops'][0]['departure'] for t in service['trips'].values())+1
        service['config']['period']='Full GTFS service day, including departures after midnight; full-trip completion'
        result.append(service)
    return result


def match_pattern(trip,templates):
    sequence=[s['id'] for s in trip['stops']]
    for template in templates:
        if template['line']!=trip['line']: continue
        candidate=[s['id'] for s in template['stops']]
        for start in range(len(candidate)-len(sequence)+1):
            if candidate[start:start+len(sequence)]==sequence: return template,start
    raise ValueError(f'{trip["trip_id"]}: full stop pattern has no audited mapped template')


def prepare_week(output,start='20261106',days=7,routes_config=None,service_window=None):
    """routes_config: route-set config path (default configs/hamilton_routes.json, routes 1/5B/51);
    service_window: optional [begin, end) of first departures (see week_services)."""
    base=load_routes_config(routes_config);NETWORK=network_directory(base)
    output=Path(output).resolve();output.mkdir(parents=True,exist_ok=True)
    from signal_plans import ensure_hamilton_signals
    ensure_hamilton_signals(NETWORK/'network.net.xml',NETWORK/'roads.osm.xml',ROOT/'configs/hamilton_junctions.nod.xml')
    source=json.loads((NETWORK/'service.json').read_text())
    original=ET.parse(NETWORK/'transit.rou.xml').getroot()
    patterns={r.get('id'):r for r in original.findall('route')}
    vehicles={v.get('id').rsplit('.',1)[0]:v for v in original.findall('vehicle')}
    audit=[]
    for service in week_services(start,days,base,service_window):
        date=service['config']['service_date'];folder=output/date;folder.mkdir(exist_ok=True)
        for name in ('network.net.xml','stops.add.xml'):
            target=folder/name
            if target.exists():
                if target.read_bytes()!=(NETWORK/name).read_bytes(): raise ValueError(f'Changed existing input {target}')
            else:
                # Link immutable network data to avoid seven large duplicate files.
                os.link(NETWORK/name,target)
        routes=ET.Element('routes');matches=[]
        for tid,trip in service['trips'].items():
            template,start_index=match_pattern(trip,list(source['trips'].values()))
            prior=vehicles[template['trip_id']];pattern=patterns[prior.get('route')]
            route=ET.SubElement(routes,'route',id='weekly_'+tid,edges=pattern.get('edges'))
            selected=pattern.findall('stop')[start_index:start_index+len(trip['stops'])]
            route.extend(copy.deepcopy(s) for s in selected)
            ET.SubElement(routes,'vehicle',id=tid+'.0',route=route.get('id'),depart=str(trip['stops'][0]['departure']))
            matches.append(dict(trip=tid,template=template['trip_id'],start_index=start_index,visits=len(selected)))
        save_xml(routes,folder/'transit.rou.xml')
        (folder/'service.json').write_text(json.dumps(service,indent=2)+'\n')
        (folder/'pattern_audit.json').write_text(json.dumps(matches,indent=2)+'\n')
        audit.append(dict(date=date,trips=len(service['trips']),routes=dict(Counter(t['line'] for t in service['trips'].values())),
            visits=sum(len(t['stops']) for t in service['trips'].values()),begin=service['config']['begin'],end=service['config']['end']))
    (output/'calendar_audit.json').write_text(json.dumps(audit,indent=2)+'\n')
    return audit


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=ROOT/'data/networks/hamilton_week')
    parser.add_argument('--start-date',default='20261106');parser.add_argument('--days',type=int,default=7)
    parser.add_argument('--routes-config',type=Path,help='route-set config (default configs/hamilton_routes.json)')
    args=parser.parse_args()
    print(json.dumps(prepare_week(args.output,args.start_date,args.days,args.routes_config),indent=2))
