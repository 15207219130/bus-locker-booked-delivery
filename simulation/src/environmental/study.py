"""Vehicle configuration and audit-gated, paired corridor differences."""
from run_hamilton import COLLISION_TOLERANCE, TELEPORT_TOLERANCE
import math
import xml.etree.ElementTree as ET

from scenario import save_xml


def prepare_vehicle_types(path,settings):
    cap=settings.get('bus_max_speed_kmh')
    if 'bus_max_speed_kmh' in settings and (isinstance(cap,bool) or not isinstance(cap,(int,float))
            or not math.isfinite(cap) or cap<=0):
        raise ValueError('bus_max_speed_kmh must be a finite positive number')
    tree=ET.parse(path);root=tree.getroot()
    if 'passenger_places_displaced' in settings:
        displaced=settings['passenger_places_displaced']
        ordinary=root.find("vType[@id='hsr_bus']")
        locker=root.find("vType[@id='hsr_locker_bus']")
        if ordinary is None or locker is None:
            raise ValueError('Both bus types are required to configure locker footprint')
        if type(displaced) is not int or not 0<=displaced<int(ordinary.get('personCapacity')):
            raise ValueError('Locker footprint must leave positive passenger capacity')
        locker.set('personCapacity',str(int(ordinary.get('personCapacity'))-displaced))
    for vehicle in root.findall('vType'):
        if vehicle.get('id') in ('hsr_bus','hsr_locker_bus'):
            vehicle.set('emissionClass',settings['bus_emission_class'])
            if cap is not None:
                # Preserve the historical two-decimal 22.22 m/s cap at 80 km/h.
                vehicle.set('maxSpeed',f'{cap/3.6:.2f}')
        elif vehicle.get('id')=='private_car':
            vehicle.set('emissionClass',settings['car_emission_class'])
    if settings.get('scope')!='bus_only':
        if root.find("vType[@id='study_courier']") is not None: raise ValueError('Courier type already present')
        root.insert(0,ET.Element('vType',id='study_courier',vClass='delivery',length='5.5',
            maxSpeed='22.22',sigma='0.5',emissionClass=settings['van_emission_class']))
    save_xml(root,path)


def compare(baseline,locker):
    a,b=baseline['environmental'],locker['environmental'];issues=[]
    bus_only=a.get('scope')=='bus_only'
    if bus_only!=(b.get('scope')=='bus_only'): issues.append('Different experiment boundaries')
    if a['parcel_ids']!=b['parcel_ids']: issues.append('Different parcel populations')
    for name,result in [('baseline',baseline),('locker',locker)]:
        env=result['environmental']
        if bus_only:
            if env['unresolved']: issues.append(f'{name}: unresolved parcel states')
            if env['courier_delivered'] or env['traffic']['groups']['courier']['vehicles']:
                issues.append(f'{name}: courier service in bus-only comparison')
        elif env['requested']!=env['completed']: issues.append(f'{name}: unserved parcel demand')
        if env['unfinished_tours'] or env['traffic']['unfinished']: issues.append(f'{name}: unfinished vehicles/tours')
        for key in ('person_teleports','unfinished_customers','uncompleted_persons','parcel_backlog'):
            if result[key]: issues.append(f'{name}: {key}')
        if result['collisions']>COLLISION_TOLERANCE: issues.append(f'{name}: collisions above tolerance')
        if result['vehicle_teleports']>TELEPORT_TOLERANCE: issues.append(f'{name}: vehicle teleports above tolerance')
        if result['buses_completed']!=result['scheduled_buses']: issues.append(f'{name}: incomplete bus service')
    for group in ('bus','background','other'):
        if a['traffic']['vehicle_ids'][group]!=b['traffic']['vehicle_ids'][group]: issues.append(f'Different {group} vehicle populations')
    difference={group:{key:b['traffic']['groups'][group][key]-value for key,value in a['traffic']['groups'][group].items()}
        for group in a['traffic']['groups']}
    total={key:b['traffic']['total'][key]-value for key,value in a['traffic']['total'].items()}
    saving=-total['co2_kg']
    result=dict(comparable=not issues,issues=issues,sign='locker minus courier-only; negative emissions/delay is a reduction',
        corridor_co2_saving_kg=saving if not issues else None,
        corridor_co2_reduction_percent=100*saving/a['traffic']['total']['co2_kg'] if not issues and a['traffic']['total']['co2_kg'] else None,
        total_delta=total if not issues else None,group_delta=difference if not issues else None,
        added_mean_bus_trip_seconds=locker['mean_bus_trip_seconds']-baseline['mean_bus_trip_seconds'] if not issues else None,
        added_mean_passenger_wait_seconds=locker['mean_passenger_wait_seconds']-baseline['mean_passenger_wait_seconds'] if not issues else None,
        added_passenger_denials=locker['passengers_denied_capacity']-baseline['passengers_denied_capacity'] if not issues else None,
        added_passenger_misses=locker['passengers_missed_bus']-baseline['passengers_missed_bus'] if not issues else None,
        omitted_transport_break_even_co2_kg=max(0,saving) if not issues else None,
        boundary='Corridor tailpipe only; bus feeder/repositioning transport and motorized customer access excluded. No lifecycle or measured Hamilton fleet claim.')
    if bus_only:
        for key in ('corridor_co2_saving_kg','corridor_co2_reduction_percent','omitted_transport_break_even_co2_kg'):
            del result[key]
        delivered=b['bus_delivered']-a['bus_delivered']
        result.update(sign='bus lockers minus ordinary buses; marginal operating impact, not avoided delivery emissions',
            additional_parcels_delivered=delivered if not issues else None,
            incremental_co2_kg_per_delivered_parcel=total['co2_kg']/delivered if not issues and delivered>0 else None,
            bus_only_co2_kg_per_delivered_parcel=difference['bus']['co2_kg']/delivered if not issues and delivered>0 else None,
            boundary='No courier vehicles, courier delivery, or avoided-van credits. Ordinary buses offer no parcel service. Unserved requests remain visible; this is not an equal-fulfillment delivery-mode comparison. Tailpipe emissions only; feeder transport and motorized access excluded.')
    return result
