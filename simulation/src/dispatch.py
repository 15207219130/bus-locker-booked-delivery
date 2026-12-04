"""Online parcel admission, bounded retries and explicit outside-area recovery."""
from dataclasses import dataclass, asdict
import math
import random

from lockers import Order

CAMPUS_STOPS = {'gtfs_2185', 'gtfs_2186', 'gtfs_2189', 'gtfs_2190', 'gtfs_2661', 'gtfs_2663'}
PRESETS = {
    'timetable-first': (15, 60, 1, 0),
    'balanced': (45, 180, 1, 20),
    'parcel-first': (120, 600, 0, 60),
}


@dataclass
class ParcelSettings:
    policy: str = 'balanced'
    dynamic_orders_per_hour: float = 60
    order_ttl: float = 900
    max_retries: int = 1
    recovery: str = 'retry-courier'
    courier_seconds: float = 900
    depot_seconds: float = 30
    preparation_seconds: float = 60
    max_extra_dwell: float | None = None
    max_bus_lateness: float | None = None
    reserved_cells: int | None = None

    def validate(self):
        if self.policy not in PRESETS or self.recovery not in ('retry-courier', 'return'):
            raise ValueError('unknown parcel policy or recovery mode')
        for key, value in zip(('max_extra_dwell', 'max_bus_lateness', 'reserved_cells'), PRESETS[self.policy][:3]):
            if getattr(self, key) is None:
                setattr(self, key, value)
        for key, value in asdict(self).items():
            if key not in ('policy', 'recovery') and (not math.isfinite(value) or value < 0):
                raise ValueError(f'{key} must be finite and nonnegative')
        if any(not isinstance(getattr(self, k), int) for k in ('max_retries', 'reserved_cells')):
            raise ValueError('retry and reserved-cell counts must be integers')
        if min(self.order_ttl, self.courier_seconds, self.depot_seconds) <= 0:
            raise ValueError('TTL, courier time and depot handling time must be positive')
        return self

    @property
    def wait_cap(self):
        return PRESETS[self.policy][3]


def make_orders(meta, settings):
    scheduled_count=meta.get('scheduled_parcels_per_trip',2)
    no_show_probability=meta.get('scheduled_no_show_probability')
    if not isinstance(scheduled_count,int) or isinstance(scheduled_count,bool) or scheduled_count<0:
        raise ValueError('scheduled_parcels_per_trip must be a nonnegative integer')
    if no_show_probability is not None and not 0<=no_show_probability<=1:
        raise ValueError('scheduled_no_show_probability must lie in [0,1]')
    rng = random.Random(meta['seed'] + 303)
    orders, pairs = [], set()
    for index, (bid, bus) in enumerate(meta['buses'].items()):
        stops = [s for s in bus['stops'] if s['id'] in meta.get('handover_stops', CAMPUS_STOPS)]
        if len(stops) < 2:
            continue
        for i in range(scheduled_count):
            absent=(index % 7 == 0 and i == 0) if no_show_probability is None else (
                random.Random(f'{meta["seed"]}:{bid}:{i}:attendance').random()<no_show_probability)
            orders.append(Order(f'S_{bid}_{i}', bid, 'scheduled', 'depot', stops[-1]['id'],
                                deadline=stops[-1]['departure'] + 120,
                                no_show=absent, assignment_count=1))
        pairs.update((a['id'], b['id']) for j, a in enumerate(stops) for b in stops[j + 1:] if a['id'] != b['id'])
    pairs = sorted(pairs)
    if settings.dynamic_orders_per_hour and pairs:
        time = meta.get('begin', 28800)
        while True:
            time += rng.expovariate(settings.dynamic_orders_per_hour / 3600)
            if time >= meta.get('end', 32400):
                break
            origin, destination = rng.choice(pairs)
            orders.append(Order(f'D_{len(orders)}', '', 'instant', origin, destination,
                                release=time, deadline=time + settings.order_ttl, status='unreleased'))
    return orders


class ParcelDispatcher:
    def __init__(self, lockers, meta, settings, assigned=None, cancelled=None):
        self.lockers, self.meta, self.settings = lockers, meta, settings.validate()
        self.assigned = assigned or (lambda order, now: None)
        self.cancelled = cancelled or (lambda order, now: None)
        self.closed, self.entered, self.exited = set(), set(), set()
        self.delay, self.busy_until, self.decisions = {}, {}, []
        for order in lockers.orders:
            if order.bus and not order.assignment_count:
                order.assignment_count = 1

    def record(self, order, now, action, reason, previous_bus=''):
        self.decisions.append(dict(time=now, order=order.id, bus=order.bus, previous_bus=previous_bus,
                                   action=action, reason=reason, retry=order.retry_count,
                                   policy=self.settings.policy))

    def on_board(self, order):
        return order.id in self.lockers.cell_ids(order.bus)

    def estimate(self, bid, stop):
        bus = self.meta['buses'][bid]
        delay = self.delay.get(bid, bus['upstream_delay'])
        return stop['departure'] + max(0, delay)

    def candidates(self, order, now):
        loaded = self.on_board(order)
        carrier = self.lockers.carriers.get(order.bus, order.bus)
        found = []
        for bid, bus in self.meta['buses'].items():
            if bid in self.exited:
                continue
            if loaded and self.lockers.carriers.get(bid, bid) != carrier:
                continue
            stops = bus['stops']
            destination = next((s for s in stops if s['id'] == order.destination), None)
            if destination is None or (bid, order.destination) in self.closed:
                continue
            if loaded:
                origin, pickup = destination, self.estimate(bid, destination)
            elif order.origin == 'depot':
                if bid in self.entered:
                    continue
                origin, pickup = stops[0], bus['depart'] + bus['upstream_delay']
            else:
                origin = next((s for s in stops if s['id'] == order.origin), None)
                if origin is None or stops.index(origin) >= stops.index(destination) or (bid, order.origin) in self.closed:
                    continue
                pickup = self.estimate(bid, origin)
            delivery = self.estimate(bid, destination) + self.lockers.collect_seconds
            if pickup < now + self.settings.preparation_seconds or delivery > order.deadline:
                continue
            if pickup - origin['departure'] > self.settings.max_bus_lateness:
                continue
            if not loaded:
                reserved = {o.id for o in self.lockers.orders if o.bus == bid and o.id != order.id
                            and o.status in ('waiting', 'loading', 'onboard', 'collecting', 'missed_pickup', 'return_pending')}
                reserved |= self.lockers.cell_ids(bid)
                limit = self.lockers.capacity - (self.settings.reserved_cells if order.service == 'instant' else 0)
                if len(reserved) >= limit:
                    continue
            found.append((delivery, pickup, bid))
        return sorted(found)

    def assign(self, order, now, retry=False):
        candidates = self.candidates(order, now)
        if not candidates:
            return False
        previous, loaded = order.bus, self.on_board(order)
        self.cancelled(order, now)
        order.bus = candidates[0][2]
        order.status = 'onboard' if loaded else 'waiting'
        order.assignment_count += 1
        if retry:
            order.retry_count += 1
            order.no_show = False
        self.record(order, now, 'reassigned' if retry else 'accepted', 'feasible_trip', previous)
        self.assigned(order, now)
        return True

    def courier(self, order, now):
        if self.meta.get('no_courier_service'):
            order.status='held_at_centre';order.courier_at=None
            self.record(order,now,'unserved','bus_only_outside_option_no_delivery')
            return
        if self.settings.recovery == 'return':
            order.status = 'returned' if order.returned_at is not None else 'unserved'
            self.record(order, now, 'closed', order.status)
            return
        order.status = 'courier_pending'
        order.courier_at = now + self.settings.courier_seconds
        self.record(order, now, 'courier_dispatched', 'outside_area_timed_service')

    def fallback(self, order, now, reason):
        self.cancelled(order, now)
        self.record(order, now, 'bus_service_failed', reason)
        if self.on_board(order):
            order.status = 'return_pending'
            if order.bus in self.exited:
                self.on_exit(order.bus, now)
        else:
            self.courier(order, now)

    def fail(self, order, now, reason):
        if self.settings.recovery == 'retry-courier' and order.retry_count < self.settings.max_retries:
            if self.assign(order, now, retry=True):
                return
        self.fallback(order, now, reason)

    def on_exit(self, bid, now):
        self.exited.add(bid)
        carrier = self.lockers.carriers.get(bid, bid)
        for order in self.lockers.orders:
            if order.status == 'return_pending' and order.id in self.lockers.cell_ids(bid):
                finish = max(now, self.busy_until.get(carrier, now)) + self.settings.depot_seconds
                self.busy_until[carrier] = finish
                order.status = 'returning'
                self.lockers.schedule(finish, order, 'returned', 'outside_area_depot')
                self.record(order, now, 'return_started', 'outside_area_depot')

    def tick(self, now):
        self.lockers.advance(now)
        for order in sorted(self.lockers.orders, key=lambda o: (o.release, o.id)):
            if order.status == 'unreleased' and now >= order.release:
                self.record(order, now, 'released', 'dynamic_request')
                order.status = 'unassigned'
                if not self.assign(order, now):
                    self.fallback(order, now, 'no_feasible_trip_or_capacity')
            elif order.status == 'waiting' and now > order.deadline:
                self.fallback(order, now, 'deadline_expired')
            elif order.status == 'returned' and self.settings.recovery == 'retry-courier' and order.courier_at is None:
                self.courier(order, order.returned_at)
            elif order.status == 'courier_pending' and not self.meta.get('physical_couriers') and now >= order.courier_at:
                order.status = 'delivered_courier'
                order.delivered_at = order.courier_at
                order.lateness = max(0, order.delivered_at - order.deadline)
                self.record(order, order.courier_at, 'courier_delivered', 'outside_area_timed_service')

    def pending(self):
        return any(o.status in ('unreleased', 'returning', 'courier_pending') for o in self.lockers.orders)
