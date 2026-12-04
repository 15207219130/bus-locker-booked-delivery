"""Manuscript CP/AP formulations. Visits are one-based; segments start at zero.

No SUMO dependency: inputs contain only information available when a model is
solved. Identically zero-demand instant pairs may be omitted without changing
the optimum (unless fixed or already accepted). Costs use currency, seconds,
and metres. No heuristic solution is substituted for a missing MIP incumbent.
"""
from dataclasses import dataclass, field, asdict
from collections import defaultdict
import json
import math
from pathlib import Path
from time import perf_counter


@dataclass(frozen=True)
class Visit:
    stop: str
    time: float
    kappa: float
    handovers: int


@dataclass(frozen=True)
class PlannedVisit(Visit):
    """Visit of the multi-window design: `time` is the planning arrival mu_kv, `sigma` its spread."""
    sigma: float = 0
    nominal_index: float = 0


@dataclass(frozen=True)
class Trip:
    route: str
    departure: float
    visits: list[Visit]


@dataclass(frozen=True)
class BookingClass:
    id: str
    count: int
    stops: dict[str, float]
    window_start: float
    window_end: float


@dataclass(frozen=True)
class Parcel:
    id: str
    ready: float
    stops: dict[str, float]
    window_start: float
    window_end: float


@dataclass(frozen=True)
class MultiWindowParcel(Parcel):
    """Parcel with one or more disjoint booking windows; window_start/end span all of them."""
    windows: tuple = ()


@dataclass(frozen=True)
class Scenario:
    id: str
    probability: float
    demand: dict[tuple[str, int, int], int]
    kappa: dict[tuple[str, int], float] = field(default_factory=dict)
    no_show: float = 0


@dataclass(frozen=True)
class Costs:
    instant_revenue: float = 5
    held_at_centre: float = 10
    lateness: float = .005
    walking: float = .002

    @classmethod
    def from_config(cls, config):
        """Read historical JSON costs without re-enabling courier recovery.

        The legacy courier coefficient becomes c^S, the centre-holding penalty.
        New snapshots and model exports use only the manuscript terminology.
        """
        values=dict(config)
        if 'courier' in values:
            if 'held_at_centre' in values:
                raise ValueError('Specify held_at_centre, not both held_at_centre and legacy courier')
            values['held_at_centre']=values.pop('courier')
        return cls(**values)


@dataclass(frozen=True)
class SolverOptions:
    time_limit: float = 60
    mip_gap: float = .01
    threads: int = 2
    seed: int = 42
    compress_models: bool = False
    solver: str = 'gurobi'  # 'gurobi' (default) or 'scip' (shared FCFS assignment model only)


SOLVERS = ('gurobi', 'scip')


def solver_parameters(options):
    """Recorded solver parameters; the default Gurobi backend keeps the historical record unchanged."""
    values = asdict(options)
    if values.get('solver') == 'gurobi':
        values.pop('solver')
    return values


def records(mapping):
    return [{'key': list(k) if isinstance(k, tuple) else k, 'value': v} for k,v in sorted(mapping.items())]


@dataclass
class CapacityPlan:
    open_stops: set[tuple[str, str]]
    loads: dict[tuple[str, str, int], int]
    held_at_centre: dict[str, int]
    allocations: dict[tuple[str, int, int], int]
    profile: dict[tuple[str, int], int]
    instant_handovers: dict[tuple[str, int], int]
    sales: dict[tuple[str, str, int, int], float]
    diagnostics: dict

    def as_dict(self):
        return dict(open_stops=sorted(self.open_stops), **{name:records(getattr(self,name)) for name in
            ('loads','held_at_centre','allocations','profile','instant_handovers','sales')}, diagnostics=self.diagnostics)


@dataclass
class Assignment:
    assignments: dict[str, tuple[str, int]]
    held_at_centre: set[str]
    diagnostics: dict

    def as_dict(self):
        return dict(assignments=self.assignments,held_at_centre=sorted(self.held_at_centre),diagnostics=self.diagnostics)


class OptimizationError(RuntimeError):
    """Solver failure or termination without a usable incumbent."""


def _nonnegative(value, name, integer=False):
    if not math.isfinite(value) or value < 0 or (integer and (not isinstance(value,int) or isinstance(value,bool))):
        raise ValueError(f'{name} must be finite, nonnegative'+(' and integer' if integer else ''))


def _validate(trips, items, capacity, costs, options):
    _nonnegative(capacity,'capacity',True)
    if capacity<1: raise ValueError('capacity must be positive')
    if len({i.id for i in items})!=len(items): raise ValueError('Duplicate booking/parcel IDs')
    for name,value in asdict(costs).items(): _nonnegative(value,name)
    for name,value in asdict(options).items():
        if name=='solver':
            if value not in SOLVERS: raise ValueError(f'solver must be one of {SOLVERS}')
            continue
        _nonnegative(value,name,name in ('threads','seed'))
    if options.time_limit<=0 or options.threads<1: raise ValueError('Solver time limit and threads must be positive')
    for k,trip in trips.items():
        if not trip.visits or not math.isfinite(trip.departure): raise ValueError(f'{k}: invalid trip')
        previous=trip.departure
        for visit in trip.visits:
            if not math.isfinite(visit.time) or visit.time<previous: raise ValueError(f'{k}: nonmonotone visit forecast')
            _nonnegative(visit.kappa,'handover cost');_nonnegative(visit.handovers,'handover budget',True)
            previous=visit.time
    for item in items:
        if not all(math.isfinite(v) for v in (item.window_start,item.window_end)) or item.window_start>item.window_end:
            raise ValueError('Invalid booking window')
        for distance in item.stops.values(): _nonnegative(distance,'walking distance')
        if isinstance(item,BookingClass): _nonnegative(item.count,'class size',True)
        elif not math.isfinite(item.ready): raise ValueError('Invalid ready time')


def _model(name,options,output):
    if getattr(options,'solver','gurobi')!='gurobi':
        raise OptimizationError(f'{name}: only the shared FCFS assignment model has a {options.solver} backend')
    try:
        import gurobipy as gp
    except ImportError as exc:
        raise OptimizationError('Install simulation/requirements-optimization.txt to use Gurobi') from exc
    env=model=None
    try:
        env=gp.Env(empty=True);env.setParam('OutputFlag',0);env.start()
        model=gp.Model(name,env=env)
        model.Params.TimeLimit=options.time_limit;model.Params.MIPGap=options.mip_gap
        model.Params.Threads=options.threads;model.Params.Seed=options.seed
        if output:
            Path(output).parent.mkdir(parents=True,exist_ok=True)
            model.Params.LogToConsole=0;model.Params.OutputFlag=1
            model.Params.LogFile=str(output)+'.log'
        return gp,env,model
    except Exception as exc:
        if model is not None: model.dispose()
        if env is not None: env.dispose()
        raise OptimizationError(f'Cannot initialize Gurobi: {exc}') from exc


def _solve(model,gp,options,started,output):
    model.update()
    if output:
        suffix='.gz' if options.compress_models else ''
        model.write(str(output)+'.lp'+suffix)
        model.write(str(output)+'.mps'+suffix)
    build_seconds=perf_counter()-started
    try:
        model.optimize()
    except gp.GurobiError as exc:
        data=dict(error_code=exc.errno,message=str(exc),variables=model.NumVars,constraints=model.NumConstrs)
        if output: Path(str(output)+'.json').write_text(json.dumps(data,indent=2)+'\n')
        raise OptimizationError(f'Gurobi failed: {exc}; see solver log (check license size and availability)') from exc
    data=dict(status=int(model.Status),solutions=int(model.SolCount),objective=None,bound=None,gap=None,
        runtime_seconds=model.Runtime,build_seconds=build_seconds,variables=model.NumVars,constraints=model.NumConstrs,
        solver_version=list(gp.gurobi.version()),parameters=solver_parameters(options))
    if model.SolCount:
        bound=model.ObjBound if model.IsMIP else (model.ObjVal if model.Status==gp.GRB.OPTIMAL else None)
        gap=model.MIPGap if model.IsMIP else (0.0 if model.Status==gp.GRB.OPTIMAL else None)
        data.update(objective=model.ObjVal,bound=bound if bound is None or math.isfinite(bound) else None,
                    gap=gap if gap is None or math.isfinite(gap) else None)
    if output: Path(str(output)+'.json').write_text(json.dumps(data,indent=2,allow_nan=False)+'\n')
    if not model.SolCount:
        if model.Status==gp.GRB.INFEASIBLE and output:
            model.computeIIS();model.write(str(output)+'.ilp')
        raise OptimizationError(f'{model.ModelName}: status {model.Status}, no feasible incumbent')
    return data


def solve_capacity_plan(trips: dict[str,Trip], classes: list[BookingClass], scenarios: list[Scenario],
        capacity: int, stop_limits: dict[str,int], costs=Costs(), mandatory_stops=None,
        options=SolverOptions(), output=None, fixed_plan=None, frozen_trips=None,
        accepted_allocations=None) -> CapacityPlan:
    """Solve equations (cp:obj)--(cp:domain), including the mean no-show buffer.

    Re-solves can fix all loads/allocations on departed trips and impose lower
    bounds for already accepted instant orders. The positive-sales-profit
    assumption is checked, so the two sales upper bounds imply x=min(D,b).
    """
    started=perf_counter();_validate(trips,classes,capacity,costs,options)
    if not scenarios or len({s.id for s in scenarios})!=len(scenarios): raise ValueError('Scenarios need unique IDs')
    if not math.isclose(sum(s.probability for s in scenarios),1,abs_tol=1e-9): raise ValueError('Scenario probabilities must sum to one')
    route_stops={(t.route,v.stop) for t in trips.values() for v in t.visits}
    mandatory_stops=set(mandatory_stops or ());frozen_trips=set(frozen_trips or ())
    accepted_allocations=accepted_allocations or {}
    if not mandatory_stops<=route_stops or not frozen_trips<=set(trips): raise ValueError('Unknown fixed stop/trip')
    if frozen_trips and fixed_plan is None: raise ValueError('Departed trips require a fixed plan')
    for r in {t.route for t in trips.values()}: _nonnegative(stop_limits[r],'stop limit',True)
    pairs=set(accepted_allocations)
    if fixed_plan: pairs.update(fixed_plan.allocations)
    for s in scenarios:
        _nonnegative(s.probability,'scenario probability');_nonnegative(s.no_show,'no-show rate')
        if s.probability==0: raise ValueError('Scenario probabilities must be strictly positive for the sales guarantee')
        if s.no_show>=1: raise ValueError('No-show rate must lie in [0,1)')
        for key,value in s.demand.items():
            _nonnegative(value,'instant demand',True)
            k,u,v=key
            if k not in trips or not 1<=u<v<=len(trips[k].visits): raise ValueError('Invalid instant visit pair')
            if value: pairs.add(key)
        for (k,v),value in s.kappa.items():
            if k not in trips or not 1<=v<=len(trips[k].visits): raise ValueError('Invalid scenario cost visit')
            _nonnegative(value,'scenario handover cost')
    for k,u,v in pairs:
        if k not in trips or not 1<=u<v<=len(trips[k].visits): raise ValueError('Invalid allocation pair')
        _nonnegative(accepted_allocations.get((k,u,v),0),'accepted allocation',True)
        for s in scenarios:
            cost=sum(s.kappa.get((k,i),trips[k].visits[i-1].kappa) for i in (u,v))
            if costs.instant_revenue<=cost: raise ValueError('Instant revenue must exceed both handover costs in every scenario')
    theta=sum(s.probability*s.no_show for s in scenarios)
    visits_by_stop=defaultdict(list)
    for k,t in trips.items():
        for v,visit in enumerate(t.visits,1): visits_by_stop[visit.stop].append((k,v,visit))
    compatible={(g.id,k,v):g for g in classes for stop in g.stops for k,v,visit in visits_by_stop[stop]
                if visit.time>=g.window_start}
    gp,env,m=_model('CP',options,output)
    try:
        y=m.addVars(sorted(route_stops),vtype=gp.GRB.BINARY,name='y')
        w={key:m.addVar(vtype=gp.GRB.INTEGER,ub=g.count,name=f'w[{key}]') for key,g in compatible.items()}
        w0={g.id:m.addVar(vtype=gp.GRB.INTEGER,ub=g.count,name=f'w0[{g.id}]') for g in classes}
        b={key:m.addVar(vtype=gp.GRB.INTEGER,lb=accepted_allocations.get(key,0),ub=capacity,name=f'b[{key}]') for key in sorted(pairs)}
        x={(s.id,*key):m.addVar(ub=s.demand.get(key,0),name=f'x[{s.id},{key}]') for s in scenarios for key in sorted(pairs) if s.demand.get(key,0)>0}
        w_trip=defaultdict(list);w_group=defaultdict(list);w_visit=defaultdict(list)
        b_trip=defaultdict(list);b_visit=defaultdict(list)
        for (g,k,v),var in w.items():
            w_trip[k].append((v,var));w_group[g].append(var);w_visit[k,v].append(var)
        for (k,u,v),var in b.items():
            b_trip[k].append((u,v,var));b_visit[k,u].append(var);b_visit[k,v].append(var)
        objective=gp.LinExpr()
        for (g,k,v),var in w.items():
            group=compatible[g,k,v];visit=trips[k].visits[v-1]
            expected_cost=sum(s.probability*s.kappa.get((k,v),visit.kappa) for s in scenarios)
            objective+=(costs.lateness*max(0,visit.time-group.window_end)+costs.walking*group.stops[visit.stop]+expected_cost)*var
            m.addConstr(var<=group.count*y[trips[k].route,visit.stop],name=f'cp_open_s[{g},{k},{v}]')
        objective+=costs.held_at_centre*gp.quicksum(w0.values())
        for group in classes:
            m.addConstr(gp.quicksum(w_group[group.id])+w0[group.id]==group.count,name=f'cp_demand[{group.id}]')
        for (k,u,v),var in b.items():
            for i in (u,v): m.addConstr(var<=capacity*y[trips[k].route,trips[k].visits[i-1].stop],name=f'cp_open_i[{k},{u},{v},{i}]')
        for s in scenarios:
            for key in sorted(pairs):
                demand=s.demand.get(key,0)
                if not demand: continue
                k,u,v=key;sale=x[s.id,k,u,v]
                m.addConstr(sale<=b[key],name=f'cp_sales[{s.id},{k},{u},{v}]')
                price=sum(s.kappa.get((k,i),trips[k].visits[i-1].kappa) for i in (u,v))
                objective+=s.probability*(costs.instant_revenue*(demand-sale)+price*sale)
        for k,t in trips.items():
            for l in range(len(t.visits)):
                instant=gp.quicksum((int(u<=l<v)+theta*int(v<=l))*var for u,v,var in b_trip[k])
                scheduled=gp.quicksum((int(v>l)+theta*int(v<=l))*var for v,var in w_trip[k])
                m.addConstr(instant+scheduled<=capacity,name=f'cp_capacity[{k},{l}]')
            for v,visit in enumerate(t.visits,1):
                m.addConstr(gp.quicksum(w_visit[k,v])+gp.quicksum(b_visit[k,v])<=visit.handovers,name=f'cp_dwell[{k},{v}]')
        for r in sorted({t.route for t in trips.values()}):
            m.addConstr(gp.quicksum(y[rr,s] for rr,s in route_stops if rr==r)<=stop_limits[r],name=f'cp_stop_limit[{r}]')
        for r,s in mandatory_stops: m.addConstr(y[r,s]==1,name=f'cp_fixed_stop[{r},{s}]')
        if fixed_plan:
            for key,var in w.items():
                if key[1] in frozen_trips: m.addConstr(var==fixed_plan.loads.get(key,0),name=f'cp_frozen_w[{key}]')
            for key,var in b.items():
                if key[0] in frozen_trips: m.addConstr(var==fixed_plan.allocations.get(key,0),name=f'cp_frozen_b[{key}]')
            if any(k in frozen_trips and key not in w for key in fixed_plan.loads for g,k,v in [key]):
                raise ValueError('A frozen scheduled assignment is no longer in the compatible set')
        m.setObjective(objective,gp.GRB.MINIMIZE)
        diagnostics=_solve(m,gp,options,started,output)
        loads={key:round(var.X) for key,var in w.items() if var.X>.5}
        allocations={key:round(var.X) for key,var in b.items() if var.X>.5}
        plan=CapacityPlan({key for key,var in y.items() if var.X>.5},loads,{g:round(var.X) for g,var in w0.items()},allocations,
            {(k,l):sum(n for (g,kk,v),n in loads.items() if kk==k and v>l) for k,t in trips.items() for l in range(len(t.visits))},
            {(k,v):sum(n for (kk,u,vv),n in allocations.items() if kk==k and v in (u,vv)) for k,t in trips.items() for v in range(1,len(t.visits)+1)},
            {key:var.X for key,var in x.items()},diagnostics)
        if output: Path(str(output)+'.solution.json').write_text(json.dumps(plan.as_dict(),indent=2)+'\n')
        return plan
    finally:
        m.dispose();env.dispose()


def solve_assignment(trips: dict[str,Trip], parcels: list[Parcel], plan: CapacityPlan, capacity: int,
        costs=Costs(), preparation=60, accepted_loads=None, options=SolverOptions(time_limit=10), output=None) -> Assignment:
    """Solve AP for uncommitted trips/parcels; caller commits only the next epoch."""
    started=perf_counter();_validate(trips,parcels,capacity,costs,options);_nonnegative(preparation,'preparation')
    accepted_loads=accepted_loads or {}
    for key,n in accepted_loads.items():
        _nonnegative(n,'instant occupancy',True)
        if key[0] not in trips or not 0<=key[1]<len(trips[key[0]].visits): raise ValueError('Unknown occupied segment')
    visits_by_stop=defaultdict(list)
    for k,t in trips.items():
        for v,visit in enumerate(t.visits,1):
            if (t.route,visit.stop) in plan.open_stops: visits_by_stop[visit.stop].append((k,v,visit))
    compatible={(j.id,k,v):j for j in parcels for stop in j.stops for k,v,visit in visits_by_stop[stop]
        if j.ready+preparation<=trips[k].departure and visit.time>=j.window_start}
    gp,env,m=_model('AP',options,output)
    try:
        chi={key:m.addVar(vtype=gp.GRB.BINARY,name=f'chi[{key}]') for key in compatible}
        chi0={j.id:m.addVar(vtype=gp.GRB.BINARY,name=f'chi0[{j.id}]') for j in parcels}
        chi_trip=defaultdict(list);chi_parcel=defaultdict(list);chi_visit=defaultdict(list)
        for (j,k,v),var in chi.items():
            chi_trip[k].append((v,var));chi_parcel[j].append(var);chi_visit[k,v].append(var)
        objective=costs.held_at_centre*gp.quicksum(chi0.values())
        for (j,k,v),var in chi.items():
            parcel=compatible[j,k,v];visit=trips[k].visits[v-1]
            objective+=(costs.lateness*max(0,visit.time-parcel.window_end)+costs.walking*parcel.stops[visit.stop]+visit.kappa)*var
        for j in parcels:
            m.addConstr(gp.quicksum(chi_parcel[j.id])+chi0[j.id]==1,name=f'ap_assignment[{j.id}]')
        for k,t in trips.items():
            for l in range(len(t.visits)):
                profile=plan.profile[k,l];_nonnegative(profile,'scheduled profile',True)
                occupancy=gp.quicksum(var for v,var in chi_trip[k] if v>l)
                m.addConstr(occupancy<=profile,name=f'ap_profile[{k},{l}]')
                m.addConstr(occupancy+accepted_loads.get((k,l),0)<=capacity,name=f'ap_capacity[{k},{l}]')
            for v,visit in enumerate(t.visits,1):
                residual=visit.handovers-plan.instant_handovers.get((k,v),0)
                m.addConstr(gp.quicksum(chi_visit[k,v])<=residual,name=f'ap_dwell[{k},{v}]')
        m.setObjective(objective,gp.GRB.MINIMIZE)
        diagnostics=_solve(m,gp,options,started,output)
        result=Assignment({j:(k,v) for (j,k,v),var in chi.items() if var.X>.5},
                          {j for j,var in chi0.items() if var.X>.5},diagnostics)
        if output: Path(str(output)+'.solution.json').write_text(json.dumps(result.as_dict(),indent=2)+'\n')
        return result
    finally:
        m.dispose();env.dispose()
