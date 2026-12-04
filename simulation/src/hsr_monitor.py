"""Bounded-memory progress checks for an existing HSR collection campaign.

Reports operational health, not scientific calibration or unique observations.
Never starts, stops, or changes the collector.
"""
import argparse
from collections import Counter
import csv
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import time
from zoneinfo import ZoneInfo

# Same default as hsr_observations.OBSERVED_ROUTES (the live campaign's route set).
OBSERVED_ROUTES = ('1', '5B', '51')


def inspect_campaign(campaign, now, service_active, disk_free_bytes, previous=None):
    report = dict(checked_epoch=now,
                  checked_at_toronto=datetime.fromtimestamp(now, ZoneInfo('America/Toronto')).isoformat(),
                  service_active=service_active, disk_free_bytes=disk_free_bytes,
                  warnings=[], monitor_finished=False)
    try:
        manifest = json.loads((campaign / 'manifest.json').read_text())
        status = json.loads((campaign / 'status.json').read_text())
        deadline = manifest['deadline_epoch']
        ended = now >= deadline
        report.update(phase='deadline_reached' if ended else 'collecting',
                      started_epoch=manifest['started_epoch'], deadline_epoch=deadline,
                      hours_remaining=max(0, deadline-now)/3600,
                      collector_state=status['state'], collector_pid=status.get('pid'),
                      last_quality=status.get('last_quality', {}),
                      monitor_finished=ended and status['state'] == 'finished' and not service_active)
        last_poll = status.get('last_position_poll')
        age = now-last_poll if last_poll is not None else None
        report['last_position_poll_age_seconds'] = age
        if not report['monitor_finished']:
            if not service_active or status['state'] != 'running':
                report['warnings'].append('collector_not_running')
            if age is None or age > 300 or age < -30:
                report['warnings'].append('position_download_stale_or_missing')
            if ended and now > deadline+300:
                report['warnings'].append('collector_not_finished_after_deadline')
        counts = Counter()
        for path in sorted((campaign / 'positions').glob('*.csv')):
            with path.open(newline='') as stream:
                # The collector appends while we read. Ignore an unfinished last line.
                for row in csv.DictReader(line for line in stream if line.endswith('\n')):
                    if row.get('route') in OBSERVED_ROUTES and row.get('timestamp'):
                        counts[row['route']] += 1
        total = sum(counts.values())
        baseline = (previous or {}).get('raw_rows')
        report.update(raw_rows=total, raw_rows_by_route=dict(counts),
                      new_raw_rows=total-baseline if baseline is not None else None,
                      counts_include_repeated_observations=True)
        if baseline is not None and total < baseline:
            report['warnings'].append('raw_row_count_decreased')
        since = (previous or {}).get('checked_epoch', now-1800)
        errors = new_errors = recent_positions = recent_accepted = 0
        with (campaign / 'polls.jsonl').open() as stream:
            for line in stream:
                if not line.endswith('\n'):
                    continue
                event = json.loads(line)
                recent = since < event['retrieved_at'] <= now
                if 'error' in event:
                    errors += 1
                    new_errors += int(recent)
                elif recent and event['feed'] == 'positions':
                    recent_positions += 1
                    recent_accepted += event.get('quality', {}).get('accepted_positions', 0)
        report.update(download_errors_total=errors, download_errors_since_check=new_errors,
                      window_start_epoch=since, position_polls_since_check=recent_positions,
                      accepted_positions_since_check=recent_accepted)
        if new_errors:
            report['warnings'].append('recent_download_errors')
        if recent_positions and not recent_accepted and not report['monitor_finished']:
            report['warnings'].append('no_accepted_positions_in_check_window')
        if disk_free_bytes < 2 * 1024**3:
            report['warnings'].append('low_disk_space')
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as error:
        report.update(inspection_error=f'{type(error).__name__}: {error}', monitor_finished=False)
        report['warnings'].append('inspection_failed')
    report['healthy'] = not report['warnings']
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    latest = args.output / 'latest.json'
    previous = json.loads(latest.read_text()) if latest.exists() else None
    result = subprocess.run(['systemctl', 'is-active', '--quiet', 'wepick-hsr.service'],
                            check=False, timeout=15)
    report = inspect_campaign(args.campaign, time.time(), result.returncode == 0,
                              shutil.disk_usage(args.campaign.parent).free, previous)
    temporary = latest.with_suffix('.tmp')
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True)+'\n')
    temporary.replace(latest)
    with (args.output / 'history.jsonl').open('a') as stream:
        stream.write(json.dumps(report, sort_keys=True)+'\n')
    if report['monitor_finished']:
        (args.output / 'finished').write_text(report['checked_at_toronto']+'\n')
    print(json.dumps(report, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
