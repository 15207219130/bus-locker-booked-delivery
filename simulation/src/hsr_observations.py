"""Archive and audit public HSR vehicle observations before calibration."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import signal
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2 as pb
from hamilton_gtfs import read_tables, route_label, seconds

ROOT=Path(__file__).resolve().parents[1]
STATIC_URL='https://opendata.hamilton.ca/GTFS-Static/google_transit.zip'
FEEDS={k:f'https://opendata.hamilton.ca/GTFS-RT/GTFS_{v}.pb' for k,v in
       [('positions','VehiclePositions'),('predictions','TripUpdates'),('alerts','ServiceAlerts'),
        ('modifications','TripModifications'),('shapes','Shapes')]}
TZ=ZoneInfo('America/Toronto')
# Routes kept by normalisation. The default is the route set of the 20 Nov campaign;
# re-normalisation of the archived raw feeds may pass another set (e.g. 1/10/51).
OBSERVED_ROUTES=('1','5B','51')
FIELDS=['static_sha256','service_date','trip_id','vehicle_id','route','direction','timestamp',
        'retrieved_at','feed_timestamp','latitude','longitude','stop_sequence','stop_id',
        'stop_status','scheduled_departure_epoch','stop_lat','stop_lon','occupancy_status','reported_direction']


def sha(data):return hashlib.sha256(data).hexdigest()


def write_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n');temp.replace(path)


def fetch(url):
    # macOS system curl uses the system TLS trust store. Never disable verification.
    return subprocess.run(['curl','--fail','--silent','--show-error','--location',
        '--connect-timeout','10','--max-time','30',url],check=True,capture_output=True).stdout


def archive(root,data,suffix):
    relative=f'objects/{sha(data)}{suffix}'
    path=root/relative;path.parent.mkdir(parents=True,exist_ok=True)
    if not path.exists():
        temp=path.with_suffix(path.suffix+'.tmp')
        temp.write_bytes(gzip.compress(data,mtime=0) if suffix.endswith('.gz') else data)
        temp.replace(path)
    return relative


def service_epoch(date,elapsed):
    # GTFS times are elapsed seconds from local noon minus 12 hours, including DST.
    noon=datetime.strptime(date,'%Y%m%d').replace(hour=12,tzinfo=TZ)
    return int(noon.timestamp())-43200+elapsed


class StaticIndex:
    def __init__(self,path):
        self.digest=sha(Path(path).read_bytes());t=read_tables(path)
        if {a['agency_timezone'] for a in t['agency.txt']}!={'America/Toronto'}:
            raise ValueError('Unexpected GTFS timezone')
        self.trips={r['trip_id']:dict(r) for r in t['trips.txt']}
        routes={r['route_id']:r for r in t['routes.txt']}
        self.calendar=t.get('calendar.txt',[]);self.exceptions=t.get('calendar_dates.txt',[])
        self.stops={r['stop_id']:r for r in t['stops.txt']}
        self.visits=defaultdict(dict);self.active_cache={}
        for trip in self.trips.values():
            trip['line']=route_label(routes[trip['route_id']]['route_short_name'],trip.get('trip_headsign',''))
        for row in t['stop_times.txt']:
            if self.trips[row['trip_id']]['line']:
                self.visits[row['trip_id']][int(row['stop_sequence'])]=row

    def active(self,date):
        if date not in self.active_cache:
            weekday=datetime.strptime(date,'%Y%m%d').strftime('%A').lower()
            active={r['service_id'] for r in self.calendar
                    if r['start_date']<=date<=r['end_date'] and r.get(weekday)=='1'}
            for r in self.exceptions:
                if r['date']==date:
                    if r['exception_type']=='1':active.add(r['service_id'])
                    else:active.discard(r['service_id'])
            self.active_cache[date]=active
        return self.active_cache[date]


def normalize(feed,index,retrieved_at,max_age=90,routes=OBSERVED_ROUTES):
    """Accept fresh scheduled vehicle positions; never convert predictions to facts."""
    q=Counter(entities=len(feed.entity));rows=[]
    if not feed.header.HasField('timestamp'):
        q['missing_feed_timestamp']=1;return rows,dict(q)
    age=retrieved_at-feed.header.timestamp
    if age>max_age or age < -30:
        q['stale_or_future_feed']=1;return rows,dict(q)
    if feed.header.incrementality!=pb.FeedHeader.FULL_DATASET:
        q['unsupported_differential_feed']=1;return rows,dict(q)
    for entity in feed.entity:
        if not entity.HasField('vehicle') or entity.is_deleted:continue
        v=entity.vehicle;trip=index.trips.get(v.trip.trip_id)
        reason=None
        if trip is None:reason='unknown_trip'
        elif trip['line'] not in routes:reason='other_route'
        elif not v.trip.start_date:reason='missing_service_date'
        elif v.trip.schedule_relationship!=pb.TripDescriptor.SCHEDULED:reason='non_scheduled_trip'
        elif v.trip.route_id and v.trip.route_id!=trip['route_id']:reason='route_mismatch'
        else:
            try:
                if trip['service_id'] not in index.active(v.trip.start_date):reason='inactive_service'
                elif abs(retrieved_at-service_epoch(v.trip.start_date,43200))>48*3600:reason='service_date_out_of_range'
            except ValueError:reason='invalid_service_date'
        if reason:q[reason]+=1;continue
        if not v.HasField('timestamp'):q['missing_vehicle_timestamp']+=1;continue
        if retrieved_at-v.timestamp>max_age:q['stale_vehicle']+=1;continue
        if v.timestamp-retrieved_at>30:q['future_vehicle']+=1;continue
        if not v.vehicle.id:q['missing_vehicle_id']+=1;continue
        if not v.HasField('position'):q['missing_position']+=1;continue
        lat,lon=v.position.latitude,v.position.longitude
        if not (43.05<=lat<=43.5 and -80.4<=lon<=-79.5):q['outside_hamilton']+=1;continue
        sequence=v.current_stop_sequence if v.HasField('current_stop_sequence') else None
        stop=index.visits[v.trip.trip_id].get(sequence)
        if stop is None:q['unknown_stop_sequence']+=1;continue
        if v.stop_id and v.stop_id!=stop['stop_id']:q['stop_mismatch']+=1;continue
        if v.trip.HasField('direction_id') and str(v.trip.direction_id)!=trip.get('direction_id'):
            q['direction_label_disagreement']+=1
        location=index.stops[stop['stop_id']]
        if not stop['departure_time']:q['missing_scheduled_time']+=1;continue
        rows.append(dict(static_sha256=index.digest,service_date=v.trip.start_date,
            trip_id=v.trip.trip_id,vehicle_id=v.vehicle.id,route=trip['line'],direction=trip.get('direction_id',''),
            timestamp=v.timestamp,retrieved_at=retrieved_at,feed_timestamp=feed.header.timestamp,
            latitude=lat,longitude=lon,stop_sequence=sequence,stop_id=stop['stop_id'],
            stop_status=pb.VehiclePosition.VehicleStopStatus.Name(v.current_status) if v.HasField('current_status') else '',
            scheduled_departure_epoch=service_epoch(v.trip.start_date,seconds(stop['departure_time'])),
            stop_lat=float(location['stop_lat']),stop_lon=float(location['stop_lon']),
            occupancy_status=pb.VehiclePosition.OccupancyStatus.Name(v.occupancy_status) if v.HasField('occupancy_status') else '',
            reported_direction=v.trip.direction_id if v.trip.HasField('direction_id') else ''))
        q['accepted_positions']+=1
    return rows,dict(q)


def distance(a,b):
    lat1,lat2=map(math.radians,(float(a[0]),float(b[0])))
    dlat=lat2-lat1;dlon=math.radians(float(b[1])-float(a[1]))
    h=math.sin(dlat/2)**2+math.cos(lat1)*math.cos(lat2)*math.sin(dlon/2)**2
    return 6371000*2*math.asin(min(1,math.sqrt(h)))


def summarize(rows,routes=OBSERVED_ROUTES):
    groups=defaultdict(dict);duplicate=0
    for r in rows:
        r=dict(r)
        for key in ('timestamp','stop_sequence','scheduled_departure_epoch'):r[key]=int(r[key])
        key=tuple(r[k] for k in ('static_sha256','service_date','trip_id','vehicle_id'))
        if r['timestamp'] in groups[key]:duplicate+=1
        else:groups[key][r['timestamp']]=r
    unique=[r for group in groups.values() for r in group.values()]
    passages=[];gaps=0;conflicts=0
    for group in groups.values():
        ordered=sorted(group.values(),key=lambda r:r['timestamp'])
        for a,b in zip(ordered,ordered[1:]):
            gap=b['timestamp']-a['timestamp']
            if gap>90:gaps+=1;continue
            if b['stop_sequence']!=a['stop_sequence']+1:continue
            # Sequence advances are only approximate passages, not observed departures.
            # Reject transitions far from the claimed stop or implausible GPS jumps.
            stop=(a['stop_lat'],a['stop_lon'])
            if (distance((a['latitude'],a['longitude']),stop)>300 or
                distance((b['latitude'],b['longitude']),stop)>300 or
                distance((a['latitude'],a['longitude']),(b['latitude'],b['longitude']))/gap>40):
                conflicts+=1;continue
            passages.append({k:a[k] for k in ('service_date','trip_id','vehicle_id','route','direction','stop_id','stop_sequence','static_sha256')} |
                dict(measurement='sequence_transition_proxy',earliest_passage_epoch=a['timestamp'],
                latest_passage_epoch=b['timestamp'],uncertainty_seconds=gap,
                schedule_deviation_lower_seconds=a['timestamp']-a['scheduled_departure_epoch'],
                schedule_deviation_upper_seconds=b['timestamp']-a['scheduled_departure_epoch']))
    byroute={}
    for route in routes:
        r=[x for x in unique if x['route']==route]
        byroute[route]=dict(positions=len(r),trip_instances=len({(x['service_date'],x['trip_id']) for x in r}),
            service_dates=sorted({x['service_date'] for x in r}),
            local_hours=sorted({datetime.fromtimestamp(x['timestamp'],TZ).strftime('%Y-%m-%d %H:00') for x in r}),
            passage_proxies=sum(x['route']==route for x in passages))
    report=dict(unique_positions=len(unique),duplicates_removed=duplicate,trip_vehicle_instances=len(groups),
        first_observation_utc=datetime.fromtimestamp(min(x['timestamp'] for x in unique),timezone.utc).isoformat() if unique else None,
        last_observation_utc=datetime.fromtimestamp(max(x['timestamp'] for x in unique),timezone.utc).isoformat() if unique else None,
        routes=byroute,gaps_over_90s=gaps,rejected_passage_transitions=conflicts,
        explicit_stopped_observations=sum(x['stop_status']=='STOPPED_AT' for x in unique),
        ready_for_calibration=False,
        calibration_status='Observational coverage only; review coverage, map matching and holdout dates before fitting.',
        passage_interpretation='Sequence-transition time brackets are proxies, not verified service departures or dwell times.')
    return report,passages


def analyze(campaign,output):
    import io
    rows=[];inputs={}
    for path in sorted((campaign/'positions').glob('*.csv')):
        data=path.read_bytes();inputs[str(path.resolve())]=sha(data)
        rows.extend(csv.DictReader(io.StringIO(data.decode())))
    report,passages=summarize(rows)
    quality=Counter();polls=0;errors=0
    if (campaign/'polls.jsonl').exists():
        for line in (campaign/'polls.jsonl').read_text().splitlines():
            try:event=json.loads(line)
            except json.JSONDecodeError:continue  # a concurrent collector may be appending its last line
            polls+=event.get('feed')=='positions';errors+=bool(event.get('error'))
            quality.update(event.get('quality',{}))
    report.update(campaign=str(campaign.resolve()),generated_utc=datetime.now(timezone.utc).isoformat(),
                  position_polls=polls,fetch_or_parse_errors=errors,quality_totals=dict(quality))
    output.mkdir(parents=True,exist_ok=True);write_json(output/'coverage.json',report)
    fields=list(passages[0]) if passages else ['measurement','earliest_passage_epoch','latest_passage_epoch']
    with (output/'passage_proxies.csv').open('w') as f:
        writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(passages)
    lines=['# HSR observed-data coverage','',f'Generated: {report["generated_utc"]}',
        '',f'Unique accepted positions: **{len(rows)-report["duplicates_removed"]}**. '
        f'Observation window: {report["first_observation_utc"]} to {report["last_observation_utc"]}.',
        '', '| Route | Positions | Trip instances | Dates | Passage proxies |', '|---|---:|---:|---:|---:|']
    for route,r in report['routes'].items():
        lines.append(f'| {route} | {r["positions"]} | {r["trip_instances"]} | {len(r["service_dates"])} | {r["passage_proxies"]} |')
    lines+=['','This is a collection/coverage report, not a calibrated SUMO result. No simulation parameters have been fitted.',
        'Passage brackets are inferred from consecutive next-stop sequence changes, with gaps at most 90 seconds and both positions within 300 m of that stop. They are not precise departures or dwell measurements.',
        'Missing stop status remains missing. Forecast TripUpdates are archived separately and never enter observed passage statistics.',
        'Review route/direction/hour coverage, stale records, GPS errors, service changes and detours before choosing separate calibration and validation dates.',
        'No passenger boarding counts, actual locker adoption or check-in/no-show probabilities are identified by these feeds.',
        '',f'Raw campaign: `{campaign.resolve()}`. Poll errors: {errors}; position polls: {polls}.',
        'See `coverage.json` for exclusions and `passage_proxies.csv` for observation intervals.']
    (output/'README.md').write_text('\n'.join(lines)+'\n')
    write_json(output/'analysis_manifest.json',dict(input_sha256=inputs,
        analysis_source_sha256=sha(Path(__file__).read_bytes()),
        report_sha256=sha((output/'coverage.json').read_bytes()),
        passages_sha256=sha((output/'passage_proxies.csv').read_bytes())))
    return report


def collect(args):
    root=args.output.resolve();root.mkdir(parents=True,exist_ok=True)
    lock=(root/'.collector.lock').open('w')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:raise RuntimeError('A collector is already running for this campaign')
    sources={p.name:sha(p.read_bytes()) for p in (Path(__file__),Path(__file__).with_name('hamilton_gtfs.py'))}
    settings=dict(interval=args.interval,update_interval=args.update_interval,days=args.days)
    manifest_path=root/'manifest.json'
    if manifest_path.exists():
        manifest=json.loads(manifest_path.read_text())
        if manifest['settings']!=settings or manifest['source_sha256']!=sources:
            raise ValueError('Settings or source changed: start a new campaign to preserve provenance')
    else:
        manifest=dict(started_epoch=time.time(),settings=settings,source_sha256=sources,
            urls=dict(static=STATIC_URL,**FEEDS),python=sys.version,
            packages={k:importlib.metadata.version(k) for k in ('gtfs-realtime-bindings','protobuf')})
        manifest['deadline_epoch']=manifest['started_epoch']+args.days*86400
        write_json(manifest_path,manifest)
        for path in (Path(__file__),Path(__file__).with_name('hamilton_gtfs.py')):
            (root/'source').mkdir(exist_ok=True);(root/'source'/path.name).write_bytes(path.read_bytes())
    stopped=False
    def stop(signum,frame):
        nonlocal stopped
        stopped=True
    old_handlers={s:signal.signal(s,stop) for s in (signal.SIGTERM,signal.SIGINT)}
    index=None;last_static=last_updates=last_report=0;poll_count=0
    status=dict(pid=__import__('os').getpid(),state='running',deadline_epoch=manifest['deadline_epoch'])
    def event(value):
        with (root/'polls.jsonl').open('a') as f:f.write(json.dumps(value,sort_keys=True)+'\n')
    try:
        while not stopped and time.time()<manifest['deadline_epoch']:
            tick=time.monotonic()
            if index is None or time.time()-last_static>=3600:
                try:
                    raw=fetch(STATIC_URL);ref=archive(root,raw,'.zip');candidate=StaticIndex(root/ref)
                    index=candidate;last_static=time.time()
                    event(dict(feed='static',retrieved_at=last_static,url=STATIC_URL,file=ref,sha256=sha(raw)))
                except Exception as error:
                    event(dict(feed='static',retrieved_at=time.time(),error=str(error)))
            if index is not None:
                try:
                    raw=fetch(FEEDS['positions']);received=time.time();ref=archive(root,raw,'.pb.gz')
                    feed=pb.FeedMessage();feed.ParseFromString(raw)
                    rows,quality=normalize(feed,index,received)
                    for date in {r['service_date'] for r in rows}:
                        path=root/'positions'/f'{date}.csv';path.parent.mkdir(exist_ok=True)
                        new=not path.exists()
                        with path.open('a') as f:
                            writer=csv.DictWriter(f,fieldnames=FIELDS)
                            if new:writer.writeheader()
                            writer.writerows(r for r in rows if r['service_date']==date)
                    event(dict(feed='positions',retrieved_at=received,url=FEEDS['positions'],file=ref,
                        sha256=sha(raw),static_sha256=index.digest,quality=quality))
                    status.update(last_position_poll=received,last_quality=quality,static_sha256=index.digest)
                except Exception as error:event(dict(feed='positions',retrieved_at=time.time(),error=str(error)))
            if time.time()-last_updates>=args.update_interval:
                for kind in ('predictions','alerts','modifications','shapes'):
                    try:
                        raw=fetch(FEEDS[kind]);ref=archive(root,raw,'.pb.gz')
                        event(dict(feed=kind,retrieved_at=time.time(),url=FEEDS[kind],file=ref,sha256=sha(raw)))
                    except Exception as error:event(dict(feed=kind,retrieved_at=time.time(),error=str(error)))
                last_updates=time.time()
            poll_count+=1;status.update(updated_epoch=time.time(),polls_this_session=poll_count)
            write_json(root/'status.json',status)
            print(json.dumps(status),flush=True)
            if args.report and time.time()-last_report>=3600:
                analyze(root,args.report);last_report=time.time()
            if args.samples and poll_count>=args.samples:break
            wait_until=tick+args.interval
            while not stopped and time.monotonic()<wait_until:
                time.sleep(min(1,max(0,wait_until-time.monotonic())))
    finally:
        status.update(state='stopped' if stopped else 'finished',updated_epoch=time.time())
        write_json(root/'status.json',status)
        if args.report:analyze(root,args.report)
        for s,handler in old_handlers.items():signal.signal(s,handler)
        lock.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__);subs=parser.add_subparsers(dest='command',required=True)
    p=subs.add_parser('collect');p.add_argument('--output',type=Path,required=True)
    p.add_argument('--days',type=float,default=7);p.add_argument('--interval',type=float,default=30)
    p.add_argument('--update-interval',type=float,default=300);p.add_argument('--samples',type=int,default=0)
    p.add_argument('--report',type=Path)
    p=subs.add_parser('analyze');p.add_argument('--campaign',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    if args.command=='collect':
        if args.interval<30 or args.update_interval<30 or args.days<=0 or args.samples<0:
            parser.error('Use intervals >=30 seconds, days >0 and samples >=0')
        collect(args)
    else:analyze(args.campaign,args.output)


if __name__=='__main__':main()
