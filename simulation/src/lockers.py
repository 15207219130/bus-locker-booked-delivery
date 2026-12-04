"""Parcel events synchronized to SUMO time; each order uses one locker cell."""
from dataclasses import dataclass
import heapq
import math


@dataclass
class Order:
    id: str
    bus: str
    service: str
    origin: str
    destination: str
    release: float = 0
    deadline: float = 900
    ready: float = 0
    no_show: bool = False
    status: str = 'waiting'
    loaded_at: float | None = None
    delivered_at: float | None = None
    lateness: float = 0
    retry_count: int = 0
    assignment_count: int = 0
    returned_at: float | None = None
    courier_at: float | None = None
    origin_visit: int | None = None
    destination_visit: int | None = None


class LockerSystem:
    def __init__(self, orders, capacity=4, load_seconds=8, collect_seconds=12, carriers=None):
        if not isinstance(capacity, int) or capacity < 1:
            raise ValueError('capacity must be a positive integer')
        if any(not math.isfinite(s) or s <= 0 for s in (load_seconds, collect_seconds)):
            raise ValueError('handling durations must be positive and finite')
        self.orders = list(orders)
        if len({o.id for o in self.orders}) != len(self.orders):
            raise ValueError('order IDs must be unique')
        self.capacity = capacity
        self.load_seconds = load_seconds
        self.collect_seconds = collect_seconds
        self.events = []
        self.pending = []
        self.cells = {}
        self.sequence = 0
        self.carriers = carriers or {}

    def cell_ids(self, bus):
        return self.cells.setdefault(self.carriers.get(bus, bus), set())

    def occupancy(self, bus):
        return len(self.cell_ids(bus))

    def preload(self, bus, now):
        """Scheduled parcels loaded outside the modeled area enter on the bus."""
        self.advance(now)
        for order in self.orders:
            if order.bus == bus and order.service == 'scheduled' and order.status == 'waiting':
                if self.occupancy(bus) >= self.capacity:
                    order.status = 'rejected_capacity'
                    self.record(now, order, order.status, 'network_entry')
                else:
                    self.cell_ids(bus).add(order.id)
                    order.status = 'onboard'
                    order.loaded_at = now
                    self.record(now, order, 'loaded', 'network_entry')

    def record(self, now, order, event, stop, bus=None, reason=None):
        current_bus = bus or order.bus
        self.events.append(dict(time=now, bus=current_bus, order=order.id,
                                service=order.service, event=event, stop=stop,
                                occupied=self.occupancy(current_bus)))
        if reason is not None:self.events[-1]['reason']=reason

    def schedule(self, now, order, action, stop):
        self.sequence += 1
        heapq.heappush(self.pending, (now, self.sequence, order, action, stop))

    def advance(self, now):
        while self.pending and self.pending[0][0] <= now:
            time, _, order, action, stop = heapq.heappop(self.pending)
            cells = self.cell_ids(order.bus)
            if action == 'loaded':
                if len(cells) >= self.capacity:
                    raise RuntimeError('locker capacity exceeded')
                cells.add(order.id)
                order.loaded_at = time
                order.status = 'onboard'
            else:
                cells.remove(order.id)
                order.status = action
                if action == 'delivered':
                    order.delivered_at = time
                    order.lateness = max(0, time - order.deadline)
                elif action == 'returned':
                    order.returned_at = time
            self.record(time, order, action, stop)

    def visit(self, bus, stop, now):
        self.advance(now)
        if any(item[2].bus == bus for item in self.pending):
            raise RuntimeError('bus arrived before its previous handover finished')
        finish = now
        projected = self.occupancy(bus)
        for order in self.orders:
            if order.bus != bus or order.id not in self.cell_ids(bus):
                continue
            if stop == 'depot_return':
                finish += self.collect_seconds
                self.schedule(finish, order, 'returned', stop)
                projected -= 1
            elif order.destination == stop and order.status == 'onboard':
                if order.no_show or order.ready > now:
                    order.status = 'missed_pickup'
                    self.record(now, order, 'missed_pickup', stop)
                else:
                    finish += self.collect_seconds
                    self.schedule(finish, order, 'delivered', stop)
                    projected -= 1
        for order in self.orders:
            if order.bus != bus or order.origin != stop or order.status != 'waiting':
                continue
            if order.release > now:
                order.status = 'missed_loading'
                self.record(now, order, order.status, stop)
            elif projected >= self.capacity:
                order.status = 'rejected_capacity'
                self.record(now, order, order.status, stop)
            else:
                finish += self.load_seconds
                order.status = 'loading'
                self.schedule(finish, order, 'loaded', stop)
                projected += 1
        return finish - now
