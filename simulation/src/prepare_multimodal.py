"""Rebuild the mixed-mode network and HSR mapping from bundled source snapshots."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import sumo
from campus_demand import AREA, ROOT, SERVICE_DATE, BEGIN, END
from scenario import binary


def main():
    subprocess.run([binary('netconvert'), '--osm-files', str(AREA / 'area.osm.xml'),
        '--output-file', str(AREA / 'area.net.xml'), '--osm.sidewalks', '--osm.crossings',
        '--sidewalks.guess.from-permissions', '--crossings.guess', '--walkingareas',
        '--geometry.remove', '--junctions.join', '--tls.join', '--tls.join-dist', '50',
        '--tls.discard-simple', '--output.street-names', 'true'], check=True)
    environment = dict(os.environ, SUMO_HOME=sumo.SUMO_HOME)
    with tempfile.TemporaryDirectory(prefix='mcmaster_gtfs_') as scratch:
        subprocess.run([sys.executable, str(Path(sumo.SUMO_HOME) / 'tools/import/gtfs/gtfs2pt.py'),
            '--network', str(AREA / 'area.net.xml'), '--gtfs', str(ROOT / 'data/raw/hsr_gtfs.zip'),
            '--date', SERVICE_DATE, '--begin', str(BEGIN), '--end', str(END),
            '--bbox=-79.932,43.253,-79.908,43.269', '--modes', 'bus', '--radius', '60',
            '--use-gtfs-stopids', '--duration', '10', '--write-arrival', '--sort', '--write-terminals',
            '--route-output', str(AREA / 'hsr.rou.xml'), '--additional-output', str(AREA / 'hsr.add.xml'),
            '--vtype-output', str(AREA / 'hsr_types.xml')], cwd=scratch, env=environment, check=True)


if __name__ == '__main__':
    main()
