"""Prepare a full-route Hamilton network and a strictly filtered archived GTFS feed."""
import argparse
from datetime import datetime, timezone
import hashlib
import math
import json
from pathlib import Path
import subprocess
import tempfile
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET

import ssl
import certifi
from hamilton_gtfs import CONFIG, GTFS, ROOT, network_directory, select_service, write_selected_feed
from hamilton_shapes import POLICY as SHAPE_POLICY, map_service
from scenario import binary

# OSM turn restrictions whose `except` names one of these classes do not bind buses.
BUS_EXEMPT_TAGS={'psv','bus'}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def download_map(bbox, target):
    """Respect the OSM API node limit by subdividing dense tiles; cache every tile."""
    tiles=target.parent/'hamilton_tiles'
    tiles.mkdir(exist_ok=True)
    paths=[]
    def fetch(box,key):
        path=tiles/f'{key}.osm.xml'
        if path.exists():
            paths.append(path)
            return
        url='https://api.openstreetmap.org/api/0.6/map?bbox='+','.join(map(str,box))
        try:
            with urllib.request.urlopen(url,timeout=120,context=ssl.create_default_context(cafile=certifi.where())) as response:
                data=response.read()
        except urllib.error.HTTPError as exc:
            message=exc.read().decode(errors='replace')
            if exc.code!=400 or 'too many nodes' not in message.lower():
                raise RuntimeError(f'{url}: {exc.code}: {message}') from exc
            w,s,e,n=box
            if e-w>n-s:
                m=(w+e)/2
                children=([w,s,m,n],[m,s,e,n])
            else:
                m=(s+n)/2
                children=([w,s,e,m],[w,m,e,n])
            for i,child in enumerate(children): fetch(child,key+str(i))
            return
        ET.fromstring(data)
        path.write_bytes(data)
        paths.append(path)
        print(f'Downloaded {key}: {len(data)/1e6:.1f} MB',flush=True)
    w,s,e,n=bbox
    for x in range(5):
        for y in range(3):
            fetch([w+(e-w)*x/5,s+(n-s)*y/3,w+(e-w)*(x+1)/5,s+(n-s)*(y+1)/3],f'{x}_{y}')
    objects={}
    for path in paths:
        for item in ET.parse(path).getroot():
            if item.tag not in ('node','way','relation'): continue
            key=(item.tag,item.get('id'))
            if key not in objects or int(item.get('version','0'))>int(objects[key].get('version','0')):
                objects[key]=item
    root=ET.Element('osm',version='0.6',generator='WePick tiled OSM API import',
        copyright='OpenStreetMap contributors',license='https://opendatacommons.org/licenses/odbl/1-0/')
    ET.SubElement(root,'bounds',minlon=str(w),minlat=str(s),maxlon=str(e),maxlat=str(n))
    for kind in ('node','way','relation'):
        root.extend(item for (tag,_),item in objects.items() if tag==kind)
    ET.ElementTree(root).write(target,encoding='utf-8',xml_declaration=True)
    (tiles/'manifest.json').write_text(json.dumps(dict(bbox=bbox,files={p.name:sha256(p) for p in paths}),indent=2))


OMITTED_WAYS=ROOT/'configs/hamilton_omitted_ways.json'


def road_extract(source,target,omitted_ways=OMITTED_WAYS):
    """Keep highways and complete turn restrictions; transit routes come from GTFS.

    Ways listed in the omitted-ways config (default configs/hamilton_omitted_ways.json,
    a route-set config may name another via `omitted_ways`) are dropped with their stated reason.
    """
    root=ET.parse(source).getroot()
    omitted=json.loads(Path(omitted_ways).read_text())['ways']
    bus_ways={m.get('ref') for r in root.findall('relation')
              if any(t.get('k')=='route' and t.get('v')=='bus' for t in r.findall('tag'))
              for m in r.findall('member') if m.get('type')=='way'}
    ways=[w for w in root.findall('way') if any(t.get('k')=='highway' for t in w.findall('tag')) and w.get('id') not in omitted]
    inferred=[]; sidewalks=[]
    for way in ways:
        tags={t.get('k'):t.get('v') for t in way.findall('tag')}
        if way.get('id') in bus_ways and 'bus' not in tags:
            ET.SubElement(way,'tag',k='bus',v='yes')
            inferred.append(way.get('id'))
        if way.get('id') in bus_ways:
            # Separate OSM sidewalks are simplified to attached SUMO lanes so every
            # parcel customer can reach the corresponding stop edge.
            for tag in list(way.findall('tag')):
                if tag.get('k','').startswith('sidewalk'): way.remove(tag)
            ET.SubElement(way,'tag',k='sidewalk',v='both')
            sidewalks.append(way.get('id'))
    way_ids={w.get('id') for w in ways}
    node_ids={n.get('ref') for w in ways for n in w.findall('nd')}
    result=ET.Element('osm',dict(root.attrib))
    result.extend(n for n in root.findall('node') if n.get('id') in node_ids)
    result.extend(ways)
    exempt=[]
    for relation in root.findall('relation'):
        tags={t.get('k'):t.get('v') for t in relation.findall('tag')}
        if tags.get('type')=='restriction' and all(
            m.get('ref') in (way_ids if m.get('type')=='way' else node_ids)
            for m in relation.findall('member')):
            # SUMO connections cannot exempt a vehicle class. A restriction that
            # excepts buses would otherwise also block them: at the Hamilton GO
            # Centre it forced simulated buses to loop 650 m around the block.
            if set(tags.get('except','').split(';'))&BUS_EXEMPT_TAGS:
                exempt.append(dict(relation=relation.get('id'),restriction=tags.get('restriction'),**{'except':tags['except']},
                    members=[dict(role=m.get('role'),type=m.get('type'),ref=m.get('ref')) for m in relation.findall('member')]))
                continue
            result.append(relation)
    (target.parent/'bus_access_audit.json').write_text(json.dumps(dict(
        rule='Infer bus access from OSM bus-route membership, preserving explicit bus tags',
        ways=inferred,attached_sidewalk_ways=sidewalks,sidewalk_assumption='Synthetic attached sidewalks replace separate/unspecified sidewalks on OSM bus corridors',
        restriction_rule='Turn restrictions tagged except=psv or except=bus are omitted because SUMO cannot exempt buses from a connection prohibition; other vehicles gain these turns',
        omitted_bus_exempt_restrictions=exempt,
        omitted_ways=omitted),indent=2)+'\n')
    ET.ElementTree(result).write(target,encoding='utf-8',xml_declaration=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=CONFIG)
    parser.add_argument('--rebuild',action='store_true')
    args=parser.parse_args()
    config=json.loads(args.config.read_text())
    service=select_service(config)
    # The route-set config names its network folder; the default is data/networks/hamilton.
    NETWORK=network_directory(config)
    NETWORK.mkdir(parents=True,exist_ok=True)
    osm=ROOT/'data/raw/hamilton.osm.xml'
    west,south,east,north=config['bbox']
    url='https://api.openstreetmap.org/api/0.6/map'
    if osm.exists():
        bounds=next(item for _,item in ET.iterparse(osm,events=('start',)) if item.tag=='bounds')
        cached=[float(bounds.get(k)) for k in ('minlon','minlat','maxlon','maxlat')]
        if cached!=config['bbox']:
            raise ValueError('Cached OSM bounds differ: preserve/archive data/raw/hamilton* before selecting a new footprint')
    else:
        download_map(config['bbox'],osm)
    roads=NETWORK/'roads.osm.xml'
    omitted_ways=ROOT/config['omitted_ways'] if config.get('omitted_ways') else OMITTED_WAYS
    if args.rebuild or not roads.exists(): road_extract(osm,roads,omitted_ways)
    network=NETWORK/'network.net.xml'
    if args.rebuild or not network.exists():
        # Existing weekly inputs may be hard-linked to the working network.
        # Generate a new inode and replace the path only after successful build.
        with tempfile.NamedTemporaryFile(dir=NETWORK,suffix='.net.xml',delete=False) as stream:
            staged_network=Path(stream.name)
        with (NETWORK/'netconvert.log').open('w') as log:
            subprocess.run([binary('netconvert'),'--osm-files',str(roads),'--output-file',str(staged_network),
                '--node-files',str(ROOT/'configs/hamilton_junctions.nod.xml'),
                '--osm.sidewalks','--osm.crossings','--sidewalks.guess.from-permissions',
                '--crossings.guess','--walkingareas','--geometry.remove','--junctions.join',
                '--tls.join','--tls.join-dist','50','--tls.layout','incoming',
                '--tls.allred.time','2','--tls.discard-simple','--output.street-names','true'],
                stdout=log,stderr=subprocess.STDOUT,check=True)
        staged_network.replace(network)
    selected=NETWORK/'selected_gtfs.zip'
    # Build conservative incoming phases first as a safe fallback for complex
    # joined signals, then regenerate compatible opposing-direction programs.
    from signal_plans import ensure_hamilton_signals
    ensure_hamilton_signals(network,roads,ROOT/'configs/hamilton_junctions.nod.xml')
    write_selected_feed(selected,service)
    # Simulated buses must follow the published GTFS shapes: the calibration
    # estimators measure real vehicles along those shapes. The mapper audits
    # connectivity, deviation, coverage and stop displacement and raises on failure.
    shape_audit=map_service(network,selected,service,NETWORK)
    (NETWORK/'service.json').write_text(json.dumps(service,indent=2)+'\n')
    (NETWORK/'manifest.json').write_text(json.dumps(dict(created_at=datetime.now(timezone.utc).isoformat(),
        config=config,osm_query=url,osm_sha256=sha256(osm),roads_sha256=sha256(roads),gtfs_sha256=sha256(GTFS),
        junction_patch_sha256=sha256(ROOT/'configs/hamilton_junctions.nod.xml'),
        network_sha256=sha256(network),trips=len(service['trips']),stops=len(service['stops']),
        stop_visits=sum(len(t['stops']) for t in service['trips'].values()),
        mapping=SHAPE_POLICY['rule'],shape_policy=SHAPE_POLICY,
        shape_audit_sha256=sha256(NETWORK/'shape_audit.json'),
        max_route_to_shape_m=max(s['max_route_to_shape_m'] for s in shape_audit['shapes'].values()),
        max_stop_displacement_m=shape_audit['stops']['max_displacement_m'],
        limitations='OSM-inferred signals/sidewalks; only selected transit lines; bus-exempt turn restrictions omitted for all vehicles; listed driveway ways omitted'),indent=2)+'\n')
    print(f'Prepared {len(service["trips"])} full trips in {NETWORK}',flush=True)


if __name__=='__main__':
    main()
