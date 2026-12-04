"""Freeze solver/controller source, original requests and simulation inputs."""
from dataclasses import asdict
import hashlib
import importlib.metadata
import json
from pathlib import Path
import shutil
import sys


def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''): h.update(block)
    return h.hexdigest()


def snapshot(folder,meta,orders):
    root=Path(__file__).resolve().parents[2]
    folder=Path(folder);archive=folder/'optimization/source';archive.mkdir(parents=True,exist_ok=True)
    files=list((root/'src').rglob('*.py'))+[root/'requirements.txt',root/'requirements-optimization.txt']
    hashes={}
    for path in files:
        relative=path.relative_to(root);destination=archive/relative
        destination.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(path,destination)
        hashes[str(relative)]=digest(path)
    inputs=folder.parent/'inputs'
    payload=dict(config=meta['optimization'],seed=meta['seed'],python=sys.version,
        versions={p:importlib.metadata.version(p) for p in ('gurobipy','eclipse-sumo','traci','sumolib')},
        source_sha256=hashes,input_sha256={str(p.relative_to(inputs)):digest(p) for p in inputs.iterdir() if p.is_file()},
        network_file=meta['network_file'],network_sha256=digest(meta['network_file']))
    manuscript=root.parent/'paper/manuscript.tex'
    if manuscript.exists():
        shutil.copy2(manuscript,archive/'manuscript.tex')
    payload.update(model_schema='cp_ap_centre_holding_v1',outside_option='held_at_centre',
        instant_admission='planned_then_spare_capacity' if meta['optimization'].get('opportunistic_instant',False) else 'fixed_cp_allocations',
        service_extension='physical_courier_comparison' if meta.get('physical_couriers') else 'none',
        manuscript=dict(path='paper/manuscript.tex',sha256=digest(manuscript)) if manuscript.exists() else None)
    if meta['optimization'].get('dispatch_policy')=='shared_fcfs':
        payload.update(model_schema='shared_fcfs_v1',instant_admission='shared_fcfs',advance_reservations=0)
    (folder/'optimization/execution_manifest.json').write_text(json.dumps(payload,indent=2)+'\n')
    (folder/'optimization/original_requests.json').write_text(json.dumps([asdict(o) for o in orders],indent=2)+'\n')
