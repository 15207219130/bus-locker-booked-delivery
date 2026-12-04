"""Apply CP/AP plans to physical parcels; no optimizer changes SUMO bus routes."""
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path

from dispatch import ParcelDispatcher
from .inputs import settings_from_config, planning_inputs, trips_from_meta, input_snapshot
from .models import Costs, solve_capacity_plan, solve_assignment


class OptimizingDispatcher(ParcelDispatcher):
    """Period CP, rolling AP, FCFS allocation admission, and confirmed handovers.

    Scheduled tentative assignments remain internal. Only departures in the
    next epoch get loading lists/customer notifications. The outside option
    holds parcels at the centre, without a delivery event. Returns become
    eligible again only after unloading.
    """
    def __init__(self,lockers,meta,settings,assigned=None,cancelled=None,observation=None):
        super().__init__(lockers,meta,settings,assigned,cancelled)
        self.config=meta['optimization'];self.optimization=settings_from_config(self.config)
        self.costs=Costs.from_config(self.config.get('costs',{}))
        self.observe=observation or (lambda:{})
        self.congestion={};self.committed_trips=set();self.accepted=Counter();self.closed_visits=Counter()
        self.started_visits=Counter();self.opportunistic_accepted=Counter();self.extra_handovers=Counter()
        self.confirmed=set();self.next_epoch=None;self.epoch=0;self.solves=[];self.control_events=[]
        self.return_after_loading=set()
        self.output=Path(meta['optimization_output']) if meta.get('optimization_output') else None
        self.handling_seconds=max(lockers.load_seconds,lockers.collect_seconds)
        trips,classes,self.bookings,scenarios,mandatory=planning_inputs(meta,lockers.orders,self.optimization,
            self.handling_seconds,settings.dynamic_orders_per_hour)
        self.no_show_rate=sum(s.probability*s.no_show for s in scenarios)
        self.visit_budgets={(k,v):visit.handovers for k,t in trips.items() for v,visit in enumerate(t.visits,1)}
        limits={t.route:self.config.get('stop_limits',{}).get(t.route,self.optimization.max_open_stops) for t in trips.values()}
        if self.output:
            self.output.mkdir(parents=True,exist_ok=True)
            snapshot=input_snapshot(trips,classes,scenarios,self.optimization,self.costs,mandatory,lockers.capacity,limits)
            (self.output/'planning_inputs.json').write_text(json.dumps(snapshot,indent=2)+'\n')
        self.plan=solve_capacity_plan(trips,classes,scenarios,lockers.capacity,limits,self.costs,mandatory,
            self.optimization.solver(True),self.output/'cp' if self.output else None)
        self.solves.append(dict(model='CP',simulation_time=meta.get('begin',28800)-300,**self.plan.diagnostics))
        for order in self.lockers.orders:
            if order.service=='scheduled':
                order.bus='';order.status='scheduled_pending';order.assignment_count=0
                order.deadline=self.bookings[order.id].window_end
        self._save()

    def _save(self):
        if self.output:
            (self.output/'solves.json').write_text(json.dumps(self.solves,indent=2)+'\n')
            (self.output/'control_events.json').write_text(json.dumps(self.control_events,indent=2)+'\n')

    def event(self,now,action,**data):
        self.control_events.append(dict(time=now,action=action,**data))

    def record(self,order,now,action,reason,previous_bus=''):
        super().record(order,now,action,reason,previous_bus)
        self.decisions[-1]['policy']='gurobi_cp_ap'

    def current_trips(self):
        return trips_from_meta(self.meta,self.optimization,self.handling_seconds,self.delay,self.congestion)

    def handover_budget(self,bid,visit):
        return self.visit_budgets[bid,visit]

    def estimate(self,bid,stop):
        # The synthetic upstream_delay field is a future realization, not a forecast.
        return stop['departure']+max(0,self.delay.get(bid,0))

    def _interval(self,order,bid):
        """Physical commitment, with whole missed parcels kept until trip end."""
        if order.bus!=bid or order.status not in ('waiting','loading','onboard','collecting','missed_pickup','return_pending'):
            return None
        n=len(self.meta['buses'][bid]['stops'])
        end=order.destination_visit
        if end is None: return None
        start=0 if order.service=='scheduled' else order.origin_visit
        if start is None: return None
        if order.id in self.return_after_loading or (order.id in self.lockers.cell_ids(bid)
                and (order.status in ('return_pending','missed_pickup') or end<=self.closed_visits[bid])):
            end=n
        return start,end

    def _loads(self,bid,exclude=None,service=None):
        n=len(self.meta['buses'][bid]['stops']);loads=[0]*n
        for order in self.lockers.orders:
            if order.id==exclude or (service and order.service!=service): continue
            interval=self._interval(order,bid)
            if interval:
                for l in range(interval[0],min(interval[1],n)): loads[l]+=1
        return loads

    def segment_capacity_available(self,bid,u,v,exclude=None):
        loads=self._loads(bid,exclude)
        if bid not in self.committed_trips:
            # Future AP may use every cell of the scheduled CP profile.
            scheduled=self._loads(bid,exclude,service='scheduled')
            loads=[n-s+max(s,self.plan.profile[bid,l]) for l,(n,s) in enumerate(zip(loads,scheduled))]
        return all(loads[l]+1<=self.lockers.capacity for l in range(u,v))

    def _spare_capacity_loads(self,bid):
        """Observed commitments plus unsold CP offers and the CP mean no-show buffer.

        No realized attendance flags or unreleased requests enter this calculation.
        Whole known returns already occupy every remaining segment in _loads.
        """
        loads=self._loads(bid)
        scheduled=self._loads(bid,service='scheduled')
        scheduled_buffer=[0.0]*len(loads)
        for o in self.lockers.orders:
            interval=self._interval(o,bid)
            if not interval: continue
            for l in range(interval[1],len(loads)):
                if o.service=='scheduled': scheduled_buffer[l]+=self.no_show_rate
                else: loads[l]+=self.no_show_rate
        for l in range(len(loads)):
            actual=scheduled[l]+scheduled_buffer[l]
            planned=self.plan.profile[bid,l]+self.no_show_rate*sum(
                n for (_,k,v),n in self.plan.loads.items() if k==bid and v<=l)
            loads[l]+= (max(actual,planned) if bid not in self.committed_trips else actual)-scheduled[l]
        for (k,u,v),limit in self.plan.allocations.items():
            if k!=bid or u<=max(self.closed_visits[bid],self.started_visits[bid]): continue
            unsold=limit-self.accepted[k,u,v]
            for l in range(u,len(loads)):
                loads[l]+=unsold*(1 if l<v else self.no_show_rate)
        return loads

    def _reserved_handovers(self,bid,v):
        used=self.plan.instant_handovers.get((bid,v),0)+self.extra_handovers[bid,v]
        actual=sum(o.bus==bid and o.service=='scheduled' and o.destination_visit==v
                   and o.status in ('waiting','loading','onboard','collecting') for o in self.lockers.orders)
        planned=sum(n for (_,k,w),n in self.plan.loads.items() if k==bid and w==v)
        return used+(max(actual,planned) if bid not in self.committed_trips else actual)

    def _opportunistic_candidate(self,order,now):
        candidates=[]
        for bid,bus in self.meta['buses'].items():
            if bid in self.exited: continue
            stops=bus['stops'];loads=None
            for u,origin in enumerate(stops,1):
                if origin['id']!=order.origin or u<=max(self.started_visits[bid],self.closed_visits[bid]): continue
                pickup=self.estimate(bid,origin)
                if pickup<now+self.optimization.preparation_seconds: continue
                for v in range(u+1,len(stops)+1):
                    destination=stops[v-1]
                    if destination['id']!=order.destination: continue
                    delivery=self.estimate(bid,destination)+self.lockers.collect_seconds
                    if delivery>order.deadline: continue
                    if any(self.congestion.get(stops[w-1]['id'],0)>self.optimization.congestion_threshold for w in (u,v)): continue
                    used={w:self._reserved_handovers(bid,w) for w in (u,v)}
                    if any(used[w]+1>self.handover_budget(bid,w) for w in (u,v)): continue
                    if loads is None: loads=self._spare_capacity_loads(bid)
                    added=[int(u<=l<v)+self.no_show_rate*int(v<=l) for l in range(len(stops))]
                    if any(loads[l]+added[l]>self.lockers.capacity+1e-9 for l in range(u,len(stops))): continue
                    evidence=dict(capacity=self.lockers.capacity,segment_loads=loads,added_loads=added,
                        handovers=[dict(visit=w,reserved=used[w],budget=self.handover_budget(bid,w)) for w in (u,v)],
                        pickup=pickup,delivery=delivery,deadline=order.deadline,
                        earliest_pickup=now+self.optimization.preparation_seconds)
                    candidates.append((pickup,delivery,bid,u,v,evidence))
        return min(candidates,key=lambda c:c[:5]) if candidates else None

    def assign(self,order,now,retry=False):
        if order.service!='instant' or retry: return False
        candidates=[]
        for (bid,u,v),limit in self.plan.allocations.items():
            bus=self.meta['buses'][bid];stops=bus['stops']
            if bid in self.exited or u<=self.closed_visits[bid] or self.accepted[bid,u,v]>=limit: continue
            if (stops[u-1]['id'],stops[v-1]['id'])!=(order.origin,order.destination): continue
            if self.optimization.opportunistic_instant and u<=self.started_visits[bid]: continue
            pickup=self.estimate(bid,stops[u-1]);delivery=self.estimate(bid,stops[v-1])+self.lockers.collect_seconds
            if pickup<now+self.optimization.preparation_seconds or delivery>order.deadline: continue
            if self.segment_capacity_available(bid,u,v): candidates.append((pickup,delivery,bid,u,v))
        opportunistic=False;evidence={}
        if candidates:
            _,_,bid,u,v=min(candidates)
        elif self.optimization.opportunistic_instant:
            candidate=self._opportunistic_candidate(order,now)
            if candidate is None: return False
            _,_,bid,u,v,evidence=candidate;opportunistic=True
        else: return False
        order.bus=bid;order.origin_visit=u;order.destination_visit=v
        order.assignment_count+=1;order.status='waiting'
        if opportunistic:
            self.opportunistic_accepted[bid,u,v]+=1
            self.extra_handovers[bid,u]+=1;self.extra_handovers[bid,v]+=1
            reason='spare_capacity_and_handover_budget'
        else:
            self.accepted[bid,u,v]+=1;reason='cp_allocation_and_segment_capacity'
        self.record(order,now,'accepted',reason);self.assigned(order,now)
        self.event(now,'instant_accepted',order=order.id,trip=bid,origin_visit=u,destination_visit=v,
                   admission='opportunistic' if opportunistic else 'planned',
                   accepted=self.accepted[bid,u,v],allocation=self.plan.allocations.get((bid,u,v),0),
                   feasibility=evidence)
        return True

    def _rolling_assignment(self,now):
        pool=[o for o in self.lockers.orders if o.service=='scheduled' and o.status=='scheduled_pending']
        if not pool:
            self.committed_trips.update(k for k,b in self.meta['buses'].items() if now<=b['depart']<now+self.optimization.interval_seconds)
            return
        latest=max(self.bookings[o.id].window_end for o in pool)
        trips={k:t for k,t in self.current_trips().items() if k not in self.committed_trips and k not in self.entered
               and now<=t.departure<=latest}
        instant={(k,l):n for k,t in trips.items() for l,n in enumerate(self._loads(k,service='instant'))}
        effective_plan=replace(self.plan,instant_handovers=dict(Counter(self.plan.instant_handovers)+self.extra_handovers))
        result=solve_assignment(trips,[self.bookings[o.id] for o in pool],effective_plan,self.lockers.capacity,self.costs,
            self.optimization.preparation_seconds,instant,self.optimization.solver(),
            self.output/f'ap_{self.epoch:04d}' if self.output else None)
        self.solves.append(dict(model='AP',simulation_time=now,**result.diagnostics))
        self.epoch+=1
        committing={k for k,t in trips.items() if t.departure<now+self.optimization.interval_seconds}
        for o in pool:
            if o.id in result.held_at_centre:
                self.hold_at_centre(o,now)
                self.event(now,'scheduled_held_at_centre',order=o.id,ready_at=self.bookings[o.id].ready)
            else:
                k,v=result.assignments[o.id]
                if k not in committing:
                    self.event(now,'tentative_assignment',order=o.id,trip=k,visit=v)
                    continue
                o.bus=k;o.destination=trips[k].visits[v-1].stop;o.destination_visit=v;o.origin_visit=0
                o.deadline=self.bookings[o.id].window_end;o.assignment_count+=1;o.status='waiting'
                self.record(o,now,'assigned','ap_committed_loading_list');self.assigned(o,now)
                self.event(now,'scheduled_committed',order=o.id,trip=k,visit=v)
        self.committed_trips.update(committing)
        for k in committing: self.event(now,'trip_committed',trip=k)

    def hold_at_centre(self,order,now):
        # chi_j0 is a disposition decision, not a customer pickup/delivery event.
        # A future-ready booking remains available only from its recorded ready time.
        order.status='held_at_centre';order.courier_at=None
        self.record(order,now,'held_at_centre','ap_centre_pickup_outside_option')

    def courier(self,order,now):
        """Inherited fallback hook; CP/AP never starts the heuristic courier timer."""
        self.hold_at_centre(order,now)

    def _refresh_observation(self):
        observed=self.observe()
        self.congestion=observed.get('congestion',{})
        for k,value in observed.get('bus_delays',{}).items(): self.delay[k]=max(0,value,self.delay.get(k,0))

    def _target(self,order,role):
        return order.origin_visit if role=='sender' else order.destination_visit

    def _budget_available(self,order,bid,v):
        visit=self.current_trips()[bid].visits[v-1]
        # CP instant handovers stay reserved even if not yet sold.
        used=self.plan.instant_handovers.get((bid,v),0)+self.extra_handovers[bid,v]
        used+=sum(o.id!=order.id and o.bus==bid and o.service=='scheduled' and o.destination_visit==v
                  and o.status in ('waiting','onboard','collecting') for o in self.lockers.orders)
        # Additional instant collection after relocation consumes an extra slot.
        used+=sum(o.id!=order.id and o.bus==bid and o.service=='instant' and o.destination_visit==v
                  and getattr(o,'relocated',False) and o.status in ('onboard','collecting') for o in self.lockers.orders)
        return used+1<=visit.handovers

    def _relocate_scheduled(self,order,now):
        # Only stops listed as acceptable in the booking count as customer consent.
        booking=self.bookings[order.id];bid=order.bus;old=order.destination_visit
        for v,visit in enumerate(self.current_trips()[bid].visits,1):
            if v<=old or visit.stop not in booking.stops or (self.meta['buses'][bid]['line'],visit.stop) not in self.plan.open_stops:
                continue
            if self.congestion.get(visit.stop,0)>self.optimization.congestion_threshold: continue
            if not booking.window_start<=visit.time<=booking.window_end: continue
            if not self._budget_available(order,bid,v) or not self.segment_capacity_available(bid,old,v,exclude=order.id): continue
            self.cancelled(order,now);order.destination=visit.stop;order.destination_visit=v;order.assignment_count+=1
            self.assigned(order,now);self.event(now,'handover_relocated',order=order.id,trip=bid,visit=v)
            return True
        return False

    def _confirm(self,order,role,now):
        v=self._target(order,role)
        key=(order.id,order.assignment_count,role,v)
        if key in self.confirmed: return
        stop=order.origin if role=='sender' else order.destination
        gamma=self.congestion.get(stop,0)
        if gamma>self.optimization.congestion_threshold:
            self.event(now,'handover_skipped',order=order.id,trip=order.bus,visit=v,role=role,congestion=gamma)
            if role=='recipient' and order.service=='scheduled' and self.on_board(order) and self._relocate_scheduled(order,now): return
            self.fail(order,now,'congestion_skip')
        else:
            self.confirmed.add(key);self.event(now,'handover_confirmed',order=order.id,trip=order.bus,visit=v,role=role,congestion=gamma)

    def on_visit_started(self,bid,visit,now):
        self.started_visits[bid]=max(self.started_visits[bid],visit)
        due=[]
        for order in self.lockers.orders:
            if order.bus!=bid: continue
            role=None
            if order.status=='waiting' and order.service=='instant' and order.origin_visit==visit: role='sender'
            elif order.status=='onboard' and order.destination_visit==visit: role='recipient'
            if role and (order.id,order.assignment_count,role,visit) not in self.confirmed: due.append((order,role))
        if due:
            self._refresh_observation()
            for order,role in due: self._confirm(order,role,now)

    def on_visit_closed(self,bid,visit,now):
        self.closed_visits[bid]=max(self.closed_visits[bid],visit)

    def fail(self,order,now,reason):
        self.cancelled(order,now);self.record(order,now,'bus_service_failed',reason)
        if order.status=='loading':
            # A physical handover already in progress must finish before return.
            self.return_after_loading.add(order.id)
        elif self.on_board(order):
            order.status='return_pending'
            if order.bus in self.exited: self.on_exit(order.bus,now)
        elif order.service=='instant':
            order.status='cancelled';self.event(now,'instant_cancelled',order=order.id,reason=reason)
        else:
            order.status='scheduled_pending';order.bus='';order.destination_visit=None
            self.bookings[order.id]=replace(self.bookings[order.id],ready=max(now,self.bookings[order.id].ready))

    def on_exit(self,bid,now):
        # Terminal return is explicit; parcels cannot silently ride a successor.
        for order in self.lockers.orders:
            if order.bus==bid and self.on_board(order):
                self.cancelled(order,now);order.status='return_pending'
        super().on_exit(bid,now)

    def tick(self,now):
        self.lockers.advance(now)
        for order in self.lockers.orders:
            if order.id in self.return_after_loading and order.status=='onboard':
                self.return_after_loading.remove(order.id)
                self.fail(order,now,'confirmed_skip_after_loading')
            if order.status=='returned':
                if order.service=='scheduled':
                    order.status='scheduled_pending';order.bus='';order.destination_visit=None
                    self.bookings[order.id]=replace(self.bookings[order.id],ready=order.returned_at)
                else:
                    order.status='held_at_centre';self.event(now,'instant_held_at_centre',order=order.id)
        if self.next_epoch is None or now>=self.next_epoch:
            self._refresh_observation();self._rolling_assignment(now)
            self.next_epoch=now+self.optimization.interval_seconds;self._save()
        for order in sorted(self.lockers.orders,key=lambda o:(o.release,o.id)):
            if order.status=='unreleased' and now>=order.release:
                self.record(order,now,'released','dynamic_request');order.status='unassigned'
                if not self.assign(order,now):
                    reason='no_feasible_planned_or_spare_capacity' if self.optimization.opportunistic_instant else 'cp_allocation_or_physical_capacity'
                    order.status='unavailable';self.record(order,now,'unavailable',reason)
            elif order.status=='waiting' and order.service=='instant' and now>order.deadline:
                self.fail(order,now,'instant_deadline_expired')
        # Confirm once at the lead time; arrived-early visits are checked by the visit hook.
        due=[]
        for order in self.lockers.orders:
            if order.bus not in self.meta['buses'] or order.id in self.return_after_loading: continue
            roles=['sender'] if order.service=='instant' and order.status=='waiting' else []
            if order.status in ('waiting','loading','onboard'): roles.append('recipient')
            for role in roles:
                v=self._target(order,role)
                key=(order.id,order.assignment_count,role,v)
                if v is None or key in self.confirmed: continue
                visit=self.meta['buses'][order.bus]['stops'][v-1]
                if self.estimate(order.bus,visit)-now<=self.optimization.confirmation_lead_seconds: due.append((order,role))
        if due:
            self._refresh_observation()
            for order,role in due:
                if order.status in ('waiting','loading','onboard') and order.id not in self.return_after_loading:
                    self._confirm(order,role,now)

    def pending(self):
        return super().pending() or any(o.status=='scheduled_pending' for o in self.lockers.orders)

    def finish(self):
        self._save()
        if self.output:
            (self.output/'accepted_allocations.json').write_text(json.dumps([
                dict(trip=k,origin_visit=u,destination_visit=v,accepted=n,allocation=self.plan.allocations.get((k,u,v),0))
                for (k,u,v),n in sorted(self.accepted.items())],indent=2)+'\n')
            (self.output/'opportunistic_allocations.json').write_text(json.dumps([
                dict(trip=k,origin_visit=u,destination_visit=v,accepted=n)
                for (k,u,v),n in sorted(self.opportunistic_accepted.items())],indent=2)+'\n')
