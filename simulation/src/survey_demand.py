"""Generate executable parcel inputs from survey frequency and explicit assumptions.

Demand volume is drawn before bus assignment. The survey identifies neither
adoption nor the booking mix, spatial pattern, release-time pattern or no-shows.
"""
import argparse
import bisect
import copy
from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import random
import statistics

from dispatch import ParcelSettings
from lockers import Order
from survey_calibration import ROOT, weekly_parcels, write_csv


def configure_survey_demand(meta, profile, assumptions, multiplier=1, volume=None):
    """Survey-calibrated parcel demand of one day. `volume` (optimization.planning.traffic_volume of the week
    config) is checked against v2 planning moments in the multi-window design; other designs ignore it."""
    required = {'region', 'frequency_coding', 'households', 'adoption', 'parcels_per_event', 'growth', 'scheduled_share'}
    if not required <= assumptions.keys():
        raise ValueError(f'Missing survey scenario assumptions: {sorted(required - assumptions.keys())}')
    share = assumptions['scheduled_share']
    if isinstance(share, bool) or not isinstance(share, (int, float)) or not math.isfinite(share) or not 0 <= share <= 1:
        raise ValueError('scheduled_share must be an explicit fraction in [0,1]')
    try:
        household = profile['profiles'][assumptions['region']]['household']
        rate = household['weekly_delivery_events_per_reporting_unit'][assumptions['frequency_coding']]
    except KeyError as exc:
        raise ValueError('Unknown survey region or frequency coding') from exc
    weekly = weekly_parcels(rate, households=assumptions['households'], adoption=assumptions['adoption'],
        parcels_per_event=assumptions['parcels_per_event'], growth=assumptions['growth'], demand_multiplier=multiplier)
    daily = weekly / 7  # Equal calendar-day allocation is an assumption, not a survey observation.
    begin, end = meta['begin'], meta['end']
    if not all(math.isfinite(v) for v in (begin, end)) or end <= begin:
        raise ValueError('Survey demand requires a positive service window')
    absent = meta.get('scheduled_no_show_probability', .05)
    if not isinstance(absent, (int, float)) or not math.isfinite(absent) or not 0 <= absent <= 1:
        raise ValueError('Invalid assumed scheduled no-show probability')
    result = copy.deepcopy(meta)
    settings = ParcelSettings(**result.get('parcel_settings', {})).validate()
    settings.dynamic_orders_per_hour = daily * (1 - share) * 3600 / (end - begin)
    result['parcel_settings'] = asdict(settings)
    result.pop('scheduled_parcels_per_trip', None)
    if 'geography' in assumptions:
        if share < 1:
            raise ValueError('The recipient-geography booking design covers booked parcels only (scheduled_share 1)')
        return _geography_bookings(result, meta, profile, assumptions, multiplier, household, rate, weekly, daily, settings, volume)
    eligible = set(meta['handover_stops'])
    slots, pairs = [], set()
    for bid, bus in sorted(meta['buses'].items()):
        visits = [(i, stop) for i, stop in enumerate(bus['stops'], 1) if stop['id'] in eligible]
        if len(visits) < 2:
            continue
        index, stop = visits[-1]
        slots.append((bid, index, stop['id'], stop['departure']))
        pairs.update((a['id'], b['id']) for i, (_, a) in enumerate(visits)
                     for _, b in visits[i + 1:] if a['id'] != b['id'])
    pairs = sorted(pairs)
    if daily and ((share and not slots) or (share < 1 and not pairs)):
        raise ValueError('Positive demand has no eligible service locations; refusing to drop requests')
    orders = []
    arrivals = random.Random(f'{meta["seed"]}:survey:arrivals')
    t = 0
    while daily:
        t += arrivals.expovariate(daily)
        if t >= 1:
            break
        i = len(orders)
        # Independent streams keep volume and booking mix invariant to bus supply.
        scheduled = random.Random(f'{meta["seed"]}:survey:booking:{i}').random() < share
        assignment = random.Random(f'{meta["seed"]}:survey:location:{i}')
        if scheduled:
            bid, visit, stop, departure = assignment.choice(slots)
            no_show = random.Random(f'{meta["seed"]}:survey:attendance:{i}').random() < absent
            order = Order(f'S_survey_{meta["seed"]}_{i}', bid, 'scheduled', 'depot', stop,
                          deadline=departure + 120, no_show=no_show, assignment_count=1, destination_visit=visit)
        else:
            origin, destination = assignment.choice(pairs)
            release = begin + t * (end - begin)
            order = Order(f'D_survey_{meta["seed"]}_{i}', '', 'instant', origin, destination,
                          release=release, deadline=release + settings.order_ttl, status='unreleased')
        orders.append(asdict(order))
    result['parcel_orders'] = orders
    result['demand_calibration'] = dict(model='survey_household_frequency',
        original_workbook_sha256=profile['source_sha256'],
        profile_content_sha256=hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest(),
        assumptions=copy.deepcopy(assumptions), multiplier=multiplier, household_sample_n=household['sample_n'],
        delivery_events_per_household_week=rate, expected_weekly_parcels=weekly, expected_daily_parcels=daily,
        expected_daily_scheduled=daily * share, expected_daily_instant=daily * (1 - share),
        forecast_instant_orders_per_hour=settings.dynamic_orders_per_hour,
        realized_requested=len(orders), realized_scheduled=sum(o['service'] == 'scheduled' for o in orders),
        realized_instant=sum(o['service'] == 'instant' for o in orders),
        uncalibrated=['Reference catchment households and adoption; not an estimate of total Hamilton route demand.',
            'One area Poisson process per day; equal daily means, uniform instant release over the service window.',
            'Booking split, parcels per event, growth and no-show probability are explicit assumptions.',
            'Scheduled nominal trips are uniform over eligible trips, retaining terminal-stop destinations.',
            'Instant OD pairs and Gurobi forecast spatial/congestion scenarios retain the existing synthetic mechanism.',
            'Waiting tolerance and walking-distance survey profiles are not applied to customer behavior in this demand change.'])
    result.setdefault('assumptions', {})['parcels'] = (
        f'Survey-derived household frequency: {daily:.6f} expected parcels/day; '
        f'{share:.0%} scheduled, {1-share:.0%} instant (assumed); area volume independent of bus count')
    return result


STOPS_PER_BOOKING = 3
HANDLING_SECONDS = 12  # max(load 8 s, collect 12 s) of the run workers; sets the default handover budget per visit
TERMINAL_RADIUS_M = 100  # stop ids of one physical terminal (Hamilton GO Centre platforms 17/18 lie 78 m apart)


def terminal_centres(meta, radius=TERMINAL_RADIUS_M):
    """{terminal stop id: centre id}: first and last stops of the day's trips within `radius` metres of each
    other (GTFS coordinates of the date's service.json) form one centre, named by its sorted stop ids."""
    service = Path(meta['network_file']).parent / 'service.json'
    stops = json.loads(service.read_text())['stops']
    terminals = sorted({b['stops'][i]['id'] for b in meta['buses'].values() for i in (0, -1)})
    coords = {sid: (float(stops[sid.removeprefix('gtfs_').split('#')[0]]['stop_lat']),
                    float(stops[sid.removeprefix('gtfs_').split('#')[0]]['stop_lon'])) for sid in terminals}
    scale = math.cos(math.radians(statistics.fmean(lat for lat, _ in coords.values())))  # one reference latitude
    point = {sid: (lat * 111195.0, lon * 111195.0 * scale) for sid, (lat, lon) in coords.items()}
    group = {sid: {sid} for sid in terminals}
    for i, a in enumerate(terminals):
        for b in terminals[i + 1:]:
            if math.dist(point[a], point[b]) <= radius and group[a] is not group[b]:
                merged = group[a] | group[b]
                for sid in merged:
                    group[sid] = merged
    return {sid: '+'.join(sorted(group[sid])) for sid in terminals}


def load_geography(path):
    """Blocks of recipient_geography: (id, dwellings, {stop: walking metres}) with every stop within the
    walking limit, sorted by block id."""
    import csv
    blocks = []
    with Path(path).open(newline='') as stream:
        for row in csv.DictReader(stream):
            stops = {}
            for entry in (row.get('stops') or '').split(';'):
                if entry:
                    stop, metres = entry.rsplit(':', 1)
                    stops[stop] = float(metres)
            if not stops or float(row['dwellings']) <= 0:
                raise ValueError(f'Block {row["dbuid"]}: no stop or no dwellings')
            blocks.append((row['dbuid'], float(row['dwellings']), stops))
    return sorted(blocks)


def acceptable_stops(block_stops, eligible, limit=STOPS_PER_BOOKING):
    """The nearest `limit` stops of a block that are served on the day, valued by extra walking over the
    nearest of them."""
    usable = sorted((d, s) for s, d in block_stops.items() if s in eligible)[:limit]
    if not usable:
        return {}
    nearest = usable[0][0]
    return {s: round(d - nearest, 1) for d, s in sorted(usable, key=lambda x: x[1])}


def offered_slots(stop_slots, stops):
    """Slots (start times) the booking app offers: at least one visit of an acceptable stop plans inside."""
    return sorted(set().union(*(stop_slots.get(s, set()) for s in stops))) if stops else []


def service_day(meta, planned):
    """[first network entry, latest planning or timetable arrival] of the day; slots are clipped to it."""
    latest = max(max(row[0] for rows in planned.values() for row in rows),
                 max(s.get('arrival', s['departure']) for b in meta['buses'].values() for s in b['stops']))
    return meta['begin'], latest


def slot_window(start, slot_seconds, day):
    """Closed window of the slot starting at `start`, clipped to the service day."""
    return [max(start, day[0]), min(start + slot_seconds, day[1])]


def slot_index(meta, planned, earliest, slot_seconds, eligible, day):
    """{stop: slot starts} whose clipped closed window [a, b] contains the planning arrival of a visit to
    the stop, on a trip leaving at or after `earliest` (= max(ready, simulation begin) + preparation, the
    compatibility check of the day-ahead solve). Slots are aligned on multiples of slot_seconds."""
    index = {}
    for bid, bus in meta['buses'].items():
        if bus['depart'] < earliest:
            continue
        for stop, (mu, _, _) in zip(bus['stops'], planned[bid]):
            if stop['id'] not in eligible:
                continue
            base = math.floor(mu / slot_seconds) * slot_seconds
            for start in (base, base - slot_seconds):
                a, b = slot_window(start, slot_seconds, day)
                if a <= mu <= b:
                    index.setdefault(stop['id'], set()).add(start)
    return index


def merge_slots(starts, slot_seconds, day):
    """Disjoint windows from selected slots: touching slots merge into one window."""
    windows = []
    for start in sorted(starts):
        a, b = slot_window(start, slot_seconds, day)
        if windows and a <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], b)
        else:
            windows.append([a, b])
    return windows


def _geography_bookings(result, meta, profile, assumptions, multiplier, household, rate, weekly, daily, settings, volume=None):
    """Booked parcels of the multi-window design (survey_demand.geography set).

    Volume: the unchanged survey Poisson process. Each booking draws a census block with probability
    proportional to its occupied dwellings; its acceptable stops are the nearest three of the block's stops
    within walking range that are served on the day, valued by extra walking over the nearest. The
    recipient gives 1-3 distinct slots (number uniform), drawn uniformly among the slots the booking app
    offers: those whose closed window (clipped to the service day) contains the planning arrival
    (survey_demand.planning_moments) of a visit of an acceptable stop on a trip leaving at or after
    max(ready, simulation begin) + preparation. Touching slots merge into one window, so windows are
    disjoint. With fewer offered slots than drawn, all are taken; with none, no booking is made (counted).
    Independent streams per seed and booking index keep volume and mix invariant to supply.
    """
    from optimization.planning import (MomentTable, planning_arrivals, LEVEL_CODES, MOMENTS_SCHEMA_V1, check_moments_profile,
                                       check_moments_volume, day_type)
    geography = ROOT / assumptions['geography']
    moments = ROOT / assumptions['planning_moments']
    low, high = assumptions.get('windows_per_booking', [1, 3])
    pairs = assumptions.get('booking_pairs', False)
    if not isinstance(pairs, bool):
        raise ValueError('booking_pairs must be boolean')
    slot_seconds = assumptions.get('slot_seconds', 1800)
    if not (isinstance(low, int) and isinstance(high, int) and 1 <= low <= high) or not slot_seconds > 0:
        raise ValueError('windows_per_booking must be [min, max] with 1 <= min <= max; slot_seconds positive')
    blocks = load_geography(geography)
    cumulative, total = [], 0.0
    for _, dwellings, _ in blocks:
        total += dwellings
        cumulative.append(total)
    moments_data = json.loads(moments.read_text())
    profile_match = check_moments_profile(moments_data, meta.get('hourly_profiles'),
                                          assumptions.get('provisional_moments_profile_mismatch', False))
    v2 = moments_data.get('schema') != MOMENTS_SCHEMA_V1
    if v2 and volume is None:
        raise ValueError('v2 planning moments need the traffic volume of the week config (configure_survey_demand volume=)')
    # v1 moments record no volume and keep skipping the check (None), as before.
    volume_match = check_moments_volume(moments_data, volume, assumptions.get('provisional_moments_volume_mismatch', False)) if v2 else None
    table = MomentTable(moments_data)
    planned, levels = planning_arrivals(meta, table)
    eligible = set(meta['handover_stops'])
    budgets = meta.get('optimization', {}).get('handover_budgets', {})
    default_budget = int(meta.get('optimization', {}).get('dwell_budget_seconds', 45) // HANDLING_SECONDS)
    offerable = {sid for sid in eligible if budgets.get(sid, default_budget) > 0}  # a handover is possible there
    ready = meta['begin'] - 300  # default ready time of a booked parcel (fcfs_controller)
    simulation_begin = meta['begin'] - 300  # the first controller tick, when the day-ahead plan is solved
    preparation = meta.get('optimization', {}).get('preparation_seconds', 60)
    day = service_day(meta, planned)
    stop_slots = slot_index(meta, planned, max(ready, simulation_begin) + preparation, slot_seconds, offerable, day)
    absent = meta.get('scheduled_no_show_probability', .05)
    orders, bookings, counts = [], {}, dict(attempted=0, not_offered=0, no_served_stop=0)
    arrivals = random.Random(f'{meta["seed"]}:survey:arrivals')
    t, i = 0, -1
    while daily:
        t += arrivals.expovariate(daily)
        if t >= 1:
            break
        i += 1
        counts['attempted'] += 1
        block = blocks[bisect.bisect_left(cumulative, random.Random(f'{meta["seed"]}:survey:location:{i}').random() * total)]
        stops = acceptable_stops(block[2], eligible)
        if not stops:
            counts['no_served_stop'] += 1
            continue
        offered = offered_slots(stop_slots, stops)
        if not offered:
            counts['not_offered'] += 1
            continue
        chooser = random.Random(f'{meta["seed"]}:survey:windows:{i}')
        wanted = chooser.randint(low, high)
        slots = sorted(chooser.sample(offered, min(wanted, len(offered))))
        walking = None
        if pairs:
            # (stop, window) pairs: the recipient offers each chosen slot at the nearest of their acceptable stops
            # with a visit planned in it, and is indifferent among the pairs offered. The operator does not
            # know the recipient's address, so the stops carry no walking weight; the walk is kept for analysis.
            chosen = {}
            for start in slots:
                stop = min((s for s in stops if start in stop_slots.get(s, ())), key=lambda s: (stops[s], s))
                chosen.setdefault(stop, []).append(start)
            windows = sorted([a, b, stop] for stop, starts in chosen.items() for a, b in merge_slots(starts, slot_seconds, day))
            walking = {s: stops[s] for s in chosen}
            stops = {s: 0.0 for s in chosen}
            nearest = min(walking, key=lambda s: (walking[s], s))
        else:
            windows = merge_slots(slots, slot_seconds, day)
            nearest = min(stops, key=lambda s: (stops[s], s))
        no_show = random.Random(f'{meta["seed"]}:survey:attendance:{i}').random() < absent
        end = max(w[1] for w in windows)
        order = Order(f'S_survey_{meta["seed"]}_{i:05d}', '', 'scheduled', 'depot', nearest,
                      deadline=end, no_show=no_show, assignment_count=0)
        orders.append(asdict(order))
        bookings[order.id] = dict(stops=stops, windows=windows, window_start=min(w[0] for w in windows), window_end=end,
                                  block=block[0], slots=len(slots), **({'walking': walking} if pairs else {}))
    result['parcel_orders'] = orders
    optimization = result.setdefault('optimization', {})
    optimization['scheduled_bookings'] = {k: {f: v for f, v in b.items() if f not in ('block', 'slots', 'walking')} for k, b in bookings.items()}
    result['booking_blocks'] = {k: b['block'] for k, b in bookings.items()}
    if pairs:
        # Extra walking (m) of each offered stop beyond the recipient's nearest acceptable stop; analysis only.
        result['booking_walking_m'] = {k: b['walking'] for k, b in bookings.items()}
    if 'network_file' in meta:
        # Recovery puts a returned parcel on a trip leaving the same physical terminal.
        result['terminal_centres'] = terminal_centres(meta)
    result['planning_arrivals'] = dict(schema='planning_arrivals_v1', moments_file=assumptions['planning_moments'],
        moments_sha256=hashlib.sha256(moments.read_bytes()).hexdigest(), levels=levels,
        moments_hourly_profiles_file=moments_data.get('hourly_profiles_file'), moments_profile_matches_inputs=profile_match,
        **({'moments_schema': moments_data['schema'], 'moments_traffic_volume': moments_data.get('traffic_volume'),
            'moments_volume_matches_inputs': volume_match, 'day_type': day_type(meta['service_date']),
            'day_type_in_moments': day_type(meta['service_date']) in table.day_types,
            'day_type_missing_lookups': table.missing_day_type_lookups} if v2 else {}),
        level_codes={v: k for k, v in LEVEL_CODES.items()
                     if moments_data.get('schema') != MOMENTS_SCHEMA_V1 or not k.startswith('day_')},
        definition='mu = timetable arrival + mean delay (nondecreasing along the trip, not before entry); sigma = sd',
        visits=planned)
    n = len(orders)
    result['demand_calibration'] = dict(model='survey_household_frequency_recipient_geography',
        original_workbook_sha256=profile['source_sha256'],
        profile_content_sha256=hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest(),
        assumptions=copy.deepcopy(assumptions), multiplier=multiplier, household_sample_n=household['sample_n'],
        delivery_events_per_household_week=rate, expected_weekly_parcels=weekly, expected_daily_parcels=daily,
        expected_daily_scheduled=daily, expected_daily_instant=0,
        forecast_instant_orders_per_hour=settings.dynamic_orders_per_hour,
        realized_requested=n, realized_scheduled=n, realized_instant=0,
        bookings_attempted=counts['attempted'], bookings_not_offered=counts['not_offered'],
        bookings_without_served_stop=counts['no_served_stop'],
        bookings_multi_stop=sum(len(b['stops']) > 1 for b in bookings.values()),
        bookings_multi_window=sum(len(b['windows']) > 1 for b in bookings.values()),
        bookings_merged_slots=sum(len(b['windows']) < b['slots'] for b in bookings.values()),
        service_day=list(day),
        terminal_centres_merged=sorted({c for c in result.get('terminal_centres', {}).values() if '+' in c}),
        windows_per_booking=[low, high], slot_seconds=slot_seconds,
        geography_file=assumptions['geography'], geography_sha256=hashlib.sha256(geography.read_bytes()).hexdigest(),
        geography_blocks=len(blocks), offered_slot_rule='slot offered when a visit of an acceptable stop has its planning arrival inside it, on a trip leaving after ready + preparation',
        hourly_profiles_file=meta.get('hourly_profiles_file'),
        uncalibrated=['Reference catchment households and adoption; not an estimate of total Hamilton route demand.',
            'One area Poisson process per day; equal daily means.',
            'Recipient block drawn with probability proportional to occupied dwellings (2021 census) among blocks within 400 m walking of a stop.',
            'Number of 30-minute windows uniform on the configured range; slots uniform among those offered.',
            'Parcels per event, growth and no-show probability are explicit assumptions.'])
    result.setdefault('assumptions', {})['parcels'] = (
        f'Survey-derived household frequency: {daily:.6f} expected bookings/day; recipient blocks by dwellings, '
        f'{low}-{high} offered 30-minute windows, acceptable stops within 400 m walking; area volume independent of bus count')
    return result


def write_demand_inputs(output, daily_inputs, config, profile, optimization):
    """Freeze explicit orders and complete metadata used by the weekly worker."""
    from optimization.planning import traffic_volume
    output, daily_inputs = Path(output), Path(daily_inputs)
    output.mkdir(parents=True, exist_ok=True)
    (output/'calibration_profile.json').write_text(json.dumps(profile,indent=2)+'\n')
    dates = [(datetime.strptime(config['start_date'], '%Y%m%d') + timedelta(days=i)).strftime('%Y%m%d')
             for i in range(config['days'])]
    sources = {date: daily_inputs / date / 'scenario.json' for date in dates}
    source_hashes = {date: hashlib.sha256(path.read_bytes()).hexdigest() for date, path in sources.items()}
    rows = []
    for level, intensity in config['levels'].items():
        for date, path in sources.items():
            meta = json.loads(path.read_text())
            if meta['seed'] != config['first_seed'] + dates.index(date):
                raise ValueError(f'Daily background seed differs from experiment config: {date}')
            # Background metadata omits the optimizer, just as in the legacy worker.
            meta['optimization'] = copy.deepcopy(optimization)
            meta['scheduled_no_show_probability'] = config['scheduled_no_show_probability']
            if 'geography' in config['survey_demand']:
                # Record which traffic/passenger profile the inputs were built with (capped or uncapped).
                meta['hourly_profiles_file'] = config.get('hourly_profiles')
                meta['hourly_profiles_sha256'] = (hashlib.sha256((ROOT / config['hourly_profiles']).read_bytes()).hexdigest()
                                                  if config.get('hourly_profiles') else None)
            meta['parcel_settings'] = asdict(ParcelSettings(policy='balanced', max_bus_lateness=1e12,
                reserved_cells=0, max_extra_dwell=meta['optimization']['dwell_budget_seconds']).validate())
            calibrated = configure_survey_demand(meta, profile, config['survey_demand'], intensity['multiplier'],
                                                 **({'volume': traffic_volume(config)} if 'geography' in config['survey_demand'] else {}))
            folder = output / level / date
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'scenario.json').write_text(json.dumps(calibrated, indent=2) + '\n')
            orders = calibrated['parcel_orders']
            # Preserve a valid header even for a zero-realization day.
            import csv
            with (folder / 'orders.csv').open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(Order.__dataclass_fields__))
                writer.writeheader(); writer.writerows(orders)
            d = calibrated['demand_calibration']
            rows.append(dict(level=level, date=date, multiplier=intensity['multiplier'],
                expected_requested=d['expected_daily_parcels'], requested=d['realized_requested'],
                scheduled=d['realized_scheduled'], instant=d['realized_instant'],
                forecast_instant_orders_per_hour=d['forecast_instant_orders_per_hour']))
    write_csv(output / 'demand_counts.csv', rows)
    manifest = dict(config=config, optimization=optimization, original_workbook_sha256=profile['source_sha256'],
        profile_content_sha256=hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest(),
        source_daily_metadata_sha256=source_hashes,
        generator_source_sha256={name:hashlib.sha256((Path(__file__).parent/name).read_bytes()).hexdigest()
            for name in ('survey_demand.py','survey_calibration.py','dispatch.py','lockers.py')
            + (('optimization/planning.py',) if 'geography' in config['survey_demand'] else ())},
        files_sha256={str(p.relative_to(output)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in list(output.glob('*/*/*'))+[output/'calibration_profile.json',output/'demand_counts.csv'] if p.is_file()},
        status='Generated demand inputs, not simulation delivery results')
    (output / 'demand_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    assumptions=config['survey_demand']
    lines=['# Survey-calibrated simulation demand','',
        'Explicit order inputs for SUMO and Gurobi. Counts below are generated requests, not delivered parcels.','',
        f'Reference scenario: {assumptions["households"]:,} households, {assumptions["adoption"]:.0%} assumed adoption, '
        f'{assumptions["scheduled_share"]:.0%} scheduled bookings; {assumptions["parcels_per_event"]:g} parcel(s) per delivery event and growth factor {assumptions["growth"]:g}. '
        'Only the household delivery-frequency component is survey-derived. These are not measured total volumes for Hamilton routes 5B, 51 and 1.','',
        '| Demand | Expected requests over configured dates | Generated requests | Scheduled | Instant |',
        '|---|---:|---:|---:|---:|']
    for level in config['levels']:
        group=[r for r in rows if r['level']==level]
        lines.append(f'| {level} | {sum(r["expected_requested"] for r in group):.2f} | '
            f'{sum(r["requested"] for r in group)} | {sum(r["scheduled"] for r in group)} | {sum(r["instant"] for r in group)} |')
    lines+=['','Each `<level>/<date>/scenario.json` contains `parcel_orders`, `parcel_settings` and a `demand_calibration` record. '
        '`run_multimodal.parcel_orders` consumes these exact orders. `run_weekly` verifies their hashes and uses them when the survey configuration is selected. '
        'Gurobi receives the expected instant arrival rate, not the realized request count.','',
        'The Poisson arrival law, equal daily means, uniform instant release times, booking mix, terminal-stop scheduled destinations, '
        'synthetic instant OD pairs, no-shows and customer walking/waiting behavior remain assumptions. '
        'The number of buses does not determine total demand. The original synthetic weekly configuration remains available for comparison.','']
    if 'geography' in assumptions:
        lines+=['Multi-window design: recipients are census blocks drawn by occupied dwellings '
            f'(`{assumptions["geography"]}`), acceptable stops are the block\'s stops within 400 m walking, and each booking '
            'carries 1-3 offered 30-minute windows; `scheduled_bookings` in each scenario holds stops and windows, '
            f'`planning_arrivals` the planning arrival moments (`{assumptions["planning_moments"]}`). The terminal-stop sentence above does not apply.','']
        if assumptions.get('booking_pairs'):
            lines+=['Pair bookings (`booking_pairs`): each chosen slot is offered at the nearest acceptable stop with a visit '
                'planned in it, as (a, b, stop) windows; the stops carry no walking weight (all 0), and `booking_walking_m` '
                'records the extra walking of each offered stop for analysis only.','']
    (output/'README.md').write_text('\n'.join(lines))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--daily-inputs', type=Path, required=True)
    parser.add_argument('--config', type=Path, default=ROOT / 'configs/hamilton_survey_week.json')
    parser.add_argument('--optimization-config', type=Path, default=ROOT / 'configs/gurobi_week.json')
    parser.add_argument('--output', type=Path, default=ROOT / 'data/processed/survey_simulation_2022')
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    profile = json.loads((ROOT / config['survey_demand']['profile']).read_text())
    optimization = json.loads(args.optimization_config.read_text())
    write_demand_inputs(args.output, args.daily_inputs, config, profile, optimization)
    print('Survey-derived simulation demand saved:', args.output)


if __name__ == '__main__': main()
