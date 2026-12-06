"""One rolling assignment model and FCFS admission to shared locker capacity."""
from collections import Counter
from dataclasses import asdict,replace
import json
from pathlib import Path

from dispatch import ParcelDispatcher
from .controller import OptimizingDispatcher
from .inputs import settings_from_config,trips_from_meta,planned_trips_from_meta,promise_standard_seconds,planning_spread
from .models import Costs,Parcel,MultiWindowParcel,OptimizationError
from .planning import promised_window,window_worst_case


class SharedCapacityDispatcher(OptimizingDispatcher):
    """Reuse physical execution hooks, never construct a CP or reserve future demand."""
    def __init__(self,lockers,meta,settings,assigned=None,cancelled=None,observation=None):
        ParcelDispatcher.__init__(self,lockers,meta,settings,assigned,cancelled)
        self.config=meta['optimization'];self.optimization=settings_from_config(self.config)
        self.costs=Costs.from_config(self.config.get('costs',{}));self.observe=observation or (lambda:{})
        self.congestion={};self.committed_trips=set();self.closed_visits=Counter();self.started_visits=Counter()
        self.confirmed=set();self.next_epoch=None;self.epoch=0;self.solves=[];self.control_events=[]
        self.return_after_loading=set();self.provisional={};self.accepted_ids=set();self.recovery=set()
        self.admission_sequence=[];self.paused=False;self.deferred_admissions={}
        self.output=Path(meta['optimization_output']) if meta.get('optimization_output') else None
        self.handling_seconds=max(lockers.load_seconds,lockers.collect_seconds)
        self.no_show_rate=self.optimization.no_show_probability
        self.collection_observations=Counter();self.attendance_cursor=0;self.pending_attendance=[]
        self.eligible=set(meta.get('handover_stops',meta.get('stop_geometry',{})))
        # Multi-window design: planning arrivals, nominal handover index, DRO day-ahead objective.
        self.dro=self.config.get('planning_objective') in ('dro_scarf','dro_exact','promise_standard')
        self.exact_deviation=self.config.get('planning_objective')=='dro_exact'
        # Promise standard theta: every promise made (booking check, day-ahead plan, re-insertion) keeps the
        # recipient's worst-case expected miss at most theta seconds; None for the other objectives.
        self.promise_standard=promise_standard_seconds(self.config)
        self.promised={};self.recovery_centre={};self.recoveries=[];self.day_ahead_solved=False
        if self.dro:
            from .planning import nominal_index,DEFAULT_INDEX_WEIGHTS
            first_tick=meta.get('begin',28800)-300
            latest=max((b['depart'] for b in meta['buses'].values()),default=first_tick)
            if first_tick+self.optimization.interval_seconds<=latest:
                # The day-ahead plan must commit every trip at its one solve; a later re-solve could move
                # a recipient who has already been told the window.
                raise ValueError('planning_objective dro_scarf needs interval_seconds longer than the service day '
                                 f'(first solve {first_tick}, last departure {latest})')
            late=[o.id for o in lockers.orders if o.service=='instant' or o.release>first_tick]
            if late:
                # The multi-window tick admits booked parcels once, before the day-ahead solve.
                raise ValueError(f'planning_objective dro_scarf takes booked parcels released by the first tick only: {late[:5]}')
            self.centre_of=dict(meta.get('terminal_centres',{}))
            self.gamma,self.gamma_summary=nominal_index(meta,tuple(self.config.get('nominal_index_weights',DEFAULT_INDEX_WEIGHTS)))
            self.trips=planned_trips_from_meta(meta,self.optimization,self.handling_seconds,self.gamma)
            if planning_spread(self.config)=='nominal':
                # Mean-value benchmark: the planner sees every arrival at its mean (sigma_kv = 0), in the booking
                # check, the day-ahead plan and re-insertion alike.
                self.trips={k:replace(t,visits=[replace(v,sigma=0.0) for v in t.visits]) for k,t in self.trips.items()}
        else:
            self.trips=trips_from_meta(meta,self.optimization,self.handling_seconds)
        self.visit_budgets={(k,v):s.handovers for k,t in self.trips.items() for v,s in enumerate(t.visits,1)}
        self.bookings={}
        overrides=self.config.get('scheduled_bookings',{})
        for o in lockers.orders:
            if o.service=='scheduled':
                b=overrides.get(o.id,{})
                unknown=set(b)-{'ready','window_start','window_end','stops','windows'}
                if unknown:raise ValueError(f'Unknown booking fields: {unknown}')
                if 'windows' in b and not self.dro:
                    raise ValueError('Multi-window bookings require planning_objective dro_scarf')
                end=b.get('window_end',o.deadline)
                ready=max(o.release,b.get('ready',meta.get('begin',28800)-300))
                if 'windows' in b:
                    if not isinstance(b.get('stops'),dict) or not b['stops']:
                        raise ValueError(f'Multi-window booking {o.id} needs a nonempty stops mapping')
                    windows=tuple(sorted(tuple(w) for w in b['windows']))
                    width=len(windows[0]) if windows else 0
                    if (not windows or width not in (2,3) or any(len(w)!=width or not w[0]<=w[1] for w in windows)
                            or (width==3 and any(w[2] not in b['stops'] for w in windows))):
                        raise ValueError(f'Invalid booking windows for {o.id}')
                    # A pair booking ((a, b, stop) entries) offers each window at its own stop: windows of one stop
                    # must be disjoint, those of different stops may touch.
                    for s in ({w[2] for w in windows} if width==3 else {None}):
                        own=[w for w in windows if width==2 or w[2]==s]
                        if any(a[1]>=c[0] for a,c in zip(own,own[1:])):
                            raise ValueError(f'Booking windows of {o.id} overlap or touch; merge them into one window')
                    end=max(w[1] for w in windows)
                    self.bookings[o.id]=MultiWindowParcel(o.id,ready,b['stops'],min(w[0] for w in windows),end,windows=windows)
                else:
                    self.bookings[o.id]=Parcel(o.id,ready,
                        b.get('stops',{o.destination:0}),b.get('window_start',end-self.optimization.booking_window_seconds),end)
                o.deadline=end
            o.bus='';o.status='unreleased';o.assignment_count=0
        if self.output:
            self.output.mkdir(parents=True,exist_ok=True)
            inputs=dict(model_schema='shared_fcfs_v1',
                capacity=lockers.capacity,eligible_stops=sorted(self.eligible),no_show_rate=self.no_show_rate,
                settings=self.optimization.record(),bookings=[asdict(p) for p in self.bookings.values()])
            if self.dro:
                planned=meta['planning_arrivals']
                inputs.update(model_schema='shared_fcfs_dro_v1',planning_objective=self.config.get('planning_objective'),
                    planning_arrivals={k:v for k,v in planned.items() if k!='visits'},nominal_index=self.gamma_summary,
                    hourly_profiles_file=meta.get('hourly_profiles_file'))
                if self.promise_standard is not None:inputs['promise_standard_seconds']=self.promise_standard
            (self.output/'shared_inputs.json').write_text(json.dumps(inputs,indent=2)+'\n')
        self._save()

    def record(self,order,now,action,reason,previous_bus=''):
        ParcelDispatcher.record(self,order,now,action,reason,previous_bus)
        self.decisions[-1]['policy']='shared_fcfs'

    def current_trips(self):
        if self.dro:
            # Planning arrivals only; no live stop counts, so no stop is ever closed.
            return self.trips
        trips=trips_from_meta(self.meta,self.optimization,self.handling_seconds,self.delay,self.congestion)
        # Congestion restrictions are held fixed during each solve.
        return {k:replace(t,visits=[replace(v,handovers=0) if self.congestion.get(v.stop,0)>
            self.optimization.congestion_threshold else v for v in t.visits]) for k,t in trips.items()}

    def _ledger(self,bid,exclude=()):
        excluded=set(exclude);n=len(self.meta['buses'][bid]['stops'])
        loads=[0.0]*(n+1);handovers=Counter()
        for o in self.lockers.orders:
            if o.id in excluded:continue
            physical=o.id in self.lockers.cell_ids(bid) and o.bus==bid
            if o.id in self.provisional:
                k,v=self.provisional[o.id]
                if k!=bid:continue
                u=0;missed=False
            elif o.bus==bid and (physical or o.status in ('waiting','loading','onboard','collecting','missed_pickup','return_pending','returning')):
                u=0 if o.service=='scheduled' else o.origin_visit;v=o.destination_visit
                if u is None or v is None:continue
                missed=(o.id in self.return_after_loading or o.status in ('missed_pickup','return_pending','returning')
                    or (physical and v<=self.closed_visits[bid]))
            else:continue
            for ell in range(u,n+1):loads[ell]+=1 if missed or ell<v else self.no_show_rate
            if not missed:
                handovers[v]+=1
                if o.service=='instant':handovers[u]+=1
        return loads,handovers

    def _certificate(self,bid,u,v,now,delivery,deadline,earliest,scheduled=False,exclude=()):
        loads,handover=self._ledger(bid,exclude)
        added=[float(u<=ell<v)+self.no_show_rate*int(v<=ell) for ell in range(len(loads))]
        ends=[v] if scheduled else [u,v]
        budgets=[dict(visit=w,reserved=handover[w],budget=self.handover_budget(bid,w)) for w in ends]
        if any(loads[ell]+added[ell]>self.lockers.capacity+1e-9 for ell in range(len(loads))):return None
        if any(h['reserved']+1>h['budget'] for h in budgets):return None
        if any(self.congestion.get(self.meta['buses'][bid]['stops'][w-1]['id'],0)>
               self.optimization.congestion_threshold for w in ends):return None
        return dict(capacity=self.lockers.capacity,segment_loads=loads,added_loads=added,
            handovers=budgets,pickup=self.meta['buses'][bid]['depart'] if scheduled else
            self.estimate(bid,self.meta['buses'][bid]['stops'][u-1]),
            delivery=delivery,deadline=deadline,earliest_pickup=earliest,no_show_rate=self.no_show_rate)

    def _candidate(self,o,now):
        candidates=[];scheduled=o.service=='scheduled';booking=self.bookings.get(o.id)
        for bid,bus in self.meta['buses'].items():
            if bid in self.exited:continue
            if scheduled:
                if bid in self.entered or bid in self.committed_trips:continue
                earliest=max(now,booking.ready)+self.optimization.preparation_seconds
                if bus['depart']<earliest:continue
                origins=[(0,bus['depart'])]
            else:
                earliest=now+self.optimization.preparation_seconds
                origins=[(u,self.estimate(bid,s)) for u,s in enumerate(bus['stops'],1)
                    if s['id']==o.origin and s['id'] in self.eligible
                    and u>max(self.started_visits[bid],self.closed_visits[bid]) and self.estimate(bid,s)>=earliest]
            if scheduled and self.dro:
                # Insert into the feasible visit with the earliest planning arrival inside a window.
                for v,visit in enumerate(self.trips[bid].visits,1):
                    if visit.stop not in self.eligible or visit.stop not in booking.stops:continue
                    window=promised_window(booking,visit.time,visit.stop)
                    if window is None or not self._meets_standard(visit,window):continue
                    evidence=self._certificate(bid,0,v,now,visit.time,window[1],earliest,True,exclude=[o.id])
                    if evidence is not None:
                        candidates.append((visit.time,booking.stops[visit.stop],bid,0,v,evidence))
                continue
            for u,pickup in origins:
                for v,s in enumerate(bus['stops'],1):
                    if v<=u or s['id'] not in self.eligible:continue
                    if (s['id'] not in booking.stops) if scheduled else (s['id']!=o.destination):continue
                    arrival=self.estimate(bid,s)
                    delivery=arrival if scheduled else arrival+self.lockers.collect_seconds
                    if scheduled and arrival<booking.window_start:continue
                    if delivery>o.deadline:continue
                    evidence=self._certificate(bid,u,v,now,delivery,o.deadline,earliest,scheduled,exclude=[o.id])
                    if evidence is not None:
                        walking=booking.stops[s['id']] if scheduled else 0
                        candidates.append((pickup,walking,bid,u,v,evidence))
        return min(candidates,key=lambda c:c[:5]) if candidates else None

    def assign(self,o,now,retry=False):
        if retry or self.paused:return False
        candidate=self._candidate(o,now)
        if candidate is None:return False
        _,_,bid,u,v,evidence=candidate
        self.accepted_ids.add(o.id)
        if o.service=='scheduled':
            self.provisional[o.id]=(bid,v);o.status='scheduled_pending';o.bus=''
        else:
            o.bus=bid;o.origin_visit=u;o.destination_visit=v;o.assignment_count+=1;o.status='waiting'
            self.assigned(o,now)
        self.record(o,now,'accepted','shared_capacity_fcfs')
        self.event(now,'request_admitted',order=o.id,service=o.service,release=o.release,trip=bid,
            origin_visit=u,destination_visit=v,admission='shared_fcfs',feasibility=evidence)
        return True

    def _rolling_assignment(self,now):
        from .fcfs_model import solve_shared_assignment
        pool=sorted([o for o in self.lockers.orders if o.id in self.accepted_ids and
            o.service=='scheduled' and o.status=='scheduled_pending'],key=lambda o:(o.release,o.id))
        # Multi-window design: a returned parcel may join the committed loading list of a later trip that
        # has not left (its committed parcels stay as fixed loads in the ledger below).
        trips={k:t for k,t in self.current_trips().items() if (self.dro or k not in self.committed_trips) and
            k not in self.entered and k not in self.exited and t.departure>=now}
        # A failed earlier solve may have left a provisional trip outside the
        # current horizon. Keep the accepted parcel, but retire that stale target
        # before constructing a MIP start or calculating any new admission.
        for o in pool:
            target=self.provisional.get(o.id)
            if target is not None and target[0] not in trips:
                self.provisional.pop(o.id)
                self.event(now,'provisional_invalidated',order=o.id,trip=target[0],visit=target[1],
                    reason='trip_outside_assignment_horizon')
        if pool:
            excluded={o.id for o in pool};loads={};handovers={}
            for k in trips:
                q,g=self._ledger(k,excluded);loads.update({(k,l):v for l,v in enumerate(q)})
                handovers.update({(k,v):n for v,n in g.items()})
            try:
                result=solve_shared_assignment(trips,[self.bookings[o.id] for o in pool],self.lockers.capacity,
                    self.costs,self.optimization.preparation_seconds,fixed_loads=loads,fixed_handovers=handovers,
                    no_show_rate=self.no_show_rate,now=now,arrival_order=[o.id for o in pool],
                    incumbent={o.id:self.provisional[o.id] for o in pool if o.id in self.provisional},
                    options=self.optimization.solver(),output=self.output/f'ap_{self.epoch:04d}' if self.output else None,
                    **({'deviation_objective':True,'exact_deviation':self.exact_deviation} if self.dro else {}),
                    **({'promise_standard':self.promise_standard} if self.promise_standard is not None else {}),
                    **({'tie_break':self.optimization.tie_break} if self.optimization.tie_break else {}))
            except OptimizationError as exc:
                self.paused=True;self.event(now,'assignment_failed',reason=str(exc));return
            self.paused=False;self.solves.append({**result.diagnostics,'model':'AP','simulation_time':now});self.epoch+=1
            if self.promise_standard is not None and result.held_at_centre:
                # Every parcel passed the booking check under the same capacities, limits and standard, so the
                # ledger is a feasible plan and AP_tau (manuscript: one cost objective) must serve them all.
                raise RuntimeError(f'Day-ahead plan under the promise standard held booked parcels: '
                                   f'{sorted(result.held_at_centre)[:5]}')
            for o in pool:
                if o.id in result.held_at_centre:
                    self.hold_at_centre(o,now);self.event(now,'scheduled_service_failure',order=o.id,
                        reason='day_ahead_hold' if self.dro else 'no_in_window_recovery')
                else:self.provisional[o.id]=result.assignments[o.id]
        else:
            self.paused=False
        committing={k for k,t in trips.items() if t.departure<now+self.optimization.interval_seconds}
        for o in pool:
            if o.id not in self.provisional:continue
            k,v=self.provisional[o.id]
            if k not in committing:continue
            o.bus=k;o.destination=trips[k].visits[v-1].stop;o.origin_visit=0;o.destination_visit=v
            window=None
            if self.dro:
                # The promise is the window containing the planning arrival of the visit used.
                window=promised_window(self.bookings[o.id],trips[k].visits[v-1].time,trips[k].visits[v-1].stop)
                self.promised[o.id]=window;o.deadline=window[1]
            o.status='waiting';o.assignment_count+=1;self.provisional.pop(o.id)
            self.record(o,now,'assigned','fcfs_ap_committed_loading_list');self.assigned(o,now)
            if self.dro:self.event(now,'scheduled_committed',order=o.id,trip=k,visit=v,window=list(window),
                planning_arrival=trips[k].visits[v-1].time,planning_sd=trips[k].visits[v-1].sigma)
            else:self.event(now,'scheduled_committed',order=o.id,trip=k,visit=v)
        self.committed_trips.update(committing)

    def hold_at_centre(self,o,now):
        self.provisional.pop(o.id,None);self.recovery.discard(o.id)
        o.status='held_at_centre';o.courier_at=None
        self.record(o,now,'held_at_centre','fcfs_centre_pickup_outside_option')

    def fail(self,o,now,reason):
        self.provisional.pop(o.id,None)
        trip=o.bus
        super().fail(o,now,reason)
        if o.status=='scheduled_pending':
            self.recovery.add(o.id)
            if self.dro and trip in self.meta['buses']:
                # Never loaded: the parcel is still at the centre the trip leaves from.
                self.recovery_centre[o.id]=self.meta['buses'][trip]['stops'][0]['id']

    def _meets_standard(self,visit,window):
        """Whether promising `window` at planning visit `visit` keeps the recipient's worst-case expected miss
        within the promise standard (always true without one)."""
        return (self.promise_standard is None
                or window_worst_case(visit.time,visit.sigma,*window)<=self.promise_standard+1e-9)

    def _refresh_observation(self):
        if self.dro:
            self.congestion={}  # the multi-window design uses no live stop counts
            return
        super()._refresh_observation()

    def _recovery_candidate(self,o,now):
        """Booking-check rule for a parcel back at centre `recovery_centre[o]`: among trips leaving from that
        terminal that have not entered the network, leave at or after max(ready, now) + preparation and have
        residual cells (with the expected missed-collection occupancy) and handover budget, the visit with the
        earliest planning arrival inside one of the parcel's windows; ties by extra walking."""
        booking=self.bookings[o.id];centre=self.recovery_centre.get(o.id)
        earliest=max(now,booking.ready)+self.optimization.preparation_seconds
        candidates=[]
        for bid,bus in self.meta['buses'].items():
            if bid in self.entered or bid in self.exited or bus['depart']<earliest:continue
            if self.centre_of.get(bus['stops'][0]['id'],bus['stops'][0]['id'])!=self.centre_of.get(centre,centre):continue
            for v,visit in enumerate(self.trips[bid].visits,1):
                if visit.stop not in self.eligible or visit.stop not in booking.stops:continue
                window=promised_window(booking,visit.time,visit.stop)
                if window is None or not self._meets_standard(visit,window):continue
                evidence=self._certificate(bid,0,v,now,visit.time,window[1],earliest,True,exclude=[o.id])
                if evidence is not None:
                    candidates.append((visit.time,booking.stops[visit.stop],bid,v,window,evidence))
        return min(candidates,key=lambda c:c[:4]) if candidates else None

    def _recover(self,o,now):
        """Re-insert a returned or unloaded parcel by the booking-check rule, or fail the delivery."""
        self.recovery.discard(o.id)
        candidate=self._recovery_candidate(o,now)
        if candidate is None:
            # Failed delivery: held at the centre for a new appointment; the old promise lapses.
            self.promised.pop(o.id,None);o.deadline=self.bookings[o.id].window_end;o.destination_visit=None
            self.hold_at_centre(o,now)
            self.recoveries.append(dict(time=now,order=o.id,outcome='failed',centre=self.recovery_centre.get(o.id)))
            self.event(now,'scheduled_service_failure',order=o.id,reason='no_recovery_trip',centre=self.recovery_centre.get(o.id))
            return False
        mu,_,bid,v,window,evidence=candidate
        o.bus=bid;o.destination=self.trips[bid].visits[v-1].stop;o.origin_visit=0;o.destination_visit=v
        self.promised[o.id]=window;o.deadline=window[1];o.status='waiting';o.assignment_count+=1
        self.committed_trips.add(bid)
        self.record(o,now,'assigned','dro_recovery_booking_check');self.assigned(o,now)
        self.recoveries.append(dict(time=now,order=o.id,outcome='reinserted',trip=bid,visit=v,window=list(window)))
        self.event(now,'scheduled_recovered',order=o.id,trip=bid,visit=v,window=list(window),planning_arrival=mu,
            centre=self.recovery_centre.get(o.id),feasibility=evidence)
        return True

    def _tick_dro(self,now):
        """Multi-window design: admissions, one day-ahead solve that commits every trip, greedy recovery."""
        self.lockers.advance(now)
        self._update_attendance(now)
        for o in self.lockers.orders:
            if o.id in self.return_after_loading and o.status=='onboard':
                self.return_after_loading.remove(o.id);self.fail(o,now,'confirmed_skip_after_loading')
            if o.status=='returned':
                if o.service=='scheduled':
                    # Unloaded at the terminal where its trip ended.
                    self.recovery_centre[o.id]=self.meta['buses'][o.bus]['stops'][-1]['id']
                    o.status='scheduled_pending';o.bus='';o.destination_visit=None
                    self.bookings[o.id]=replace(self.bookings[o.id],ready=max(o.returned_at,self.bookings[o.id].ready))
                    self.recovery.add(o.id)
                else:self.hold_at_centre(o,now)
        for identifier in sorted(self.recovery):
            o=next(x for x in self.lockers.orders if x.id==identifier)
            if o.status=='scheduled_pending' and self.day_ahead_solved:self._recover(o,now)
        due=[o for o in self.lockers.orders if o.status=='unreleased' and o.release<=now]
        for o in sorted(due,key=lambda o:(o.release,o.id)):
            self.admission_sequence.append(o.id)
            self.event(now,'request_considered',order=o.id,service=o.service,release=o.release)
            if not self.assign(o,now):
                if o.service=='scheduled':self.hold_at_centre(o,now)
                else:o.status='unavailable';self.record(o,now,'unavailable','no_shared_capacity_insertion')
                self.event(now,'request_declined',order=o.id,service=o.service,release=o.release)
        if not self.day_ahead_solved:
            self._rolling_assignment(now)
            if self.paused:
                raise RuntimeError('Day-ahead assignment failed; see control_events.json (no retry in the multi-window design)')
            pending=[o.id for o in self.lockers.orders if o.status=='scheduled_pending' or o.id in self.provisional]
            if pending:
                raise RuntimeError(f'Day-ahead plan left parcels uncommitted: {pending[:5]}')
            self.day_ahead_solved=True;self.next_epoch=float('inf');self._save()
        confirmations=[]
        for o in self.lockers.orders:
            if o.bus not in self.meta['buses'] or o.id in self.return_after_loading:continue
            if o.status in ('waiting','loading','onboard'):
                v=o.destination_visit;key=(o.id,o.assignment_count,'recipient',v)
                if v is not None and key not in self.confirmed:
                    visit=self.meta['buses'][o.bus]['stops'][v-1]
                    if self.estimate(o.bus,visit)-now<=self.optimization.confirmation_lead_seconds:confirmations.append(o)
        for o in confirmations:
            if o.status in ('waiting','loading','onboard') and o.id not in self.return_after_loading:self._confirm(o,'recipient',now)

    def _budget_available(self,o,bid,v):
        return self._ledger(bid,[o.id])[1][v]+1<=self.handover_budget(bid,v)

    def segment_capacity_available(self,bid,u,v,exclude=None):
        loads,_=self._ledger(bid,[exclude] if exclude else ())
        return all(loads[l]+1<=self.lockers.capacity+1e-9 for l in range(u,v))

    def _relocate_scheduled(self,o,now):
        booking=self.bookings[o.id];bid=o.bus;old=o.destination_visit
        for v,visit in enumerate(self.current_trips()[bid].visits,1):
            if v<=old or visit.stop not in booking.stops or visit.stop not in self.eligible:continue
            if self.congestion.get(visit.stop,0)>self.optimization.congestion_threshold:continue
            if self.dro:
                window=promised_window(booking,visit.time,visit.stop)
                if window is None or not self._meets_standard(visit,window):continue
                f=self._certificate(bid,0,v,now,visit.time,window[1],0,True,[o.id])
                if f is None:continue
                self.promised[o.id]=window;o.deadline=window[1]
            else:
                if not booking.window_start<=visit.time<=booking.window_end:continue
                f=self._certificate(bid,0,v,now,visit.time,o.deadline,0,True,[o.id])
                if f is None:continue
            self.cancelled(o,now);o.destination=visit.stop;o.destination_visit=v;o.assignment_count+=1
            self.assigned(o,now);self.event(now,'handover_relocated',order=o.id,trip=bid,visit=v)
            return True
        return False

    def tick(self,now):
        if self.dro:
            return self._tick_dro(now)
        self.lockers.advance(now)
        self._update_attendance(now)
        for o in self.lockers.orders:
            if o.id in self.return_after_loading and o.status=='onboard':
                self.return_after_loading.remove(o.id);self.fail(o,now,'confirmed_skip_after_loading')
            if o.status=='returned':
                if o.service=='scheduled':
                    o.status='scheduled_pending';o.bus='';o.destination_visit=None
                    self.bookings[o.id]=replace(self.bookings[o.id],ready=max(o.returned_at,self.bookings[o.id].ready))
                    self.recovery.add(o.id)
                else:self.hold_at_centre(o,now)
        due=[o for o in self.lockers.orders if o.status=='unreleased' and o.release<=now]
        epoch=self.next_epoch is None or now>=self.next_epoch
        if due or epoch or self.recovery:self._refresh_observation()
        # Recover accepted service before deciding the backlog. Failed solves
        # retry at the next epoch, rather than turn a pause into a rejection.
        reconciled=False
        if (self.recovery and not self.paused) or (self.paused and epoch):
            self._rolling_assignment(now);reconciled=True
            if not self.paused:self.recovery.clear()
        for o in sorted(due,key=lambda o:(o.release,o.id)):
            if self.paused:
                if o.id not in self.deferred_admissions:
                    self.deferred_admissions[o.id]=now
                    self.event(now,'request_deferred',order=o.id,service=o.service,release=o.release,
                        reason='assignment_reconciliation_pending')
                continue
            if o.id in self.deferred_admissions:
                deferred_at=self.deferred_admissions.pop(o.id)
                self.event(now,'request_resumed',order=o.id,service=o.service,release=o.release,
                    deferred_at=deferred_at,solver_delay_seconds=now-deferred_at)
            self.admission_sequence.append(o.id)
            self.event(now,'request_considered',order=o.id,service=o.service,release=o.release)
            if not self.assign(o,now):
                if o.service=='scheduled':self.hold_at_centre(o,now)
                else:o.status='unavailable';self.record(o,now,'unavailable','no_shared_capacity_insertion')
                self.event(now,'request_declined',order=o.id,service=o.service,release=o.release)
        if epoch:
            if not reconciled:self._rolling_assignment(now)
            self.next_epoch=now+self.optimization.interval_seconds;self._save()
        for o in self.lockers.orders:
            if o.status=='waiting' and o.service=='instant' and now>o.deadline:self.fail(o,now,'instant_deadline_expired')
        confirmations=[]
        for o in self.lockers.orders:
            if o.bus not in self.meta['buses'] or o.id in self.return_after_loading:continue
            roles=['sender'] if o.service=='instant' and o.status=='waiting' else []
            if o.status in ('waiting','loading','onboard'):roles.append('recipient')
            for role in roles:
                v=self._target(o,role);key=(o.id,o.assignment_count,role,v)
                if v is not None and key not in self.confirmed:
                    visit=self.meta['buses'][o.bus]['stops'][v-1]
                    if self.estimate(o.bus,visit)-now<=self.optimization.confirmation_lead_seconds:confirmations.append((o,role))
        if confirmations:
            self._refresh_observation()
            for o,role in confirmations:
                if o.status in ('waiting','loading','onboard') and o.id not in self.return_after_loading:self._confirm(o,role,now)

    def finish(self):
        self._save()
        if self.output:
            (self.output/'fcfs_ledger.json').write_text(json.dumps(dict(model_schema='shared_fcfs_v1',
                accepted=sorted(self.accepted_ids),considered=self.admission_sequence,
                requests=[dict(id=o.id,release=o.release,service=o.service,status=o.status) for o in self.lockers.orders],
                provisional=self.provisional,advance_reservations=0),indent=2)+'\n')
            if self.dro:
                (self.output/'promised_windows.json').write_text(json.dumps(
                    {k:list(v) for k,v in sorted(self.promised.items())},indent=2)+'\n')
                (self.output/'recoveries.json').write_text(json.dumps(self.recoveries,indent=2)+'\n')

    def _update_attendance(self,now):
        """Estimate missed collections using only outcomes observed before now.

        The rate is missed-collection events over collection attempts (delivered plus missed events), not
        missed parcels: a no-show recipient stays absent for the whole day, so a parcel re-inserted after a
        miss can miss again and count twice.

        The configured probability is a cold-start assumption, replaced by the
        empirical fraction after the first collection outcome. Sender failures,
        policy skips and centre returns are not recipient attendance trials.
        """
        events=self.pending_attendance+self.lockers.events[self.attendance_cursor:]
        self.attendance_cursor=len(self.lockers.events);self.pending_attendance=[]
        changed=False
        from manuscript_metrics import attendance_trial
        for event in events:
            outcome=attendance_trial(event)
            if outcome is None:continue
            if event['time']>=now:
                self.pending_attendance.append(event);continue
            self.collection_observations[outcome]+=1;changed=True
        if changed:
            total=sum(self.collection_observations.values())
            self.no_show_rate=self.collection_observations['missed_pickup']/total
            self.event(now,'attendance_estimate_updated',no_show_rate=self.no_show_rate,
                observed_collections=total,missed_collections=self.collection_observations['missed_pickup'])

    def metrics(self):
        return dict(model_schema='shared_fcfs_v1',outside_option='held_at_centre',instant_admission='shared_fcfs',
            scheduled_admitted=sum(o.id in self.accepted_ids and o.service=='scheduled' for o in self.lockers.orders),
            instant_admitted=sum(o.id in self.accepted_ids and o.service=='instant' for o in self.lockers.orders),
            solves=len(self.solves),capacity_planning_solves=0,advance_reservations=0,eligible_stops=len(self.eligible),
            no_show_estimation='past_collection_outcomes',no_show_rate=self.no_show_rate,
            collection_observations=dict(self.collection_observations),
            feasible_incumbent_rate=(sum(s['feasible_incumbent'] for s in self.solves)/len(self.solves)
                                     if self.solves else None),
            max_solve_seconds=max((s['runtime_seconds'] for s in self.solves),default=0),
            max_build_and_solve_seconds=max((s['build_seconds']+s['runtime_seconds'] for s in self.solves),default=0),
            **(dict(planning_objective=self.config.get('planning_objective'),promised_windows=len(self.promised),
                    **({'promise_standard_seconds':self.promise_standard} if self.promise_standard is not None else {}),
                    first_solve_objective_components=next((s.get('objective_components') for s in self.solves),None),
                    day_ahead_all_passes_optimal=bool(self.solves) and all(s.get('all_passes_optimal') for s in self.solves),
                    day_ahead_non_optimal_passes=[p for s in self.solves for p in s.get('non_optimal_passes',[])],
                    recoveries_reinserted=sum(r['outcome']=='reinserted' for r in self.recoveries),
                    recoveries_failed=sum(r['outcome']=='failed' for r in self.recoveries),
                    missed_collection_rate_definition='missed-collection events / collection attempts (delivered + missed events) observed so far; a no-show recipient stays absent all day, so a re-inserted parcel can miss again')
               if self.dro else {}))
