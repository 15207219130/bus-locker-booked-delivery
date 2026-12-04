"""Live recipient notifications from an arrival forecaster and a lead-time rule (manuscript Section 4.3).

A recipient planned for visit v of trip k is told to leave at n = t_hat(tau) - L - omega, where t_hat is
the forecast arrival of the chosen forecaster (TT timetable, TD timetable plus current delay, LF the
learned model), L the lead time and omega the walking time. The first notice is issued when the
forecast arrival is within the notification horizon; while the recipient has not left, the notice is
refreshed whenever the forecast moves by more than the tolerance. Recipients keep the same
behavioural scatter around the told time as under the plan-time rule.
"""
import json
import math
from pathlib import Path

import traci

from eta_capture import EtaCapture, baseline_forecasts

FORECASTERS = ('TT', 'TD', 'LF')
LEAD_HORIZON_MIN = 5  # the leave time is fixed by the last notice before leaving, a few minutes out


def lead_from_quantile(leads, forecaster, quantile, horizon_min=LEAD_HORIZON_MIN):
    """Lead time (s) for a target miss rate 1-q: the q-quantile of forecast minus realized arrival, floored at zero."""
    table = leads['quantiles'][forecaster][str(horizon_min)]
    key = f'{quantile:g}'
    if key not in table:
        raise ValueError(f'No lead calibrated for quantile {quantile} of {forecaster} at {horizon_min} min')
    return max(0.0, float(table[key]))


def notification_decision(record, forecast, now, horizon, tolerance):
    """'notify' for a first notice, 'update' when the forecast moved beyond the tolerance, else None."""
    if forecast is None or record['inserted']:
        return None
    if record['notified_at'] is None:
        return 'notify' if forecast - now <= horizon else None
    return 'update' if abs(forecast - record['predicted_bus_arrival']) > tolerance else None


def leave_time(forecast, lead, offset, walking_seconds, now):
    """Departure from home and the arrival the recipient aims for, given the behavioural offset."""
    target_arrival = forecast - lead + offset
    return max(now, target_arrival - walking_seconds), target_arrival


class LiveForecaster:
    """Arrival forecasts for (trip, stop index) pairs from the running simulation."""

    def __init__(self, meta, operations, forecaster, model_folder=None, root=None):
        if forecaster not in FORECASTERS:
            raise ValueError('forecaster must be TT, TD or LF')
        self.kind, self.meta, self.op = forecaster, meta, operations
        self.capture = EtaCapture(meta, operations, interval=1, horizon_seconds=10 ** 9)
        self.predictor = None
        if forecaster == 'LF':
            from eta_model import ArrivalPredictor
            folder = Path(model_folder)
            if not folder.is_absolute():
                folder = Path(root) / folder
            self.predictor = ArrivalPredictor(folder, meta)
        self.turnaround = operations.settings.minimum_terminal_turnaround_seconds
        self.calls = 0
        self._memo_time, self._memo = None, {}  # forecasts are reused within one tick across recipients

    def forecasts(self, now, pairs):
        """{(bus, stop index): forecast arrival time or None once the visit is over}."""
        self.calls += 1
        if self._memo_time != now:
            self._memo_time, self._memo = now, {}
        pairs = set(pairs)
        result = {pair: self._memo[pair] for pair in pairs if pair in self._memo}
        pending = pairs - set(result)
        if not pending:
            return result
        live = set(traci.vehicle.getIDList())
        wanted = {}
        for bid, index in pending:
            if bid in live and bid not in self.op.exits:
                wanted.setdefault(bid, set()).add(index)
        rows = {(r['bus'], r['target_stop_index']): r for r in self.capture.forecast_rows(now, wanted)} if wanted else {}
        for bid, index in sorted(pending):
            if bid in self.op.exits:
                value = None
            elif bid in live:
                row = rows.get((bid, index))
                value = None if row is None else now + self._eta(row)
            else:
                value = self._before_entry(bid, index, now)
            self._memo[(bid, index)] = result[(bid, index)] = value
        return result

    def _eta(self, row):
        tt, td = baseline_forecasts(row['scheduled_remaining_s'], row['current_delay_s'])
        if self.kind == 'TT':
            return float(tt)
        if self.kind == 'TD':
            return float(td)
        import pandas as pd
        return float(self.predictor.predict(pd.DataFrame([row]))[0])

    def _before_entry(self, bid, index, now):
        """A trip not yet in the network: the timetable (TT), or the timetable shifted by the entry delay
        already known, including the forecast return of the bus from its previous trip plus the turnaround."""
        bus = self.meta['buses'][bid]
        scheduled = bus['stops'][index]['arrival']
        if self.kind == 'TT':
            return max(scheduled, now)
        release = max(bus['depart'] + bus['upstream_delay'], now)
        previous = self.op.duty.predecessor.get(bid)
        if previous and previous not in self.op.exits:
            if previous in traci.vehicle.getIDList():
                last = len(self.meta['buses'][previous]['stops']) - 1
                back = self.forecasts(now, [(previous, last)])[(previous, last)]
                if back is None:
                    back = now
            else:
                back = self._before_entry(previous, len(self.meta['buses'][previous]['stops']) - 1, now)
            release = max(release, back + self.turnaround)
        return scheduled + max(0, release - bus['depart'])


def read_leads(path):
    leads = json.loads(Path(path).read_text())
    if 'quantiles' not in leads:
        raise ValueError('Lead table lacks quantiles')
    return leads
