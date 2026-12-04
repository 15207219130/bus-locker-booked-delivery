"""Derive a (stop, window) pair-booking input folder from a registered booked-week input folder.

The networks, daily background inputs and calibration files are hard-linked from the source folder (same bytes,
no extra space); only the parcel inputs are regenerated, by survey_demand.write_demand_inputs with the week config
given, which must equal the source's config except survey_demand.booking_pairs and purpose. The manifest is the
source's, with the new config, the new parcel-input hashes, the current source-code hashes and a derived_from record.

    python scripts/derive_pair_inputs.py --source data/processed/booked_week_dro_capped_inputs_20261128 \
        --config configs/hamilton_booked_week_pairs_capped_20261130.json \
        --output data/processed/booked_week_pairs_capped_inputs_20261130
"""
import argparse
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from run_weekly import digest, source_hashes  # noqa: E402
import survey_demand  # noqa: E402
from survey_demand import write_demand_inputs  # noqa: E402

_terminal_centres = survey_demand.terminal_centres


def _local_terminal_centres(meta, *args, **kwargs):
    """The daily inputs record the network path of the host that built them (e.g. /root/wepick/...); read the
    same service.json from this copy of the repository."""
    path = meta['network_file']
    marker = '/simulation/'
    local = ROOT / path[path.index(marker) + len(marker):] if marker in path and not Path(path).exists() else Path(path)
    return _terminal_centres(dict(meta, network_file=str(local)), *args, **kwargs)


survey_demand.terminal_centres = _local_terminal_centres

LINKED = ('networks', 'daily_inputs', 'calibration')


def link_tree(source, target):
    for path in source.rglob('*'):
        out = target / path.relative_to(source)
        if path.is_dir():
            out.mkdir(parents=True, exist_ok=True)
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(path, out)
        except OSError:
            shutil.copy2(path, out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    source, output = (ROOT / args.source).resolve(), ROOT / args.output
    if output.exists():
        raise SystemExit(f'{output} exists; choose a new output directory')
    registered = json.loads((source / 'manifest.json').read_text())
    config = json.loads((ROOT / args.config).read_text())
    old, new = copy.deepcopy(registered['config']), copy.deepcopy(config)
    for c in (old, new):
        c.pop('purpose', None)
        c['survey_demand'].pop('booking_pairs', None)
    if old != new:
        raise SystemExit('The week config differs from the source config beyond booking_pairs and purpose')
    if config['survey_demand'].get('booking_pairs') is not True:
        raise SystemExit('The week config must set survey_demand.booking_pairs to true')
    # The source files must still be the registered ones.
    for name, value in registered['inputs_sha256'].items():
        if name.split('/')[0] in LINKED and digest(source / name) != value:
            raise SystemExit(f'Source input changed: {name}')
    output.mkdir(parents=True)
    for name in LINKED:
        link_tree(source / name, output / name)
    profile = json.loads((output / 'calibration/profiles.json').read_text())
    write_demand_inputs(output / 'parcel_inputs', output / 'daily_inputs', config, profile, registered['optimization'])
    files = {str(p.relative_to(output)): digest(p) for base in
             (output / 'daily_inputs', output / 'networks', output / 'calibration', output / 'parcel_inputs')
             for p in base.rglob('*') if p.is_file() and p.name != 'network.net.xml'}
    for name, value in files.items():
        if name.split('/')[0] in LINKED and registered['inputs_sha256'].get(name) != value:
            raise SystemExit(f'Linked input differs from the source manifest: {name}')
    derived = dict(source_directory=str(source.relative_to(ROOT)), source_manifest_sha256=digest(source / 'manifest.json'),
                   config_file=str(args.config), created_at=datetime.now(timezone.utc).isoformat(),
                   note='Networks, daily inputs and calibration hard-linked from the source; parcel inputs regenerated '
                        'with survey_demand.booking_pairs = true ((stop, window) pairs, no walking weight).')
    manifest = dict(registered, config=config, inputs_sha256=files, source_sha256=source_hashes(), derived_from=derived)
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    preparation = json.loads((source / 'preparation.json').read_text())
    preparation.update(config=config, source_sha256=source_hashes(), derived_from=derived)
    (output / 'preparation.json').write_text(json.dumps(preparation, indent=2) + '\n')
    print('Pair-booking inputs saved:', output)


if __name__ == '__main__':
    main()
