"""Tables and figures for audited calendar-week parcel-demand experiments."""
from pathlib import Path


def render(output,manifest,rows,totals):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({'figure.dpi':150,'savefig.dpi':300,'font.family':'serif','font.size':11,
        'axes.titlesize':13,'axes.labelsize':12,'xtick.labelsize':10,'ytick.labelsize':10,
        'legend.fontsize':10,'axes.grid':True,'grid.alpha':.3,'lines.linewidth':2})
    output=Path(output);figures=output/'figures';figures.mkdir(exist_ok=True)
    fig,axes=plt.subplots(1,2,figsize=(12,4.5))
    valid=[t for t in totals if t['complete']]
    if valid:
        x=list(range(len(valid)));bus=[t['weekly_bus_delivered'] for t in valid];courier=[t['weekly_courier_delivered'] for t in valid]
        axes[0].bar(x,bus,color='#E63946',label='Bus-locker')
        axes[0].bar(x,courier,bottom=bus,color='#457B9D',label='Courier')
        axes[0].set_xticks(x,[f'{t["multiplier"]:g}×' for t in valid]);axes[0].legend()
    else: axes[0].text(.5,.5,'Full-week totals pending\nAll seven dates must pass',ha='center',va='center',transform=axes[0].transAxes)
    axes[0].set(xlabel='Parcel-demand multiplier',ylabel='Delivered parcels in seven service days',title='Weekly delivery totals')
    dates=[d['date'] for d in manifest['calendar']]
    for level,color in zip(manifest['config']['levels'],['#2A9D8F','#E63946','#1D3557']):
        selected={r['date']:r for r in rows if r['level']==level and r['passed']}
        y=[selected[d]['bus_delivered'] if d in selected else float('nan') for d in dates]
        axes[1].plot(range(len(dates)),y,marker='o',label=level,color=color)
    axes[1].set_xticks(range(len(dates)),[d[4:6]+'/'+d[6:] for d in dates],rotation=35)
    axes[1].set(xlabel='GTFS service date (2026)',ylabel='Parcels delivered by bus',title='Daily bus-locker deliveries')
    axes[1].legend();fig.tight_layout()
    fig.savefig(figures/'weekly_deliveries.png',bbox_inches='tight');fig.savefig(figures/'weekly_deliveries.pdf',bbox_inches='tight');plt.close(fig)
    text=['# Seven full service days: bus-locker parcel deliveries','',
        'Gurobi CP/AP on Hamilton routes 5B, 51 and 1. Each demand intensity runs every calendar date; weekends retain their published service.','',
        '| Parcel demand | Days passed | Bus deliveries | Courier deliveries | All delivered | Unavailable requests |',
        '|---|---:|---:|---:|---:|---:|']
    for t in totals:
        values=[str(t[k]) if t['complete'] else 'Withheld' for k in ('weekly_bus_delivered','weekly_courier_delivered','weekly_total_delivered','weekly_unavailable')]
        text.append(f'| {t["level"]} ({t["multiplier"]:g}×) | {t["days_passed"]}/{manifest["config"]["days"]} | '+' | '.join(values)+' |')
    demand_description='Low/medium/high means 1/2/4 scheduled parcels per trip and 90/180/360 nominal instant requests per operating hour.'
    if 'survey_demand' in manifest['config']:
        s=manifest['config']['survey_demand']
        demand_description=(f'Survey-derived household delivery frequency with {s["households"]:,} reference households, '
            f'{s["adoption"]:.0%} assumed adoption and {s["scheduled_share"]:.0%} assumed scheduled bookings. '
            'Low/medium/high multiply area-level demand by 0.5/1/2; demand volume is independent of bus count. '
            'These are normalized reference scenarios, not measured route catchment volumes. '
            'See [frozen demand inputs and expected/generated counts](parcel_inputs/README.md).')
    text+=['','![Weekly and daily deliveries](figures/weekly_deliveries.png)','',
        'Detailed results: [daily CSV](tables/daily_results.csv), [weekly CSV](tables/weekly_totals.csv), [JSON](summary.json), and [manifest](manifest.json).','',
        demand_description+' Background demand is held at 600 cars/hour, 300 walkers/hour and two boarding passengers per trip. Four locker cells and the same optimizer settings apply throughout.','',
        'Each date has its own seed; the same date/seed and background traffic are shared across intensities. Scheduled attendance uses a fixed 5% synthetic no-show probability. Dates are heterogeneous service days, not seven independent replications of a single stationary scenario; no inferential confidence interval is claimed.','',
        f'The service-day window runs from the first departure to the last, including GTFS times after midnight. Trips continue to completion, with a {manifest["config"].get("clearance_seconds",21600)/3600:g}-hour clearance cap after the last scheduled stop. Days initialize independently with empty lockers; terminal returns and courier outcomes are resolved within each run, without next-day carryover. These are completed service-cohort totals, not a claim that every delivery occurred within seven consecutive 24-hour calendar days.','',
        'Synthetic forecasts, traffic and cost parameters remain uncalibrated. Unavailable, cancelled and held requests are not deliveries. A complete weekly total requires all seven operational audits to pass; failed days and partial outputs remain visible. These are locker-only runs measuring parcel throughput, without a new no-locker traffic comparison.','',
        'The previous pilot had no overlap between realized instant OD requests and positive CP allocations. This experiment retains that forecast mechanism, so any weak instant service must not be interpreted as a physical network capacity limit.','']
    failed=[r for r in rows if not r['passed']]
    if failed:
        text+=['## Failed daily audits','']+[f'- {r["date"]}/{r["level"]}: {r["issues"]}' for r in failed]+['']
    (output/'README.md').write_text('\n'.join(text))
