"""Day-ahead planning inputs of the multi-window booking design (planning_objective = 'dro_scarf').

Planning arrival moments: for (route, direction, stop, hour of the timetable arrival) the mean and
standard deviation of the arrival delay (arrival minus timetable) estimated from ordinary-bus runs
(`estimate_arrival_moments.py`). Schema v2 also keys every table by day type (weekday Mon-Fri,
weekend Sat-Sun, from the service date) and falls back to the pooled tables; v1 files are pooled only. The planning arrival of visit (k, v) is mu_kv = timetable arrival +
mean delay, its spread sigma_kv the standard deviation.

Nominal handover index Gamma_nom[s, h]: without live counts, the weighted sum of the scheduled bus
arrivals at stop s in hour h and the expected boardings there, each divided by its 95th percentile
over the stop-hours with service.
"""
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import statistics
import warnings

MOMENTS_SCHEMA_V1 = 'planning_arrival_moments_v1'
MOMENTS_SCHEMA = 'planning_arrival_moments_v2'  # v1 plus day-type tables and the traffic volume of the sources
MOMENTS_SCHEMAS = (MOMENTS_SCHEMA_V1, MOMENTS_SCHEMA)
LEVEL_CODES = {'hour': 'h', 'block': 'b', 'overall': 'o', 'default': 'd',
               'day_hour': 'H', 'day_block': 'B', 'day_overall': 'O'}
DAY_TYPES = ('weekday', 'weekend')
VOLUME_KEYS = ('cars_per_hour', 'walkers_per_hour', 'passengers_per_trip', 'window_consistent_volume', 'service_window',
               'traffic_volume_multiplier')
VOLUME_DEFAULTS = dict(window_consistent_volume=False, service_window=None, traffic_volume_multiplier=1)
DEFAULT_MIN_COUNT = 30
DEFAULT_INDEX_WEIGHTS = (0.5, 0.5)


def profile_content_sha256(profiles):
    """Content hash of an hourly profile dict (None when the scenario has no profile)."""
    return None if not profiles else hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest()


def check_moments_profile(moments, profiles, allow_mismatch=False):
    """Refuse planning moments estimated under another hourly traffic/passenger profile.

    `moments` is the moments JSON, `profiles` the hourly profile dict the inputs are built with.
    `allow_mismatch` (survey_demand.provisional_moments_profile_mismatch) admits a declared provisional
    mismatch; the function returns whether the profiles match.
    """
    expected = moments.get('hourly_profiles_content_sha256')
    actual = profile_content_sha256(profiles)
    if expected == actual:
        return True
    if allow_mismatch:
        return False
    raise ValueError(f'Planning moments were estimated under hourly profile {moments.get("hourly_profiles_file")} '
                     f'({expected}); the inputs use {actual}. Estimate moments for this profile, or declare '
                     'survey_demand.provisional_moments_profile_mismatch for a provisional plan.')


def day_type(service_date):
    """'weekday' (Monday-Friday) or 'weekend' (Saturday, Sunday) of a YYYYMMDD service date."""
    text = str(service_date or '')
    if len(text) != 8 or not text.isdigit():
        raise ValueError(f'Service date must be YYYYMMDD, got {service_date!r}')
    import datetime
    return 'weekend' if datetime.date(int(text[:4]), int(text[4:6]), int(text[6:])).weekday() >= 5 else 'weekday'


def traffic_volume(config, multiplier=1):
    """Background volume of a week config and the study's car multiplier.

    Cars and walkers per hour and riders per trip (before hourly profiles), plus what changes the realised
    density: window_consistent_volume and service_window of the week config, and the run_environmental
    traffic_volume_multiplier applied to the background cars (1 when the study sets none).
    """
    required = ('cars_per_hour', 'walkers_per_hour', 'passengers_per_trip')
    missing = [k for k in required if k not in config]
    if missing:
        raise ValueError(f'Week config lacks traffic volume keys {missing}')
    volume = {k: config[k] for k in required}
    volume['window_consistent_volume'] = bool(config.get('window_consistent_volume', False))
    volume['service_window'] = config.get('service_window')
    volume['traffic_volume_multiplier'] = multiplier
    return volume


def same_volume(a, b):
    """Whether two traffic_volume() records agree on every key (missing keys take their defaults)."""
    value = lambda v, k: v.get(k, VOLUME_DEFAULTS.get(k)) if isinstance(v, dict) else None
    for k in VOLUME_KEYS:
        x, y = value(a, k), value(b, k)
        if isinstance(x, (int, float)) and isinstance(y, (int, float)) and not isinstance(x, bool) and not isinstance(y, bool):
            if float(x) != float(y):
                return False
        elif x != y:
            return False
    return True


def check_moments_volume(moments, volume, allow_mismatch=False):
    """Refuse planning moments estimated under another background traffic volume.

    `volume` is `traffic_volume(config)` of the inputs. v1 moments record no volume: the check returns None
    (unknown) and leaves them as before. `allow_mismatch` (survey_demand.provisional_moments_volume_mismatch)
    admits a declared provisional mismatch; otherwise the function returns whether the volumes match.
    """
    recorded = moments.get('traffic_volume')
    if moments.get('schema') == MOMENTS_SCHEMA_V1 and recorded is None:
        return None
    if recorded is not None and same_volume(recorded, volume):
        return True
    if allow_mismatch:
        return False
    raise ValueError(f'Planning moments were estimated under traffic volume {recorded}; the inputs use {volume}. '
                     'Estimate moments for this volume, or declare survey_demand.provisional_moments_volume_mismatch '
                     'for a provisional plan.')


def hour_of(seconds):
    """Hour of day of a service-day time (times after midnight wrap)."""
    return int(seconds // 3600) % 24


def block_of(hour):
    """Three-hour block of an hour of day: 0 = 00-02, ..., 7 = 21-23."""
    return int(hour) // 3


def _one_sided(sigma, x):
    """0.5 (sqrt(sigma^2 + x^2) + x), evaluated without cancellation for x < 0."""
    root = math.hypot(sigma, x)
    if x >= 0:
        return 0.5 * (root + x)
    return 0.5 * sigma * sigma / (root - x) if root - x > 0 else 0.0


def scarf_bounds(mu, sigma, a, b):
    """(late, early) one-sided Scarf bounds for an arrival with mean mu and standard deviation sigma.

    late = sup E[(T - b)^+] = 0.5 (sqrt(sigma^2 + (mu - b)^2) + (mu - b)) and early = sup E[(a - T)^+]
    = 0.5 (sqrt(sigma^2 + (a - mu)^2) + (a - mu)), each supremum over all distributions of T with mean mu
    and standard deviation sigma (Scarf 1958; Gallego and Moon 1993, whose closed form is used here);
    each one-sided bound is tight.
    """
    if not all(math.isfinite(v) for v in (mu, sigma, a, b)) or sigma < 0 or a > b:
        raise ValueError('Scarf bound needs finite mu, sigma >= 0 and a <= b')
    return _one_sided(sigma, mu - b), _one_sided(sigma, a - mu)


def scarf_deviation(mu, sigma, a, b):
    """Upper bound on the worst-case expected deviation of the arrival outside the window [a, b].

    The worst case of E[(T - b)^+ + (a - T)^+] over all distributions with mean mu and standard deviation
    sigma is bounded by the sum of the two one-sided Scarf bounds (`scarf_bounds`; Scarf 1958, in the
    closed form of Gallego and Moon 1993). The sum is an upper
    bound, not the exact two-sided worst case: the late and early suprema are attained by different
    two-point distributions, so in general no single distribution reaches both. With sigma = 0 the bound
    is the distance of mu outside [a, b] (zero inside).
    """
    late, early = scarf_bounds(mu, sigma, a, b)
    return late + early


def window_worst_case(mu, sigma, a, b):
    """Exact worst-case E dist(T, [a, b]) over all distributions of T with mean mu and std sigma.

    Requires a <= mu <= b (a promised window contains the planning arrival). With midpoint m, half-width
    h and s2 = sigma^2 + (mu - m)^2 the supremum is attained by
      - a two-point law beyond the nearer edge (the one-sided Scarf bound) when s2 <= 2 h |mu - m|,
      - the three points a - h, m, b + h when 2 h |mu - m| <= s2 <= 4 h^2, value s2 / (4 h),
      - two points outside the window when s2 >= 4 h^2, value sqrt(s2) - h.
    """
    if not all(math.isfinite(v) for v in (mu, sigma, a, b)) or sigma < 0 or not a <= mu <= b:
        raise ValueError('window_worst_case needs finite inputs, sigma >= 0 and a <= mu <= b')
    if a == b or sigma == 0:
        return sigma if a == b else 0.0
    m, h = (a + b) / 2, (b - a) / 2
    d = abs(mu - m)
    s2 = sigma * sigma + d * d
    if s2 <= 2 * h * d:
        return _one_sided(sigma, -(h - d))
    if s2 <= 4 * h * h:
        return s2 / (4 * h)
    return math.sqrt(s2) - h


def miss_pieces(mu, groups):
    """Affine pieces of f(t) = sum_w X_w dist(t, [a_w, b_w]) for windows that all contain mu.

    groups: list of ((a, b), X) with X a number or a linear expression. Returns (slopes, intercepts) as
    lists of (coefficient, X) pairs, each piece written alpha (t - mu) + beta; the zero piece comes first.
    f is convex, so it equals the maximum of these pieces.
    """
    out = [([], [])]
    for (a, b), _ in groups:
        right = [(w, x) for w, x in groups if w[1] <= b]
        out.append(([(1.0, x) for _, x in right], [(mu - w[1], x) for w, x in right]))
        left = [(w, x) for w, x in groups if w[0] >= a]
        out.append(([(-1.0, x) for _, x in left], [(w[0] - mu, x) for w, x in left]))
    return out


def _golden(f, lo, hi, iterations=200):
    """Minimum of a convex function on [lo, hi] by golden-section search."""
    ratio = (math.sqrt(5) - 1) / 2
    x1, x2 = hi - ratio * (hi - lo), lo + ratio * (hi - lo)
    f1, f2 = f(x1), f(x2)
    for _ in range(iterations):
        if f1 <= f2:
            hi, x2, f2 = x2, x1, f1
            x1 = hi - ratio * (hi - lo)
            f1 = f(x1)
        else:
            lo, x1, f1 = x1, x2, f2
            x2 = lo + ratio * (hi - lo)
            f2 = f(x2)
    return min(f1, f2)


def visit_worst_case(mu, sigma, counts):
    """Exact worst-case expected total miss of the parcels at one visit.

    counts maps each promised window (a, b), which contains mu, to its number of parcels. The supremum of
    E sum_w n_w dist(T, [a_w, b_w]) over the mean-variance set equals the moment dual
    min z0 + z2 s.t. z0 + z1 u + z2 u^2 >= f(mu + sigma u) for all u; with one window it is n times
    `window_worst_case`. Otherwise z0 = max_p [beta_p + (z1 - sigma alpha_p)^2 / (4 z2)] and the convex
    problem in (z1, z2) is solved by nested golden-section search.
    """
    counts = {tuple(w): n for w, n in counts.items() if n}
    if not counts or sigma == 0:
        return 0.0
    if len(counts) == 1:
        (window, n), = counts.items()
        return n * window_worst_case(mu, sigma, *window)
    pieces = [(sigma * sum(c * x for c, x in slope), sum(c * x for c, x in intercept))
              for slope, intercept in miss_pieces(mu, sorted(counts.items()))]
    lo1, hi1 = min(p[0] for p in pieces), max(p[0] for p in pieces)

    def given(z2):
        return z2 + _golden(lambda z1: max(beta + (z1 - alpha) ** 2 / (4 * z2) for alpha, beta in pieces), lo1, hi1)

    upper = sum(n * scarf_deviation(mu, sigma, *w) for w, n in counts.items())
    return _golden(given, 0.0, upper + max(abs(p[1]) for p in pieces) + 1.0)


def booking_windows(parcel):
    """The parcel's windows as a sorted tuple of (a, b); a single-window parcel has one. A pair booking
    ((a, b, stop) entries) lists each distinct (a, b) once."""
    windows = getattr(parcel, 'windows', None)
    return tuple(sorted({(w[0], w[1]) for w in windows})) if windows else ((parcel.window_start, parcel.window_end),)


def paired(parcel):
    """Whether the parcel's windows are (stop, window) pairs, stored as (a, b, stop) entries: each window is
    offered at its own stop only (survey_demand booking_pairs)."""
    windows = getattr(parcel, 'windows', None)
    return bool(windows) and len(windows[0]) == 3


def promised_window(parcel, time, stop=None):
    """The first (earliest) window of the parcel that contains `time`, or None. For a pair booking only the
    windows paired with `stop`, the stop of the visit, count; `stop` is then required."""
    if paired(parcel):
        if stop is None:
            raise ValueError(f'{parcel.id}: a pair booking needs the stop of the visit')
        for a, b, s in sorted(parcel.windows):
            if s == stop and a <= time <= b:
                return (a, b)
        return None
    for a, b in booking_windows(parcel):
        if a <= time <= b:
            return (a, b)
    return None


def percentile(values, q):
    """Linear-interpolation percentile (numpy's default) of a nonempty sequence."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError('percentile of an empty sequence')
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


class MomentTable:
    """Hierarchical lookup of planning arrival moments with the count threshold of the estimator."""

    def __init__(self, data):
        if data.get('schema') not in MOMENTS_SCHEMAS:
            raise ValueError('Unknown planning moments schema')
        self.schema = data['schema']
        self.min_count = data['min_count']
        self.hour = {(r['route'], str(r['direction']), r['stop'], int(r['hour'])): r for r in data['hourly']}
        self.block = {(r['route'], str(r['direction']), r['stop'], int(r['block'])): r for r in data['block']}
        self.overall = {(r['route'], str(r['direction']), r['stop']): r for r in data['overall']}
        day = data.get('day_type', {}) if self.schema == MOMENTS_SCHEMA else {}
        self.day_hour = {(r['day_type'], r['route'], str(r['direction']), r['stop'], int(r['hour'])): r for r in day.get('hourly', [])}
        self.day_block = {(r['day_type'], r['route'], str(r['direction']), r['stop'], int(r['block'])): r for r in day.get('block', [])}
        self.day_overall = {(r['day_type'], r['route'], str(r['direction']), r['stop']): r for r in day.get('overall', [])}
        self.median_sd = data['route_direction_median_sd']
        self.global_median_sd = data['global_median_sd']
        # Day types the sources covered; a lookup for another day type falls back to the pooled cells.
        self.day_types = set(data.get('day_types', {})) if self.schema == MOMENTS_SCHEMA else set()
        self.missing_day_type_lookups = 0

    @classmethod
    def from_file(cls, path):
        return cls(json.loads(Path(path).read_text()))

    def lookup(self, route, direction, stop, hour, day=None):
        """(mean delay, sd, n, level) for a visit whose timetable arrival falls in `hour`.

        With `day` ('weekday' or 'weekend') and a v2 table, the day-type cells are tried first (hour, block,
        stop overall), then the pooled ones; a v1 table, or `day` None, uses the pooled cells only.
        """
        route, direction = str(route), str(direction)
        if day is not None and day not in DAY_TYPES:
            raise ValueError(f'day type must be one of {DAY_TYPES}')
        if day is not None and self.schema == MOMENTS_SCHEMA and day not in self.day_types:
            self.missing_day_type_lookups += 1
        elif day is not None and self.schema == MOMENTS_SCHEMA:
            for level, row in (('day_hour', self.day_hour.get((day, route, direction, stop, int(hour)))),
                               ('day_block', self.day_block.get((day, route, direction, stop, block_of(hour)))),
                               ('day_overall', self.day_overall.get((day, route, direction, stop)))):
                if row is not None and row['n'] >= self.min_count:
                    return row['mean'], row['sd'], row['n'], level
        for level, row in (('hour', self.hour.get((route, direction, stop, int(hour)))),
                           ('block', self.block.get((route, direction, stop, block_of(hour)))),
                           ('overall', self.overall.get((route, direction, stop)))):
            if row is not None and row['n'] >= self.min_count:
                return row['mean'], row['sd'], row['n'], level
        sd = self.median_sd.get(f'{route}|{direction}', self.global_median_sd)
        return 0.0, sd, 0, 'default'


def planning_arrivals(meta, table):
    """Per visit [mu, sigma, level code] for every trip of a scenario, plus level counts.

    mu = timetable arrival + mean delay, made nondecreasing along the trip and not earlier than the
    trip's network entry, so that the assignment model's monotone-forecast check holds.
    """
    visits, levels = {}, Counter()
    # Day-type cells need the service date; v1 tables ignore it, so old inputs are unchanged.
    day = day_type(meta['service_date']) if table.schema == MOMENTS_SCHEMA else None
    if day is not None and day not in table.day_types:
        warnings.warn(f'Planning moments have no {day} sources; {meta["service_date"]} uses the pooled cells', stacklevel=2)
    for bid, bus in meta['buses'].items():
        rows, previous = [], bus['depart']
        for stop in bus['stops']:
            scheduled = stop.get('arrival', stop['departure'])
            mean, sd, _, level = table.lookup(bus['line'], bus.get('direction_id', ''), stop['id'], hour_of(scheduled), day)
            mu = max(previous, scheduled + mean)
            rows.append([round(mu, 3), round(sd, 3), LEVEL_CODES[level]])
            levels[level] += 1
            previous = mu
        visits[bid] = rows
    return visits, dict(levels)


def _hourly_weight(profiles, kind, seconds):
    # Same rule as hamilton_demand.hourly_weight; kept here to avoid importing TraCI for planning.
    if not profiles or kind not in profiles:
        return 1.0
    return float(profiles[kind][str(hour_of(seconds))])


def nominal_index(meta, weights=DEFAULT_INDEX_WEIGHTS, quantile=0.95):
    """Gamma_nom[(stop, hour)] and a summary, from the timetable and the demand parameters only.

    Both terms are counted at the hour of the timetable arrival at the stop, the hour the handover cost
    kappa looks up. Scheduled bus arrivals are counted there; expected boardings are passengers_per_bus x
    the hourly passenger weight of the trip's first departure, spread uniformly over the trip's stops
    except the last (the rule of hamilton_demand.build_scenario). Each term is divided by its `quantile`
    over the stop-hours with a scheduled arrival or an expected boarding.
    """
    if len(weights) != 2 or any(not math.isfinite(w) or w < 0 for w in weights):
        raise ValueError('nominal index weights must be two finite nonnegative numbers')
    profiles = meta.get('hourly_profiles')
    try:
        per_trip = meta['demand']['passengers_per_bus']
    except (KeyError, TypeError) as exc:
        raise ValueError('The nominal index needs meta["demand"]["passengers_per_bus"]') from exc
    arrivals, boardings = Counter(), defaultdict(float)
    for bus in meta['buses'].values():
        stops = bus['stops']
        for stop in stops:
            arrivals[stop['id'], hour_of(stop.get('arrival', stop['departure']))] += 1
        if len(stops) > 1:
            expected = per_trip * _hourly_weight(profiles, 'passengers', stops[0]['departure'])
            for stop in stops[:-1]:
                boardings[stop['id'], hour_of(stop.get('arrival', stop['departure']))] += expected / (len(stops) - 1)
    cells = sorted(set(arrivals) | set(boardings))
    scale_a = percentile([arrivals[c] for c in cells], quantile) if cells else 0
    scale_b = percentile([boardings.get(c, 0.0) for c in cells], quantile) if cells else 0
    gamma = {c: (weights[0] * arrivals[c] / scale_a if scale_a > 0 else 0.0)
                + (weights[1] * boardings.get(c, 0.0) / scale_b if scale_b > 0 else 0.0) for c in cells}
    values = list(gamma.values())
    summary = dict(weights=list(weights), quantile=quantile, stop_hours=len(cells),
                   arrivals_scale=scale_a, boardings_scale=scale_b, passengers_per_bus=per_trip,
                   hourly_profiles=bool(profiles),
                   index_mean=statistics.fmean(values) if values else None,
                   index_p95=percentile(values, .95) if values else None, index_max=max(values) if values else None)
    return gamma, summary
