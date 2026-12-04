"""Field feature set of the arrival forecaster: inputs a transit operator has without stop sensing.

`field` = the data_layer features minus the three live people counts that need cameras or stop
counters (people_near_bus, people_near_target, target_waiting_people), plus four nominal inputs computed
from the timetable, the calendar and the historical demand parameters of the run:

- nominal_boardings_at_target: expected boardings at the target stop on this trip;
- nominal_boardings_before_target: expected boardings summed over the intermediate stops (the
  `intermediate_stops` stops immediately before the target, i.e. the unarrived stops strictly between
  the bus and the target), target excluded;
- weekend: 1 on Saturday and Sunday service dates, else 0;
- nominal_cars_hour: the expected background car departure rate (cars per hour) of the clock hour
  holding the snapshot; a rate, also in an hour the service day covers only in part.

Expected boardings follow hamilton_demand.build_scenario: a trip draws Poisson(passengers_per_bus x the
hourly passenger weight of its first-stop departure) riders, each boarding at a stop drawn uniformly
among the trip's stops except the last; so each of those stops expects that mean / (stops - 1) and the
last stop zero. Car departures follow hamilton_demand.sample_hourly_time: the day's `demand.cars` spread
over [begin, end) in proportion to hourly car weight x overlap with the hour; when run_environmental
scaled the background cars (`meta['traffic_volume']`, traffic_volume_multiplier), the rate is scaled by
the realised ratio of scaled to original cars (uniform hash-ranked thinning or copying). In the field these come
from the operator's ridership archive (APC or fare data) and traffic counts; customers_near_bus is kept,
sourced from the recipient app's location or check-in.

The same function serves the dataset builder (post hoc, from captured snapshot columns) and the live
predictor (rows from EtaCapture.forecast_rows), so a model sees identical inputs in training and use.
No TraCI import: this module runs in the dataset build.
"""
import numpy as np

from optimization.planning import day_type

FIELD = 'field'
REMOVED_FROM_DATA_LAYER = ('people_near_bus', 'people_near_target', 'target_waiting_people')
FIELD_FEATURE_SPEC = {
    'nominal_boardings_at_target': dict(dtype='float', unit='riders', group='nominal_demand', source='field_nominal',
        description='Expected boardings at the target stop on this trip, from the historical ridership parameters (riders per trip x hourly weight of the trip start, spread uniformly over the trip stops except the last)'),
    'nominal_boardings_before_target': dict(dtype='float', unit='riders', group='nominal_demand', source='field_nominal',
        description='Expected boardings summed over the intermediate stops before the target (target excluded), same parameters'),
    'weekend': dict(dtype='float', unit='binary', group='calendar', source='field_nominal',
        description='1 on a Saturday or Sunday service date, else 0'),
    'nominal_cars_hour': dict(dtype='float', unit='cars/h', group='nominal_traffic', source='field_nominal',
        description='Expected background car departure rate (cars per hour) of the clock hour of the snapshot, from the historical hourly traffic profile and volume; a rate, not the count of a partial hour'),
}
FIELD_SOURCES = ('AVL position and delay, timetable and map, onboard counts (APC), historical ridership and traffic '
                 'parameters, service calendar, recipient app (location or check-in), locker plan')
REQUIRED_COLUMNS = ('bus', 'target_stop_index', 'intermediate_stops', 'snapshot_time')


def code_sha256():
    """Hashes of the code that defines the field inputs (this file and optimization/planning.py, for day_type)."""
    import hashlib
    from pathlib import Path
    here = Path(__file__).resolve().parent
    return {name: hashlib.sha256((here / name).read_bytes()).hexdigest() for name in ('eta_field.py', 'optimization/planning.py')}


def field_feature_columns(data_layer_columns):
    """Ordered column list of the field set from the data_layer columns."""
    missing = [c for c in REMOVED_FROM_DATA_LAYER if c not in data_layer_columns]
    if missing:
        raise ValueError(f'data_layer set lacks {missing}')
    return [c for c in data_layer_columns if c not in REMOVED_FROM_DATA_LAYER] + list(FIELD_FEATURE_SPEC)


def _hourly_weight(profiles, kind, seconds):
    # hamilton_demand.hourly_weight: the hour of a service-day time, wrapping after midnight; 1 without a profile.
    if not profiles or kind not in profiles:
        return 1.0
    return float(profiles[kind][str(int(seconds // 3600) % 24)])


class NominalContext:
    """Per-scenario constants of the field features, from scenario.json (`meta`) only."""

    def __init__(self, meta):
        try:
            per_trip = float(meta['demand']['passengers_per_bus'])
            cars = float(meta['demand']['cars'])
            begin, end = float(meta['begin']), float(meta['end'])
        except (KeyError, TypeError) as exc:
            raise ValueError('Field features need meta demand.passengers_per_bus, demand.cars, begin and end') from exc
        if not end > begin:
            raise ValueError('Scenario end must follow begin')
        scaled = meta.get('traffic_volume')
        if scaled:
            # run_environmental scaled the background cars after the scenario was built.
            original, vehicles = scaled.get('original_vehicles'), scaled.get('vehicles')
            cars *= vehicles / original if original else float(scaled['multiplier'])
        self.car_scale = cars / float(meta['demand']['cars']) if float(meta['demand']['cars']) else 1.0
        profiles = meta.get('hourly_profiles')
        self.weekend = 1.0 if day_type(meta.get('service_date')) == 'weekend' else 0.0
        self.per_stop = {}
        for bid, bus in meta['buses'].items():
            stops = bus['stops']
            if len(stops) > 1:
                mean = per_trip * _hourly_weight(profiles, 'passengers', stops[0]['departure'])
                self.per_stop[bid] = (mean / (len(stops) - 1), len(stops))
            else:
                self.per_stop[bid] = (0.0, len(stops))
        # Car departures: sample_hourly_time picks hour h with weight w_h x overlap_h, uniform inside it.
        self.car_rate, total, h = {}, 0.0, int(begin // 3600)
        spans = []
        while h * 3600 < end:
            lo, hi = max(begin, h * 3600), min(end, (h + 1) * 3600)
            w = _hourly_weight(profiles, 'cars', lo) if profiles and 'cars' in profiles else 1.0
            spans.append((h, w))
            total += w * (hi - lo)
            h += 1
        for h, w in spans:
            self.car_rate[h] = cars * w * 3600 / total if total > 0 else 0.0

    def boardings(self, bus, target_index, intermediate):
        """(expected boardings at the target, expected boardings at the `intermediate` stops before it)."""
        if bus not in self.per_stop:
            raise ValueError(f'Unknown trip {bus} for the field features')
        each, n = self.per_stop[bus]
        target_index, intermediate = int(target_index), int(intermediate)
        if not 0 <= target_index < n or not 0 <= intermediate <= target_index:
            raise ValueError(f'{bus}: target index {target_index} / intermediate stops {intermediate} outside the trip')
        at = each if target_index < n - 1 else 0.0
        before = each * intermediate  # stops target-intermediate .. target-1, all before the last stop
        return at, before

    def cars_hour(self, seconds):
        return self.car_rate.get(int(float(seconds) // 3600), 0.0)


def add_field_features(frame, meta, context=None):
    """Copy of a snapshot frame with the four nominal field columns (pandas DataFrame in, DataFrame out)."""
    missing = [c for c in REQUIRED_COLUMNS if c not in frame.columns]
    if missing:
        raise ValueError(f'Field features need snapshot columns {missing}')
    context = context or NominalContext(meta)
    out = frame.copy()
    pairs = [context.boardings(b, t, i) for b, t, i in
             zip(out['bus'].astype(str), out['target_stop_index'], out['intermediate_stops'])]
    out['nominal_boardings_at_target'] = np.array([p[0] for p in pairs], dtype=float)
    out['nominal_boardings_before_target'] = np.array([p[1] for p in pairs], dtype=float)
    out['weekend'] = context.weekend
    out['nominal_cars_hour'] = np.array([context.cars_hour(t) for t in out['snapshot_time']], dtype=float)
    for name in FIELD_FEATURE_SPEC:
        if not np.isfinite(out[name].to_numpy(dtype=float)).all():
            raise ValueError(f'Nonfinite field feature {name}')
    return out
