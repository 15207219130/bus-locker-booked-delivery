"""Online synthetic van tours with an independent physical delivery ledger.

The bus model's off-network loading/returns remain outside this study boundary.
Courier delivery uses stop-area address proxies, not observed household addresses.
"""
import json
import math
from pathlib import Path

import sumolib
import traci


def delivery_stops(orders,points):
    """Consolidate common addresses; collect instant parcels before deliveries."""
    pickups={};deliveries={}
    for order in orders:
        if order.service=='instant' and order.returned_at is None:
            point=points[order.origin];key=(point['edge'],point['pos'])
            item=pickups.setdefault(key,dict(point=point,deliveries=[],units=0));item['units']+=1
        point=points[order.destination];key=(point['edge'],point['pos'])
        item=deliveries.setdefault(key,dict(point=point,deliveries=[],units=0))
        item['deliveries'].append(order.id);item['units']+=1
    return list(pickups.values())+list(deliveries.values())


class CourierTraffic:
    def __init__(self,meta,orders,mode,folder,dispatcher):
        self.meta=meta;self.orders=orders;self.mode=mode;self.folder=Path(folder);self.dispatcher=dispatcher
        self.settings=meta['environmental'];s=self.settings
        for key in ('dispatch_interval_seconds','service_seconds','max_endpoint_projection_m'):
            if not isinstance(s[key],(int,float)) or not math.isfinite(s[key]) or s[key]<=0: raise ValueError(f'Invalid {key}')
        if type(s['batch_capacity']) is not int or s['batch_capacity']<1: raise ValueError('Invalid batch capacity')
        # CP/AP has already built its booking windows. Apply their effective
        # deadlines to physical delivery accounting without changing those windows.
        overrides=meta.get('optimization',{}).get('scheduled_bookings',{})
        self.ready={}
        for order in orders:
            booking=overrides.get(order.id,{}) if order.service=='scheduled' else {}
            order.deadline=booking.get('window_end',order.deadline)
            self.ready[order.id]=max(meta['begin']-300,order.ready,order.release,
                booking.get('ready',meta['begin']-300))
        self.ledger={o.id:dict(id=o.id,service=o.service,release=o.release,deadline=o.deadline,
            mode=None,delivered_at=None,courier_dispatched_at=None,ready_at=None,tour=None) for o in orders}
        self.pending={};self.tours=[];self.active={};self.next_dispatch=None;self.paths={}
        self.net=sumolib.net.readNet(meta['network_file'])
        self.points={sid:self._point(g) for sid,g in meta['stop_geometry'].items()}
        if s.get('depot_edge'):
            edge=self.net.getEdge(s['depot_edge'])
            if not edge.allows('delivery'): raise ValueError('Depot edge is not van-accessible')
        else:
            coords=[p['xy'] for p in self.points.values()]
            centre=(sum(p[0] for p in coords)/len(coords),sum(p[1] for p in coords)/len(coords))
            edge=min({p['edge'] for p in self.points.values()},key=lambda eid:(math.dist(self.net.getEdge(eid).getShape()[0],centre),eid))
            edge=self.net.getEdge(edge)
        lane=next(l for l in edge.getLanes() if l.allows('delivery'))
        self.depot=dict(edge=edge.getID(),lane=lane.getIndex(),pos=min(10,edge.getLength()/2),projection_m=0)
        (self.folder/'courier_spatial_inputs.json').write_text(json.dumps(dict(depot=self.depot,stops=self.points,settings=s),indent=2)+'\n')

    def _point(self,g):
        edge=self.net.getEdge(g['edge'])
        xy=sumolib.geomhelper.positionAtShapeOffset(edge.getShape(),min(g['end'],edge.getLength()))
        candidates=[]
        for candidate,distance in self.net.getNeighboringEdges(*xy,r=self.settings['max_endpoint_projection_m']):
            lanes=[l for l in candidate.getLanes() if l.allows('delivery') and l.getLength()>12]
            if lanes: candidates.append((distance,candidate.getID(),lanes[0]))
        if not candidates: raise ValueError(f'No accessible van endpoint near {g["edge"]}')
        distance,_,lane=min(candidates,key=lambda v:(v[0],v[1]))
        pos=sumolib.geomhelper.polygonOffsetWithMinimumDistanceToPoint(xy,lane.getShape())
        return dict(edge=lane.getEdge().getID(),lane=lane.getIndex(),pos=min(lane.getLength()-1,max(10,pos)),projection_m=distance,xy=xy)

    def _path(self,a,b):
        key=(a['edge'],a['pos'],b['edge'],b['pos'])
        if key in self.paths: return self.paths[key]
        if a['edge']==b['edge'] and b['pos']<=a['pos']:
            candidates=[]
            for edge in self.net.getEdge(a['edge']).getAllowedOutgoing('delivery'):
                stage=traci.simulation.findRoute(edge.getID(),b['edge'],vType='study_courier')
                if stage.edges: candidates.append((stage.length,(a['edge'],)+stage.edges))
            if not candidates: raise ValueError(f'No return loop for {a["edge"]}')
            route=min(candidates)[1]
        else:
            route=traci.simulation.findRoute(a['edge'],b['edge'],vType='study_courier').edges
            if not route: raise ValueError(f'No van path {a["edge"]} to {b["edge"]}')
        self.paths[key]=route
        return route

    def before_step(self,now):
        for order in self.orders:
            record=self.ledger[order.id]
            if record['mode'] or order.id in self.pending or record['tour']: continue
            if self.mode=='locker' and order.status=='delivered':
                record.update(mode='bus',delivered_at=order.delivered_at);continue
            if self.mode=='baseline':
                ready=self.ready[order.id]
            elif order.status in ('courier_pending','unavailable','cancelled','held_at_centre','unserved','rejected_capacity'):
                if self.dispatcher.on_board(order):
                    raise RuntimeError(f'Cannot dispatch a parcel still on a bus: {order.id}')
                ready=max(now,self.ready[order.id],order.returned_at or 0)
                if order.id in getattr(self.dispatcher,'bookings',{}):
                    ready=max(ready,self.dispatcher.bookings[order.id].ready)
                order.status='courier_pending'
                # Arrival is set only by the actual van delivery stop, never a timer.
                order.courier_at=None
            else: continue
            if ready<=now:
                record['ready_at']=ready;self.pending[order.id]=order
        if self.next_dispatch is None: self.next_dispatch=now
        if now<self.next_dispatch: return
        self.next_dispatch=now+self.settings['dispatch_interval_seconds']
        ready=sorted(self.pending.values(),key=lambda o:(self.ledger[o.id]['ready_at'],o.id))
        capacity=self.settings['batch_capacity']
        for offset in range(0,len(ready),capacity):
            self._dispatch(ready[offset:offset+capacity],now)

    def _dispatch(self,orders,now):
        vid=f'courier_{len(self.tours):06d}';stops=delivery_stops(orders,self.points)
        route=[];previous=self.depot
        for stop in stops+[dict(point=self.depot)]:
            point=stop['point']
            segment=self._path(previous,point)
            route.extend(segment if not route else segment[1:]);previous=point
        traci.route.add(vid,route)
        traci.vehicle.add(vid,vid,typeID='study_courier',depart='now',departLane='best',
            departPos=str(self.depot['pos']),arrivalPos=str(self.depot['pos']))
        for stop in stops:
            point=stop['point']
            traci.vehicle.setStop(vid,point['edge'],pos=point['pos'],laneIndex=point['lane'],
                duration=self.settings['service_seconds']*stop['units'],flags=traci.constants.STOP_PARKING if self.settings['parking'] else 0)
        tour=dict(id=vid,orders=[o.id for o in orders],dispatched_at=now,returned_at=None,
            last_delivery_at=None,route=route,stop_index=0,stops=stops)
        self.tours.append(tour);self.active[vid]=tour
        for order in orders:
            self.ledger[order.id].update(tour=vid,courier_dispatched_at=now)
            del self.pending[order.id]

    def after_step(self,now):
        orders={o.id:o for o in self.orders}
        for vid in traci.simulation.getStopEndingVehiclesIDList():
            if vid not in self.active: continue
            tour=self.active[vid];stop=tour['stops'][tour['stop_index']];tour['stop_index']+=1
            for oid in stop['deliveries']:
                order=orders[oid];self.ledger[oid].update(mode='courier',delivered_at=now)
                tour['last_delivery_at']=now
                order.status='delivered_courier';order.delivered_at=now
                order.courier_at=now;order.lateness=max(0,now-order.deadline)
        for vid in traci.simulation.getArrivedIDList():
            if vid in self.active:
                tour=self.active.pop(vid)
                if tour['stop_index']!=len(tour['stops']): raise RuntimeError('Courier arrived without all delivery stops')
                tour['returned_at']=now

    def has_pending(self):
        return bool(self.active or self.pending or any(r['mode'] is None for r in self.ledger.values()))

    def finish(self):
        # Capture a bus delivery on the last simulation step as well.
        for order in self.orders:
            if order.status=='delivered': self.ledger[order.id].update(mode='bus',delivered_at=order.delivered_at)
        rows=list(self.ledger.values())
        (self.folder/'environmental_orders.json').write_text(json.dumps(rows,indent=2)+'\n')
        (self.folder/'courier_tours.json').write_text(json.dumps(self.tours,indent=2)+'\n')
        return dict(requested=len(rows),completed=sum(r['mode'] is not None for r in rows),
            bus_delivered=sum(r['mode']=='bus' for r in rows),courier_delivered=sum(r['mode']=='courier' for r in rows),
            on_time=sum(r['delivered_at'] is not None and r['delivered_at']<=r['deadline'] for r in rows),
            courier_tours=len(self.tours),unfinished_tours=sum(t['returned_at'] is None for t in self.tours),
            parcel_ids=sorted(self.ledger))
