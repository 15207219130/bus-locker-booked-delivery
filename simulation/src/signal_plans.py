"""Rebuild generated signal plans with consistent internal junction logic.

Road geometry/speeds/permissions and external lane movements must remain exact.
Joined controllers rejected by SUMO are regenerated as separate controllers at
the same physical junctions. No signal, crossing, or road movement is removed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import shutil
import os
import xml.etree.ElementTree as ET

from scenario import binary

POLICY = 'opposites_downtown_separation_v3'
POLICY_CONFIG = Path(__file__).resolve().parents[1]/'configs/hamilton_signal_policy.json'


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''): h.update(block)
    return h.hexdigest()


def network_data(path):
    lanes={};movements=set();controlled={};programs={};signals={};pedestrian={}
    for _,node in ET.iterparse(path,events=['end']):
        if node.tag=='edge':
            if node.get('function') in ('crossing','walkingarea'):
                pedestrian[node.get('id')]=hashlib.sha256(json.dumps([(child.tag,sorted(child.attrib.items())) for child in node.iter()]).encode()).hexdigest()
            if not node.get('id').startswith(':'):
                for lane in node.findall('lane'):
                    lanes[lane.get('id')]=dict(lane.attrib)
            node.clear()
        elif node.tag=='connection':
            key=tuple(node.get(k) for k in ('from','to','fromLane','toLane'))
            if not node.get('from').startswith(':'): movements.add(key)
            if node.get('tl'):
                controlled.setdefault(node.get('tl'),set()).add((*key,node.get('via'),node.get('linkIndex')))
            node.clear()
        elif node.tag=='tlLogic':
            programs[node.get('id')]=ET.tostring(node,encoding='unicode');node.clear()
        elif node.tag=='junction':
            if node.get('type','').startswith('traffic_light'):
                signals[node.get('id')]={k:v for k,v in node.attrib.items() if k!='intLanes'}
            node.clear()
    return lanes,movements,controlled,programs,signals,pedestrian


def audit_roads(source,candidate):
    a=network_data(source);b=network_data(candidate)
    if a[0]!=b[0] or a[1]!=b[1]:
        raise ValueError('Signal rebuild changed external lanes or permitted road movements')
    if a[4]!=b[4]: raise ValueError('Signal rebuild changed physical signalized junctions')
    if a[5]!=b[5]: raise ValueError('Signal rebuild changed crossings or walking areas')
    return dict(external_lanes=len(a[0]),external_movements=len(a[1]),traffic_lights=len(b[3]),
        original_controllers=len(a[3]),signalized_junctions=len(b[4]),pedestrian_edges=len(b[5]),
        road_geometry_speeds_permissions_unchanged=True,pedestrian_geometry_unchanged=True,
        max_lane_length_change_m=0)


def controller_junctions(path,ids):
    """Find physical junctions controlled by a rejected joined controller."""
    ends={};found=set()
    for _,node in ET.iterparse(path,events=['end']):
        if node.tag=='edge':
            if node.get('to'): ends[node.get('id')]=node.get('to')
            node.clear()
        elif node.tag=='connection':
            if node.get('tl') in ids and node.get('from') in ends:
                found.add(ends[node.get('from')])
            node.clear()
        elif node.tag in ('junction','tlLogic'): node.clear()
    if not found: raise ValueError('Cannot identify physical junctions for incompatible controllers')
    return found


def audit_exclusions(path,excluded):
    """Fail if a requested physical junction was silently omitted or rejoined."""
    ends={};controllers={junction:set() for junction in excluded}
    for _,node in ET.iterparse(path,events=['end']):
        if node.tag=='edge':
            if node.get('to') in controllers:ends[node.get('id')]=node.get('to')
            node.clear()
        elif node.tag=='connection':
            junction=ends.get(node.get('from'))
            if junction is not None and node.get('tl'):controllers[junction].add(node.get('tl'))
            node.clear()
        elif node.tag in ('junction','tlLogic'):node.clear()
    for junction,ids in controllers.items():
        if ids!={junction}:raise ValueError(f'Requested separate controller missing or rejoined: {junction}')
    return {junction:sorted(ids) for junction,ids in sorted(controllers.items())}


def validate(path,log):
    result=subprocess.run([binary('sumo'),'-n',str(path),'--begin','0','--end','0',
        '--no-step-log','true','--duration-log.disable','true'],text=True,capture_output=True)
    text=result.stdout+result.stderr;Path(log).write_text(text)
    if result.returncode: raise ValueError(f'SUMO rejected network; see {log}')
    return set(re.findall(r"at tlLogic '([^']+)' is incompatible",text))


def resolve_requested(source,requested):
    """Map policy junction ids onto the source network's junction ids.

    netconvert names a joined junction after its member OSM nodes, so the cluster that contains a
    requested physical junction changes its id whenever the kept road set changes. A requested id
    that is absent is replaced by the junction whose id shares an OSM node id with it.
    """
    present=set()
    for _,node in ET.iterparse(source,events=['end']):
        if node.tag=='junction':
            if not node.get('id','').startswith(':'):present.add(node.get('id'))
            node.clear()
        elif node.tag in ('edge','connection','tlLogic'):node.clear()
    def members(jid):return {p for p in jid.replace('cluster_','').split('_') if p.isdigit()}
    resolved={}
    for jid in requested:
        if jid in present:resolved[jid]=[jid];continue
        want=members(jid)
        hits=sorted(j for j in present if members(j)&want)
        if not hits:raise ValueError(f'Cannot resolve requested junction {jid}: no junction shares one of its OSM nodes')
        resolved[jid]=hits  # the physical junction may now be several netconvert junctions
    return resolved


def rebuild(source,output,roads,nodes):
    source,output,roads,nodes=map(Path,(source,output,roads,nodes))
    if source.resolve()==output.resolve(): raise ValueError('Preserve the source network; use a distinct output')
    output.parent.mkdir(parents=True,exist_ok=True)
    audit_path=output.with_suffix('.audit.json')
    signature=dict(source_sha256=sha(source),roads_sha256=sha(roads),nodes_sha256=sha(nodes),
        policy=POLICY,signal_policy_sha256=sha(POLICY_CONFIG))
    resolved=resolve_requested(source,json.loads(POLICY_CONFIG.read_text())['excluded_junctions'])
    requested={j for hits in resolved.values() for j in hits}
    if output.exists():
        audit=json.loads(audit_path.read_text())
        if any(audit.get(k)!=v for k,v in signature.items()) or audit['output_sha256']!=sha(output):
            raise ValueError('Signal inputs/output changed; choose a fresh network destination')
        return audit
    with tempfile.TemporaryDirectory(dir=output.parent,prefix='signal_build_') as temp:
        candidate=Path(temp)/'candidate.net.xml'
        command=[binary('netconvert'),'--osm-files',str(roads),'--output-file',str(candidate),
            '--node-files',str(nodes),'--osm.sidewalks','--osm.crossings','--sidewalks.guess.from-permissions',
            '--crossings.guess','--walkingareas','--geometry.remove','--junctions.join',
            '--tls.join','--tls.join-dist','50','--tls.layout','opposites',
            '--tls.allred.time','2','--tls.discard-simple','--output.street-names','true']
        excluded=set(requested);rejected=set()
        for attempt in range(4):
            args=command+(['--tls.join-exclude',','.join(sorted(excluded))] if excluded else [])
            with output.with_suffix(f'.build_{attempt}.log').open('w') as log:
                subprocess.run(args,stdout=log,stderr=subprocess.STDOUT,check=True)
            road_audit=audit_roads(source,candidate)
            separation_audit=audit_exclusions(candidate,requested)
            bad=validate(candidate,output.with_suffix(f'.validation_{attempt}.log'))
            if not bad: break
            rejected.update(bad)
            additions=controller_junctions(candidate,bad)-excluded
            if not additions: raise ValueError('Signal/junction compatibility remains unresolved')
            excluded.update(additions)
        else: raise ValueError('Signal/junction compatibility remains unresolved')
        candidate.replace(output)
    audit=dict(**signature,**road_audit,rejected_joined_controllers=sorted(rejected),
        requested_junctions_resolved=resolved,
        excluded_from_controller_joining=sorted(excluded),requested_separate_controllers=separation_audit,
        output_sha256=sha(output))
    audit_path.write_text(json.dumps(audit,indent=2)+'\n')
    return audit


def ensure_hamilton_signals(network,roads,nodes):
    """Upgrade the working cache atomically; never mutate archived hard links."""
    network=Path(network);marker=network.parent/'signal_plan_audit.json'
    current=sha(network)
    if marker.exists():
        existing=json.loads(marker.read_text())
        if (existing.get('policy')==POLICY and existing['output_sha256']==current and existing['roads_sha256']==sha(roads)
                and existing['nodes_sha256']==sha(nodes) and existing.get('signal_policy_sha256')==sha(POLICY_CONFIG)):
            return existing
    cache=network.parent/'signal_plans'/POLICY/sha(POLICY_CONFIG)[:12]/current
    cache.mkdir(parents=True,exist_ok=True)
    source=cache/'source.net.xml'
    if not source.exists(): os.link(network,source)
    audit=rebuild(source,cache/'network.net.xml',roads,nodes)
    with tempfile.NamedTemporaryFile(dir=network.parent,delete=False,suffix='.net.xml') as stream:
        staged=Path(stream.name)
    try:
        shutil.copyfile(cache/'network.net.xml',staged)
        staged.replace(network)
    finally:
        staged.unlink(missing_ok=True)
    marker.write_text(json.dumps(audit,indent=2)+'\n')
    return audit


if __name__=='__main__':
    root=Path(__file__).resolve().parents[1]
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--roads',type=Path,default=root/'data/networks/hamilton/roads.osm.xml')
    parser.add_argument('--nodes',type=Path,default=root/'configs/hamilton_junctions.nod.xml')
    args=parser.parse_args();print(json.dumps(rebuild(args.source,args.output,args.roads,args.nodes),indent=2))
