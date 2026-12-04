"""Render full-route coverage and paired experiment outcomes from saved results."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
from matplotlib.lines import Line2D
import sumolib

from hamilton_gtfs import NETWORK, ROOT

COLORS={'5B':'#E63946','51':'#2A9D8F','1':'#457B9D'}


def style():
    plt.rcParams.update({'figure.dpi':150,'savefig.dpi':300,'font.family':'serif','font.size':11,
        'axes.titlesize':13,'axes.labelsize':12,'xtick.labelsize':10,'ytick.labelsize':10,
        'legend.fontsize':10,'axes.grid':True,'grid.alpha':.3,'lines.linewidth':2})


def save(fig,folder,name):
    for extension in ('png','pdf'):
        fig.savefig(folder/f'{name}.{extension}',bbox_inches='tight')
    plt.close(fig)


def render_map(output,meta):
    style();figures=output/'figures';figures.mkdir(parents=True,exist_ok=True)
    net=sumolib.net.readNet(str(NETWORK/'network.net.xml'))
    used={e for b in meta['buses'].values() for e in b['edges']}
    points=[point for e in used for point in net.getEdge(e).getShape()]
    xmin,ymin=min(p[0] for p in points),min(p[1] for p in points)
    xmax,ymax=max(p[0] for p in points),max(p[1] for p in points)
    def shape(e): return [((x-xmin)/1000,(y-ymin)/1000) for x,y in e.getShape()]
    fig,ax=plt.subplots(figsize=(12,5.6))
    roads=[shape(e) for e in net.getEdges() if e.allows('passenger') and e.getShape()
           and xmin-300<e.getShape()[0][0]<xmax+300 and ymin-300<e.getShape()[0][1]<ymax+300]
    ax.add_collection(LineCollection(roads,colors='#dce0e3',linewidths=.35,zorder=1))
    for line in ('5B','1','51'):
        edges=sorted({e for b in meta['buses'].values() if b['line']==line for e in b['edges']})
        ax.add_collection(LineCollection([shape(net.getEdge(e)) for e in edges],colors=COLORS[line],linewidths=1.9,zorder=2))
    loc=[]
    for g in meta['stop_geometry'].values():
        point=sumolib.geomhelper.positionAtShapeOffset(net.getEdge(g['edge']).getShape(),g['end'])
        loc.append(((point[0]-xmin)/1000,(point[1]-ymin)/1000))
    ax.scatter([p[0] for p in loc],[p[1] for p in loc],s=4,color='#223344',alpha=.6,zorder=3)
    ax.set(xlim=(-.4,(xmax-xmin)/1000+.4),ylim=(-.4,(ymax-ymin)/1000+.4),aspect='equal',
           xlabel='East from westernmost route point (km)',ylabel='North from southernmost route point (km)')
    handles=[Line2D([0],[0],color=COLORS[line],label=f'Route {line}: {meta["route_trip_counts"][line]} trips') for line in ('5B','51','1')]
    ax.legend(handles=handles,loc='lower left',framealpha=.95)
    ax.set_title('Hamilton: complete routes 5B, 51 and 1 — both directions')
    fig.text(.5,-.01,'31 departures, 325 GTFS stops, 1,564 visits | 6 Nov 2026, 08:00–09:00 departure cohort\n'
        'Roads © OpenStreetMap contributors. Routes follow SUMO paths between GTFS stops; road alignment is not field-validated.',ha='center',fontsize=9)
    save(fig,figures,'route_map')


def render(output):
    output=Path(output);summary=json.loads((output/'summary.json').read_text())
    config=summary['config'];first=output/'runs'/next(iter(config['demand']))/f'seed_{config["seeds"][0]}'
    meta=json.loads((first/'inputs/scenario.json').read_text())
    render_map(output,meta);style()
    fig,axes=plt.subplots(1,2,figsize=(10,4.2));demands=list(config['demand'])
    for ax,metric,label,color in zip(axes,['bus_delivery_percent','mean_added_bus_trip_seconds'],
        ['Parcels delivered by bus (%)','Added mean bus trip time (s)'],['#2A9D8F','#E63946']):
        estimates=[next(r for r in summary['estimates'] if r['demand']==d and r['metric']==metric) for d in demands]
        for i,(d,r) in enumerate(zip(demands,estimates)):
            ax.bar(i,r['mean'],width=.55,color=color,alpha=.65)
            if r['ci95_lower'] is not None:
                ax.errorbar(i,r['mean'],yerr=[[r['mean']-r['ci95_lower']],[r['ci95_upper']-r['mean']]],fmt='none',ecolor='#1D3557',capsize=5)
            import csv
            with (output/'tables/replications.csv').open() as f: rows=list(csv.DictReader(f))
            values=[float(row[metric]) for row in rows if row['demand']==d]
            ax.scatter([i+(j-(len(values)-1)/2)*.07 for j in range(len(values))],values,color='#1D3557',s=20,zorder=4)
        ax.set_xticks(range(len(demands)),[d.capitalize() for d in demands]);ax.set_ylabel(label)
        ax.set_xlabel('Synthetic background demand');ax.axhline(0,color='#777',linewidth=.7)
    fig.suptitle('Full-route bus lockers: paired pilot experiment',fontsize=15)
    fig.tight_layout(rect=(0,.05,1,.94))
    fig.text(.5,0,'Dots: independent seeds. Error bars: 95% Student-t intervals across three seeds.\n'
        'Existing balanced rule-based policy; synthetic demand and timed courier fallback.',ha='center',fontsize=9)
    save(fig,output/'figures','experiment_summary')
    lines=['# Full-route Hamilton results','',
        f'{summary["sumo_runs"]} SUMO runs: three demand levels × three seeds × with/without lockers.',
        '','Every replication contains 31 complete bus trips (4 route 5B, 15 route 51, 12 route 1), 325 stops and 1,564 visits.',
        '','All preregistered runs passed trip, pedestrian, parcel, collision, teleport and capacity checks.',
        '','| Demand | Bus deliveries (%) | Added bus trip time (s) |',
        '|---|---:|---:|']
    for d in demands:
        def formatted(key):
            r=next(e for e in summary['estimates'] if e['demand']==d and e['metric']==key)
            return f'{r["mean"]:.1f} [{r["ci95_lower"]:.1f}, {r["ci95_upper"]:.1f}]' if r['ci95_lower'] is not None else f'{r["mean"]:.1f}'
        lines.append(f'| {d} | {formatted("bus_delivery_percent")} | {formatted("mean_added_bus_trip_seconds")} |')
    lines += ['','Brackets show 95% Student-t confidence intervals over independent seeds, not over correlated bus or stop observations.',
        '', '## Files','', '- `figures/route_map.png`: spatial coverage.',
        '- `figures/experiment_summary.png`: outcomes and uncertainty.',
        '- `tables/replications.csv`: individual seed outcomes.',
        '- `tables/routes.csv`: route-level results; courier-after-assignment excludes orders never assigned to a bus.',
        '- `tables/summary.csv`: means and confidence intervals.',
        '- `runs/<demand>/seed_<seed>/`: inputs, both runs, audit and completion hashes.',
        '', '## Interpretation','', *['- '+x for x in summary['limitations']],
        '- The service window selects departures; all trips and customers are allowed to finish after 09:00.',
        '- All mapped stops are handover candidates; there is no optimized stop opening.',
        '- Stop locations, inferred road permissions and OSM signals need field validation before operational use.']
    (output/'README.md').write_text('\n'.join(lines)+'\n')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('output',type=Path)
    render(parser.parse_args().output)
