"""Explicit synthetic planning inputs and live forecast adapters for SUMO.

Forecast scenarios use a separate fixed seed, never the simulation's future
instant orders, realized traffic trajectories, or realized no-show flags.
"""
from dataclasses import dataclass, asdict
from collections import Counter
import json
import math
import random

from .models import Visit, PlannedVisit, Trip, BookingClass, Parcel, Scenario, Costs, SolverOptions

# Scarf-sum bound; exact worst case (SCIP); promise standard: each parcel's worst-case expected miss at most
# promise_standard_seconds, then minimum walking and dwell cost.
PLANNING_OBJECTIVES = ('dro_scarf', 'dro_exact', 'promise_standard')


def promise_standard_seconds(config):
    """theta of planning_objective promise_standard (None for the other objectives); validated."""
    theta = config.get('promise_standard_seconds')
    if config.get('planning_objective') != 'promise_standard':
        if theta is not None:
            raise ValueError('promise_standard_seconds needs planning_objective promise_standard')
        return None
    if isinstance(theta, bool) or not isinstance(theta, (int, float)) or not math.isfinite(theta) or theta < 0:
        raise ValueError('planning_objective promise_standard needs a finite promise_standard_seconds >= 0')
    return float(theta)
TIE_BREAKS = ('', 'earliest_window')
# Spread used by the planner: 'moments' (the planning sigma_kv, distributionally robust) or 'nominal'
# (sigma_kv = 0: the mean-value plan; every window containing mu_kv has zero deviation).
PLANNING_SPREADS = ('moments', 'nominal')


def planning_spread(config):
    """'moments' (default) or 'nominal'; validated, and only with a multi-window planning_objective."""
    spread = config.get('planning_spread', 'moments')
    if spread not in PLANNING_SPREADS:
        raise ValueError(f'planning_spread must be one of {PLANNING_SPREADS}')
    if spread != 'moments' and config.get('planning_objective') not in PLANNING_OBJECTIVES:
        raise ValueError('planning_spread nominal needs a planning_objective')
    return spread


@dataclass(frozen=True)
class OptimizationSettings:
    interval_seconds: float = 300
    preparation_seconds: float = 60
    confirmation_lead_seconds: float = 60
    congestion_threshold: float = 1
    max_open_stops: int = 8
    dwell_budget_seconds: float = 45
    booking_window_seconds: float = 1800
    scenario_count: int = 3
    scenario_seed: int = 7019
    no_show_probability: float = .05
    bus_delay_cost_per_second: float = .001
    idle_cost_per_second: float = .0001
    congestion_slope: float = 1
    cp_time_limit: float = 60
    ap_time_limit: float = 10
    mip_gap: float = .01
    threads: int = 2
    seed: int = 42
    compress_models: bool = False
    opportunistic_instant: bool = False
    solver_backend: str = 'gurobi'  # config key "solver"
    tie_break: str = ''  # '' (none) or 'earliest_window' (multi-window day-ahead model only)

    def validate(self):
        if not isinstance(self.opportunistic_instant,bool):
            raise ValueError('opportunistic_instant must be boolean')
        from .models import SOLVERS
        if self.solver_backend not in SOLVERS: raise ValueError(f'solver must be one of {SOLVERS}')
        if self.tie_break not in TIE_BREAKS: raise ValueError(f'tie_break must be one of {TIE_BREAKS[1:]}')
        for key,value in asdict(self).items():
            if key in ('solver_backend','tie_break'): continue
            if not math.isfinite(value) or value<0: raise ValueError(f'{key} must be finite and nonnegative')
        for key in ('max_open_stops','scenario_count','scenario_seed','threads','seed'):
            if not isinstance(getattr(self,key),int): raise ValueError(f'{key} must be integer')
        if min(self.interval_seconds,self.scenario_count,self.cp_time_limit,self.ap_time_limit,self.threads)<=0:
            raise ValueError('Epoch, scenario count, time limits and threads must be positive')
        if self.no_show_probability>=1: raise ValueError('No-show probability must lie in [0,1)')
        if self.ap_time_limit>=self.interval_seconds: raise ValueError('AP time limit must be shorter than its epoch')
        return self

    def solver(self, capacity_plan=False):
        return SolverOptions(self.cp_time_limit if capacity_plan else self.ap_time_limit,self.mip_gap,self.threads,self.seed,
                             self.compress_models,self.solver_backend)

    def record(self):
        """Settings as recorded in run outputs; the default Gurobi backend keeps the historical record unchanged."""
        values=asdict(self)
        backend=values.pop('solver_backend')
        if backend!='gurobi': values['solver']=backend
        if not values['tie_break']: values.pop('tie_break')
        return values


def settings_from_config(config):
    allowed=(set(OptimizationSettings.__dataclass_fields__)-{'solver_backend'})|{'solver','costs','scenarios','stop_limits','handover_budgets','scheduled_bookings','dispatch_policy',
        'planning_objective','nominal_index_weights','promise_standard_seconds','planning_spread'}
    if config.get('dispatch_policy','legacy_cp_ap') not in ('legacy_cp_ap','shared_fcfs'):
        raise ValueError('Unknown dispatch_policy')
    if 'planning_objective' in config and config['planning_objective'] not in PLANNING_OBJECTIVES:
        raise ValueError(f'planning_objective must be one of {PLANNING_OBJECTIVES}')
    promise_standard_seconds(config)
    planning_spread(config)
    if ({'planning_objective','nominal_index_weights','tie_break'}&set(config)) and config.get('dispatch_policy')!='shared_fcfs':
        raise ValueError('planning_objective and nominal_index_weights require dispatch_policy shared_fcfs')
    unknown=set(config)-allowed
    if unknown: raise ValueError(f'Unknown optimization options: {sorted(unknown)}')
    values={k:v for k,v in config.items() if k in OptimizationSettings.__dataclass_fields__ and k!='solver_backend'}
    return OptimizationSettings(**values,solver_backend=config.get('solver','gurobi')).validate()


def cost_per_handover(settings, handling_seconds, congestion):
    return handling_seconds*(settings.bus_delay_cost_per_second*(1+settings.congestion_slope*congestion)+settings.idle_cost_per_second)


def trips_from_meta(meta, settings, handling_seconds, delay=None, congestion=None):
    delay=delay or {};congestion=congestion or {}
    budgets=meta['optimization'].get('handover_budgets',{})
    candidates=set(meta.get('handover_stops',meta['stop_geometry']))
    return {bid:Trip(bus['line'],bus['depart'],[
        Visit(s['id'],s['departure']+max(0,delay.get(bid,0)),
              cost_per_handover(settings,handling_seconds,max(0,congestion.get(s['id'],0))),
              budgets.get(s['id'],int(settings.dwell_budget_seconds//handling_seconds)) if s['id'] in candidates else 0)
        for s in bus['stops']]) for bid,bus in meta['buses'].items()}


def planned_trips_from_meta(meta, settings, handling_seconds, gamma):
    """Trips of the multi-window design: visit time = planning arrival mu_kv, its spread sigma_kv, and
    the handover cost at the nominal index Gamma_nom of the stop and hour of the timetable arrival.

    mu/sigma come from meta['planning_arrivals'] (frozen with the bookings when the inputs were built).
    Handover budgets follow trips_from_meta.
    """
    from .planning import hour_of
    planned=meta.get('planning_arrivals')
    if not planned: raise ValueError('planning_objective dro_scarf needs planning_arrivals in the scenario')
    budgets=meta['optimization'].get('handover_budgets',{})
    candidates=set(meta.get('handover_stops',meta['stop_geometry']))
    trips={}
    for bid,bus in meta['buses'].items():
        if bid not in planned.get('visits',{}): raise ValueError(f'planning_arrivals has no visits for {bid}')
        rows=planned['visits'][bid]
        if len(rows)!=len(bus['stops']): raise ValueError(f'{bid}: planning arrivals do not match the stop list')
        visits=[]
        for s,(mu,sigma,_) in zip(bus['stops'],rows):
            g=gamma.get((s['id'],hour_of(s.get('arrival',s['departure']))),0.0)
            visits.append(PlannedVisit(s['id'],mu,cost_per_handover(settings,handling_seconds,g),
                budgets.get(s['id'],int(settings.dwell_budget_seconds//handling_seconds)) if s['id'] in candidates else 0,
                sigma=sigma,nominal_index=g))
        trips[bid]=Trip(bus['line'],bus['depart'],visits)
    return trips


def planning_inputs(meta, orders, settings, handling_seconds, nominal_rate):
    trips=trips_from_meta(meta,settings,handling_seconds)
    overrides=meta['optimization'].get('scheduled_bookings',{})
    scheduled={};groups={};mandatory=set()
    for order in orders:
        if order.service!='scheduled': continue
        data=overrides.get(order.id,{})
        unknown=set(data)-{'ready','window_start','window_end','stops'}
        if unknown: raise ValueError(f'Unknown booking fields for {order.id}: {unknown}')
        stops=data.get('stops',{order.destination:0})
        a=data.get('window_start',order.deadline-settings.booking_window_seconds)
        b=data.get('window_end',order.deadline)
        ready=max(order.release,data.get('ready',meta.get('begin',28800)-300))
        parcel=Parcel(order.id,ready,stops,a,b);scheduled[order.id]=parcel
        key=(tuple(sorted(stops.items())),a,b)
        groups.setdefault(key,[]).append(order.id)
        if order.bus in trips:
            mandatory.add((trips[order.bus].route,order.destination))
    classes=[BookingClass(f'class_{i}',len(ids),dict(key[0]),key[1],key[2]) for i,(key,ids) in enumerate(groups.items())]
    explicit=meta['optimization'].get('scenarios')
    if explicit is not None:
        scenarios=[]
        for s in explicit:
            demand={(r['trip'],r['origin_visit'],r['destination_visit']):r['count'] for r in s.get('demand',[])}
            gamma=s.get('congestion_index',0)
            kappa={(k,v):cost_per_handover(settings,handling_seconds,gamma) for k,t in trips.items() for v in range(1,len(t.visits)+1)}
            scenarios.append(Scenario(s['id'],s['probability'],demand,kappa,s.get('no_show',settings.no_show_probability)))
    else:
        # The same independent synthetic planning scenarios are used across evaluation seeds.
        rng=random.Random(settings.scenario_seed);scenarios=[]
        pairs=[(k,u,v) for k,t in trips.items() for u in range(1,len(t.visits)) for v in range(u+1,len(t.visits)+1)
               if t.visits[u-1].handovers>0 and t.visits[v-1].handovers>0 and t.visits[u-1].stop!=t.visits[v-1].stop]
        duration=meta.get('end',32400)-meta.get('begin',28800)
        for i in range(settings.scenario_count):
            demand=Counter();time=0
            if nominal_rate and pairs:
                while True:
                    time+=rng.expovariate(nominal_rate/3600)
                    if time>=duration: break
                    demand[rng.choice(pairs)]+=1
            gamma=.2+.8*i/max(1,settings.scenario_count-1)
            kappa={(k,v):cost_per_handover(settings,handling_seconds,gamma) for k,t in trips.items() for v in range(1,len(t.visits)+1)}
            scenarios.append(Scenario(f'synthetic_{i}',1/settings.scenario_count,dict(demand),kappa,settings.no_show_probability))
    return trips,classes,scheduled,scenarios,mandatory


def input_snapshot(trips,classes,scenarios,settings,costs,mandatory,capacity,limits):
    return dict(trips={k:asdict(t) for k,t in trips.items()},classes=[asdict(g) for g in classes],
        scenarios=[dict(id=s.id,probability=s.probability,no_show=s.no_show,
            demand=[dict(trip=k,origin_visit=u,destination_visit=v,count=n) for (k,u,v),n in sorted(s.demand.items())],
            kappa=[dict(trip=k,visit=v,cost=n) for (k,v),n in sorted(s.kappa.items())]) for s in scenarios],
        settings=settings.record(),costs=asdict(costs),mandatory_stops=sorted(mandatory),capacity=capacity,stop_limits=limits,
        assumptions=['Synthetic independent scenarios unless explicit scenarios supplied; no learned ETA or fitted congestion cost.',
                     'Each GTFS trip has off-network terminal loading/return facilities; it is not a manuscript round-trip tour.',
                     'Timetable plus observed delay supplies current ETA; published future departures remain fixed in AP.'])
