"""Build complete HSR trips of the configured route set and reproducible synthetic background demand."""
from collections import Counter
from dataclasses import asdict
import json
import hashlib
import math
from pathlib import Path
import random
import xml.etree.ElementTree as ET

import sumolib
import traci
from hamilton_gtfs import CONFIG, NETWORK, GTFS, terminal_layovers
from operations import OperationSettings, DutySchedule
from scenario import save_xml, binary


def mapped_service(network=NETWORK):
    network=Path(network)
    if network.resolve()==NETWORK.resolve():
        from signal_plans import ensure_hamilton_signals
        ensure_hamilton_signals(network/'network.net.xml',network/'roads.osm.xml',
            CONFIG.parent/'hamilton_junctions.nod.xml')
    service=json.loads((network/'service.json').read_text())
    net=sumolib.net.readNet(str(network/'network.net.xml'))
    imported=ET.parse(network/'transit.rou.xml').getroot()
    patterns={r.get('id'):r for r in imported.findall('route')}
    additional=ET.parse(network/'stops.add.xml').getroot()
    stops={s.get('id'):s for s in additional.findall('busStop')}
    vehicles=imported.findall('vehicle')
    imported_ids=[v.get('id').rsplit('.',1)[0] for v in vehicles]
    if set(imported_ids)!=set(service['trips']) or len(imported_ids)!=len(service['trips']):
        raise ValueError('GTFS import dropped or duplicated trips; inspect gtfs_import.log')
    used={s.get('busStop') for v in vehicles for s in patterns[v.get('route')].findall('stop')}
    stops={sid:s for sid,s in stops.items() if sid in used}
    relocations=[]
    for sid,stop in stops.items():
        lane=net.getLane(stop.get('lane'))
        if lane.getLength()<13:
            affected=[patterns[v.get('route')] for v in vehicles
                      if any(s.get('busStop')==sid for s in patterns[v.get('route')].findall('stop'))]
            common=set.intersection(*(set(p.get('edges').split()) for p in affected))
            src=service['stops'][sid.removeprefix('gtfs_').split('#')[0]]
            point=net.convertLonLat2XY(float(src['stop_lon']),float(src['stop_lat']))
            candidates=[(sumolib.geomhelper.distancePointToPolygon(point,l.getShape()),l)
                        for eid in common for l in net.getEdge(eid).getLanes() if l.allows('bus') and l.getLength()>=14]
            if not candidates: raise ValueError(f'No usable bus stop lane for {sid}')
            distance,lane=min(candidates,key=lambda x:x[0])
            if distance>120: raise ValueError(f'{sid}: replacement lane too far from GTFS')
            position=sumolib.geomhelper.polygonOffsetWithMinimumDistanceToPoint(point,lane.getShape())
            end=min(lane.getLength()-1,max(13,position))
            relocations.append(dict(stop=sid,from_lane=stop.get('lane'),to_lane=lane.getID(),distance_m=distance))
            stop.set('lane',lane.getID());stop.set('startPos',str(end-12));stop.set('endPos',str(end))
        stop.set('personCapacity','100')
    additional=ET.Element('additional')
    additional.extend(stops.values())
    buses={}; audit=[]
    for v in vehicles:
        tid=v.get('id').rsplit('.',1)[0]; original=service['trips'][tid]
        pattern=patterns[v.get('route')]
        mapped=pattern.findall('stop')
        raw=[s.get('busStop').removeprefix('gtfs_').split('#')[0] for s in mapped]
        if raw!=[s['id'] for s in original['stops']]:
            raise ValueError(f'{tid}: imported stop sequence differs from complete GTFS trip')
        selected=[dict(id=m.get('busStop'),arrival=s['arrival'],departure=s['departure'],
                       **({'timepoint':s['timepoint']} if 'timepoint' in s else {})) for m,s in zip(mapped,original['stops'])]
        edges=pattern.get('edges').split()
        first,last=stops[selected[0]['id']],stops[selected[-1]['id']]
        first_edge=net.getLane(first.get('lane')).getEdge().getID()
        last_edge=net.getLane(last.get('lane')).getEdge().getID()
        edges=edges[edges.index(first_edge):]
        edges=edges[:len(edges)-edges[::-1].index(last_edge)]
        cursor=0; previous_end=-1
        for s in selected:
            stop=stops[s['id']]; edge=net.getLane(stop.get('lane')).getEdge().getID()
            start=cursor+(edge==edges[cursor] and float(stop.get('endPos'))<=previous_end)
            cursor=edges.index(edge,start)
            previous_end=float(stop.get('endPos'))
        for a,b in zip(edges,edges[1:]):
            if b not in {e.getID() for e in net.getEdge(a).getAllowedOutgoing('bus')}:
                raise ValueError(f'Illegal bus route {tid}: {a} -> {b}')
        bid='hsr_'+tid
        buses[bid]=dict(trip_id=tid,block_id=original['block_id'] or bid,line=original['line'],
            direction_id=original['direction_id'],headsign=original['trip_headsign'],
            depart=selected[0]['departure']-10,stops=selected,edges=edges,
            depart_pos=float(first.get('endPos')),
            arrival_pos=min(net.getLane(last.get('lane')).getLength()-.1,float(last.get('endPos'))+1),
            upstream_delay=0,route_length_m=sum(net.getEdge(e).getLength() for e in edges))
        audit.extend(dict(bus=bid,route=original['line'],stop=s['id'],sequence=i,
                          mapped_departure=s['departure'],gtfs_departure=original['stops'][i]['departure'])
                     for i,s in enumerate(selected))
    geometry={sid:dict(edge=net.getLane(s.get('lane')).getEdge().getID(),start=float(s.get('startPos')),end=float(s.get('endPos')))
              for sid,s in stops.items()}
    for sid,g in geometry.items():
        if not net.getEdge(g['edge']).allows('pedestrian'):
            raise ValueError(f'{sid}: no sidewalk on mapped stop edge')
    mapping=[]
    for sid,s in stops.items():
        source=service['stops'][sid.removeprefix('gtfs_').split('#')[0]]
        target=net.convertLonLat2XY(float(source['stop_lon']),float(source['stop_lat']))
        lane=net.getLane(s.get('lane'))
        x,y=sumolib.geomhelper.positionAtShapeOffset(lane.getShape(),float(s.get('endPos')))
        distance=math.hypot(x-target[0],y-target[1])
        if distance>150: raise ValueError(f'{sid}: stop displacement {distance:.1f} m exceeds 150 m')
        mapping.append(dict(stop=sid,name=source['stop_name'],lane=lane.getID(),distance_m=round(distance,2)))
    return service,net,additional,buses,geometry,audit,relocations,mapping


def hourly_weight(profiles, kind, seconds_of_day):
    """Weight for the hour containing a service-day time; 1 when no profile is configured."""
    if not profiles or kind not in profiles: return 1.0
    return float(profiles[kind][str(int(seconds_of_day//3600)%24)])


def sample_hourly_time(rng, begin, end, profiles, kind):
    """Departure time in [begin, end) drawn from the hourly weight profile (uniform within an hour)."""
    if not profiles or kind not in profiles: return rng.uniform(begin, end)
    hours=[];weights=[]
    h=int(begin//3600)
    while h*3600<end:
        lo=max(begin,h*3600);hi=min(end,(h+1)*3600)
        hours.append((lo,hi));weights.append(hourly_weight(profiles,kind,lo)*(hi-lo));h+=1
    lo,hi=rng.choices(hours,weights)[0]
    return rng.uniform(lo,hi)


def poisson(rng, mean):
    """Knuth's method; adequate for the small passenger counts used here."""
    if mean<=0: return 0
    limit=math.exp(-mean);k=0;product=rng.random()
    while product>limit:
        k+=1;product*=rng.random()
    return k


def background_paths(net,buses,geometry,folder,rng,network_file=NETWORK/'network.net.xml'):
    corridor=sorted({e for b in buses.values() for e in b['edges'] if net.getEdge(e).allows('passenger')})
    car_paths=[]
    for _ in range(1200):
        a,b=rng.sample(corridor,2)
        path,length=net.getShortestPath(net.getEdge(a),net.getEdge(b),vClass='passenger')
        if path and 500<length<20000: car_paths.append(' '.join(e.getID() for e in path))
        if len(car_paths)>=180: break
    if not car_paths: raise ValueError('No car routes on the selected corridors')
    foot=sorted({g['edge'] for g in geometry.values() if net.getEdge(g['edge']).allows('pedestrian')})
    points={e:net.getEdge(e).getShape()[0] for e in foot}
    pairs=[(a,b) for a in foot for b in foot if a!=b and 80<math.dist(points[a],points[b])<500]
    rng.shuffle(pairs)
    traci.start([binary('sumo'),'-n',str(network_file),'--no-step-log','true',
                 '--duration-log.disable','true','--error-log',str(folder/'pedestrian_routing.log')],label='route_validation')
    connection=traci.getConnection('route_validation'); walks=[]
    try:
        for a,b in pairs[:800]:
            stages=connection.simulation.findIntermodalRoute(a,b,modes='',pType='DEFAULT_PEDTYPE')
            if stages: walks.append((a,b))
            if len(walks)>=180: break
    finally:
        connection.close()
    if not walks: raise ValueError('No connected walking routes near bus stops')
    return car_paths,walks


def build_scenario(folder,demand='medium',seed=42,config=None):
    config=config or json.loads(CONFIG.read_text())
    network=Path(config.get('network_directory',NETWORK))
    service,net,additional,buses,geometry,audit,relocations,mapping=mapped_service(network)
    if service['config']!=config:
        # Experiment demand/seeds can change without rebuilding identical transit input.
        for key in ('service_date','routes','begin','end','bbox'):
            if service['config'][key]!=config[key]: raise ValueError('Rebuild network for changed transit configuration')
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    settings=config['demand'][demand];rng=random.Random(seed)
    operations=OperationSettings(displaced_capacity=config['capacity'],
        stop_policy=config.get('stop_policy','mandatory'),
        empty_stop_dwell_seconds=config.get('empty_stop_dwell_seconds',10),
        customer_checkin_mode=config.get('customer_checkin_mode','legacy'),
        recipient_arrival_buffer_seconds=config.get('recipient_arrival_buffer_seconds',0)).validate()
    duty=DutySchedule(buses,operations.recovery_seconds)
    delays=random.Random(seed+101)
    for bid in sorted(buses):
        if bid not in duty.predecessor: buses[bid]['upstream_delay']=round(delays.uniform(0,operations.upstream_delay_max))
    routes=ET.Element('routes')
    common=dict(vClass='bus',guiShape='bus',length='12',maxSpeed='22.22',boardingDuration='3',loadingDuration='2',color='0.48,0.06,0.20')
    ET.SubElement(routes,'vType',id='hsr_bus',personCapacity=str(operations.passenger_capacity),**common)
    ET.SubElement(routes,'vType',id='hsr_locker_bus',personCapacity=str(operations.passenger_capacity-operations.displaced_capacity),**common)
    ET.SubElement(routes,'vType',id='private_car',vClass='passenger',sigma='.5',color='.25,.45,.65')
    for name,speed,color in [('walker','1.4','.1,.65,.35'),('rider','1.3','.95,.65,.1'),('customer','1.3','.65,.1,.85')]:
        ET.SubElement(routes,'vType',id=name,vClass='pedestrian',maxSpeed=speed,color=color)
    elements=[];passengers={}
    for bid,bus in buses.items():
        for i in range(operations.initial_passengers):
            pid=f'initial_{bus["trip_id"]}_{i}'
            passengers[pid]=dict(bus=bid,origin='upstream',destination=rng.choice(bus['stops'])['id'],initial=True)
        profiles=config.get('hourly_profiles')
        expected=settings['passengers_per_bus']*hourly_weight(profiles,'passengers',bus['stops'][0]['departure'])
        count=poisson(rng,expected) if profiles else settings['passengers_per_bus']
        for i in range(count):
            index=rng.randrange(len(bus['stops'])-1)
            origin=bus['stops'][index];destination=rng.choice(bus['stops'][index+1:])
            pid=f'passenger_{bus["trip_id"]}_{i}';t=origin['departure']-rng.randint(35,110)
            person=ET.Element('person',id=pid,type='rider',depart=str(t),departPos=str(geometry[origin['id']]['start']))
            ET.SubElement(person,'walk',**{'from':geometry[origin['id']]['edge'],'busStop':origin['id']})
            ET.SubElement(person,'ride',busStop=destination['id'],lines=bid)
            elements.append((t,person));passengers[pid]=dict(bus=bid,origin=origin['id'],destination=destination['id'],initial=False)
    cars,walks=background_paths(net,buses,geometry,folder,rng,network/'network.net.xml')
    for i in range(settings['cars']):
        t=sample_hourly_time(rng,config['begin'],config['end'],config.get('hourly_profiles'),'cars')
        car=ET.Element('vehicle',id=f'car_{i}',type='private_car',depart=f'{t:.2f}',departLane='best',departSpeed='max')
        ET.SubElement(car,'route',edges=rng.choice(cars));elements.append((t,car))
    for i in range(settings['walkers']):
        t=sample_hourly_time(rng,config['begin'],config['end'],config.get('hourly_profiles'),'passengers');a,b=rng.choice(walks)
        person=ET.Element('person',id=f'walk_{i}',type='walker',depart=f'{t:.2f}')
        ET.SubElement(person,'walk',**{'from':a,'to':b});elements.append((t,person))
    routes.extend(v for _,v in sorted(elements,key=lambda p:p[0]))
    save_xml(routes,folder/'traffic.rou.xml');save_xml(additional,folder/'stops.add.xml')
    cfg=ET.Element('configuration');inputs=ET.SubElement(cfg,'input')
    ET.SubElement(inputs,'net-file',value=str((network/'network.net.xml').resolve()))
    ET.SubElement(inputs,'route-files',value='traffic.rou.xml');ET.SubElement(inputs,'additional-files',value='stops.add.xml')
    time=ET.SubElement(cfg,'time');ET.SubElement(time,'begin',value=str(config['begin']-300));ET.SubElement(time,'step-length',value='1')
    save_xml(cfg,folder/'simulation.sumocfg')
    latest=max(s['departure'] for b in buses.values() for s in b['stops'])
    meta=dict(service_date=config['service_date'],period=config.get('period','08:00–09:00 departures; full-trip completion'),
        begin=config['begin'],end=config['end'],simulation_deadline=latest+config.get('clearance_seconds',21600),
        network_file=str((network/'network.net.xml').resolve()),config_file='simulation.sumocfg',
        seed=seed,demand_profile=demand,demand=settings,hourly_profiles=config.get('hourly_profiles'),buses=buses,stop_geometry=geometry,
        handover_stops=sorted(geometry),schedule_audit=audit,stop_mapping=mapping,stop_relocations=relocations,
        routes=config['routes'],scheduled_buses=len(buses),private_vehicles=settings['cars'],walking_pedestrians=settings['walkers'],
        transit_passengers=len(passengers),initial_passengers=sum(p['initial'] for p in passengers.values()),
        physical_buses=len({b['block_id'] for b in buses.values()}),continuing_trips=len(duty.predecessor),
        passenger_manifest=passengers,operations=asdict(operations),
        route_trip_counts=dict(Counter(b['line'] for b in buses.values())),
        assumptions=dict(scope='Selected routes only; complete trips departing in the hour; no already-running buses',
            sidewalks='Synthetic attached sidewalks on OSM bus corridors; separate footways simplified',
            traffic='Uncalibrated corridor OD demand; background cars/walkers depart only during the cohort hour',
            routing='SUMO fastest paths between GTFS stops, not shape-constrained or field-validated',
            parcels='Two scheduled parcels per trip; Poisson instant orders over feasible ordered stop pairs',
            handovers='All mapped route stops eligible; no optimized stop selection',
            courier='Timed outside-network fallback; no courier traffic or carbon estimate'))
    meta['terminal_layovers']=terminal_layovers(buses,config['service_date'])
    meta['duty_gtfs_sha256']=hashlib.sha256(GTFS.read_bytes()).hexdigest()
    meta['assumptions']['duty_continuity']='Consecutive active GTFS trips at the same terminal absorb layover slack, subject to minimum turnaround and parcel unloading; other links retain off-network work.'
    meta['assumptions']['empty_stop_dwell']=(
        'Empty intermediate stops are passed on demand; native passenger demand and ready parcel customers request service before braking. Terminals and explicit timing points remain mandatory. Early passage is recorded separately from lateness.'
        if operations.stop_policy=='on_demand' else
        f'Empty intermediate stops have a {operations.empty_stop_dwell_seconds:g}-second minimum; active service and terminals retain 10 seconds, timetable holds and actual handling remain binding. Stops are not skipped.')
    meta['assumptions']['customer_checkin']=f'{operations.customer_checkin_mode}: automatic mode simulates a click at verified physical arrival; manual mode requires an event. Enabled modes admit only customers checked in and still present at bus arrival; no absent-customer grace wait.'
    meta['assumptions']['recipient_arrival']=f'Recipients shift the existing arrival-offset distribution {operations.recipient_arrival_buffer_seconds:g} seconds earlier relative to the assignment-time bus ETA. Walking and notification time remain binding; no-shows unchanged. Scenario assumption, not calibrated behaviour.'
    for key in ('scheduled_parcels_per_trip','scheduled_no_show_probability'):
        if key in config: meta[key]=config[key]
    if 'scheduled_parcels_per_trip' in config:
        meta['assumptions']['parcels']=f'{config["scheduled_parcels_per_trip"]} scheduled parcels per trip; synthetic Poisson instant requests'
    if config.get('optimization'):
        meta['assumptions']['handovers']='Gurobi CP selects parcel stops; AP assigns scheduled parcels'
    if config.get('terminal_delay_profile'):
        from hsr_calibration import apply_configured_profile
        apply_configured_profile(meta,config)
    (folder/'scenario.json').write_text(json.dumps(meta,indent=2)+'\n')
    return meta
