"""Additional parcel service and marginal impacts, with no courier counterfactual."""
from collections import Counter
from dataclasses import asdict
import csv
import json


def service_summary(folder,meta,orders,mode):
    if mode=='baseline':
        rows=[dict(o,status='not_offered',delivered_at=None) for o in meta['parcel_orders']]
    else:
        rows=[asdict(o) for o in orders]
    (folder/'environmental_orders.json').write_text(json.dumps(rows,indent=2)+'\n')
    counts=Counter(o['status'] for o in rows)
    unserved=sum(counts[s] for s in ('held_at_centre','unavailable','cancelled','unserved','returned','rejected_capacity'))
    delivered=counts['delivered'];not_offered=counts['not_offered']
    return dict(scope='bus_only',requested=len(rows),offered=len(rows) if mode=='locker' else 0,
        completed=delivered,bus_delivered=delivered,courier_delivered=counts['delivered_courier'],
        unserved=unserved,not_offered=not_offered,unresolved=len(rows)-delivered-unserved-not_offered,
        on_time=sum(o['status']=='delivered' and o['delivered_at']<=o['deadline'] for o in rows),
        courier_tours=0,unfinished_tours=0,parcel_ids=sorted(o['id'] for o in rows),statuses=dict(counts))


def report(output,manifest,records):
    lines=['# Adding lockers to existing bus service','',
        f'{len(records)}/{len(manifest["cases"])} paired cases recorded. Ordinary buses versus bus lockers, with identical timetables, background traffic and survey-derived parcel opportunities.','',
        'The ordinary-bus baseline offers passenger service without parcel delivery. Unserved locker requests remain visible. '
        'Differences measure marginal effects of adding parcel service, not savings against an alternative delivery system.','',
        '| Case | Audit | Bus-delivered / opportunities | On time | Unserved | Added bus CO2 kg | Added network CO2 kg | Added mean bus trip s |',
        '|---|---|---:|---:|---:|---:|---:|---:|']
    for record in records:
        c=record['comparison'];env=record['locker']['environmental']
        if c['comparable']:
            lines.append(f'| {record["case"]} | Passed | {env["bus_delivered"]}/{env["requested"]} | {env["on_time"]} | {env["unserved"]} | {c["group_delta"]["bus"]["co2_kg"]:+.3f} | {c["total_delta"]["co2_kg"]:+.3f} | {c["added_mean_bus_trip_seconds"]:+.3f} |')
        else: lines.append(f'| {record["case"]} | Failed | Withheld | Withheld | Withheld | Withheld | Withheld | Withheld |')
    recorded={r['case'] for r in records}
    for case in manifest['cases']:
        if case not in recorded:lines.append(f'| {case} | Pending | — | — | — | — | — | — |')
    lines+=['','## Service commitments and utilization','',
        'Acceptance divides accepted requests by all requests of that service. On-time completion divides '
        'bus deliveries within the full booked window by accepted requests, including failures after acceptance. '
        'A zero denominator is reported as undefined. Missed handovers and returns count events, so retries may contribute more than once.','',
        '| Case | Service | Accepted / requested | In-window / accepted | Missed loadings | Missed collections | Returns | Cell utilization |',
        '|---|---|---:|---:|---:|---:|---:|---:|']
    service_rows=[];solver_rows=[]
    for record in records:
        if not record['comparison']['comparable']:continue
        metrics=record['locker'];study=metrics.get('manuscript_metrics')
        if not study:continue
        utilization=study['cell_utilization']
        util='undefined' if utilization is None else f'{100*utilization:.2f}%'
        for service,s in study['services'].items():
            service_rows.append(dict(case=record['case'],service=service,**s,
                cell_utilization=utilization,occupied_cell_seconds=study['occupied_cell_seconds'],
                available_cell_seconds=study['available_cell_seconds']))
            lines.append(f'| {record["case"]} | {service} | {s["accepted"]}/{s["requested"]} | '
                f'{s["bus_completed_in_window"]}/{s["accepted"]} | {s["missed_loadings"]} | '
                f'{s["missed_collections"]} | {s["returns_to_centre"]} | {util} |')
        opt=metrics['optimization']
        solver_rows.append(dict(case=record['case'],solves=opt['solves'],
            feasible_incumbent_rate=opt.get('feasible_incumbent_rate'),
            max_solve_seconds=opt.get('max_solve_seconds'),
            max_build_and_solve_seconds=opt.get('max_build_and_solve_seconds'),
            final_observed_missed_collection_rate=opt.get('no_show_rate'),
            **({k:opt[k] for k in ('day_ahead_all_passes_optimal','day_ahead_non_optimal_passes','recoveries_reinserted','recoveries_failed')
                if k in opt})))
    for filename,rows in [('service_metrics.csv',service_rows),('solver_metrics.csv',solver_rows)]:
        with (output/filename).open('w',newline='') as stream:
            if rows:
                writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    lines+=['','Audited service measures: [service_metrics.csv](service_metrics.csv). '
        'Solver diagnostics and final attendance estimates: [solver_metrics.csv](solver_metrics.csv). '
        'Cell utilization integrates occupied cells over actual bus-trip time, divided by cell capacity times trip duration. '
        'The missed-collection estimate starts at the configured prior, then uses observed past recipient collection outcomes only.','']
    lines+=['','Parcels held at the centre are unserved by bus; pickup there is not counted as a completed bus delivery. '
        'In the shared-capacity FCFS policy, one rolling assignment model preserves accepted service in arrival order before minimizing handover and walking costs.','',
        'Reports retain bus and background-car CO2, NOx, PMx, vehicle-km, traffic time loss, planned stops, '
        'bus-trip duration, passenger waiting and missed/denied boarding. '
        'Incremental emissions per delivered parcel are undefined if no parcels are delivered. '
        'Negative marginal emissions in one realization can reflect signal/traffic interactions and are not evidence of avoided delivery travel.','',
        'Scheduled parcel loading and return facilities are outside the network. Feeder transport, motorized customer access, '
        'locker mass/manufacture and upstream energy emissions are excluded. Bus/car HBEFA3 classes and background traffic are scenario assumptions. '
        'The survey calibrates household delivery frequency only. A single date supports no confidence interval or typical-week claim.','',
        'Detailed records: [summary.json](summary.json), [manifest.json](manifest.json), and `cases/<level>/<date>/comparison.json`. '
        'Each arm has raw SUMO trip emissions and an explicit parcel ledger. Physical audit passage is separate from service quality.','']
    (output/'README.md').write_text('\n'.join(lines))
