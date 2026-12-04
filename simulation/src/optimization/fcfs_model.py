"""One rolling shared-capacity assignment model (manuscript AP_tau).

Only accepted, uncommitted scheduled parcels belong here. The caller supplies
actual fixed commitments and the original FCFS order; no forecast demand or
service-specific capacity allocation is constructed. Visits are one-based and
segments include the final return to the centre (0 through n, inclusive).
"""
from collections import defaultdict
from dataclasses import asdict
import json
import math
from pathlib import Path
from time import perf_counter

from .models import (Assignment, Costs, OptimizationError, Parcel, SolverOptions,
                     Trip, _model, _nonnegative, _validate, solver_parameters)

# Gurobi status codes, used for both backends so that audits read one convention.
OPTIMAL, INFEASIBLE, TIME_LIMIT, INTERRUPTED = 2, 3, 9, 11


def solve_shared_assignment(trips: dict[str, Trip], parcels: list[Parcel], capacity: int,
        costs=Costs(), preparation_seconds=0, fixed_loads=None, fixed_handovers=None,
        no_show_rate=0, now=0, arrival_order=None, incumbent=None,
        options=SolverOptions(), output=None, deviation_objective=False, tie_break='',
        exact_deviation=False, promise_standard=None) -> Assignment:
    """Preserve earlier accepted service lexicographically, then minimize cost.

    ``incumbent`` maps assigned parcel IDs to (trip, visit); omitted parcels are
    held at the centre. A structurally valid ledger made infeasible by a changed
    forecast is ignored. A feasible ledger is a complete MIP start and remains
    available if a time limit expires before Gurobi processes that start.
    ``arrival_order=None`` uses the order of ``parcels``; an explicit order must
    be a permutation of their IDs. Fixed loads may be fractional expectations;
    handovers must be whole counts. Known missed collections are whole loads.

    ``deviation_objective=True`` is the multi-window design: visit times are
    planning arrivals mu_kv with spread ``visit.sigma``, a visit is compatible
    when mu_kv lies in one of the parcel's windows (the earliest such window is
    the promised one), and between the hold indicators and the walking/handover
    cost the model minimizes the sum over assignments of the Scarf upper bound
    on the expected deviation outside the promised window
    (``planning.scarf_deviation``).

    ``tie_break='earliest_window'`` (deviation objective only) adds, below the cost, one pass per parcel in
    arrival order that minimises the rank of its (trip, visit) among its candidates, ranked by promised
    window start, planning arrival mu, trip id and visit. Ranks are distinct integers per parcel and each
    pass is held at its optimum, so the plan is unique: every solver returns the same one.

    ``exact_deviation=True`` (deviation objective, SCIP backend; planning_objective ``dro_exact``) replaces
    the sum of per-parcel Scarf bounds by the exact worst-case expected total miss
    sum_kv sup_P E sum_j chi_jkv dist(T_kv, promised window), over all arrival distributions with the
    visit's mean and variance (``planning.visit_worst_case``). Where every candidate of a visit has the
    same promised window the term is linear (count times ``planning.window_worst_case``); where windows
    differ, the exact value of every count vector allowed by the handover limit is tabulated
    (``planning.visit_worst_case``) and selected by binary pattern variables, so the model stays linear.

    ``promise_standard=theta`` (deviation objective, either backend; planning_objective ``promise_standard``)
    imposes the standard as a constraint instead of minimizing the miss: a candidate (j, k, v) is admitted only
    when the parcel's own worst-case expected miss ``planning.window_worst_case(mu_kv, sigma_kv, promised window)``
    is at most theta seconds. The hierarchy is then holds, walking and handover cost, the total of the parcels'
    worst-case misses, and the tie-break. Each parcel's worst case is taken over all distributions of its own
    visit's arrival, so the joint distribution of different visits does not enter.
    """
    started = perf_counter()
    _validate(trips, parcels, capacity, costs, options)
    _nonnegative(preparation_seconds, 'preparation_seconds')
    _nonnegative(no_show_rate, 'no_show_rate')
    if no_show_rate > 1:
        raise ValueError('no_show_rate must lie in [0,1]')
    if not math.isfinite(now):
        raise ValueError('now must be finite')
    if tie_break not in ('', 'earliest_window'):
        raise ValueError('tie_break must be earliest_window or empty')
    if tie_break and not deviation_objective:
        raise ValueError('tie_break needs the deviation objective (multi-window design)')
    if exact_deviation and not deviation_objective:
        raise ValueError('exact_deviation needs the deviation objective (multi-window design)')
    if exact_deviation and options.solver != 'scip':
        raise ValueError('exact_deviation is implemented for the SCIP backend only')
    standard = promise_standard is not None
    if standard:
        if not deviation_objective or exact_deviation:
            raise ValueError('promise_standard needs the deviation objective and excludes exact_deviation')
        if isinstance(promise_standard, bool) or not isinstance(promise_standard, (int, float)) or not (
                promise_standard >= 0) or math.isnan(promise_standard):
            raise ValueError('promise_standard must be a nonnegative number of seconds')
    fixed_loads = {} if fixed_loads is None else dict(fixed_loads)
    fixed_handovers = {} if fixed_handovers is None else dict(fixed_handovers)
    parcel_by_id = {parcel.id: parcel for parcel in parcels}
    order = list(parcel_by_id) if arrival_order is None else list(arrival_order)
    if len(order) != len(parcel_by_id) or set(order) != set(parcel_by_id):
        raise ValueError('arrival_order must contain each parcel ID exactly once')

    for resources, label, first, integer in ((fixed_loads, 'fixed load', 0, False),
                                            (fixed_handovers, 'fixed handover', 1, True)):
        for key, value in resources.items():
            if (not isinstance(key, tuple) or len(key) != 2 or key[0] not in trips
                    or not isinstance(key[1], int) or isinstance(key[1], bool)
                    or not first <= key[1] <= len(trips[key[0]].visits)):
                raise ValueError(f'Unknown {label} resource: {key}')
            _nonnegative(value, label, integer)
    residual_loads = {(k, segment): max(0, capacity - fixed_loads.get((k, segment), 0))
                      for k, trip in trips.items() for segment in range(len(trip.visits) + 1)}
    residual_handovers = {(k, v): max(0, visit.handovers - fixed_handovers.get((k, v), 0))
                          for k, trip in trips.items() for v, visit in enumerate(trip.visits, 1)}
    compatible = {}
    deviation, promised, risk = {}, {}, {}
    outside_standard = 0  # candidates removed by the promise standard
    if deviation_objective:
        from .planning import booking_windows, promised_window, scarf_bounds, window_worst_case
        for parcel in parcels:
            for a, b in booking_windows(parcel):
                if not (math.isfinite(a) and math.isfinite(b) and parcel.window_start <= a <= b <= parcel.window_end):
                    raise ValueError(f'{parcel.id}: booking window outside its span')
        from .models import PlannedVisit
        for k, trip in trips.items():
            for visit in trip.visits:
                if not isinstance(visit, PlannedVisit):
                    raise ValueError(f'{k}: the deviation objective needs planning visits with sigma')
                if not math.isfinite(visit.sigma) or visit.sigma < 0:
                    raise ValueError(f'{k}: invalid planning arrival spread')
    for parcel in parcels:
        for k, trip in trips.items():
            if max(parcel.ready, now) + preparation_seconds > trip.departure:
                continue
            for v, visit in enumerate(trip.visits, 1):
                if deviation_objective:
                    if visit.handovers <= 0 or visit.stop not in parcel.stops:
                        continue
                    window = promised_window(parcel, visit.time, visit.stop)
                    if window is None:
                        continue
                    own = window_worst_case(visit.time, visit.sigma, *window)
                    if standard and own > promise_standard + 1e-9:
                        outside_standard += 1
                        continue
                    risk[parcel.id, k, v] = own
                    compatible[parcel.id, k, v] = costs.walking * parcel.stops[visit.stop] + visit.kappa
                    deviation[parcel.id, k, v] = scarf_bounds(visit.time, visit.sigma, *window)
                    promised[parcel.id, k, v] = window
                elif (visit.handovers > 0 and visit.stop in parcel.stops
                        and parcel.window_start <= visit.time <= parcel.window_end):
                    compatible[parcel.id, k, v] = costs.walking * parcel.stops[visit.stop] + visit.kappa

    rank = {}
    if tie_break:
        candidates = defaultdict(list)
        for (identifier, k, v) in compatible:
            candidates[identifier].append((promised[identifier, k, v][0], trips[k].visits[v - 1].time, k, v))
        for identifier, keys in candidates.items():
            for position, (_, _, k, v) in enumerate(sorted(keys)):
                rank[identifier, k, v] = position

    def feasible(assignments):
        loads = defaultdict(float)
        handovers = defaultdict(int)
        for identifier, (k, v) in assignments.items():
            if (identifier, k, v) not in compatible:
                return False
            handovers[k, v] += 1
            for segment in range(len(trips[k].visits) + 1):
                loads[k, segment] += 1 if segment < v else no_show_rate
        return (all(load <= residual_loads[key] + 1e-8 for key, load in loads.items())
                and all(count <= residual_handovers[key] for key, count in handovers.items()))

    def worst_case(assignments):
        """Exact worst-case expected total miss of a plan (planning.visit_worst_case per visit)."""
        from .planning import visit_worst_case
        counts = defaultdict(lambda: defaultdict(int))
        for identifier, (k, v) in assignments.items():
            counts[k, v][promised[identifier, k, v]] += 1
        return sum(visit_worst_case(trips[k].visits[v - 1].time, trips[k].visits[v - 1].sigma, c)
                   for (k, v), c in counts.items())

    def deviation_value(assignments):
        if exact_deviation:
            return worst_case(assignments)
        return sum(sum(deviation[identifier, k, v]) for identifier, (k, v) in assignments.items())

    def objective_vector(assignments):
        if deviation_objective:
            cost = sum(compatible[identifier, k, v] for identifier, (k, v) in assignments.items())
            own = sum(risk[identifier, k, v] for identifier, (k, v) in assignments.items())
            return [int(identifier not in assignments) for identifier in order] + (
                [cost, own] if standard else [deviation_value(assignments), cost]) + (
                [rank[(identifier,) + assignments[identifier]] if identifier in assignments else 0 for identifier in order]
                if tie_break else [])
        return [int(identifier not in assignments) for identifier in order] + [
            sum(compatible[identifier, k, v] for identifier, (k, v) in assignments.items())]

    supplied = None if incumbent is None else dict(incumbent)
    if supplied is not None:
        for identifier, target in supplied.items():
            if (identifier not in parcel_by_id or not isinstance(target, (tuple, list)) or len(target) != 2
                    or target[0] not in trips or not isinstance(target[1], int)
                    or isinstance(target[1], bool) or not 1 <= target[1] <= len(trips[target[0]].visits)):
                raise ValueError(f'Invalid incumbent assignment for {identifier}')
        supplied = {identifier: tuple(target) for identifier, target in supplied.items()}
    incumbent_feasible = supplied is not None and feasible(supplied)
    if options.solver == 'scip':
        return _solve_scip(trips, parcel_by_id, order, compatible, deviation, promised, residual_loads,
                           residual_handovers, no_show_rate, costs, supplied, incumbent_feasible, feasible,
                           objective_vector, options, output, started, deviation_objective,
                           rank if tie_break else None, exact_deviation, worst_case,
                           dict(theta=float(promise_standard), risk=risk, outside=outside_standard) if standard else None)
    standard_record = dict(theta=float(promise_standard), risk=risk, outside=outside_standard) if standard else None
    gp, env, model = _model('AP_shared_fcfs', options, output)
    try:
        chi = {key: model.addVar(vtype=gp.GRB.BINARY, name=f'chi[{key[0]},{key[1]},{key[2]}]')
               for key in compatible}
        held = {identifier: model.addVar(vtype=gp.GRB.BINARY, name=f'chi0[{identifier}]') for identifier in order}
        by_parcel = defaultdict(list)
        by_trip = defaultdict(list)
        by_visit = defaultdict(list)
        for (identifier, k, v), variable in chi.items():
            by_parcel[identifier].append(variable)
            by_trip[k].append((v, variable))
            by_visit[k, v].append(variable)
        for identifier in order:
            model.addConstr(gp.quicksum(by_parcel[identifier]) + held[identifier] == 1,
                            name=f'ap_assignment[{identifier}]')
        for k, trip in trips.items():
            for segment in range(len(trip.visits) + 1):
                occupancy = gp.quicksum((1 if segment < v else no_show_rate) * variable
                                        for v, variable in by_trip[k])
                model.addConstr(occupancy <= residual_loads[k, segment], name=f'ap_capacity[{k},{segment}]')
            for v in range(1, len(trip.visits) + 1):
                model.addConstr(gp.quicksum(by_visit[k, v]) <= residual_handovers[k, v],
                                name=f'ap_dwell[{k},{v}]')
        shift = 1 if deviation_objective else 0
        lift = len(order) if tie_break else 0  # tie-break passes sit below the cost pass
        for index, identifier in enumerate(order):
            model.setObjectiveN(held[identifier], index, priority=len(order) - index + shift + lift,
                                abstol=0, reltol=0, name=f'hold[{identifier}]')
            # Binary service promises must be solved exactly even when the caller
            # allows a nonzero gap on the final monetary objective.
            objective_env = model.getMultiobjEnv(index)
            objective_env.setParam('MIPGap', 0)
            objective_env.setParam('MIPGapAbs', 0)
        if standard:
            # Promise standard: the cost is the decision objective (exact), the miss total only breaks its ties.
            model.setObjectiveN(gp.quicksum(compatible[key] * variable for key, variable in chi.items()),
                                len(order), priority=1 + lift, abstol=0, reltol=0, name='walking_handover_cost')
            model.setObjectiveN(gp.quicksum(risk[key] * variable for key, variable in chi.items()),
                                len(order) + 1, priority=lift, abstol=0, reltol=0, name='promise_risk')
            for index in (len(order), len(order) + 1):
                objective_env = model.getMultiobjEnv(index)
                objective_env.setParam('MIPGap', 0)
                objective_env.setParam('MIPGapAbs', 0)
        elif deviation_objective:
            model.setObjectiveN(gp.quicksum(sum(deviation[key]) * variable for key, variable in chi.items()),
                                len(order), priority=1 + lift, abstol=0, reltol=0, name='arrival_deviation_bound')
            objective_env = model.getMultiobjEnv(len(order))
            objective_env.setParam('MIPGap', 0)
            objective_env.setParam('MIPGapAbs', 0)
        if not standard:
            model.setObjectiveN(gp.quicksum(compatible[key] * variable for key, variable in chi.items()),
                                len(order) + shift, priority=lift, abstol=0, reltol=0, name='walking_handover_cost')
        if tie_break:
            by_parcel_key = defaultdict(list)
            for key, variable in chi.items():
                by_parcel_key[key[0]].append((key, variable))
            for position, identifier in enumerate(order):
                index = len(order) + shift + 1 + position
                model.setObjectiveN(gp.quicksum(rank[key] * variable for key, variable in by_parcel_key[identifier]),
                                    index, priority=lift - 1 - position, abstol=0, reltol=0,
                                    name=f'tie_break[{identifier}]')
                objective_env = model.getMultiobjEnv(index)
                objective_env.setParam('MIPGap', 0)
                objective_env.setParam('MIPGapAbs', 0)
        model.ModelSense = gp.GRB.MINIMIZE
        if incumbent_feasible:
            for (identifier, k, v), variable in chi.items():
                variable.Start = int(supplied.get(identifier) == (k, v))
            for identifier, variable in held.items():
                variable.Start = int(identifier not in supplied)
        model.update()
        if output:
            suffix = '.gz' if options.compress_models else ''
            model.write(str(output) + '.lp' + suffix)
            model.write(str(output) + '.mps' + suffix)
        build_seconds = perf_counter() - started
        try:
            model.optimize()
        except gp.GurobiError as exc:
            if output:
                Path(str(output) + '.json').write_text(json.dumps(
                    dict(error_code=exc.errno, message=str(exc), model='AP_shared_fcfs'), indent=2) + '\n')
            raise OptimizationError(f'AP_shared_fcfs: Gurobi failed: {exc}') from exc

        assignments = None
        source = None
        if model.SolCount:
            assignments = {identifier: (k, v) for (identifier, k, v), variable in chi.items() if variable.X > .5}
            if not feasible(assignments):
                raise OptimizationError('AP_shared_fcfs: solver incumbent failed shared-resource validation')
            source = 'solver'
        # Even a nanosecond time limit may expire before a valid MIP start is
        # loaded. Retain the actual supplied ledger, never invent a fallback.
        if incumbent_feasible and model.Status == gp.GRB.TIME_LIMIT:
            if assignments is None or objective_vector(supplied) < objective_vector(assignments):
                assignments = dict(supplied)
                source = 'supplied_incumbent'
        vector = objective_vector(assignments) if assignments is not None else None
        diagnostics = dict(model='AP_shared_fcfs', policy='shared_fcfs_v1', status=int(model.Status),
            solutions=int(model.SolCount), feasible_incumbent=assignments is not None,
            incumbent_supplied=supplied is not None, incumbent_feasible=incumbent_feasible,
            solution_source=source,
            objective=vector[len(order) + (0 if standard else shift)] if vector is not None else None,
            objective_vector=vector, arrival_order=order,
            objective_names=[f'hold[{identifier}]' for identifier in order] + ['walking_handover_cost'],
            objective_priorities=list(range(len(order), -1, -1)),
            # ObjBound, ObjBoundC and MIPGap are unsupported for multi-objective
            # models. One scalar bound would not describe the hierarchy anyway.
            bound=None, gap=None, runtime_seconds=model.Runtime, build_seconds=build_seconds,
            variables=model.NumVars, constraints=model.NumConstrs,
            solver_version=list(gp.gurobi.version()), parameters=solver_parameters(options))
        if deviation_objective:
            # Every lexicographic pass (each hold, the deviation bound, the cost) must be proven optimal;
            # a pass ended by a time limit is recorded and fails the run audit.
            passes = []
            for number in range(model.NumObjPasses if model.SolCount else 0):
                model.Params.ObjPassNumber = number
                passes.append(dict(pass_number=number, status=int(model.ObjPassNStatus),
                                   runtime_seconds=model.ObjPassNRuntime))
            optimal = bool(passes) and model.Status == gp.GRB.OPTIMAL and all(x['status'] == gp.GRB.OPTIMAL for x in passes)
            diagnostics.update(objective_passes=passes, all_passes_optimal=optimal,
                               non_optimal_passes=[x['pass_number'] for x in passes if x['status'] != gp.GRB.OPTIMAL])
            names = [f'hold[{identifier}]' for identifier in order] + (
                ['walking_handover_cost', 'promise_risk'] if standard else ['arrival_deviation_bound', 'walking_handover_cost'])
            diagnostics.update(policy='shared_fcfs_dro_v1', objective_names=names,
                               objective_priorities=list(range(len(order) + 1, -1, -1)),
                               compatible_pairs=len(compatible))
            if tie_break:
                diagnostics.update(tie_break=tie_break,
                    objective_names=names + [f'tie_break[{identifier}]' for identifier in order],
                    objective_priorities=list(range(2 * len(order) + 1, -1, -1)),
                    tie_break_rule='per parcel in arrival order: rank of (promised window start, mu, trip id, visit)')
            if assignments is not None:
                chosen = [(identifier, k, v) for identifier, (k, v) in sorted(assignments.items())]
                walking = sum(costs.walking * parcel_by_id[j].stops[trips[k].visits[v - 1].stop] for j, k, v in chosen)
                diagnostics.update(
                    objective_components=dict(
                        held=sum(identifier not in assignments for identifier in order),
                        arrival_deviation_bound_seconds=sum(sum(deviation[key]) for key in chosen),
                        late_bound_seconds=sum(deviation[key][0] for key in chosen),
                        early_bound_seconds=sum(deviation[key][1] for key in chosen),
                        walking_cost=walking,
                        extra_walking_metres=sum(parcel_by_id[j].stops[trips[k].visits[v - 1].stop] for j, k, v in chosen),
                        handover_cost=sum(trips[k].visits[v - 1].kappa for j, k, v in chosen),
                        walking_handover_cost=sum(compatible[key] for key in chosen),
                        mid_route_assignments=sum(1 < v < len(trips[k].visits) for j, k, v in chosen)),
                    promised_windows={j: list(promised[j, k, v]) for j, k, v in chosen},
                    assignment_moments={j: dict(trip=k, visit=v, stop=trips[k].visits[v - 1].stop,
                        mu=trips[k].visits[v - 1].time, sigma=trips[k].visits[v - 1].sigma,
                        late_bound=deviation[j, k, v][0], early_bound=deviation[j, k, v][1]) for j, k, v in chosen})
            if standard:
                _standard_diagnostics(diagnostics, standard_record, assignments, worst_case)
        if output:
            Path(str(output) + '.json').write_text(json.dumps(diagnostics, indent=2, allow_nan=False) + '\n')
        if assignments is None:
            raise OptimizationError(f'AP_shared_fcfs: status {model.Status}, no feasible incumbent')
        result = Assignment(assignments, set(parcel_by_id) - set(assignments), diagnostics)
        if output:
            Path(str(output) + '.solution.json').write_text(json.dumps(result.as_dict(), indent=2, allow_nan=False) + '\n')
        return result
    finally:
        model.dispose()
        env.dispose()


def _exact_deviation_terms(model, trips, chi, promised, residual_handovers, auxiliary):
    """Objective terms of the exact worst-case miss, as a linear model.

    Returns (terms, patterns): terms maps variable references to objective coefficients, ('chi', j, k, v)
    for visits whose candidates share one promised window and ('aux', name) for pattern variables;
    patterns maps each visit with mixed windows to (windows, count vectors, pattern variables, candidate keys
    per window), from which a complete starting solution is derived (`_pattern_values`).

    One window: f = X dist(t, window) is positively homogeneous in the count X, so phi = X times the closed
    form (planning.window_worst_case). Mixed windows: phi depends on the vector of counts per window, which
    the handover limit bounds, so every feasible count vector X is tabulated with its exact value
    planning.visit_worst_case(X) (the moment dual; see that function) and a binary y_X selects one vector,
    with sum_X y_X = 1 and sum_X X_w y_X = sum of chi over the candidates promised window w. Because the
    selected vector is forced to equal the actual counts, the objective sum_X phi(X) y_X equals phi exactly.
    """
    import itertools
    from .planning import visit_worst_case, window_worst_case
    by_visit = defaultdict(list)
    for key in chi:
        by_visit[key[1], key[2]].append(key)
    terms, patterns = {}, {}
    for (k, v), keys in sorted(by_visit.items()):
        mu, sigma = trips[k].visits[v - 1].time, trips[k].visits[v - 1].sigma
        if sigma == 0:
            continue  # every promised window contains mu: no miss
        groups = defaultdict(list)
        for key in keys:
            groups[promised[key]].append(key)
        if len(groups) == 1:
            (window, members), = groups.items()
            value = window_worst_case(mu, sigma, *window)
            terms.update({('chi',) + key: value for key in members})
            continue
        windows = sorted(groups)
        limit = min(residual_handovers[k, v], len(keys))
        vectors = [x for x in itertools.product(*(range(min(len(groups[w]), limit) + 1) for w in windows))
                   if sum(x) <= limit]
        y = []
        for index, x in enumerate(vectors):
            variable = model.addVar(name=f'pattern[{k},{v},{index}]', vtype='B')
            auxiliary[variable.name] = variable
            y.append(variable)
            value = visit_worst_case(mu, sigma, dict(zip(windows, x)))
            if value:
                terms[('aux', variable.name)] = value
        model.addCons(sum(y) == 1, name=f'pattern_choice[{k},{v}]')
        for position, window in enumerate(windows):
            model.addCons(sum(x[position] * variable for x, variable in zip(vectors, y))
                          == sum(chi[key] for key in groups[window]), name=f'pattern_count[{k},{v},{position}]')
        patterns[k, v] = (windows, vectors, y, {w: list(groups[w]) for w in windows})
    return terms, patterns


def _pattern_values(patterns, chi, values):
    """Set the pattern variables of a starting solution to the counts its assignment implies.

    SCIP accepts only complete starting solutions here, and the pattern of a visit is determined by the
    assignment: the vector of parcels per promised window. A start whose counts exceed the handover limit
    is infeasible anyway; it gets no pattern and SCIP discards it."""
    for windows, vectors, y, members in patterns.values():
        counts = tuple(int(round(sum(values[chi[key].name] for key in members[w]))) for w in windows)
        for x, variable in zip(vectors, y):
            values[variable.name] = float(x == counts)


def _standard_diagnostics(diagnostics, standard, assignments, worst_case):
    """Record the promise standard and the miss it leaves (per parcel and, for comparison, the plan's joint
    worst case rho of Proposition 1)."""
    diagnostics.update(deviation_objective='promise_standard', promise_standard_seconds=standard['theta'],
                       candidates_outside_standard=standard['outside'])
    if assignments is None:
        return
    own = [standard['risk'][(j,) + tuple(target)] for j, target in assignments.items()]
    diagnostics['objective_components'].update(
        promise_risk_seconds=sum(own), max_promise_risk_seconds=max(own, default=0.0),
        arrival_deviation_worst_case_seconds=worst_case(assignments))
    for j, moments in diagnostics.get('assignment_moments', {}).items():
        moments['worst_case_miss'] = standard['risk'][j, moments['trip'], moments['visit']]



def _scip_status(model):
    status = model.getStatus()
    if status in ('optimal', 'gaplimit'):
        return OPTIMAL
    if status == 'infeasible':
        return INFEASIBLE
    if status == 'timelimit':
        return TIME_LIMIT
    return INTERRUPTED


def _solve_scip(trips, parcel_by_id, order, compatible, deviation, promised, residual_loads, residual_handovers,
                no_show_rate, costs, supplied, incumbent_feasible, feasible, objective_vector, options, output,
                started, deviation_objective, rank=None, exact_deviation=False, worst_case=None, standard=None):
    """The same formulation as the Gurobi branch, with the hierarchical objective emulated by sequential solves.

    Gurobi solves a hierarchical model pass by pass in decreasing priority; after each pass with
    ObjNAbsTol = ObjNRelTol = 0 the objective is held at its optimum z (constraint obj <= z) and the next
    objective is minimized. Here each pass is one SCIP solve of the same constraints plus the constraints
    of the earlier passes. Hold and deviation passes use a zero gap, the final cost pass the configured gap,
    as in the Gurobi branch. The time limit is shared by all passes; a pass ended by it stops the hierarchy
    and keeps the best solution found so far, as Gurobi does. Each pass is warm-started with the previous
    pass's solution (feasible by construction) and the first with the supplied incumbent when feasible.
    """
    try:
        import pyscipopt
    except ImportError as exc:
        raise OptimizationError('Install pyscipopt (simulation/requirements-optimization.txt) to use SCIP') from exc
    model = pyscipopt.Model('AP_shared_fcfs')
    model.hideOutput(True)
    model.setParam('randomization/randomseedshift', int(options.seed))
    model.setParam('limits/absgap', 0.0)
    chi = {key: model.addVar(name=f'chi[{key[0]},{key[1]},{key[2]}]', vtype='B') for key in compatible}
    held = {identifier: model.addVar(name=f'chi0[{identifier}]', vtype='B') for identifier in order}
    by_parcel, by_trip, by_visit = defaultdict(list), defaultdict(list), defaultdict(list)
    for (identifier, k, v), variable in chi.items():
        by_parcel[identifier].append(variable)
        by_trip[k].append((v, variable))
        by_visit[k, v].append(variable)
    constraints = 0
    for identifier in order:
        model.addCons(pyscipopt.quicksum(by_parcel[identifier]) + held[identifier] == 1,
                      name=f'ap_assignment[{identifier}]')
        constraints += 1
    for k, trip in trips.items():
        for segment in range(len(trip.visits) + 1):
            model.addCons(pyscipopt.quicksum((1 if segment < v else no_show_rate) * variable
                                             for v, variable in by_trip[k]) <= residual_loads[k, segment],
                          name=f'ap_capacity[{k},{segment}]')
            constraints += 1
        for v in range(1, len(trip.visits) + 1):
            model.addCons(pyscipopt.quicksum(by_visit[k, v]) <= residual_handovers[k, v], name=f'ap_dwell[{k},{v}]')
            constraints += 1
    # Objectives in decreasing priority: (name, coefficients by variable key, exact pass?).
    objectives = [(f'hold[{identifier}]', {('chi0', identifier): 1.0}, True) for identifier in order]
    auxiliary, mixed_visits, patterns = {}, [], {}
    if deviation_objective and exact_deviation:
        terms, patterns = _exact_deviation_terms(model, trips, chi, promised, residual_handovers, auxiliary)
        mixed_visits = sorted(patterns)
        constraints += sum(1 + len({promised[key] for key in chi if key[1:] == visit}) for visit in mixed_visits)
        objectives.append(('arrival_deviation_worst_case', terms, True))
    elif standard is not None:
        # Promise standard: cost first (exact, lower passes follow), the parcels' worst-case misses break its ties.
        objectives.append(('walking_handover_cost', {('chi',) + key: compatible[key] for key in chi}, True))
        objectives.append(('promise_risk', {('chi',) + key: standard['risk'][key] for key in chi}, True))
    elif deviation_objective:
        objectives.append(('arrival_deviation_bound', {('chi',) + key: sum(deviation[key]) for key in chi}, True))
    if standard is None:
        objectives.append(('walking_handover_cost', {('chi',) + key: compatible[key] for key in chi}, False))
    for identifier in (order if rank is not None else []):
        objectives.append((f'tie_break[{identifier}]',
                           {('chi',) + key: float(rank[key]) for key in chi if key[0] == identifier}, True))
    variable = lambda ref: (held[ref[1]] if ref[0] == 'chi0' else auxiliary[ref[1]] if ref[0] == 'aux'
                            else chi[ref[1:]])
    variables = list(chi.items()) + [(('chi0', i), x) for i, x in held.items()] + [
        (('aux', variable.name), variable) for _, _, y, _ in patterns.values() for variable in y]
    if output:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        written = Path(str(output) + '.scip.mps')
        model.writeProblem(str(written), verbose=False)
        if options.compress_models:
            import gzip
            Path(str(written) + '.gz').write_bytes(gzip.compress(written.read_bytes(), mtime=0))
            written.unlink()
        Path(str(output) + '.objectives.json').write_text(json.dumps([dict(
            name=name, priority=len(objectives) - 1 - index, abstol=0, reltol=0, mip_gap=0 if exact else options.mip_gap,
            coefficients={variable(ref).name: c for ref, c in sorted(terms.items(), key=lambda t: variable(t[0]).name) if c})
            for index, (name, terms, exact) in enumerate(objectives)], indent=1, allow_nan=False) + '\n')
    build_seconds = perf_counter() - started
    values = None  # variable name -> value of the best solution so far
    if incumbent_feasible:
        values = {f'chi[{i},{k},{v}]': float(supplied.get(i) == (k, v)) for (i, k, v) in chi}
        values.update({f'chi0[{i}]': float(i not in supplied) for i in held})
        _pattern_values(patterns, chi, values)
    passes, status, solutions = [], OPTIMAL, 0
    solve_started = perf_counter()
    for number, (name, terms, exact) in enumerate(objectives):
        remaining = options.time_limit - (perf_counter() - solve_started)
        if remaining <= 0:
            status = TIME_LIMIT
            break
        model.freeTransform()
        expression = pyscipopt.quicksum(c * variable(ref) for ref, c in terms.items() if c)
        model.setObjective(expression, 'minimize')
        model.setParam('limits/time', remaining)
        model.setParam('limits/gap', 0.0 if exact else float(options.mip_gap))
        if values is not None:
            start = model.createSol()
            for _, x in variables:
                model.setSolVal(start, x, values[x.name])
            model.addSol(start)
        pass_started = perf_counter()
        model.optimize()
        pass_status = _scip_status(model)
        passes.append(dict(pass_number=number, status=pass_status, runtime_seconds=perf_counter() - pass_started))
        solutions = model.getNSols()
        if solutions:
            best = model.getBestSol()
            values = {x.name: model.getSolVal(best, x) for _, x in variables}
            optimum = model.getSolObjVal(best)
        if pass_status != OPTIMAL or not solutions:
            status = pass_status if solutions or pass_status != OPTIMAL else INFEASIBLE
            break
        # Hold this objective at its optimum for the lower priorities (ObjNAbsTol = ObjNRelTol = 0).
        model.freeTransform()
        model.addCons(expression <= optimum, name=f'pass[{number}]')
    runtime = perf_counter() - solve_started

    assignments = source = None
    if values is not None and solutions:
        assignments = {i: (k, v) for (i, k, v) in chi if values[f'chi[{i},{k},{v}]'] > .5}
        if not feasible(assignments):
            raise OptimizationError('AP_shared_fcfs: solver incumbent failed shared-resource validation')
        source = 'solver'
    if incumbent_feasible and status == TIME_LIMIT:
        if assignments is None or objective_vector(supplied) < objective_vector(assignments):
            assignments, source = dict(supplied), 'supplied_incumbent'
    vector = objective_vector(assignments) if assignments is not None else None
    version = ['scip', str(model.version()), 'pyscipopt', pyscipopt.__version__]
    diagnostics = dict(model='AP_shared_fcfs', policy='shared_fcfs_v1', status=int(status),
        solutions=int(solutions), feasible_incumbent=assignments is not None,
        incumbent_supplied=supplied is not None, incumbent_feasible=incumbent_feasible,
        solution_source=source,
        objective=vector[len(order) + (1 if deviation_objective and standard is None else 0)] if vector is not None else None,
        objective_vector=vector, arrival_order=order,
        objective_names=[f'hold[{identifier}]' for identifier in order] + ['walking_handover_cost'],
        objective_priorities=list(range(len(order), -1, -1)),
        bound=None, gap=None, runtime_seconds=runtime, build_seconds=build_seconds,
        variables=len(variables), constraints=constraints,
        solver_version=version, parameters=solver_parameters(options), solver='scip',
        lexicographic='sequential solves, each pass held at its optimum (abstol = reltol = 0)')
    if deviation_objective:
        optimal = len(passes) == len(objectives) and all(x['status'] == OPTIMAL for x in passes)
        diagnostics.update(objective_passes=passes, all_passes_optimal=optimal,
                           non_optimal_passes=[x['pass_number'] for x in passes if x['status'] != OPTIMAL])
        deviation_name = 'arrival_deviation_worst_case' if exact_deviation else 'arrival_deviation_bound'
        names = [f'hold[{identifier}]' for identifier in order] + (
            ['walking_handover_cost', 'promise_risk'] if standard is not None else [deviation_name, 'walking_handover_cost'])
        if exact_deviation:
            diagnostics.update(deviation_objective='exact_worst_case', mixed_window_visits=len(mixed_visits),
                               variables=len(variables) + len(auxiliary))
        diagnostics.update(policy='shared_fcfs_dro_v1', objective_names=names,
                           objective_priorities=list(range(len(order) + 1, -1, -1)),
                           compatible_pairs=len(compatible))
        if rank is not None:
            diagnostics.update(tie_break='earliest_window',
                objective_names=names + [f'tie_break[{identifier}]' for identifier in order],
                objective_priorities=list(range(2 * len(order) + 1, -1, -1)),
                tie_break_rule='per parcel in arrival order: rank of (promised window start, mu, trip id, visit)')
        if assignments is not None:
            chosen = [(identifier, k, v) for identifier, (k, v) in sorted(assignments.items())]
            walking = sum(costs.walking * parcel_by_id[j].stops[trips[k].visits[v - 1].stop] for j, k, v in chosen)
            diagnostics.update(
                objective_components=dict(
                    held=sum(identifier not in assignments for identifier in order),
                    arrival_deviation_bound_seconds=sum(sum(deviation[key]) for key in chosen),
                    late_bound_seconds=sum(deviation[key][0] for key in chosen),
                    early_bound_seconds=sum(deviation[key][1] for key in chosen),
                    walking_cost=walking,
                    extra_walking_metres=sum(parcel_by_id[j].stops[trips[k].visits[v - 1].stop] for j, k, v in chosen),
                    handover_cost=sum(trips[k].visits[v - 1].kappa for j, k, v in chosen),
                    walking_handover_cost=sum(compatible[key] for key in chosen),
                    mid_route_assignments=sum(1 < v < len(trips[k].visits) for j, k, v in chosen),
                    **({'arrival_deviation_worst_case_seconds': worst_case(assignments)} if exact_deviation else {})),
                promised_windows={j: list(promised[j, k, v]) for j, k, v in chosen},
                assignment_moments={j: dict(trip=k, visit=v, stop=trips[k].visits[v - 1].stop,
                    mu=trips[k].visits[v - 1].time, sigma=trips[k].visits[v - 1].sigma,
                    late_bound=deviation[j, k, v][0], early_bound=deviation[j, k, v][1]) for j, k, v in chosen})
        if standard is not None:
            _standard_diagnostics(diagnostics, standard, assignments, worst_case)
    if output:
        Path(str(output) + '.json').write_text(json.dumps(diagnostics, indent=2, allow_nan=False) + '\n')
    if assignments is None:
        raise OptimizationError(f'AP_shared_fcfs: status {status}, no feasible incumbent')
    result = Assignment(assignments, set(parcel_by_id) - set(assignments), diagnostics)
    if output:
        Path(str(output) + '.solution.json').write_text(json.dumps(result.as_dict(), indent=2, allow_nan=False) + '\n')
    return result
