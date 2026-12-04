"""Download and normalize public Hamilton travel and census context, without fitting demand."""
import argparse
import csv
import io
import json
from pathlib import Path
import time
import zipfile
from hsr_observations import ROOT,fetch,sha,write_json

SOURCES={
    'tts2022_ward_Hamilton.csv':'https://dmg.utoronto.ca/wp-content/uploads/2026/01/tts2022_ward_Hamilton.csv',
    'tts2022_mun_Hamilton.csv':'https://dmg.utoronto.ca/wp-content/uploads/2026/01/tts2022_mun_Hamilton.csv',
    'census_98100015_eng.zip':'https://www150.statcan.gc.ca/n1/tbl/csv/98100015-eng.zip',
}


def tts_long(text):
    rows=list(csv.reader(io.StringIO(text)));header=None;result=[]
    for number,row in enumerate(rows,1):
        if len(row)>1 and row[1].strip()=='City of Hamilton' and not row[0].strip():
            header=row;continue
        if header is None or not row or not row[0].strip():continue
        for area,raw in zip(header[1:],row[1:]):
            if not area.strip():continue
            value=raw.strip();status='observed';parsed=''
            if value=='*':status='suppressed'
            elif value=='N/A':status='not_available'
            elif not value:status='missing'
            else:
                try:parsed=float(value.replace(',',''))
                except ValueError:status='text'
            result.append(dict(source_row=number,measure=row[0].strip(),area=area.strip(),
                               value=parsed,status=status,source_value=raw))
    if header is None:raise ValueError('Missing Hamilton TTS header')
    return result


def census_hamilton(rows):
    city=None;areas=[]
    for row in rows:
        if len(row)<11:continue
        dguid=row[2]
        if dguid!='2021A00053525005' and not dguid.startswith('2021S05123525'):continue
        record=dict(dguid=dguid,geography=row[1],year=2021,population=int(row[4]),
                    total_private_dwellings=int(row[6]),occupied_private_dwellings=int(row[8]),
                    land_area_km2=float(row[10]))
        if dguid=='2021A00053525005':city=record
        else:areas.append(record)
    if city is None or not areas:raise ValueError('Missing Hamilton city or dissemination areas')
    if len({r['dguid'] for r in areas})!=len(areas):raise ValueError('Duplicate census area')
    for key in ('population','total_private_dwellings','occupied_private_dwellings'):
        if sum(r[key] for r in areas)!=city[key]:raise ValueError(f'Census area total does not reconcile: {key}')
    return city,areas


def write_csv(path,rows):
    with path.open('w') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)


def prepare(raw,output):
    raw.mkdir(parents=True,exist_ok=True);output.mkdir(parents=True,exist_ok=True)
    manifest_path=raw/'manifest.json'
    old=json.loads(manifest_path.read_text()) if manifest_path.exists() else dict(sources=[])
    known={r['file']:r for r in old['sources']};records=[]
    for name,url in SOURCES.items():
        path=raw/name
        if path.exists():
            if name not in known or known[name].get('sha256')!=sha(path.read_bytes()) or known[name]['url']!=url:
                raise ValueError(f'Cached source lacks matching provenance: {path}')
            records.append(known[name])
        else:
            data=fetch(url)
            # Reject an HTML error page before persisting a successful download.
            if name.endswith('.zip'):
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    if '98100015.csv' not in z.namelist():raise ValueError('Unexpected census archive')
            else:tts_long(data.decode('utf-8-sig'))
            path.write_bytes(data)
            records.append(dict(file=name,url=url,retrieved_epoch=time.time(),bytes=len(data),sha256=sha(data)))
        # Record each success so an interrupted download batch can resume safely.
        write_json(manifest_path,dict(sources=records+[r for n,r in known.items() if n not in {x['file'] for x in records}]))
    with zipfile.ZipFile(raw/'census_98100015_eng.zip') as z:
        city,areas=census_hamilton(csv.reader(io.TextIOWrapper(z.open('98100015.csv'),encoding='utf-8-sig')))
    write_csv(output/'census2021_hamilton_dissemination_areas.csv',areas)
    summaries={}
    for name in ('tts2022_ward_Hamilton.csv','tts2022_mun_Hamilton.csv'):
        rows=tts_long((raw/name).read_text(encoding='utf-8-sig'))
        write_csv(output/name.replace('.csv','_long.csv'),rows)
        summaries[name]=dict(cells=len(rows),suppressed=sum(r['status']=='suppressed' for r in rows),
            city_households=next(r['value'] for r in rows if r['area']=='City of Hamilton' and r['measure']=='Total Number of households'))
    report=dict(census_city=city,dissemination_areas=len(areas),tts=summaries,route_catchment_households=None,
        census_area_totals_reconcile=True,simulation_parameters_changed=False,
        limitations=['City totals are not route catchment totals. Spatial catchments must be joined and deduplicated.',
            '2021 Census and 2022/23 TTS represent different dates and populations; do not treat differences as measured growth.',
            'Suppressed TTS cells remain missing, not zero. TTS trip counts are expanded survey estimates.',
            'Ward summaries cannot identify stop-level boarding, alighting or arrival timing.',
            'Locker adoption, parcels per event, booking time and check-in/no-show behavior remain assumptions.'])
    write_json(output/'summary.json',report)
    write_json(output/'manifest.json',dict(sources=records,script_sha256=sha(Path(__file__).read_bytes()),
        outputs_sha256={p.name:sha(p.read_bytes()) for p in output.glob('*.csv')}))
    (output/'README.md').write_text(
        '# Public Hamilton calibration inputs\n\n'
        f'2021 Census: {city["population"]:,} people and {city["occupied_private_dwellings"]:,} occupied private dwellings '
        f'across {len(areas):,} dissemination areas. Area totals reconcile exactly with the City of Hamilton. '
        'Hamilton Township and duplicate census-division totals are excluded by DGUID.\n\n'
        f'2022 TTS Hamilton household estimate: {summaries["tts2022_ward_Hamilton.csv"]["city_households"]:,.0f}. '
        'The ward and municipality CSVs are normalized to long format, retaining source row numbers, suppression and missingness.\n\n'
        '**These are citywide context inputs, not the household count served by routes 1/5B/51.** '
        'Route catchment households remain unestimated until a spatial join with census geography is completed. '
        'The reference 1,000-household parcel scenario has not been replaced with the whole city.\n\n'+
        '\n'.join('- '+x for x in report['limitations'])+'\n\n'+
        'Sources: [TTS downloads](https://dmg.utoronto.ca/download-tts-data/) and '
        '[Statistics Canada table 98-10-0015-01](https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=9810001501). '
        'Raw URLs, acquisition timestamps and SHA-256 hashes are in `manifest.json`.\n')
    print(json.dumps(report,indent=2));return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();prepare(args.raw,args.output)
