"""Manuscript measures with explicit denominators and physical cell-time."""
from collections import Counter, defaultdict


# Missed collections caused by a bus-side policy limit are not recipient attendance trials.
POLICY_MISS_REASONS=('handover_budget','bus_lateness','dwell_budget','trip_wait_budget','stop_wait_budget')


def attendance_trial(event):
    """'missed_pickup' or 'delivered' for a recipient attendance trial (one collection attempt), else None.

    One definition for the plan's running missed-collection rate (fcfs_controller) and the reported
    rate: missed-collection events over collection attempts, policy-limit misses excluded.
    """
    if event['event']=='delivered':return 'delivered'
    if event['event']=='missed_pickup' and event.get('reason') not in POLICY_MISS_REASONS:return 'missed_pickup'
    return None


def delivered_in_promised_window(order,promised):
    """Multi-window design: delivered inside the window promised for the visit actually used (both sides)."""
    window=promised.get(order.id)
    return window is not None and order.delivered_at is not None and window[0]<=order.delivered_at<=window[1]


def service_metrics(orders,accepted_ids,bookings,events,promised=None):
    """Failures after admission stay in the on-time denominator; centre pickup is unserved.

    ``promised`` (multi-window design only) maps a parcel to the window promised for the visit actually
    used; its delivery is within window when it falls inside that window. With ``promised`` given, missed
    collections are also reported per parcel and as a rate over collection attempts (events, since a
    no-show recipient stays absent for the whole day and a re-inserted parcel can miss again).
    """
    result={}
    extended=promised is not None
    promised=promised or {}
    for service in ('scheduled','instant'):
        group=[o for o in orders if o.service==service]
        accepted=[o for o in group if o.id in accepted_ids]
        completed=[o for o in accepted if o.status=='delivered']
        on_time=sum(o.delivered_at is not None and (
            delivered_in_promised_window(o,promised) if o.id in promised else
            (bookings[o.id].window_start if o.id in bookings else o.release)<=o.delivered_at<=o.deadline)
            for o in completed)
        counts=Counter(e['event'] for e in events if e['service']==service)
        result[service]=dict(requested=len(group),accepted=len(accepted),rejected=len(group)-len(accepted),
            bus_completed=len(completed),bus_completed_in_window=on_time,
            accepted_not_completed=len(accepted)-len(completed),
            held_at_centre=sum(o.status=='held_at_centre' for o in group),
            missed_loadings=counts['missed_loading'],missed_collections=counts['missed_pickup'],
            returns_to_centre=counts['returned'],
            acceptance_rate=len(accepted)/len(group) if group else None,
            on_time_rate_among_accepted=on_time/len(accepted) if accepted else None)
        if extended:
            ids={o.id for o in group}
            missed={e['order'] for e in events if e['service']==service and e['event']=='missed_pickup' and e['order'] in ids}
            trials=Counter(attendance_trial(e) for e in events if e['service']==service)
            attempts=trials['missed_pickup']+trials['delivered']
            result[service].update(missed_collection_events=counts['missed_pickup'],missed_collection_parcels=len(missed),
                collection_attempts=attempts,attendance_misses=trials['missed_pickup'],
                missed_collection_rate_per_attempt=trials['missed_pickup']/attempts if attempts else None)
    return result


def cell_utilization(events,trip_intervals,capacity):
    """Integrate physical occupancy during SUMO trips; exclude terminal unload time."""
    by_bus=defaultdict(list)
    for event in events:by_bus[event['bus']].append(event)
    occupied=available=0.0
    for bid,(start,end) in trip_intervals.items():
        if end<start:raise ValueError('Unfinished trip cannot supply utilization')
        available+=capacity*(end-start)
        previous=start;cells=0
        for event in sorted(by_bus[bid],key=lambda e:e['time']):
            time=event['time']
            if time>end:break
            if time>start:
                occupied+=cells*(time-previous);previous=time
            cells=event['occupied']
        occupied+=cells*(end-previous)
    return dict(occupied_cell_seconds=occupied,available_cell_seconds=available,
                cell_utilization=occupied/available if available else None)
