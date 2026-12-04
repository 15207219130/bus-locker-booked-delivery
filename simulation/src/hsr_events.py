"""Conservative, schedule-independent HSR passage and stationary-vicinity proxies.

No event in this module is an inferred passenger service event. Sample brackets
are observation support intervals, not calibrated probabilistic GPS intervals.
"""
import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path

import numpy as np
from pyproj import Transformer

from hamilton_gtfs import read_tables, seconds
from hsr_observations import service_epoch

POLICY = dict(lateral_tolerance_m=60, maximum_gap_seconds=180, maximum_speed_mps=30,
              reverse_noise_allowance_m=15, branch_separation_m=60,
              ambiguity_cost_delta=4, lateral_cost_scale_m=15,
              stationary_radius_m=40, stationary_displacement_m=10,
              terminal_exit_radius_m=60,
              terminal_zone_m=40, terminal_exit_m=60, anchor_minimum_coverage=0.9, anchor_maximum_from_end=8,
              implausible_schedule_offset_seconds=1800,
              schedule_window='terminal events whose midpoint lies more than implausible_schedule_offset_seconds from the scheduled time are flagged, not dropped; vehicles parked at a terminal can report a stale or future trip label',
              terminal_zone='Euclidean distance to the GTFS terminal stop; exit/entry judged by unambiguous shape progress beyond the exit radius; one zone sample suffices',
              anchor='fixed stops-from-end per route/direction, chosen by passage coverage on fitting dates before any comparison',
              passage='linear proxy with actual adjacent observation brackets; no endpoint extrapolation',
              matching='multiple local segment candidates; forward/backward sequence costs; no schedule',
              dwell='stationary vicinity proxy; signal/queue stops cannot be distinguished from service',
              segment='elapsed time includes stops and traffic; not pure driving time',
              uncertainty='support bracket, not a calibrated confidence interval')
GATE = dict(minimum_distinct_trips_per_route=20, absolute_median_error_seconds=30,
            p90_absolute_error_seconds=90, scenario='60s_sigma5m',
            phases_seconds=[0,20,40], synthetic_wrong_ordered_transitions=0,
            pooling='median per unique trip across phases; phase results also reported')
GATE_V2 = dict(version=2, scenario='60s_sigma5m', phases_seconds=[0,20,40], minimum_distinct_trips_per_route=20,
               departure=dict(reference='dense_trace_terminal_zone_exit_estimate', absolute_median_error_seconds=30,
                              p90_absolute_error_seconds=60, minimum_coverage=0.8),
               anchor_segment=dict(reference='dense_trace_departure_to_anchor_passage_elapsed', absolute_median_error_seconds=30,
                                   p90_absolute_error_seconds=90, minimum_coverage=0.8),
               synthetic_wrong_ordered_transitions=0,
               supersedes=dict(version=1, observable='terminal_to_terminal passage elapsed',
                   reason='Unobservable by construction: simulated traces start and end at the terminals, and the live feed '
                          'changes trip ID before the final stop (4-10% of instances have any sample within 40 m of the last stop). '
                          'Version 2 measures first-stop zone exit and elapsed time to a frozen anchor stop near the end.'))
WGS_TO_METRIC = Transformer.from_crs('EPSG:4326', 'EPSG:32617', always_xy=True)


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False)+'\n')


def write_csv(path, rows, fields=()):
    columns = sorted(set(fields).union(*(r.keys() for r in rows)))
    with Path(path).open('w', newline='') as f:
        writer = csv.DictWriter(f, columns); writer.writeheader(); writer.writerows(rows)


class Shape:
    """Metric polyline plus independent GTFS distance units (never assumed metres)."""
    def __init__(self, xy, distances):
        self.xy = np.asarray(xy, dtype=float)
        self.delta = np.diff(self.xy, axis=0)
        self.length = np.linalg.norm(self.delta, axis=1)
        self.s = np.r_[0., np.cumsum(self.length)]
        self.distances = np.asarray(distances, dtype=float)
        if len(self.xy) < 2 or self.s[-1] <= 0:
            raise ValueError('Shape must contain positive length')
        if np.any(np.diff(self.distances)<0) or not np.all(np.isfinite(self.distances)):
            raise ValueError('Missing/nonmonotone GTFS shape distances')

    def candidates(self, x, y):
        d2 = self.length**2
        fraction = np.sum((np.array([x,y])-self.xy[:-1])*self.delta, axis=1)/np.where(d2>0,d2,1)
        clipped = np.clip(fraction,0,1)
        lateral = np.linalg.norm(self.xy[:-1]+clipped[:,None]*self.delta-[x,y], axis=1)
        progress = self.s[:-1]+clipped*self.length
        # Adjacent segments give the same branch near vertices. Keep local minima
        # in distance, then merge only the same progress (never overlapping visits).
        eligible = np.flatnonzero((lateral<=POLICY['lateral_tolerance_m']) & (self.length>0))
        candidates=[]
        for j in eligible:
            if j>0 and lateral[j-1]<lateral[j]-1e-8 and abs(progress[j-1]-progress[j])<60: continue
            if j+1<len(lateral) and lateral[j+1]<lateral[j]-1e-8 and abs(progress[j+1]-progress[j])<60: continue
            c=dict(s=float(progress[j]), lateral=float(lateral[j]), segment=int(j),
                   endpoint_clipped=bool((j==0 and fraction[j]<-1e-8) or
                                         (j==len(lateral)-1 and fraction[j]>1+1e-8)))
            if not any(abs(c['s']-o['s'])<1e-6 for o in candidates): candidates.append(c)
        return sorted(candidates,key=lambda c:c['s'])


def locate_stops(shape, visits):
    visits = [dict(v) for v in sorted(visits,key=lambda v:int(v['sequence']))]
    for v in visits:
        d=v.get('distance')
        v['s']=None
        if d is not None and str(d).strip()!='':
            d=float(d)
            if shape.distances[0]<=d<=shape.distances[-1]:
                v['s']=float(np.interp(d,shape.distances,shape.s)); v['location_method']='gtfs_distance_units_interpolated_to_metric'
    for i,v in enumerate(visits):
        if v['s'] is not None: continue
        lower=max((u['s'] for u in visits[:i] if u['s'] is not None),default=0.)
        upper=min((u['s'] for u in visits[i+1:] if u['s'] is not None),default=shape.s[-1])
        c=[c for c in shape.candidates(v['x'],v['y']) if lower-1e-6<=c['s']<=upper+1e-6]
        if c:
            best=min(c,key=lambda a:a['lateral'])
            near=[a for a in c if a['lateral']<=best['lateral']+5]
            if max(a['s'] for a in near)-min(a['s'] for a in near)<=POLICY['branch_separation_m']:
                v['s']=best['s'];v['location_method']='ordered_stop_projection'
        if v['s'] is None: v['location_method']='unresolved_stop_projection'
    valid=[v['s'] for v in visits if v['s'] is not None]
    if any(b<a-1e-6 for a,b in zip(valid,valid[1:])):
        raise ValueError('Nonmonotone stop distances')
    return visits


def _transition(a,b,dt):
    delta=np.array([c['s'] for c in b])[None,:]-np.array([c['s'] for c in a])[:,None]
    valid=(delta>=-POLICY['reverse_noise_allowance_m']) & (delta<=POLICY['maximum_speed_mps']*dt+15)
    return np.where(valid,np.minimum(delta,0)**2/225,np.inf)


def _solve_block(block, audit, block_id):
    if not block:return []
    forward=[np.array([c['lateral']**2/225 for c in block[0]['candidates']])]
    transitions=[]
    for i in range(1,len(block)):
        tr=_transition(block[i-1]['candidates'],block[i]['candidates'],block[i]['t']-block[i-1]['t'])
        transitions.append(tr)
        f=np.min(forward[-1][:,None]+tr,axis=0)+np.array([c['lateral']**2/225 for c in block[i]['candidates']])
        if not np.any(np.isfinite(f)):
            audit['rejected_branch_jump_boundaries']+=1
            return _solve_block(block[:i],audit,block_id)+_solve_block(block[i:],audit,block_id+1000000+i)
        forward.append(f)
    backward=[None]*len(block);backward[-1]=np.zeros(len(block[-1]['candidates']))
    for i in range(len(block)-2,-1,-1):
        emit=np.array([c['lateral']**2/225 for c in block[i+1]['candidates']])
        backward[i]=np.min(transitions[i]+emit[None,:]+backward[i+1][None,:],axis=1)
    # Trace one coherent optimum; ambiguity is evaluated against *all* near-optimal paths.
    chosen=[0]*len(block);chosen[-1]=int(np.argmin(forward[-1]))
    for i in range(len(block)-2,-1,-1):chosen[i]=int(np.argmin(forward[i]+transitions[i][:,chosen[i+1]]))
    best=float(np.min(forward[-1]));result=[];highwater=-math.inf
    for i,row in enumerate(block):
        choices=[c for j,c in enumerate(row['candidates']) if forward[i][j]+backward[i][j]<=best+POLICY['ambiguity_cost_delta']]
        ambiguous=max(c['s'] for c in choices)-min(c['s'] for c in choices)>POLICY['branch_separation_m']
        selected=row['candidates'][chosen[i]]
        if not ambiguous:
            if selected['s']<highwater-POLICY['reverse_noise_allowance_m']:
                ambiguous=True;audit['cumulative_reverse_rejections']+=1
            else:highwater=max(highwater,selected['s'])
        if ambiguous:audit['ambiguous_samples']+=1
        result.append(dict(row,**row['candidates'][chosen[i]],ambiguous=ambiguous,block=block_id))
    return result


def match_samples(shape,samples,audit):
    bytime={}
    for raw in samples:
        r=dict(raw);r['t']=float(r['t']);t=r['t']
        if t in bytime:
            if any(float(r[k])!=float(bytime[t][k]) for k in ('x','y')):
                audit['conflicting_timestamps']+=1;return []
            audit['duplicates_removed']+=1
        else:bytime[t]=r
    result=[];block=[];block_id=0
    for row in sorted(bytime.values(),key=lambda r:r['t']):
        row['candidates']=shape.candidates(row['x'],row['y'])
        if block and row['t']-block[-1]['t']>POLICY['maximum_gap_seconds']:
            result.extend(_solve_block(block,audit,block_id));block=[];block_id+=1;audit['long_gap_boundaries']+=1
        if not row['candidates']:
            result.extend(_solve_block(block,audit,block_id));block=[];block_id+=1
            result.append(dict(row,ambiguous=True,block=-1));audit['off_shape_samples']+=1
        else:block.append(row)
    result.extend(_solve_block(block,audit,block_id))
    return result


def _connected(a,b):
    return (not a['ambiguous'] and not b['ambiguous'] and a['block']==b['block'] and
            0<b['t']-a['t']<=POLICY['maximum_gap_seconds'])


def _distance(a,b):return math.hypot(a['x']-b['x'],a['y']-b['y'])


def estimate(shape,stops,samples):
    audit=Counter({k:0 for k in ('wrong_ordered_transitions','ambiguous_samples','conflicting_timestamps')})
    matched=match_samples(shape,samples,audit)
    passages=[];dwells=[];segments=[];departures=[]
    for stop in stops:
        if stop.get('s') is None:audit['unlocated_stops']+=1;continue
        hits=[]
        for a,b in zip(matched,matched[1:]):
            if not _connected(a,b) or a.get('endpoint_clipped') or b.get('endpoint_clipped'):continue
            if a['s']<=stop['s']<=b['s'] and b['s']>a['s']+1e-6:
                f=(stop['s']-a['s'])/(b['s']-a['s'])
                hits.append(dict(stop_id=stop['stop_id'],sequence=stop['sequence'],progress_m=stop['s'],
                    stops_from_end=len(stops)-1-stops.index(stop),scheduled_time=stop.get('scheduled_departure'),
                    time_lower=a['t'],time_upper=b['t'],time_estimate=a['t']+f*(b['t']-a['t']),
                    uncertainty_seconds=b['t']-a['t'],arrival_time=None,departure_time=None,
                    lateral_lower_m=a['lateral'],lateral_upper_m=b['lateral'],
                    progress_lower_m=a['s'],progress_upper_m=b['s'],
                    location_support='two_adjacent_on_shape_samples',
                    method='bracketed_linear_passage_proxy',block=a['block']))
        # Distinct noise recrossings do not establish a unique event.
        if len(hits)==2 and abs(hits[0]['time_estimate']-hits[1]['time_estimate'])<1e-8 and hits[0]['time_upper']==hits[1]['time_lower']:
            hit=hits[0];hit['time_lower']=hit['time_upper']=hit['time_estimate'];hit['uncertainty_seconds']=0
            hit['location_support']='exact_shared_observed_shape_progress';hits=[hit]
        elif len(hits)>1:
            # A bus standing at the stop produces one crossing into and one out of
            # the stop progress. When every sample between the two brackets lies at
            # the stop, this is one visit: widen the bracket, never pick one side.
            hits.sort(key=lambda h:h['time_lower']);chain=True
            for a,b in zip(hits,hits[1:]):
                between=[r for r in matched if a['time_upper']<=r['t']<=b['time_lower']]
                if not between or any(r.get('ambiguous') or r.get('s') is None or abs(r['s']-stop['s'])>POLICY['reverse_noise_allowance_m'] for r in between):
                    chain=False;break
            if chain:
                hit=dict(hits[0],time_upper=hits[-1]['time_upper'],progress_upper_m=hits[-1]['progress_upper_m'],lateral_upper_m=hits[-1]['lateral_upper_m'])
                hit['time_estimate']=(hit['time_lower']+hit['time_upper'])/2;hit['uncertainty_seconds']=hit['time_upper']-hit['time_lower']
                hit['location_support']='stationary_at_stop_merged_crossings';hit['method']='bracketed_stationary_visit_proxy';hits=[hit]
                audit['merged_stationary_crossings']+=1
        if len(hits)==1:passages.append(hits[0])
        elif len(hits)>1:audit['ambiguous_repeated_crossings']+=1
    passages.sort(key=lambda p:p['sequence'])
    bad_order={p['sequence'] for a,b in zip(passages,passages[1:]) if b['time_estimate']<=a['time_estimate'] for p in (a,b)}
    audit['wrong_ordered_transitions']=sum(b['time_estimate']<=a['time_estimate'] for a,b in zip(passages,passages[1:]))
    passages=[p for p in passages if p['sequence'] not in bad_order]
    byseq={p['sequence']:p for p in passages}
    named=[s for s in stops if s.get('timepoint',True) or s in (stops[0],stops[-1])]
    pairs=[(a,b,'named_stop_segment') for a,b in zip(named,named[1:])]
    if len(stops)>1:pairs.append((stops[0],stops[-1],'terminal_to_terminal'))
    for sa,sb,kind in pairs:
        a=byseq.get(sa['sequence']);b=byseq.get(sb['sequence'])
        if a is None or b is None:continue
        lower=b['time_lower']-a['time_upper'];upper=b['time_upper']-a['time_lower']
        elapsed=b['time_estimate']-a['time_estimate']
        if elapsed<=0 or upper<=0 or lower<0:
            audit['nonpositive_or_ambiguous_segments']+=1;continue
        segments.append(dict(from_sequence=sa['sequence'],to_sequence=sb['sequence'],
            from_stop_id=sa['stop_id'],to_stop_id=sb['stop_id'],kind=kind,
            elapsed_estimate=elapsed,elapsed_lower=lower,elapsed_upper=upper,
            endpoint_brackets_json=json.dumps([[a['time_lower'],a['time_upper']],[b['time_lower'],b['time_upper']]]),
            measurement='stop_to_stop_elapsed_including_stops_and_traffic'))
    audit['missing_terminal_passages']=sum(s['sequence'] not in byseq for s in (stops[0],stops[-1])) if stops else 0
    i=0
    while i<len(matched)-1:
        a=matched[i]
        near=[s for s in stops if s.get('s') is not None and not a['ambiguous'] and
              abs(s['s']-a['s'])<=60 and _distance(a,s)<=40]
        if len(near)!=1:i+=1;continue
        stop=near[0];j=i
        while j+1<len(matched) and _connected(matched[j],matched[j+1]) and _distance(a,matched[j+1])<=10 and _distance(stop,matched[j+1])<=40:
            j+=1
        if j==i:i+=1;continue
        pre=matched[i-1] if i else None;post=matched[j+1] if j+1<len(matched) else None
        left=pre is None or not _connected(pre,a) or _distance(pre,a)<=10
        right=post is None or not _connected(matched[j],post) or _distance(matched[j],post)<=10
        d=dict(stop_id=stop['stop_id'],sequence=stop['sequence'],stationary_first_time=a['t'],stationary_last_time=matched[j]['t'],
            duration_lower=matched[j]['t']-a['t'],duration_upper=None if left or right else post['t']-pre['t'],
            left_censored=left,right_censored=right,
            pre_moving_time=None if left else pre['t'],post_moving_time=None if right else post['t'],
            sample_count=j-i+1,measurement='stationary_stop_vicinity_proxy',
            limitation='signal_or_queue_or_service_unidentified; no passenger inference')
        dwells.append(d)
        if stop['sequence']==stops[0]['sequence'] and not right and _distance(stop,post)>60 and post['s']-stop['s']>60:
            scheduled=stop.get('scheduled_departure')
            lo=matched[j]['t'];hi=post['t']
            departures.append(dict(origin_stop=stop['stop_id'],sequence=stop['sequence'],earliest_proxy_time=lo,latest_proxy_time=hi,
                scheduled_departure_time=scheduled,delay_lower_seconds=None if scheduled is None else lo-scheduled,
                delay_upper_seconds=None if scheduled is None else hi-scheduled,
                signed_delay_midpoint_seconds=None if scheduled is None else (lo+hi)/2-scheduled,
                uncertainty_seconds=hi-lo,measurement='stationary_origin_departure_proxy',left_censored=left))
        i=j+1
    if len(departures)>1:audit['ambiguous_terminal_departures']+=1;departures=[]
    zone_events,zone_audit=terminal_zone_events(matched,stops)
    audit.update(zone_audit)
    audit['input_samples']=len(samples);audit['matched_samples']=sum(not r['ambiguous'] for r in matched)
    return dict(passages=passages,segments=segments,dwells=dwells,terminal_departures=departures,
                terminal_zone_events=zone_events,audit=dict(audit))


def terminal_zone_events(matched, stops):
    """First-stop departure (zone exit) and last-stop arrival (zone entry) brackets.

Zone membership is Euclidean distance to the GTFS terminal stop, so a single
stationary sample suffices. Exit/entry require an unambiguous on-shape sample
beyond the exit radius; off-shape or ambiguous samples break the chain. The
midpoint is a proxy, not a measured door event.
"""
    events=[];audit=Counter()
    if not stops:return events,audit
    rows=matched;zone_m=POLICY['terminal_zone_m'];exit_m=POLICY['terminal_exit_m']
    def clear(r):return r.get('s') is not None and not r.get('ambiguous')
    first=stops[0]
    if first.get('s') is not None:
        zone=[i for i,r in enumerate(rows) if _distance(r,first)<=zone_m]
        if not zone:audit['no_first_terminal_zone_samples']+=1
        else:
            i0,i1=zone[0],zone[-1]
            if any(clear(r) and r['s']>first['s']+exit_m for r in rows[i0+1:i1]):
                audit['ambiguous_first_terminal_reentry']+=1
            else:
                j=i1+1;crawl=False;broken=False
                while j<len(rows) and clear(rows[j]) and rows[j]['s']<=first['s']+exit_m:
                    crawl=True;j+=1
                if j>=len(rows):audit['first_terminal_departure_right_censored']+=1
                elif not clear(rows[j]):audit['first_terminal_departure_chain_broken']+=1
                elif rows[j]['t']-rows[i1]['t']>POLICY['maximum_gap_seconds']:audit['first_terminal_departure_gap']+=1
                else:
                    lo,hi=rows[i1]['t'],rows[j]['t'];scheduled=first.get('scheduled_departure')
                    events.append(dict(kind='first_stop_departure',stop_id=first['stop_id'],sequence=first['sequence'],
                        time_lower=lo,time_upper=hi,time_estimate=(lo+hi)/2,uncertainty_seconds=hi-lo,
                        zone_samples=len(zone),left_censored=i0==0,crawl_within_exit_radius=crawl,
                        exit_progress_m=rows[j]['s']-first['s'],scheduled_time=scheduled,
                        signed_delay_midpoint_seconds=None if scheduled is None else (lo+hi)/2-scheduled,
                        implausible_schedule_offset=scheduled is not None and abs((lo+hi)/2-scheduled)>POLICY['implausible_schedule_offset_seconds'],
                        measurement='terminal_zone_exit_proxy',method='last_zone_sample_to_first_unambiguous_sample_beyond_exit_radius'))
    last=stops[-1]
    if len(stops)>1 and last.get('s') is not None:
        zone=[i for i,r in enumerate(rows) if _distance(r,last)<=zone_m]
        if not zone:audit['no_last_terminal_zone_samples']+=1
        else:
            i0=zone[0]
            if i0==0:audit['last_terminal_arrival_left_censored']+=1
            else:
                p=rows[i0-1]
                if not clear(p) or p['s']>last['s']-zone_m:audit['last_terminal_arrival_chain_broken']+=1
                elif rows[i0]['t']-p['t']>POLICY['maximum_gap_seconds']:audit['last_terminal_arrival_gap']+=1
                else:
                    lo,hi=p['t'],rows[i0]['t'];scheduled=last.get('scheduled_departure')
                    events.append(dict(kind='last_stop_arrival',stop_id=last['stop_id'],sequence=last['sequence'],
                        time_lower=lo,time_upper=hi,time_estimate=(lo+hi)/2,uncertainty_seconds=hi-lo,
                        zone_samples=len(zone),right_censored=zone[-1]==len(rows)-1,approach_progress_m=last['s']-p['s'],
                        scheduled_time=scheduled,signed_delay_midpoint_seconds=None if scheduled is None else (lo+hi)/2-scheduled,
                        implausible_schedule_offset=scheduled is not None and abs((lo+hi)/2-scheduled)>POLICY['implausible_schedule_offset_seconds'],
                        measurement='terminal_zone_entry_proxy',method='last_unambiguous_sample_before_zone_to_first_zone_sample'))
    return events,dict(audit)


def group_key(r):return tuple(str(r[k]) for k in ('service_date','trip_id','vehicle_id'))


def select_anchors(passages, groups):
    """Smallest stops-from-end whose passage coverage over fitting groups meets the policy.

Fixed before any comparison; the same anchor applies to observed and simulated
records. Routes without fitting groups receive no anchor.
"""
    keys=defaultdict(set);per=defaultdict(set)
    for g in groups:keys[(str(g['route']),str(g['direction']))].add(group_key(g))
    for p in passages:per[(str(p['route']),str(p['direction']),int(p['stops_from_end']))].add(group_key(p))
    anchors={}
    for (route,direction),trips in sorted(keys.items()):
        chosen=None;coverage={}
        for k in range(1,POLICY['anchor_maximum_from_end']+1):
            c=len(per[(route,direction,k)]&trips)/len(trips) if trips else 0.;coverage[str(k)]=c
            if chosen is None and c>=POLICY['anchor_minimum_coverage']:chosen=k
        anchors[f'{route}/{direction}']=dict(route=route,direction=direction,stops_from_end=chosen,
            coverage_by_stops_from_end=coverage,fitting_groups=len(trips),
            rule=f"smallest k in 1..{POLICY['anchor_maximum_from_end']} with coverage >= {POLICY['anchor_minimum_coverage']}")
    return anchors


def anchor_segments(departures, passages, anchors):
    """Elapsed time from first-stop zone exit to the frozen anchor passage, with support brackets."""
    byseg={};result=[]
    for p in passages:
        a=anchors.get(f"{p['route']}/{p['direction']}")
        if a and a.get('stops_from_end') is not None and int(p['stops_from_end'])==a['stops_from_end']:byseg[group_key(p)]=p
    for d in departures:
        if d.get('kind','first_stop_departure')!='first_stop_departure':continue
        p=byseg.get(group_key(d))
        if p is None:continue
        elapsed=float(p['time_estimate'])-float(d['time_estimate'])
        lower=float(p['time_lower'])-float(d['time_upper']);upper=float(p['time_upper'])-float(d['time_lower'])
        if elapsed<=0 or upper<=0:continue
        sched=None
        if p.get('scheduled_time') not in (None,'') and d.get('scheduled_time') not in (None,''):
            sched=float(p['scheduled_time'])-float(d['scheduled_time'])
        meta={k:d[k] for k in ('static_sha256','service_date','trip_id','vehicle_id','route','direction','split','fit_eligible','fit_exclusion_reasons_json') if k in d}
        result.append(dict(meta,kind='departure_to_anchor_passage',from_stop_id=d['stop_id'],to_stop_id=p['stop_id'],
            anchor_stops_from_end=int(p['stops_from_end']),to_sequence=int(p['sequence']),
            departure_estimate=float(d['time_estimate']),anchor_passage_estimate=float(p['time_estimate']),
            elapsed_estimate=elapsed,elapsed_lower=max(lower,0.),elapsed_upper=upper,scheduled_elapsed=sched,
            elapsed_minus_scheduled=None if sched is None else elapsed-sched,
            departure_implausible_schedule_offset=str(d.get('implausible_schedule_offset','False')).lower()=='true',
            measurement='zone_exit_to_anchor_passage_elapsed_including_stops_and_traffic'))
    return result


def quality_reasons(rows):
    reasons=set()
    for r in rows:
        reasons.update(json.loads(r.get('fit_exclusion_reasons_json','[]')))
        if str(r.get('revision_conflict','False')).lower()=='true':reasons.add('revision_conflict')
    return sorted(reasons-{'date_not_for_fitting'})


def interval_error(value,lower,upper):return value-lower if value<lower else value-upper if value>upper else 0.


def recovery_gate(routes,wrong_transitions):
    result={}
    for route,rows in routes.items():
        grouped=defaultdict(list)
        for r in rows:grouped[r['trip_id']].append(r['error'])
        errors=[float(np.median(v)) for v in grouped.values()]
        median=float(np.median(errors)) if errors else None
        p90=float(np.percentile(np.abs(errors),90)) if errors else None
        result[route]=dict(distinct_trips=len(errors),median_signed_error_seconds=median,p90_absolute_error_seconds=p90,
            passed=bool(len(errors)>=20 and abs(median)<=30 and p90<=90 and wrong_transitions==0),
            fitting_status='permitted_by_recovery_only' if len(errors)>=20 and abs(median)<=30 and p90<=90 and wrong_transitions==0 else 'unidentified_do_not_fit')
    return result


class StaticGeometry:
    def __init__(self,tables):
        self.tables=tables;self.trips={r['trip_id']:r for r in tables['trips.txt']}
        self.stops={r['stop_id']:r for r in tables['stops.txt']};self.visits=defaultdict(list);shape_rows=defaultdict(list)
        for r in tables['stop_times.txt']:self.visits[r['trip_id']].append(r)
        for r in tables['shapes.txt']:shape_rows[r['shape_id']].append(r)
        self.shapes={};self.shape_rows=shape_rows;self.cache={}

    def trip(self,tid,date=None):
        if tid not in self.cache:
            sid=self.trips[tid]['shape_id']
            if sid not in self.shapes:
                rows=sorted(self.shape_rows[sid],key=lambda r:int(r['shape_pt_sequence']))
                xy=[WGS_TO_METRIC.transform(float(r['shape_pt_lon']),float(r['shape_pt_lat'])) for r in rows]
                self.shapes[sid]=Shape(xy,[float(r['shape_dist_traveled']) for r in rows])
            visits=[]
            for r in self.visits[tid]:
                stop=self.stops[r['stop_id']];x,y=WGS_TO_METRIC.transform(float(stop['stop_lon']),float(stop['stop_lat']))
                visits.append(dict(stop_id=r['stop_id'],sequence=int(r['stop_sequence']),x=x,y=y,
                    distance=r.get('shape_dist_traveled'),timepoint=r.get('timepoint','1')=='1',
                    timepoint_explicit='timepoint' in r,scheduled_service_seconds=seconds(r['departure_time'])))
            self.cache[tid]=(self.shapes[sid],locate_stops(self.shapes[sid],visits))
        shape,stops=self.cache[tid]
        return shape,[dict(s,scheduled_departure=service_epoch(date,s['scheduled_service_seconds']) if date else s['scheduled_service_seconds']) for s in stops]


def reconstruct(observations,output):
    observations=Path(observations);output=Path(output)
    if output.exists() and any(output.iterdir()):raise ValueError('Refusing to replace nonempty events directory')
    manifest=json.loads((observations/'manifest.json').read_text())
    for name,digest in manifest['output_sha256'].items():
        if sha(observations/name)!=digest:raise ValueError(f'Input hash mismatch: {name}')
    with (observations/'observations.csv').open() as stream:
        rows=list(csv.DictReader(stream))
    groups=defaultdict(list)
    for r in rows:groups[tuple(r[k] for k in ('static_sha256','service_date','trip_id','vehicle_id'))].append(r)
    geometry={};inputs={str(observations/'manifest.json'):sha(observations/'manifest.json'),
                       str(observations/'observations.csv'):sha(observations/'observations.csv'),
                       str(observations/'coverage.json'):sha(observations/'coverage.json')}
    for digest in sorted({r['static_sha256'] for r in rows}):
        path=Path(manifest['campaign'])/'objects'/f'{digest}.zip'
        if sha(path)!=digest:raise ValueError('Static archive hash mismatch')
        inputs[str(path)]=digest;geometry[digest]=StaticGeometry(read_tables(path))
    collected={k:[] for k in ('passages','segments','dwells','terminal_departures','terminal_zone_events')};audit=Counter();group_rows=[]
    for key,group in sorted(groups.items()):
        digest,date,tid,vehicle=key;first=group[0];reasons=quality_reasons(group)
        meta=dict(static_sha256=digest,service_date=date,trip_id=tid,vehicle_id=vehicle,
            route=first['route'],direction=first['direction'],split=first['split'],
            fit_eligible=all(str(r['fit_eligible']).lower()=='true' for r in group),
            quality_eligible=not reasons,fit_exclusion_reasons_json=json.dumps(sorted(set().union(*(json.loads(r['fit_exclusion_reasons_json']) for r in group)))))
        g=dict(meta,observation_count=len(group),first_observation_time=min(float(r['timestamp']) for r in group),
               last_observation_time=max(float(r['timestamp']) for r in group))
        audit['input_trip_vehicle_groups']+=1
        if reasons:
            audit['quality_excluded_groups']+=1;g['reconstruction_status']='excluded';group_rows.append(g);continue
        shape,stops=geometry[digest].trip(tid,date)
        samples=[]
        for r in group:
            x,y=WGS_TO_METRIC.transform(float(r['longitude']),float(r['latitude']))
            samples.append(dict(t=float(r['timestamp']),x=x,y=y))
        result=estimate(shape,stops,samples);audit.update(result['audit'])
        for kind in collected:
            collected[kind].extend(dict(meta,**r) for r in result[kind]);g[kind]=len(result[kind])
        g['stop_count']=len(stops)
        g['reconstruction_status']='processed';g['audit_json']=json.dumps(result['audit'],sort_keys=True);group_rows.append(g)
    fitting=[g for g in group_rows if g['reconstruction_status']=='processed' and g['fit_eligible']]
    anchors=select_anchors([p for p in collected['passages'] if p['fit_eligible']],fitting)
    departures=[e for e in collected['terminal_zone_events'] if e['kind']=='first_stop_departure']
    collected['anchor_segments']=anchor_segments(departures,collected['passages'],anchors)
    output.mkdir(parents=True,exist_ok=True)
    write_json(output/'anchors.json',dict(policy={k:POLICY[k] for k in ('anchor_minimum_coverage','anchor_maximum_from_end','anchor')},
        selection_population='quality-eligible, fit-eligible processed trip/vehicle groups and their passages',anchors=anchors))
    names=dict(passages='observed_stop_passages.csv',segments='observed_segments.csv',dwells='observed_dwells.csv',terminal_departures='observed_terminal_departures.csv',
               terminal_zone_events='observed_terminal_zone_events.csv',anchor_segments='observed_anchor_segments.csv')
    for kind,name in names.items():write_csv(output/name,collected[kind],('service_date','trip_id','vehicle_id','route','split','fit_eligible','fit_exclusion_reasons_json'))
    write_csv(output/'trip_quality.csv',group_rows)
    quality=dict(counts=dict(audit),output_counts={k:len(v) for k,v in collected.items()},
        counts_by_split={split:{k:sum(r['split']==split for r in v) for k,v in collected.items()} for split in sorted({r['split'] for r in rows})},
        policy=POLICY,gate=GATE,gate_v2=GATE_V2,anchors=anchors,ready_for_fitting=False,
        terminal_observables='first_stop_departure = terminal zone exit; last_stop_arrival = zone entry (rare in the live feed); anchor segments replace terminal-to-terminal elapsed',
        coverage_mask_source=str(observations/'coverage.json'),
        coverage_policy='Match trip, stop sequence and observed time/hour support for comparisons; Nov18 is partial-day. Excluded group labels retained in trip_quality.csv.',
        validation_policy='Validation/descriptive data reconstructed mechanically with frozen estimator; no outcome metrics or model selection performed.',
        timepoints='Feed has no explicit timepoint column; named adjacent stop-sequence segments are provided, without claiming official timepoints.')
    write_json(output/'quality.json',quality)
    provenance=dict(schema_version=1,input_sha256=inputs,policy=POLICY,
        source_sha256={str(Path(__file__).resolve()):sha(__file__)},
        output_sha256={p.name:sha(p) for p in output.iterdir() if p.is_file()})
    write_json(output/'provenance.json',provenance)
    return quality


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--observations',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    args=p.parse_args();print(json.dumps(reconstruct(args.observations,args.output),indent=2))
