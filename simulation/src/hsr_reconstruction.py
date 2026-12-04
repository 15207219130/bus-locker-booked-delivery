"""Reconstruct immutable, enriched vehicle observations for HSR calibration.

Only VehiclePositions are observations. Alert and modification snapshots are
conservative exclusions, never measured arrivals/departures. See manifest policy.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import csv
import gzip
import hashlib
import importlib.metadata
import json
import re
from pathlib import Path

from google.transit import gtfs_realtime_pb2 as pb
import hsr_observations as obs
from hamilton_gtfs import read_tables, seconds

KEY = ('service_date', 'trip_id', 'vehicle_id', 'timestamp')
PROVENANCE = ('retrieved_at', 'feed_timestamp', 'entity_id', 'entity_index', 'poll_line', 'object_sha256')
SPLIT = dict(weekday_train=['20261111','20261112','20261113','20261116'],
             final_validation=['20261117','20261118'], saturday_fit_descriptive=['20261114'],
             sunday_descriptive_only=['20261115'], excluded=['20261110'],
             stage_selection_dates=['20261111','20261112','20261113','20261116'],
             stage_selection_rule='Use an inner split of weekday_train dates only; final_validation is never used for stage, parameter, or model selection.')


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest_file(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):h.update(block)
    return h.hexdigest()


def enrich_positions(feed, index, event, routes=obs.OBSERVED_ROUTES):
    """Run the established screens entity-by-entity to retain exact provenance."""
    rows=[];quality=Counter()
    # normalize checks feed freshness/incrementality even for empty feeds.
    envelope=pb.FeedMessage();envelope.header.CopyFrom(feed.header)
    _, header_quality=obs.normalize(envelope,index,event['retrieved_at'],routes=routes)
    if any(k not in ('entities',) for k in header_quality):
        header_quality['entities']=len(feed.entity)
        return [],header_quality
    for ordinal, entity in enumerate(feed.entity):
        envelope.ClearField('entity');envelope.entity.add().CopyFrom(entity)
        accepted,q=obs.normalize(envelope,index,event['retrieved_at'],routes=routes);quality.update(q)
        if not accepted:continue
        row=accepted[0];v=entity.vehicle
        row.update(speed_mps=v.position.speed if v.position.HasField('speed') else None,
                   bearing_degrees=v.position.bearing if v.position.HasField('bearing') else None,
                   speed_present=v.position.HasField('speed'),bearing_present=v.position.HasField('bearing'),
                   current_status_present=v.HasField('current_status'),entity_id=entity.id,
                   entity_index=ordinal, poll_line=event['poll_line'],object_sha256=event['sha256'],
                   trip_start_time=v.trip.start_time if v.trip.HasField('start_time') else None,
                   route_id=index.trips[v.trip.trip_id]['route_id'])
        rows.append(row)
    return rows,dict(quality)


def deduplicate(rows):
    """One row per observation key; conflicting cells blank, all revisions retained."""
    grouped=defaultdict(list)
    for row in rows:grouped[tuple(row[k] for k in KEY)].append(row)
    result=[];conflicts=0;repeats=0
    for key, group in sorted(grouped.items()):
        variants={};provenance=[]
        for row in group:
            value={k:v for k,v in row.items() if k not in PROVENANCE}
            # Disruption classification can change between polls without a position revision.
            value={k:v for k,v in value.items() if not k.startswith('_')}
            variants[compact(value)]=value
            provenance.append({k:row[k] for k in PROVENANCE})
        ordered=[variants[k] for k in sorted(variants)]
        merged=dict(ordered[0])
        differing=[k for k in merged if any(v.get(k)!=merged[k] for v in ordered[1:])]
        for k in differing:merged[k]=None
        conflict=len(ordered)>1;conflicts+=conflict;repeats+=len(group)-len(ordered)
        provenance.sort(key=lambda p:(p['retrieved_at'],p['poll_line'],p['entity_index']))
        merged.update(retrieved_at=provenance[0]['retrieved_at'],
                      feed_timestamp=provenance[0]['feed_timestamp'],
                      entity_id=provenance[0]['entity_id'],
                      first_retrieved_at=provenance[0]['retrieved_at'],last_retrieved_at=provenance[-1]['retrieved_at'],
                      evidence_count=len(group),revision_conflict=conflict,
                      conflicting_fields_json=compact(differing),
                      revisions_json=compact(ordered) if conflict else '[]',provenance_json=compact(provenance))
        # Union uncertainty and effects across all archived polls of a repeated observation.
        for kind in ('alerts','modifications'):
            statuses={r.get('_'+kind+'_status','unavailable') for r in group}
            merged[kind+'_status']=('affected' if 'affected' in statuses else
                                   'unavailable' if 'unavailable' in statuses else 'absent')
            merged[kind+'_ids_json']=compact(sorted({i for r in group for i in r.get('_'+kind+'_ids',[])}))
        result.append(merged)
    return result,dict(raw_accepted_rows=sum(len(g) for g in grouped.values()),
                       unique_observation_keys=len(result),exact_repeat_rows=repeats,
                       duplicate_key_rows=sum(len(g)-1 for g in grouped.values()),conflicting_keys=conflicts)


def service_time_seconds(value):
    """Parse elapsed GTFS service time; invalid/missing values remain unknown."""
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+:[0-5][0-9]:[0-5][0-9]', value):
        return None
    hours, minutes, seconds_value = map(int, value.split(':'))
    return hours * 3600 + minutes * 60 + seconds_value


def time_constraint_matches(selected_time, actual_time):
    selected = service_time_seconds(selected_time)
    actual = service_time_seconds(actual_time)
    # Unknown time cannot establish that a disruption is irrelevant.
    return selected is None or actual is None or selected == actual


def selector_matches(selector, context):
    """Selectors are ORed; populated fields inside one selector are ANDed.

    Missing contextual metadata and empty identifying strings never prove
    irrelevance. Numeric zero remains a meaningful selector. Stop selectors
    check the full scheduled trip, because the whole trip is excluded.
    """
    for field, key in [('route_id', 'route_id'), ('agency_id', 'agency_id'),
                       ('route_type', 'route_type'), ('direction_id', 'direction')]:
        if not selector.HasField(field):
            continue
        value = getattr(selector, field)
        actual = context.get(key)
        if value != '' and actual not in (None, '') and str(value) != str(actual):
            return False
    if selector.stop_id and selector.stop_id not in context['stop_ids']:
        return False
    if selector.HasField('trip'):
        trip = selector.trip
        for field, key in [('trip_id', 'trip_id'), ('route_id', 'route_id'),
                           ('direction_id', 'direction'), ('start_date', 'service_date')]:
            if not trip.HasField(field):
                continue
            value = getattr(trip, field)
            actual = context.get(key)
            if value != '' and actual not in (None, '') and str(value) != str(actual):
                return False
        if not time_constraint_matches(trip.start_time, context.get('start_time')):
            return False
        if trip.HasField('modified_trip'):
            # affected_trip_id identifies the original static trip; missing
            # replacement-selector metadata remains conservatively broad.
            modified = trip.modified_trip
            for field, key in [('affected_trip_id', 'trip_id'), ('start_date', 'service_date')]:
                value = getattr(modified, field)
                actual = context.get(key)
                if value != '' and actual not in (None, '') and value != actual:
                    return False
            if not time_constraint_matches(modified.start_time, context.get('start_time')):
                return False
    return True


def alert_affects(alert, context):
    periods=alert.impact_period or alert.active_period
    # communication_period controls display, not when operations are affected.
    if periods and not any((not p.HasField('end') or p.end>context['start_epoch']) and
                           (not p.HasField('start') or p.start<=context['end_epoch']) for p in periods):
        return False
    return not alert.informed_entity or any(selector_matches(s,context) for s in alert.informed_entity)


def modification_affects(modification, context):
    if (modification.service_dates and '' not in modification.service_dates
            and context['service_date'] not in modification.service_dates):
        return False
    if modification.start_times:
        if not any(time_constraint_matches(value, context.get('start_time'))
                   for value in modification.start_times):
            return False
    # shape_id describes replacement geometry; it is NOT a static-trip selector.
    return not modification.selected_trips or any(
        not selected.trip_ids or '' in selected.trip_ids or context['trip_id'] in selected.trip_ids
        for selected in modification.selected_trips
    )


class SnapshotIndex:
    def __init__(self, events, feeds, kind, maximum_gap):
        self.kind=kind;self.feeds=feeds;self.maximum_gap=maximum_gap;self.cache={}
        self.events=sorted([e for e in events if e['feed']==kind],key=lambda e:(e['retrieved_at'],e['poll_line']))
        self.times=[e['retrieved_at'] for e in self.events]
        self.stats=Counter(polls=len(self.events), successful=sum(bool(e.get('file')) and not e.get('error') for e in self.events))
        self.stats['failed']=self.stats['polls']-self.stats['successful']

    def classify(self, row, context, context_key):
        at=bisect_right(self.times,row['retrieved_at'])-1
        if at<0:return 'unavailable',[]
        event=self.events[at]
        if event.get('error') or not event.get('file') or row['retrieved_at']-event['retrieved_at']>self.maximum_gap:
            return 'unavailable',[]
        feed=self.feeds[event['sha256']]
        if (feed.header.incrementality!=pb.FeedHeader.FULL_DATASET or not feed.header.HasField('timestamp')
            or feed.header.timestamp>event['retrieved_at']+30):return 'unavailable',[]
        # A fresh successful full snapshot is the publisher's current state;
        # unchanged auxiliary entities can validly retain old header timestamps.
        context=dict(context,start_epoch=min(context['start_epoch'],row['timestamp']),
                     end_epoch=max(context['end_epoch'],row['timestamp']))
        cache_key=(event['sha256'],context_key,context['start_epoch'],context['end_epoch'])
        if cache_key not in self.cache:
            field='alert' if self.kind=='alerts' else 'trip_modifications'
            matcher=alert_affects if self.kind=='alerts' else modification_affects
            ids=[];uncertain=False
            for entity in feed.entity:
                if entity.is_deleted:uncertain=True;continue
                if entity.HasField(field):
                    if matcher(getattr(entity,field),context):ids.append(entity.id)
                elif self.kind=='modifications' and (entity.HasField('shape') or entity.HasField('stop')):
                    pass  # Valid replacement-geometry/stop companions, not selectors.
                else:uncertain=True
            self.cache[cache_key]=('affected' if ids else 'unavailable' if uncertain else 'absent',sorted(set(ids)))
        return self.cache[cache_key]


def reconstruct(campaign, output, outer_archive=None, outer_sha256=None, routes=obs.OBSERVED_ROUTES):
    routes=tuple(routes)
    campaign=Path(campaign).resolve();output=Path(output).resolve()
    if output.exists() and any(output.iterdir()):raise FileExistsError(f'Refusing nonempty output directory: {output}')
    inputs={};object_hashes={};events=[];quality=Counter();feeds={};indexes={}
    polls=campaign/'polls.jsonl';inputs['polls.jsonl']=digest_file(polls)
    for number,line in enumerate(polls.read_text().splitlines(),1):
        e=json.loads(line);e['poll_line']=number;events.append(e)
    meta_path=campaign/'manifest.json';meta=json.loads(meta_path.read_text())
    inputs['manifest.json']=digest_file(meta_path)
    for name,expected in meta.get('source_sha256',{}).items():
        path=campaign/'source'/name;actual=digest_file(path)
        if actual!=expected:raise ValueError(f'Archived source hash mismatch: {name}')
        inputs['source/'+name]=actual
    outer_info=None
    verification=campaign.parent/'transfer_verification.json'
    if outer_archive is None and verification.exists():
        candidates=sorted(campaign.parent.glob('*.tar.gz'))
        if len(candidates)==1:
            outer_archive=candidates[0]
            inputs['../transfer_verification.json']=digest_file(verification)
            outer_sha256=json.loads(verification.read_text())['archive_sha256']
    if outer_archive is not None:
        if not outer_sha256:raise ValueError('Outer archive requires an expected SHA-256')
        actual=digest_file(outer_archive)
        if actual!=outer_sha256:raise ValueError('Outer archive hash mismatch')
        outer_info=dict(path=str(Path(outer_archive).resolve()),sha256=actual,verified=True)
    # Verify every referenced object, including prediction/shape archives, without
    # interpreting those feeds as observations. Hash refers to decompressed bytes.
    for event in events:
        if not event.get('file'):continue
        relative=event['file'];path=(campaign/relative).resolve()
        if not path.is_relative_to(campaign):raise ValueError('Object path escapes campaign')
        expected=event['sha256']
        if relative in object_hashes:
            if object_hashes[relative]['payload_sha256']!=expected:raise ValueError('Object hash mismatch between references')
            continue
        encoded=path.read_bytes();raw=gzip.decompress(encoded) if path.suffix=='.gz' else encoded
        actual=obs.sha(raw)
        if actual!=expected or path.name.split('.')[0]!=expected:raise ValueError(f'Object hash mismatch: {relative}')
        object_hashes[relative]=dict(payload_sha256=actual,archive_sha256=obs.sha(encoded))
    static_refs={e['sha256']:e['file'] for e in events if e['feed']=='static' and e.get('file')}
    route_meta={};trip_contexts={}
    for digest in sorted({e['static_sha256'] for e in events if e['feed']=='positions' and e.get('file')}):
        if digest not in static_refs:raise ValueError(f'Unreferenced static hash: {digest}')
        path=campaign/static_refs[digest];indexes[digest]=obs.StaticIndex(path)
        if indexes[digest].digest!=digest:raise ValueError('Static hash mismatch')
        tables=read_tables(path);agencies=tables['agency.txt']
        route_meta[digest]={r['route_id']:dict(r,agency_id=r.get('agency_id') or (agencies[0].get('agency_id','') if len(agencies)==1 else '')) for r in tables['routes.txt']}
    for e in events:
        if e['feed'] in ('alerts','modifications') and e.get('file') and not e.get('error') and e['sha256'] not in feeds:
            feeds[e['sha256']]=pb.FeedMessage.FromString(gzip.decompress((campaign/e['file']).read_bytes()))
    maximum_gap=2*float(meta.get('settings',{}).get('update_interval',300))+90
    snapshots={k:SnapshotIndex(events,feeds,k,maximum_gap) for k in ('alerts','modifications')}
    raw_rows=[]
    for e in events:
        if e['feed']!='positions' or not e.get('file') or e.get('error'):continue
        index=indexes[e['static_sha256']]
        feed=pb.FeedMessage.FromString(gzip.decompress((campaign/e['file']).read_bytes()))
        rows,q=enrich_positions(feed,index,e,routes);quality.update(q)
        for row in rows:
            ck=(index.digest,row['service_date'],row['trip_id'],row['trip_start_time'])
            if ck not in trip_contexts:
                t=index.trips[row['trip_id']];visits=index.visits[row['trip_id']]
                ordered=sorted(visits.items());times=[seconds(s['departure_time']) for _,s in ordered if s['departure_time']]
                route=route_meta[index.digest][t['route_id']]
                trip_contexts[ck]=dict(trip_id=row['trip_id'],route_id=t['route_id'],direction=t.get('direction_id'),
                    service_date=row['service_date'],start_time=row['trip_start_time'] or ordered[0][1]['departure_time'],
                    stop_ids={s['stop_id'] for s in visits.values()},agency_id=route.get('agency_id'),route_type=route.get('route_type'),
                    start_epoch=obs.service_epoch(row['service_date'],min(times)),end_epoch=obs.service_epoch(row['service_date'],max(times)))
            for k,snapshot in snapshots.items():
                status,ids=snapshot.classify(row,trip_contexts[ck],ck)
                row['_'+k+'_status']=status;row['_'+k+'_ids']=ids
            raw_rows.append(row)
    rows,audit=deduplicate(raw_rows)
    del raw_rows
    reasons=defaultdict(set)
    for row in rows:
        trip=tuple(row[k] for k in KEY[:3])
        if row['revision_conflict']:reasons[trip].add('conflicting_revisions')
        for kind in snapshots:
            if row[kind+'_status']!='absent':reasons[trip].add(kind+'_'+row[kind+'_status'])
        if row['service_date'] not in SPLIT['weekday_train']+SPLIT['saturday_fit_descriptive']:
            reasons[trip].add('date_not_for_fitting')
    for row in rows:
        r=reasons[tuple(row[k] for k in KEY[:3])]
        row['fit_eligible']=not r;row['fit_exclusion_reasons_json']=compact(sorted(r))
        row['split']=next((k for k in ('weekday_train','final_validation','saturday_fit_descriptive','sunday_descriptive_only','excluded') if row['service_date'] in SPLIT[k]),'unassigned_excluded')
    coverage=dict(audit,normalization_quality=dict(sorted(quality.items())),
        position_polls=sum(e['feed']=='positions' for e in events),
        position_poll_errors=sum(e['feed']=='positions' and bool(e.get('error')) for e in events),
        unique_rows_by_route=dict(sorted(Counter(r['route'] or 'conflicting_route' for r in rows).items())),
        unique_rows_by_service_date=dict(sorted(Counter(r['service_date'] for r in rows).items())),
        fit_eligible_rows=sum(r['fit_eligible'] for r in rows),trip_vehicle_instances=len(reasons),
        fit_eligible_trip_instances=sum(not r for r in reasons.values()),
        trip_exclusions=dict(sorted(Counter(reason for values in reasons.values() for reason in values).items())),
        row_exclusions=dict(sorted(Counter(reason for row in rows for reason in json.loads(row['fit_exclusion_reasons_json'])).items())),
        auxiliary_feeds={k:dict(s.stats,status_rows=dict(Counter(r[k+'_status'] for r in rows))) for k,s in snapshots.items()},
        speed_present_rows=sum(r['speed_present'] is True for r in rows),
        bearing_present_rows=sum(r['bearing_present'] is True for r in rows),
        current_status_present_rows=sum(r['current_status_present'] is True for r in rows),
        ready_for_calibration=False)
    output.mkdir(parents=True,exist_ok=True)
    fields=sorted({k for row in rows for k in row}) if rows else list(KEY)
    with (output/'observations.csv').open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader();writer.writerows(rows)
    obs.write_json(output/'coverage.json',coverage)
    source_files=[Path(__file__),Path(obs.__file__),Path(obs.__file__).with_name('hamilton_gtfs.py')]
    manifest=dict(schema_version=1,campaign=str(campaign),split=SPLIT,input_sha256=inputs,
        **({} if routes==tuple(obs.OBSERVED_ROUTES) else dict(routes=list(routes))),
        objects=object_hashes,outer_archive=outer_info,
        source_sha256={p.name:digest_file(p) for p in source_files},
        packages={name:importlib.metadata.version(name) for name in ('gtfs-realtime-bindings','protobuf')},
        output_sha256={name:digest_file(output/name) for name in ('observations.csv','coverage.json')},
        counts=audit,quality_and_exclusion_counts=coverage,
        policy=dict(identity=list(KEY),
            selector_values='Empty string constraints are unknown; numeric zero remains meaningful. Start times compare elapsed service-day seconds, preserving hours above 24; invalid/missing times cannot prove irrelevance. Original values remain unchanged.',
            conflicts='One key, blank conflicting cells; all distinct revisions and all poll/entity provenance retained. Entire affected trip excluded.',
            auxiliary_maximum_poll_gap_seconds=maximum_gap,
            auxiliary_header_age='No age cutoff: unchanged full auxiliary snapshots may retain old timestamps; missing/future timestamps remain uncertain.',
            auxiliary_join='Latest preceding successfully fetched FULL_DATASET at each position retrieval. Failed, missing, differential, future or retrieval-gap snapshots are unavailable. No backward lookahead.',
            alert_effects='All matching alert effects conservatively excluded, including missing selectors; impact_period preferred over active_period. No period means unbounded. Stop selectors check the full scheduled trip.',
            trip_modifications='Match selected_trips.trip_ids, service_dates, start_times. shape_id is replacement geometry. Missing required selectors/dates conservatively match.',
            trip_propagation='Any affected or unavailable accepted observation excludes its entire date/trip/vehicle instance from fitting.',
            predictions='Hash-verified archives only; never read as observed events.',
            absence='absent means no relevant entity in a temporally usable full snapshot, not proof that no real disruption occurred.',
            manifest_hash='Manifest includes output file hashes; its own hash is recorded externally in the task report to avoid a circular self-hash.'),
        schema_sources=['https://gtfs.org/documentation/realtime/reference/','https://gtfs.org/documentation/realtime/feed-entities/trip-modifications/'])
    obs.write_json(output/'manifest.json',manifest)
    return coverage


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign',required=True,type=Path);parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--outer-archive',type=Path);parser.add_argument('--outer-sha256')
    parser.add_argument('--routes',nargs='+',default=list(obs.OBSERVED_ROUTES),help='route labels to keep (default: the campaign route set 1 5B 51)')
    args=parser.parse_args();report=reconstruct(args.campaign,args.output,args.outer_archive,args.outer_sha256,args.routes)
    print(compact({k:report[k] for k in ('raw_accepted_rows','unique_observation_keys','conflicting_keys','fit_eligible_rows')}))


if __name__=='__main__':main()
