"""Bus duty continuity and physical handover queues, independent of TraCI."""
from collections import defaultdict
from dataclasses import dataclass, asdict
import math


# Blocked bay (platform note in docs/promise-experiment.md): a bus that has waited this long alongside its
# next stop, in another lane of the stop's edge, cannot enter the bay (another bus holds it and waits for this
# one in turn). It drives on without serving the stop. The threshold lies above every such wait that resolved
# by itself in the 158 audited runs of the promise experiment (longest 320 s) and below the waits of the blocked
# buses (595 s or more) and SUMO's 600 s teleport, so runs without a block are unchanged.
BAY_BLOCK_SECONDS = 420
BAY_APPROACH_METRES = 15


def blocked_bay(stop_lane, stop_start, road_id, lane_index, position, waited):
    """True when a bus waiting `waited` s at `position` of lane `lane_index` on `road_id` is blocked out of
    its next stop, which lies on `stop_lane` (SUMO lane id) from `stop_start` m: same edge, another lane,
    alongside or past the bay start, and waiting for BAY_BLOCK_SECONDS."""
    stop_edge, index = stop_lane.rsplit('_', 1)
    return (waited >= BAY_BLOCK_SECONDS and road_id == stop_edge and lane_index != int(index)
            and position >= stop_start - BAY_APPROACH_METRES)


STRING_SETTINGS = ('access', 'customer_checkin_mode', 'stop_policy', 'customer_wait_policy',
                   'notification_forecaster', 'notification_model', 'notification_rule')


@dataclass
class OperationSettings:
    access: str = 'shared'
    initial_passengers: int = 12
    passenger_capacity: int = 60
    displaced_capacity: int = 4
    upstream_delay_max: float = 120
    recovery_seconds: float = 30
    minimum_terminal_turnaround_seconds: float = 30
    empty_stop_dwell_seconds: float = 10
    stop_policy: str = 'mandatory'
    customer_checkin_mode: str = 'legacy'
    customer_grace: float = 20
    customer_early: float = 90
    customer_late: float = 45
    recipient_arrival_buffer_seconds: float = 0
    customer_min_arrival_lead_seconds: float = 0
    customer_wait_policy: str = 'arrival_only'
    stop_customer_wait_seconds: float = 0
    trip_customer_wait_budget_seconds: float = 0
    alighting_seconds: float = 2
    # Recipient notification: 'plan' tells the recipient once, when the parcel is assigned, to be at
    # the stop recipient_arrival_buffer_seconds before the timetable; TT, TD and LF issue a live
    # notification from that forecaster once the forecast arrival is within notification_horizon_seconds
    # and refresh it while the recipient has not left and the forecast moved by more than the tolerance.
    notification_forecaster: str = 'plan'
    notification_lead_seconds: float = 0
    notification_horizon_seconds: float = 900
    notification_tolerance_seconds: float = 60
    notification_interval_seconds: float = 10
    notification_model: str = ''
    notification_rule: str = ''

    def validate(self):
        if self.access not in ('shared', 'separate'):
            raise ValueError('access must be shared or separate')
        if self.customer_checkin_mode not in ('legacy','automatic','manual'):
            raise ValueError('customer_checkin_mode must be legacy, automatic or manual')
        if self.stop_policy not in ('mandatory','on_demand'):
            raise ValueError('stop_policy must be mandatory or on_demand')
        if self.customer_wait_policy not in ('arrival_only','bounded'):
            raise ValueError('customer_wait_policy must be arrival_only or bounded')
        if self.customer_wait_policy == 'bounded' and self.customer_checkin_mode == 'legacy':
            raise ValueError('Bounded waiting requires physical automatic or manual check-in')
        if self.customer_min_arrival_lead_seconds and self.recipient_arrival_buffer_seconds:
            raise ValueError('Choose a minimum arrival lead or the historical recipient buffer, not both')
        for key, value in asdict(self).items():
            if key in STRING_SETTINGS: continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f'{key} must be finite and nonnegative')
        if self.notification_forecaster not in ('plan', 'TT', 'TD', 'LF'):
            raise ValueError('notification_forecaster must be plan, TT, TD or LF')
        if self.notification_forecaster != 'plan':
            if self.notification_horizon_seconds <= 0 or self.notification_interval_seconds < 1:
                raise ValueError('Live notification needs a positive horizon and an interval of at least one second')
            if not float(self.notification_interval_seconds).is_integer():
                raise ValueError('notification_interval_seconds must be a whole number of seconds')
            if self.recipient_arrival_buffer_seconds or self.customer_min_arrival_lead_seconds:
                raise ValueError('Live notification replaces the recipient buffer and minimum lead; set both to zero')
        if (self.notification_forecaster == 'LF') != bool(self.notification_model):
            raise ValueError('notification_model is required for LF and must be empty otherwise')
        for key in ('stop_customer_wait_seconds','trip_customer_wait_budget_seconds'):
            if isinstance(getattr(self,key),bool) or not float(getattr(self,key)).is_integer():
                raise ValueError(f'{key} must be a whole number of seconds')
        for key in ('initial_passengers', 'passenger_capacity', 'displaced_capacity'):
            if not isinstance(getattr(self, key), int):
                raise ValueError(f'{key} must be an integer')
        if not 1 <= self.empty_stop_dwell_seconds <= 10:
            raise ValueError('empty_stop_dwell_seconds must be between 1 and 10')
        if self.passenger_capacity - self.displaced_capacity < 1:
            raise ValueError('lockers must leave at least one passenger space')
        if self.initial_passengers > self.passenger_capacity - self.displaced_capacity:
            raise ValueError('initial passenger count exceeds locker-bus passenger capacity')
        return self


class DutySchedule:
    def __init__(self, buses, recovery=30, terminal_layovers=None, minimum_turnaround=30):
        self.buses, self.recovery = buses, recovery
        if not math.isfinite(minimum_turnaround) or minimum_turnaround<0:
            raise ValueError('Minimum turnaround must be finite and nonnegative')
        self.minimum_turnaround=minimum_turnaround
        self.terminal_layovers=dict(terminal_layovers or {})
        self.predecessor = {}
        blocks = defaultdict(list)
        for bid, bus in buses.items():
            blocks[bus['block_id']].append(bid)
        for trips in blocks.values():
            trips.sort(key=lambda bid: buses[bid]['depart'])
            self.predecessor.update(zip(trips[1:], trips[:-1]))
        if any(self.predecessor.get(k)!=v for k,v in self.terminal_layovers.items()):
            raise ValueError('Terminal layover must refer to the immediate selected predecessor')

    def release_time(self, bid, exits, last_departures):
        bus = self.buses[bid]
        scheduled = bus['depart'] + bus['upstream_delay']
        previous = self.predecessor.get(bid)
        if previous is None:
            return scheduled
        if previous not in exits:
            return None
        if bid in self.terminal_layovers:
            # A verified same-terminal layover is slack, not additional travel.
            return max(scheduled, exits[previous]+self.minimum_turnaround)
        nominal_gap = max(0, bus['depart'] - self.buses[previous]['stops'][-1]['departure']
                          - self.recovery)
        return max(scheduled, exits[previous], last_departures[previous] + nominal_gap)


@dataclass
class TripWaitBudget:
    """One ledger per bus trip, shared by all its stop visits."""
    limit: float
    used: float = 0

    def __post_init__(self):
        if not math.isfinite(self.limit) or self.limit < 0:
            raise ValueError('Trip waiting budget must be finite and nonnegative')

    @property
    def remaining(self):
        return max(0, self.limit - self.used)


def waiting_issues(rows, meta, recorded_total):
    """Audit exported stop ledgers independently of the live controller."""
    settings=OperationSettings(**meta['operations']).validate()
    if settings.customer_wait_policy!='bounded':return []
    issues=[];totals=defaultdict(float)
    for row in rows:
        value=float(row.get('customer_wait_seconds') or 0)
        if not math.isfinite(value) or value<0 or value>settings.stop_customer_wait_seconds+1e-6:
            issues.append('Invalid or exceeded stop customer-wait budget')
        totals[row['bus']]+=value
    if any(v>settings.trip_customer_wait_budget_seconds+1e-6 for v in totals.values()):
        issues.append('Exceeded cumulative trip customer-wait budget')
    if not math.isfinite(recorded_total) or abs(sum(totals.values())-recorded_total)>1e-6:
        issues.append('Stop waiting ledger disagrees with total customer waiting')
    return issues


class Handover:
    def __init__(self, lockers, bus, stop, arrival, access, grace, policy=None, scheduled_departure=None,
                 visit_index=None, max_handovers=None, ready_at_arrival=None,
                 wait_budget=None, stop_wait_limit=0):
        self.lockers, self.bus, self.stop = lockers, bus, stop
        self.access, self.cutoff = access, arrival + grace
        self.finish = arrival
        self.handling = 0
        self.started = []
        self.decisions = []
        self.policy = policy
        self.ready_at_arrival = None if ready_at_arrival is None else frozenset(ready_at_arrival)
        self.wait_budget, self.stop_wait_limit = wait_budget, stop_wait_limit
        self.wait_seconds = 0
        self.wait_until = self.wait_accounted_at = arrival
        self.service_pending_until = arrival
        self.visit_index, self.max_handovers = visit_index, max_handovers
        self.scheduled_departure = arrival if scheduled_departure is None else scheduled_departure
        self.deadline = max(arrival + 10, self.scheduled_departure) + policy.max_extra_dwell if policy else float('inf')
        reference_time = max(arrival, self.scheduled_departure) if max_handovers is not None else arrival
        self.cutoff = reference_time + grace
        if policy:
            self.cutoff = min(self.cutoff, reference_time + policy.wait_cap, self.deadline)
        self.tasks = []
        for order in lockers.orders:
            if order.bus != bus:
                continue
            if order.origin == stop and order.status == 'waiting' and self.matches_visit(order.origin_visit):
                self.tasks.append((order, 'sender'))
            if order.destination == stop and order.status == 'onboard' and self.matches_visit(order.destination_visit):
                self.tasks.append((order, 'recipient'))

    def matches_visit(self, target):
        return target is None or target == self.visit_index

    def account_wait(self, now):
        if self.wait_budget is not None:
            elapsed = max(0, min(now, self.wait_until) - self.wait_accounted_at)
            self.wait_seconds += elapsed
            self.wait_budget.used += elapsed
            self.wait_accounted_at = now
            self.wait_until = now

    def extend_wait(self, now, free_departure_at):
        if self.wait_budget is not None and self.tasks and now + 1 >= free_departure_at:
            start = max(now,free_departure_at)
            self.wait_accounted_at = start
            # Arm the next native step before SUMO releases the stop. The
            # final extension is truncated to the actual remaining budget.
            self.wait_until = min(now+2, start+min(self.wait_budget.remaining,
                                                  self.stop_wait_limit-self.wait_seconds))

    def step(self, now, present, passenger_busy_until, free_departure_at=None):
        self.account_wait(now)
        free_departure_at = passenger_busy_until if free_departure_at is None else free_departure_at
        self.lockers.advance(now)
        if now < self.finish:
            return
        seen = {(o.id, role) for o, role in self.tasks} | {(s['order'], s['role']) for s in self.started}
        for order in self.lockers.orders:
            if order.bus != self.bus:
                continue
            role = 'sender' if order.origin == self.stop and order.status == 'waiting' and self.matches_visit(order.origin_visit) else (
                'recipient' if order.destination == self.stop and order.status == 'onboard' and self.matches_visit(order.destination_visit) else None)
            if role and (order.id, role) not in seen:
                self.tasks.append((order, role))
        waiting = []
        for order, role in self.tasks:
            if order.status != ('waiting' if role == 'sender' else 'onboard'):
                continue
            key = (order.id, role)
            duration = self.lockers.load_seconds if role == 'sender' else self.lockers.collect_seconds
            reason = None
            if self.wait_budget is None and self.ready_at_arrival is not None and key not in self.ready_at_arrival:
                reason = 'not_checked_in_at_bus_arrival'
            elif self.wait_budget is None and self.ready_at_arrival is not None and key not in present:
                reason = 'customer_left_stop'
            elif self.max_handovers is not None and len(self.started)>=self.max_handovers:
                reason = 'handover_budget'
            elif self.policy and now + duration - self.scheduled_departure > self.policy.max_bus_lateness:
                reason = 'bus_lateness'
            elif now + duration > self.deadline:
                reason = 'dwell_budget'
            elif self.wait_budget is not None and key not in present and now >= free_departure_at:
                if self.wait_budget.remaining <= 1e-9:
                    reason = 'trip_wait_budget'
                elif self.wait_seconds >= self.stop_wait_limit - 1e-9:
                    reason = 'stop_wait_budget'
            elif self.wait_budget is None and ((self.max_handovers is None and order.no_show) or (now > self.cutoff and present.get(key, float('inf')) > self.cutoff)):
                reason = 'customer_absent'
            if reason:
                order.status = 'missed_pickup' if role == 'recipient' else 'missed_loading'
                self.lockers.record(now, order, order.status, self.stop,reason=reason)
                self.decisions.append(dict(time=now, order=order.id, bus=self.bus, stop=self.stop, reason=reason))
            else:
                waiting.append((order, role))
        self.tasks = waiting
        if self.access == 'shared' and now < passenger_busy_until:
            if self.wait_budget is not None:
                if any((o.id,role) in present for o,role in self.tasks):
                    self.service_pending_until=passenger_busy_until+1
                else:
                    self.extend_wait(now,free_departure_at)
            return
        eligible = [(o, r) for o, r in self.tasks if (o.id, r) in present
                    and (self.wait_budget is not None or present[(o.id, r)] <= self.cutoff)]
        if not eligible:
            self.extend_wait(now,free_departure_at)
            return
        if self.max_handovers is not None and self.lockers.occupancy(self.bus) >= self.lockers.capacity:
            collections = [(o,r) for o,r in eligible if r == 'recipient']
            if collections:
                eligible = collections
            elif any(role == 'recipient' for _,role in self.tasks):
                self.extend_wait(now,free_departure_at)
                return  # Wait within the bounded customer/dwell window for a cell to free.
        order, role = min(eligible, key=lambda item: (present[(item[0].id, item[1])],
                                                     item[1] != 'recipient', item[0].id))
        self.tasks.remove((order, role))
        if role == 'sender' and self.lockers.occupancy(self.bus) >= self.lockers.capacity:
            order.status = 'rejected_capacity'
            self.lockers.record(now, order, order.status, self.stop)
            self.decisions.append(dict(time=now, order=order.id, bus=self.bus, stop=self.stop, reason='locker_capacity'))
            return
        duration = self.lockers.load_seconds if role == 'sender' else self.lockers.collect_seconds
        self.finish = now + duration
        self.handling += duration
        order.status = 'loading' if role == 'sender' else 'collecting'
        self.lockers.record(now, order, 'handover_started', self.stop)
        self.lockers.schedule(self.finish, order, 'loaded' if role == 'sender' else 'delivered', self.stop)
        self.started.append(dict(order=order.id, role=role, start=now, end=self.finish,
                                 queue_seconds=now - present[(order.id, role)]))

    def pending(self, now):
        return bool(self.tasks) or now < self.finish
