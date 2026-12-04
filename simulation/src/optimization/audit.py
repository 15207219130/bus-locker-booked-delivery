"""Check planned quotas separately from supplementary admission certificates."""
from collections import Counter
import json
import math
from pathlib import Path


def admission_issues(folder):
    folder=Path(folder);issues=[]
    if (folder/'fcfs_ledger.json').exists():return shared_admission_issues(folder)
    planned=json.loads((folder/'accepted_allocations.json').read_text())
    if any(not 0<=r['accepted']<=r['allocation'] for r in planned):
        issues.append('CP booking limit violated')
    extra=json.loads((folder/'opportunistic_allocations.json').read_text())
    events=json.loads((folder/'control_events.json').read_text())
    counts=Counter();seen=set()
    for e in events:
        if e['action']!='instant_accepted' or e.get('admission')!='opportunistic': continue
        counts[e['trip'],e['origin_visit'],e['destination_visit']]+=1
        if e['order'] in seen: issues.append('Duplicate opportunistic admission')
        seen.add(e['order'])
        f=e['feasibility'];loads=f['segment_loads'];added=f['added_loads']
        u=e['origin_visit'];v=e['destination_visit']
        if (not 0<u<v<=len(loads) or len(loads)!=len(added) or
            any(not math.isfinite(x) or x<0 for x in loads+added) or
            any(added[l]!=1 for l in range(u,v)) or
            any(loads[l]+added[l]>f['capacity']+1e-9 for l in range(u,len(loads)))):
            issues.append('Opportunistic segment capacity violated')
        if ({h['visit'] for h in f['handovers']}!={u,v} or len(f['handovers'])!=2 or
            any(not 0<=h['reserved']+1<=h['budget'] for h in f['handovers'])):
            issues.append('Opportunistic handover budget violated')
        if not f['earliest_pickup']<=f['pickup']<=f['delivery']<=f['deadline']:
            issues.append('Opportunistic timing violated')
    recorded=Counter({(r['trip'],r['origin_visit'],r['destination_visit']):r['accepted'] for r in extra})
    if recorded!=counts: issues.append('Opportunistic ledger does not match admission events')
    return issues


def shared_admission_issues(folder):
    """Check chronological admission and its segment/handover certificates."""
    folder=Path(folder);issues=[]
    ledger=json.loads((folder/'fcfs_ledger.json').read_text())
    events=json.loads((folder/'control_events.json').read_text())
    solves=json.loads((folder/'solves.json').read_text())
    if ledger.get('advance_reservations')!=0 or any(s['model']!='AP' for s in solves) or list(folder.glob('cp*.json')):
        issues.append('FCFS contains advance allocation or capacity planning')
    considered=[e for e in events if e['action']=='request_considered']
    ids=[e['order'] for e in considered]
    requests={r['id']:r for r in ledger['requests']}
    if (len(ids)!=len(set(ids)) or ids!=ledger['considered'] or
        ids!=sorted(ids,key=lambda i:(requests[i]['release'],i)) or
        any(e['time']<requests[e['order']]['release'] for e in considered)):
        issues.append('FCFS arrival order violated')
    accepted=[e for e in events if e['action']=='request_admitted']
    if sorted(e['order'] for e in accepted)!=ledger['accepted'] or len(ledger['accepted'])!=len(set(ledger['accepted'])):
        issues.append('FCFS accepted ledger mismatch')
    for solve in solves:
        # Multi-window design: every lexicographic pass of the day-ahead solve must be proven optimal.
        if 'all_passes_optimal' in solve and not solve['all_passes_optimal']:
            issues.append(f'Day-ahead solve not proven optimal in passes {solve.get("non_optimal_passes")}')
        expected=len(solve.get('arrival_order',[]))*(2 if solve.get('tie_break') else 1)+2
        if 'all_passes_optimal' in solve and len(solve.get('objective_passes',[]))!=expected:
            issues.append('Day-ahead solve recorded a pass count other than holds + deviation + cost'+
                          (' + tie-break' if solve.get('tie_break') else ''))
    accepted=accepted+[dict(e,service='scheduled',origin_visit=0,destination_visit=e['visit'])
                       for e in events if e['action']=='scheduled_recovered']
    outcomes=Counter(e['order'] for e in events if e['action'] in ('request_admitted','request_declined'))
    if outcomes!=Counter(ids):issues.append('FCFS missing or duplicate admission decision')
    for e in accepted:
        f=e['feasibility'];loads=f['segment_loads'];added=f['added_loads']
        u=e['origin_visit'];v=e['destination_visit'];scheduled=e['service']=='scheduled'
        if (not 0<=u<v<len(loads) or (scheduled and u!=0) or (not scheduled and u<1) or
            len(loads)!=len(added) or any(not math.isfinite(x) or x<0 for x in loads+added) or
            any(abs(added[l]-(int(u<=l<v)+f['no_show_rate']*int(v<=l)))>1e-9 for l in range(len(loads))) or
            any(loads[l]+added[l]>f['capacity']+1e-9 for l in range(len(loads)))):
            issues.append('FCFS segment capacity violated')
        ends={v} if scheduled else {u,v}
        if ({h['visit'] for h in f['handovers']}!=ends or len(f['handovers'])!=len(ends) or
            any(not 0<=h['reserved']+1<=h['budget'] for h in f['handovers'])):
            issues.append('FCFS handover budget violated')
        if not f['earliest_pickup']<=f['pickup']<=f['delivery']<=f['deadline']:
            issues.append('FCFS timing violated')
    return list(dict.fromkeys(issues))
