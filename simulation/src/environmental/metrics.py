"""SUMO trip totals: absolute masses are mg, distances are metres."""
from collections import defaultdict
import math
import xml.etree.ElementTree as ET


def read_traffic(path,bus_ids):
    groups={k:defaultdict(float) for k in ('bus','courier','background','other')}
    unfinished=[];ids={k:[] for k in groups}
    for _,trip in ET.iterparse(path,events=('end',)):
        if trip.tag!='tripinfo': continue
        vid=trip.get('id');emission=trip.find('emissions')
        if emission is None: raise ValueError(f'Missing emissions for {vid}')
        group='bus' if vid in bus_ids else 'courier' if vid.startswith('courier_') else 'background' if vid.startswith('car_') else 'other'
        ids[group].append(vid);g=groups[group];g['vehicles']+=1
        if float(trip.get('arrival'))<0 or trip.get('vaporized','').lower() not in ('','false','0'):
            unfinished.append(vid)
        fields={'vehicle_km':('routeLength',1000),'duration_seconds':('duration',1),
            'time_loss_seconds':('timeLoss',1),'waiting_seconds':('waitingTime',1),
            'stop_seconds':('stopTime',1),'departure_delay_seconds':('departDelay',1)}
        for key,(attr,divisor) in fields.items():
            value=float(trip.get(attr,'0'))/divisor
            if not math.isfinite(value) or value<0: raise ValueError(f'Invalid {attr}: {vid}')
            g[key]+=value
        for key,attr,divisor in [('co2_kg','CO2_abs',1e6),('nox_g','NOx_abs',1e3),('pmx_g','PMx_abs',1e3),('fuel_kg','fuel_abs',1e6)]:
            value=float(emission.attrib[attr])/divisor
            if not math.isfinite(value) or value<0: raise ValueError(f'Invalid {attr}: {vid}')
            g[key]+=value
        trip.clear()
    keys={k for g in groups.values() for k in g}
    groups={name:{k:g[k] for k in keys} for name,g in groups.items()}
    return dict(total={k:sum(g[k] for g in groups.values()) for k in keys},groups=groups,
        vehicle_ids={k:sorted(v) for k,v in ids.items()},unfinished=unfinished,
        scope='Modeled network tailpipe emissions; not lifecycle CO2e')
