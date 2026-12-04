"""Reproducible background-car demand scaling, leaving transit demand fixed."""
from copy import deepcopy
import hashlib
import math
import random
import xml.etree.ElementTree as ET

from scenario import save_xml


def scale_background_traffic(path, multiplier, seed):
    if (isinstance(multiplier,bool) or not isinstance(multiplier,(int,float))
            or not math.isfinite(multiplier) or multiplier<=0):
        raise ValueError('Traffic multiplier must be finite and positive')
    if type(seed) is not int or not 0 <= seed < 2**31:
        raise ValueError('Traffic seed must be an integer in [0, 2**31)')
    root=ET.parse(path).getroot()
    if any(e.tag in ('flow','trip') and (e.get('type')=='private_car' or e.get('id','').startswith('car_')) for e in root):
        raise ValueError('Traffic scaling requires explicit background vehicle routes')
    cars=[e for e in root if e.tag=='vehicle' and e.get('id','').startswith('car_')]
    car_set=set(cars)
    if any(e.tag=='vehicle' and e.get('type')=='private_car' and e not in car_set for e in root):
        raise ValueError('Background cars must use the car_ ID prefix for accounting')
    count=len(cars);target=int(math.floor(count*multiplier+.5))
    details=dict(multiplier=multiplier,seed=seed,original_vehicles=count,vehicles=target,
                 method='Hash-ranked thinning; route copies with +/-30s departure jitter for added cars')
    if multiplier==1:return details
    if not cars:
        return details
    ranked=sorted(cars,key=lambda e:hashlib.sha256(f'{seed}:{e.get("id")}'.encode()).digest())
    lo=min(float(e.get('depart')) for e in cars);hi=max(float(e.get('depart')) for e in cars)
    for car in cars:root.remove(car)
    selected=list(ranked[:min(target,count)])
    used_ids={e.get('id') for e in root}|{e.get('id') for e in cars}
    for i in range(count,target):
        source=ranked[(i-count)%count];copy_number=(i-count)//count+1
        clone=deepcopy(source);name=f'{source.get("id")}__volume_{copy_number}'
        if name in used_ids:raise ValueError('Scaled vehicle ID collision')
        used_ids.add(name);clone.set('id',name)
        rng=random.Random(f'{seed}:{name}:departure')
        clone.set('depart',f'{min(hi,max(lo,float(source.get("depart"))+rng.uniform(-30,30))):.2f}')
        selected.append(clone)
    root.extend(selected)
    definitions=[e for e in root if e.tag not in ('vehicle','person','flow','trip','personFlow')]
    travelers=[e for e in root if e not in definitions]
    travelers.sort(key=lambda e:(float(e.get('depart',e.get('begin','0'))),e.get('id','')))
    root[:]=definitions+travelers
    save_xml(root,path)
    return details
