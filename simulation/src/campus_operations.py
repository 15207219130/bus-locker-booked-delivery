"""TraCI adapter for physical customers, passenger access and bus block state."""
import random
import math

import traci

from operations import DutySchedule, Handover, OperationSettings, TripWaitBudget, blocked_bay
from dispatch import ParcelSettings, ParcelDispatcher


class CampusOperations:
    def __init__(self, meta, lockers, mode):
        self.meta, self.lockers, self.mode = meta, lockers, mode
        self.settings = OperationSettings(**meta['operations']).validate()
        self.wait_budgets = {bid: TripWaitBudget(self.settings.trip_customer_wait_budget_seconds)
                             for bid in meta['buses']}
        self.duty = DutySchedule(meta['buses'], self.settings.recovery_seconds,
            terminal_layovers=meta.get('terminal_layovers'),
            minimum_turnaround=self.settings.minimum_terminal_turnaround_seconds)
        self.pending = set(meta['buses'])
        self.exits, self.last_departures, self.entry_records = {}, {}, []
        self.active, self.visits, self.onboard = {}, [], {}
        self.completed_visits, self.stop_on_demand = {}, {}
        self.bypasses = []
        self.missed_passengers_pending = set()
        self.present, self.customers, self.customer_by_key = {}, {}, {}
        self.checkin_events = []
        self.pending_checkins = [dict(e) for e in meta.get('customer_checkins',[])]
        for event in self.pending_checkins:
            if (not isinstance(event.get('person'),str) or not isinstance(event.get('time'),(int,float))
                    or not math.isfinite(event['time']) or event['time']<0):
                raise ValueError('Customer check-in events require a person ID and finite nonnegative time')
        self.pending_checkins.sort(key=lambda e:e['time'])
        self.services, self.passenger_outcomes = [], []
        self.policy_decisions = []
        self.passenger_done = set()
        self.parcel_settings = ParcelSettings(**meta.get('parcel_settings', {})).validate()
        self.optimized = mode == 'locker' and bool(meta.get('optimization'))
        self._observation_cache = None
        # Live recipient notification (Section 4.3): forecasts come from the running simulation.
        self.live = mode == 'locker' and self.settings.notification_forecaster != 'plan'
        self.forecaster, self.notifications, self.next_notification_check = None, [], 0
        if self.optimized:
            if meta['optimization'].get('dispatch_policy')=='shared_fcfs':
                from optimization.fcfs_controller import SharedCapacityDispatcher as OptimizingDispatcher
            else:
                from optimization.controller import OptimizingDispatcher
            self.dispatcher = OptimizingDispatcher(lockers, meta, self.parcel_settings,
                self.register_customers, self.cancel_customers, observation=self.optimization_observation)
        else:
            self.dispatcher = ParcelDispatcher(lockers, meta, self.parcel_settings,
                                               self.register_customers, self.cancel_customers)
        if self.live:
            from notification import LiveForecaster
            from hamilton_gtfs import ROOT
            self.forecaster = LiveForecaster(meta, self, self.settings.notification_forecaster,
                                             self.settings.notification_model or None, root=ROOT)
        for order in lockers.orders:
            if order.bus and order.status != 'unreleased':
                self.register_customers(order, meta.get('begin', 28800) - 300)

    def optimization_observation(self):
        """SUMO proxies for camera queues; reference counts/weights are illustrative."""
        time = traci.simulation.getTime()
        if self._observation_cache and self._observation_cache[0] == time:
            return self._observation_cache[1]
        edges = {g['edge'] for g in self.meta['stop_geometry'].values()}
        queued = {}
        for edge in edges:
            ids = traci.edge.getLastStepVehicleIDs(edge)
            buses = sum(v in self.meta['buses'] and traci.vehicle.getSpeed(v) < .1 for v in ids)
            cars = max(0, traci.edge.getLastStepHaltingNumber(edge) - buses)
            queued[edge] = .4 * buses / 2 + .4 * cars / 10
        congestion = {sid:queued[g['edge']] + .2 * traci.busstop.getPersonCount(sid) / 20
                      for sid,g in self.meta['stop_geometry'].items()}
        result = dict(congestion=congestion)
        self._observation_cache = (time, result)
        return result

    def register_customers(self, order, now):
        bus = self.meta['buses'][order.bus]
        roles = [('recipient', order.destination)]
        if order.service == 'instant' and order.loaded_at is None:
            roles.insert(0, ('sender', order.origin))
        for role, sid in roles:
            rng = random.Random(f"{self.meta['seed']}:{order.id}:{order.assignment_count}:{role}")
            geometry = self.meta['stop_geometry'][sid]
            visit_index = order.origin_visit if role == 'sender' else order.destination_visit
            stop = (bus['stops'][visit_index-1] if visit_index is not None else
                    next(s for s in bus['stops'] if s['id'] == sid))
            minimum_lead = self.settings.customer_min_arrival_lead_seconds
            target = stop.get('arrival',stop['departure']) if minimum_lead else stop['departure']
            if self.optimized:
                target += max(0, self.dispatcher.delay.get(order.bus, 0))
            distance = min(geometry['start'], rng.uniform(30, 100))
            offset = rng.uniform(-self.settings.customer_early, self.settings.customer_late)
            live = self.live and role == 'recipient'
            if role == 'recipient' and not live:
                offset -= self.settings.recipient_arrival_buffer_seconds
            if minimum_lead:
                # Use the same random draw, with a one-sided early offset.
                offset = -minimum_lead - max(0,-offset)
            walking_seconds = (distance + geometry['end'] - geometry['start']) / 1.3
            target_arrival = target + offset
            depart = max(now, target_arrival - walking_seconds)
            if live:
                # Told later, from the live forecast; the same behavioural offset applies to the told time.
                target = target_arrival = depart = None
            key = (order.id, role)
            previous = self.customer_by_key.get(key, '')
            self.present.pop(key, None)
            pid = f'customer_{role}_{order.id}_{order.assignment_count}'
            record = dict(person=pid, order=order.id, bus=order.bus, role=role, stop=sid,
                          depart=None if live else round(depart), start_pos=max(0, geometry['start'] - distance),
                          arrived=None, released=None, finished=None,
                          no_show=bool(order.no_show and role == 'recipient'), inserted=False, close=False,
                          cancelled=False, previous_person=previous)
            record.update(checked_in_at=None,checkin_source='')
            record.update(notified_at=None if live else now,predicted_bus_arrival=target,
                          target_arrival=target_arrival,minimum_arrival_lead_seconds=minimum_lead,
                          arrival_target_feasible=None if live else now+walking_seconds<=target_arrival,
                          notifications=0 if live else 1,walking_seconds=walking_seconds,arrival_offset=offset,
                          registered_at=now)
            record['visit_index'] = visit_index
            self.customers[pid] = record
            self.customer_by_key[key] = pid

    def cancel_customers(self, order, now):
        for pid, c in self.customers.items():
            if c['order'] == order.id and not c['no_show']:
                self.close_customer(pid, now)

    def _at_customer_stop(self,pid,c,stage):
        geometry=self.meta['stop_geometry'][c['stop']]
        return (stage.type==traci.constants.STAGE_WAITING
            and getattr(stage,'destStop','') in ('',c['stop'])
            and traci.person.getRoadID(pid)==geometry['edge']
            and geometry['start']-1<=traci.person.getLanePosition(pid)<=geometry['end']+1)

    def _checkin_deadline_passed(self,c):
        def target(visit):
            return (visit['visit_index']==c['visit_index'] if c.get('visit_index') is not None
                    else visit['stop']==c['stop'])
        if c['bus'] in self.exits or any(v['bus']==c['bus'] and target(v) for v in self.visits):
            return True
        visit=self.active.get(c['bus'])
        if visit and target(visit) and self.settings.customer_wait_policy == 'bounded':
            # Native departure precedes this tick's check-in processing. Do
            # not accept a click against a stale active-visit record.
            if c['bus'] not in traci.vehicle.getIDList() or not traci.vehicle.isAtBusStop(c['bus']):
                return True
            remaining=traci.vehicle.getStops(c['bus'])
            if (not remaining or remaining[0].stoppingPlaceID!=c['stop']
                    or (c.get('visit_index') is not None and
                        len(self.meta['buses'][c['bus']]['stops'])-len(remaining)+1!=c['visit_index'])):
                return True
            return not any(o.id == c['order'] and role == c['role']
                           for o,role in visit['handler'].tasks)
        if visit and target(visit) and visit['handler'].ready_at_arrival is not None:
            return (c['order'],c['role']) not in visit['handler'].ready_at_arrival
        return False

    def check_in_customer(self, pid, now, source='manual'):
        """Handle an app event on the simulation thread using its current clock.

        A click is accepted only for the current assignment's live waiting
        stage at the assigned stop. Client-reported location is not trusted.
        """
        c=self.customers.get(pid);reason='accepted'
        if c is None:
            reason='unknown_customer'
        elif (c['cancelled'] or c['close'] or c['released'] is not None
                or self.customer_by_key.get((c['order'],c['role']))!=pid):
            reason='inactive_assignment'
        elif self._checkin_deadline_passed(c):
            reason='checkin_deadline_passed'
        elif c['arrived'] is None or now<c['arrived'] or pid not in traci.person.getIDList():
            reason='not_physically_present'
        else:
            stage=traci.person.getStage(pid)
            if stage.type!=traci.constants.STAGE_WAITING:reason='not_waiting'
            elif not self._at_customer_stop(pid,c,stage):reason='wrong_stop'
        accepted=reason=='accepted'
        if accepted and c.get('checked_in_at') is None:
            c['checked_in_at']=now;c['checkin_source']=source
        self.checkin_events.append(dict(time=now,person=pid,order=c['order'] if c else '',
            role=c['role'] if c else '',stop=c['stop'] if c else '',accepted=accepted,reason=reason,source=source))
        return accepted

    def ready_customers_at(self, now):
        return {(c['order'],c['role']) for pid,c in self.customers.items()
            if c.get('checked_in_at') is not None and c['checked_in_at']<=now
            and not c['cancelled'] and not c['close'] and c['released'] is None
            and self.customer_by_key.get((c['order'],c['role']))==pid
            and self.present.get((c['order'],c['role']),float('inf'))<=now}

    def notify(self, now):
        """Issue or refresh live notifications for recipients who have not left home yet."""
        settings = self.settings
        pending = []
        for pid, c in self.customers.items():
            if (c['role'] != 'recipient' or c['inserted'] or c['no_show'] or c['cancelled'] or c['close']
                    or self.customer_by_key.get((c['order'], c['role'])) != pid or c['bus'] not in self.meta['buses']):
                continue
            stops = self.meta['buses'][c['bus']]['stops']
            index = c['visit_index'] - 1 if c.get('visit_index') is not None else next(i for i, s in enumerate(stops) if s['id'] == c['stop'])
            pending.append((pid, c, index))
        if not pending:
            return
        from notification import notification_decision, leave_time
        forecasts = self.forecaster.forecasts(now, {(c['bus'], index) for _, c, index in pending})
        for pid, c, index in pending:
            forecast = forecasts[(c['bus'], index)]
            action = notification_decision(c, forecast, now, settings.notification_horizon_seconds,
                                           settings.notification_tolerance_seconds)
            if action is None:
                continue
            depart, target_arrival = leave_time(forecast, settings.notification_lead_seconds, c['arrival_offset'],
                                                c['walking_seconds'], now)
            if c['notified_at'] is None:
                c['notified_at'] = now
            c.update(depart=round(depart), predicted_bus_arrival=forecast, target_arrival=target_arrival,
                     arrival_target_feasible=now + c['walking_seconds'] <= target_arrival,
                     notifications=c['notifications'] + 1, last_notified_at=now)
            self.notifications.append(dict(time=now, person=pid, order=c['order'], bus=c['bus'], stop=c['stop'],
                visit_index=index + 1, forecaster=settings.notification_forecaster, forecast_arrival=forecast,
                lead_seconds=settings.notification_lead_seconds, leave_at=c['depart'], target_arrival=target_arrival,
                kind=action, notification_number=c['notifications']))

    def before_step(self, now):
        self.dispatcher.tick(now)
        if self.live and now >= self.next_notification_check:
            self.notify(now)
            self.next_notification_check = now + self.settings.notification_interval_seconds
        for bid in sorted(self.pending):
            release = self.duty.release_time(bid, self.exits, self.last_departures)
            if release is not None:
                release = max(release, self.dispatcher.busy_until.get(self.meta['buses'][bid]['block_id'], 0))
            if release is None or now < release:
                continue
            data = self.meta['buses'][bid]
            traci.route.add(bid, data['edges'])
            capacity = self.settings.passenger_capacity
            if self.mode == 'locker':
                capacity -= self.settings.displaced_capacity
            traci.vehicle.add(bid, bid, typeID='hsr_locker_bus' if self.mode == 'locker' else 'hsr_bus',
                              depart='now', departLane='best',
                              departPos=str(data['depart_pos']), arrivalPos=str(data['arrival_pos']),
                              line=bid)
            if traci.vehicle.getPersonCapacity(bid) != capacity:
                raise RuntimeError(f'Native SUMO passenger capacity mismatch for {bid}')
            if data.get('speed_factor') is not None:
                # Calibrated per-trip compliance with speed limits (SUMO speedFactor).
                traci.vehicle.setSpeedFactor(bid, float(data['speed_factor']))
            for index,s in enumerate(data['stops'],1):
                demand=self.settings.stop_policy=='on_demand' and not self.required_timing_stop(bid,index)
                traci.vehicle.setBusStop(bid, s['id'], duration=10, until=-1 if demand else s['departure'])
                if demand:traci.vehicle.setStopParameter(bid,index-1,'onDemand','true')
                self.stop_on_demand[bid,index]=demand
            for pid, p in self.meta['passenger_manifest'].items():
                if p['bus'] == bid and p['initial']:
                    geometry = self.meta['stop_geometry'][p['destination']]
                    traci.person.add(pid, data['edges'][0], data['depart_pos'],
                                     depart=traci.constants.DEPARTFLAG_TRIGGERED, typeID='rider')
                    traci.person.appendDrivingStage(pid, geometry['edge'], bid, p['destination'])
            self.pending.remove(bid)
            self.entry_records.append(dict(bus=bid, block=data['block_id'], predecessor=self.duty.predecessor.get(bid, ''),
                                           scheduled_entry=data['depart'], upstream_delay=data['upstream_delay'],
                                           speed_factor=data.get('speed_factor'),
                                           released=now, entered=None,
                                           carried_delay=max(0, release - data['depart'] - data['upstream_delay']),
                                           inherited_cells=self.lockers.occupancy(bid)))
        for pid, customer in self.customers.items():
            if (customer['inserted'] or customer['no_show'] or customer['cancelled']
                    or customer['depart'] is None or now < customer['depart']):
                continue
            previous = self.customers.get(customer['previous_person'])
            if previous and not previous['no_show']:
                if previous['finished'] is None or now < previous['finished'] + self.parcel_settings.preparation_seconds:
                    continue
            geometry = self.meta['stop_geometry'][customer['stop']]
            traci.person.add(pid, geometry['edge'], customer['start_pos'], typeID='customer')
            traci.person.appendWalkingStage(pid, [geometry['edge']], geometry['end'], stopID=customer['stop'])
            traci.person.appendWaitingStage(pid, 7200, 'locker queue', customer['stop'])
            traci.person.appendWalkingStage(pid, [geometry['edge']], customer['start_pos'])
            customer['inserted'] = True
        if self.settings.stop_policy=='on_demand':
            self.protect_requested_stops(now)

    def required_timing_stop(self,bid,index):
        stops=self.meta['buses'][bid]['stops']
        return index in (1,len(stops)) or stops[index-1].get('timepoint') in (True,1,'1')

    def protect_requested_stops(self,now):
        """Protect onboard destinations and verified parcel requests before braking.

        SUMO makes the skip decision at braking distance. A later check-in cannot
        reverse a native skip decision already made on that approach.
        Native alighting detection can miss stops near the beginning of the next
        lane while the bus is still on the preceding edge. The actual onboard
        passenger manifest therefore explicitly protects those destinations.
        """
        ready=(self.ready_customers_at(now) if self.settings.customer_checkin_mode!='legacy'
               else set(self.present))
        due=set()
        for order in self.lockers.orders:
            if order.status not in ('waiting','onboard'):continue
            role='sender' if order.status=='waiting' and order.service=='instant' else 'recipient'
            waiting_allowed = (self.settings.customer_wait_policy == 'bounded'
                and self.settings.stop_customer_wait_seconds > 0
                and self.wait_budgets.get(order.bus,TripWaitBudget(0)).remaining > 0)
            if (order.id,role) not in ready and not waiting_allowed:continue
            index=order.origin_visit if role=='sender' else order.destination_visit
            sid=order.origin if role=='sender' else order.destination
            if order.bus not in self.meta['buses']:continue
            for i,s in enumerate(self.meta['buses'][order.bus]['stops'],1):
                if s['id']==sid and (index is None or index==i):due.add((order.bus,i))
        for bid in set(traci.vehicle.getIDList()) & set(self.meta['buses']):
            remaining=traci.vehicle.getStops(bid);done=len(self.meta['buses'][bid]['stops'])-len(remaining)
            alighting={self.meta['passenger_manifest'].get(pid,{}).get('destination')
                       for pid in self.onboard.get(bid,set())}
            for offset,stop in enumerate(remaining):
                index=done+offset+1;key=(bid,index)
                # An actual service already underway must finish.
                if self.active.get(bid,{}).get('visit_index')==index:continue
                demand=(not self.required_timing_stop(bid,index) and key not in due
                        and stop.stoppingPlaceID not in alighting)
                if self.stop_on_demand.get(key)!=demand:
                    traci.vehicle.setStopParameter(bid,offset,'onDemand',str(demand).lower())
                    self.stop_on_demand[key]=demand

    def record_skipped_visit(self,bid,index,now):
        s=self.meta['buses'][bid]['stops'][index-1]
        if self.settings.stop_policy!='on_demand' or self.required_timing_stop(bid,index):
            raise RuntimeError(f'Unobserved mandatory stop: {bid}/{index}')
        handler=Handover(self.lockers,bid,s['id'],now,self.settings.access,0,
            scheduled_departure=s['departure'],visit_index=index,ready_at_arrival=set())
        # Close outstanding parcel tasks explicitly; passage cannot perform service.
        for order,role in handler.tasks:
            order.status='missed_loading' if role=='sender' else 'missed_pickup'
            self.lockers.record(now,order,order.status,s['id'],reason='not_checked_in_at_bus_arrival')
            handler.decisions.append(dict(time=now,order=order.id,bus=bid,stop=s['id'],reason='stop_skipped_without_service'))
        handler.tasks=[]
        self.active[bid]=dict(bus=bid,stop=s['id'],visit_index=index,arrival=now,departure=now,
            scheduled_departure=s['departure'],handling_seconds=0,waiting_people=0,
            passenger_busy_until=now,last_occupancy=traci.vehicle.getPersonNumber(bid),
            passenger_capacity=traci.vehicle.getPersonCapacity(bid),service_required=False,
            dwell_floor_seconds=0,stop_state='skipped',handler=handler)
        self.close_visit(bid,now)

    def release_blocked_bays(self, now, live):
        """Resolve the mutual block at a bay. A bus that has waited BAY_BLOCK_SECONDS alongside its next
        stop because it cannot change into the stop lane (the bay is held by a bus that waits for this one
        in turn; SUMO would teleport it after 600 s) drives on without serving the stop, as a driver would.
        Riders bound for that stop alight where the bus stands, on the stop's edge; parcel tasks there are
        missed; the visit is recorded with stop_state 'bypassed' and the event in bay_bypasses.csv."""
        for bid in sorted(live):
            if bid in self.active:
                continue
            waited = traci.vehicle.getWaitingTime(bid)
            remaining = traci.vehicle.getStops(bid) if waited > 0 else []
            if not remaining:
                continue
            stop = remaining[0]
            if not blocked_bay(stop.lane, stop.startPos, traci.vehicle.getRoadID(bid), traci.vehicle.getLaneIndex(bid),
                               traci.vehicle.getLanePosition(bid), waited):
                continue
            index = len(self.meta['buses'][bid]['stops']) - len(remaining) + 1
            if self.meta['buses'][bid]['stops'][index - 1]['id'] != stop.stoppingPlaceID:
                raise RuntimeError(f'Stop plan disagrees with SUMO for {bid}/{index}')
            alighted = [pid for pid in traci.vehicle.getPersonIDList(bid)
                        if self.meta['passenger_manifest'].get(pid, {}).get('destination') == stop.stoppingPlaceID]
            for pid in alighted:
                traci.person.removeStage(pid, 0)  # the ride ends here, on its destination edge
            traci.vehicle.replaceStop(bid, 0, '')  # an empty edge removes the stop from the plan
            self.bypasses.append(dict(time=now, bus=bid, stop=stop.stoppingPlaceID, visit_index=index,
                                      waited_seconds=waited, lane=traci.vehicle.getLaneID(bid), stop_lane=stop.lane,
                                      position=round(traci.vehicle.getLanePosition(bid), 2), riders_alighted=len(alighted)))
            self.record_bypassed_visit(bid, index, now)

    def record_bypassed_visit(self, bid, index, now):
        s = self.meta['buses'][bid]['stops'][index - 1]
        handler = Handover(self.lockers, bid, s['id'], now, self.settings.access, 0,
                           scheduled_departure=s['departure'], visit_index=index, ready_at_arrival=set())
        for order, role in handler.tasks:
            order.status = 'missed_loading' if role == 'sender' else 'missed_pickup'
            self.lockers.record(now, order, order.status, s['id'], reason='bay_blocked')
            handler.decisions.append(dict(time=now, order=order.id, bus=bid, stop=s['id'], reason='stop_bypassed_bay_blocked'))
        handler.tasks = []
        self.active[bid] = dict(bus=bid, stop=s['id'], visit_index=index, arrival=now, departure=now,
                                scheduled_departure=s['departure'], handling_seconds=0,
                                waiting_people=traci.busstop.getPersonCount(s['id']),
                                passenger_busy_until=now, last_occupancy=traci.vehicle.getPersonNumber(bid),
                                passenger_capacity=traci.vehicle.getPersonCapacity(bid), service_required=False,
                                dwell_floor_seconds=0, stop_state='bypassed', handler=handler)
        self.close_visit(bid, now)

    def close_customer(self, pid, now):
        c = self.customers[pid]
        c['close'] = True
        key = (c['order'], c['role'])
        if self.customer_by_key.get(key) == pid:
            self.present.pop(key, None)
        if not c['inserted']:
            c['cancelled'] = True
            c['released'] = c['finished'] = now
            return
        if c['arrived'] is not None and c['released'] is None:
            if pid not in traci.person.getIDList():
                c['finished'] = now
            elif traci.person.getStage(pid).type == traci.constants.STAGE_WAITING:
                traci.person.removeStage(pid, 0)
            c['released'] = now

    def close_visit(self, bid, now):
        visit = self.active.pop(bid)
        visit['handler'].account_wait(now)
        if visit['handler'].wait_budget is not None:
            # Native departure can occur at the exact waiting deadline before
            # the next adapter tick. Close unfinished exchanges explicitly.
            handler=visit['handler']
            for order,role in handler.tasks:
                if order.status != ('waiting' if role=='sender' else 'onboard'):continue
                reason=('trip_wait_budget' if handler.wait_budget.remaining<=1e-9 else
                        'stop_wait_budget' if handler.wait_seconds>=handler.stop_wait_limit-1e-9
                        else 'customer_absent')
                order.status='missed_loading' if role=='sender' else 'missed_pickup'
                self.lockers.record(now,order,order.status,visit['stop'],reason=reason)
                handler.decisions.append(dict(time=now,order=order.id,bus=bid,stop=visit['stop'],reason=reason))
            handler.tasks=[]
        visit['customer_wait_seconds'] = visit['handler'].wait_seconds
        visit['trip_customer_wait_used_seconds'] = self.wait_budgets[bid].used
        visit['departure'] = now
        visit['departure_delay_seconds'] = now - visit['scheduled_departure']
        self.visits.append(visit)
        self.completed_visits[bid]=visit['visit_index']
        self.last_departures[bid] = now
        self.dispatcher.closed.add((bid, visit['stop']))
        self.dispatcher.delay[bid] = max(0, visit['departure_delay_seconds'])
        if self.optimized:
            self.dispatcher.on_visit_closed(bid, visit['visit_index'], now)
        self.policy_decisions.extend(visit['handler'].decisions)
        for pid, c in self.customers.items():
            if (c['bus'] == bid and c['stop'] == visit['stop'] and not c['no_show']
                    and c.get('visit_index') in (None, visit['visit_index'])):
                self.close_customer(pid, now)
        for order in self.lockers.orders:
            if order.bus == bid and order.status in ('missed_loading', 'missed_pickup', 'rejected_capacity'):
                self.dispatcher.fail(order, now, order.status)
        person_ids = set(traci.person.getIDList())
        for pid, p in self.meta['passenger_manifest'].items():
            if p['initial'] or p['bus'] != bid or p['origin'] != visit['stop'] or pid in self.passenger_done:
                continue
            if (pid in person_ids and not traci.person.getVehicle(pid)) or (
                    self.settings.stop_policy=='on_demand' and pid not in person_ids):
                waiting=pid in person_ids and traci.person.getStage(pid).type==traci.constants.STAGE_DRIVING
                reason = 'denied_capacity' if waiting and visit['last_occupancy'] >= visit['passenger_capacity'] else 'missed_bus'
                self.passenger_outcomes.append(dict(person=pid, bus=bid, stop=visit['stop'], time=now, outcome=reason))
                self.passenger_done.add(pid)
                if pid in person_ids:traci.person.removeStages(pid)
                else:self.missed_passengers_pending.add(pid)

    def update_customers(self, now, ids):
        """Reconcile native walking/waiting stages before considering handovers."""
        mode=getattr(getattr(self,'settings',None),'customer_checkin_mode','legacy')
        for pid, c in self.customers.items():
            stage=traci.person.getStage(pid) if pid in ids else None
            at_stop=(stage is not None and stage.type==traci.constants.STAGE_WAITING
                and (mode=='legacy' or self._at_customer_stop(pid,c,stage)))
            if c['arrived'] is None and at_stop:
                c['arrived'] = now
                if self.customer_by_key.get((c['order'], c['role'])) == pid:
                    self.present[(c['order'], c['role'])] = now
                if c['close']:
                    self.close_customer(pid, now)
            if c['arrived'] is not None and c['released'] is None:
                if not at_stop:
                    # The finite native waiting stage may expire before a delayed
                    # bus arrives. A customer walking home is no longer present.
                    self.close_customer(pid, now)
            if c['released'] is not None and pid not in ids and c['finished'] is None:
                c['finished'] = now
        if mode=='automatic':
            for pid,c in self.customers.items():
                if (c.get('checked_in_at') is None and c['arrived']==now
                        and c['released'] is None and not c['close'] and not c['cancelled']):
                    self.check_in_customer(pid,now,source='automatic')
        if mode=='manual':
            while self.pending_checkins and self.pending_checkins[0]['time']<=now:
                event=self.pending_checkins.pop(0)
                self.check_in_customer(event['person'],now)

    def after_step(self, now):
        ids = set(traci.person.getIDList())
        for pid in self.missed_passengers_pending & ids:
            traci.person.removeStages(pid)
        self.missed_passengers_pending.difference_update(ids)
        self.update_customers(now, ids)
        for bid in traci.simulation.getDepartedIDList():
            if bid in self.meta['buses']:
                self.dispatcher.entered.add(bid)
                self.lockers.preload(bid, now)
                next(r for r in self.entry_records if r['bus'] == bid)['entered'] = now
                if self.optimized:
                    self.dispatcher.delay[bid] = max(0, now - self.meta['buses'][bid]['depart'])
                for order in self.lockers.orders:
                    if order.bus == bid and order.status == 'rejected_capacity':
                        self.dispatcher.fail(order, now, 'preload_capacity')
        for bid in traci.simulation.getArrivedIDList():
            if bid in self.meta['buses']:
                if bid in self.active:
                    self.close_visit(bid, now)
                self.exits[bid] = now
                self.last_departures.setdefault(bid, now)
                for order in self.lockers.orders:
                    if order.id in self.lockers.cell_ids(bid):
                        self.lockers.record(now, order, 'left_network_onboard', 'network_exit', bus=bid)
                self.dispatcher.on_exit(bid, now)
        live = set(traci.vehicle.getIDList()) & set(self.meta['buses'])
        self.release_blocked_bays(now, live)
        for bid in live:
            remaining = traci.vehicle.getStops(bid)
            sid = remaining[0].stoppingPlaceID if remaining and traci.vehicle.isAtBusStop(bid) else None
            visit_index = len(self.meta['buses'][bid]['stops']) - len(remaining) + 1 if sid else None
            if bid in self.active and self.active[bid]['visit_index'] != visit_index:
                self.close_visit(bid, now)
            completed=len(self.meta['buses'][bid]['stops'])-len(remaining)
            for index in range(self.completed_visits.get(bid,0)+1,completed+1):
                self.record_skipped_visit(bid,index,now)
            if sid and bid not in self.active and self.settings.stop_policy=='on_demand':
                if visit_index<=self.completed_visits.get(bid,0):
                    sid=None
                elif remaining[0].duration<=0:
                    # Native skipped stops are moving waypoints with zero remaining
                    # duration; real arrivals retain the initial 10-second dwell.
                    self.record_skipped_visit(bid,visit_index,now)
                    sid=None
            riders = set(traci.vehicle.getPersonIDList(bid))
            old_riders = self.onboard.get(bid, set())
            boarding, alighting = riders - old_riders, old_riders - riders
            for pid in boarding:
                self.passenger_done.add(pid)
            if sid:
                if bid not in self.active:
                    scheduled = self.meta['buses'][bid]['stops'][visit_index-1]['departure']
                    if self.optimized:
                        self.dispatcher.on_visit_started(bid, visit_index, now)
                    budget = (self.dispatcher.handover_budget(bid,visit_index)
                              if self.optimized else None)
                    handler = Handover(self.lockers, bid, sid, now, self.settings.access, self.settings.customer_grace,
                                       policy=self.parcel_settings, scheduled_departure=scheduled,
                                       visit_index=visit_index, max_handovers=budget,
                                       ready_at_arrival=(None if self.settings.customer_checkin_mode=='legacy'
                                           else self.ready_customers_at(now)),
                                       wait_budget=(self.wait_budgets[bid]
                                           if self.settings.customer_wait_policy=='bounded' else None),
                                       stop_wait_limit=self.settings.stop_customer_wait_seconds)
                    self.active[bid] = dict(bus=bid, stop=sid, arrival=now, departure=None,
                                           visit_index=visit_index,
                                           scheduled_departure=scheduled, handling_seconds=0,
                                           stop_state='stopped',
                                           service_required=False, dwell_floor_seconds=10,
                                           waiting_people=traci.busstop.getPersonCount(sid),
                                           passenger_busy_until=now, handler=handler,
                                           last_occupancy=len(riders), passenger_capacity=traci.vehicle.getPersonCapacity(bid))
                visit = self.active[bid]
                # Initial riders enter with the bus and do not board through its campus door.
                n_board = sum(not self.meta['passenger_manifest'].get(p, {}).get('initial', False) for p in boarding)
                passenger_work = n_board * 3 + len(alighting) * self.settings.alighting_seconds
                if passenger_work:
                    visit['passenger_busy_until'] = max(now, visit['passenger_busy_until']) + passenger_work
                visit['last_occupancy'] = len(riders)
                capacity_available = len(riders) < visit['passenger_capacity']
                eligible_waiters = any(p in ids and p not in self.passenger_done and not data['initial']
                                      and data['bus'] == bid and data['origin'] == sid
                                      and traci.person.getStage(p).type == traci.constants.STAGE_DRIVING
                                      for p, data in self.meta['passenger_manifest'].items())
                pending_alighters = any(self.meta['passenger_manifest'].get(p, {}).get('destination') == sid
                                        for p in riders)
                busy_until = max(visit['passenger_busy_until'],
                                 now + 2 if pending_alighters or (capacity_available and eligible_waiters) else now)
                handler = visit['handler']
                # Latch activity so a completed boarding/handover cannot shorten
                # the same visit later. Native boarding and parcel work still bind.
                parcel_activity = bool(handler.tasks or handler.started) if handler.ready_at_arrival is None else False
                if handler.wait_budget is not None:
                    checked_in = self.ready_customers_at(now)
                    presence = {k:t for k,t in self.present.items() if k in checked_in}
                    # A parcel-requested stop retains the physical service floor.
                    free_departure_at = max(visit['scheduled_departure'],visit['arrival']+10,busy_until)
                    handler.step(now,presence,busy_until,free_departure_at=free_departure_at)
                else:
                    handler.step(now, self.present, busy_until)
                visit['service_required'] |= bool(n_board or alighting or pending_alighters
                    or (capacity_available and eligible_waiters) or parcel_activity or handler.tasks or handler.started)
                visit['handling_seconds'] = handler.handling
                # One shared opening: prevent new boarding during a parcel exchange.
                blocked = self.settings.access == 'shared' and now < handler.finish
                traci.vehicle.setStopParameter(bid, 0, 'permitted', '__locker_busy__' if blocked else '')
                terminal = visit_index in (1, len(self.meta['buses'][bid]['stops']))
                visit['dwell_floor_seconds'] = (10 if terminal or visit['service_required']
                    else self.settings.empty_stop_dwell_seconds)
                hold = max(visit['scheduled_departure'],
                           visit['arrival'] + visit['dwell_floor_seconds'], busy_until)
                if handler.pending(now):
                    if handler.wait_budget is None:
                        hold = max(hold, now + 2, handler.finish + 1)
                    else:
                        hold = max(hold, handler.wait_until, handler.service_pending_until,
                                   handler.finish + 1 if now < handler.finish else now)
                traci.vehicle.setStopParameter(bid, 0, 'until', str(hold))
                # At an active stop SUMO uses its remaining duration; changing
                # only 'until' does not recompute that remaining duration.
                traci.vehicle.setStopParameter(bid, 0, 'duration', str(max(0, hold - now)))
                for service in handler.started:
                    if service.get('recorded'):
                        continue
                    if now >= service['end']:
                        pid = self.customer_by_key[(service['order'], service['role'])]
                        self.close_customer(pid, now)
                        self.services.append(dict(bus=bid, stop=sid, person=pid, **{k: v for k, v in service.items() if k != 'recorded'}))
                        service['recorded'] = True
            self.onboard[bid] = riders

    def has_pending(self):
        return bool(self.pending) or self.dispatcher.pending() or any(
            not c['no_show'] and not c['inserted'] and not c['cancelled'] for c in self.customers.values())

    def final_orders(self):
        for order in self.lockers.orders:
            if order.id in self.lockers.cell_ids(order.bus):
                order.status = 'onboard_at_exit'
