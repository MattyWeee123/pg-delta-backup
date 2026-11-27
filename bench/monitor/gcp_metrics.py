"""Google's own per-minute view of the run's VMs, from Cloud Monitoring, fetched after the run.

    python -m bench.monitor.gcp_metrics --vm pgd-bench-x-src --vm pgd-bench-x-dst --start T0 --end T1 --out m.json

Every compute.googleapis.com/instance/disk/* metric that exists (bytes and operations read and written, the disk's
average latency and queue depth, its provisioned throughput and IOPS, and the performance_status Google reports
as healthy, degraded or severely degraded), plus CPU utilization and
network bytes, for each VM by name. Google's metrics list (read November 27, 2026) has no per-disk throttling
counter; a disk held at the limit shows as reads or writes flat at the limits in bench/monitor/limits.py.
Points are 60 s apart and appear up to 240 s late, so fetch a few minutes after the window ends. Read-only.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.error
import urllib.request

API = 'https://monitoring.googleapis.com/v3/projects/{project}/'
PREFIXES = ('compute.googleapis.com/instance/disk/',)
EXTRA = ('compute.googleapis.com/instance/cpu/utilization', 'compute.googleapis.com/instance/network/sent_bytes_count',
         'compute.googleapis.com/instance/network/received_bytes_count')


def _gcloud(*args):
    return subprocess.run(['gcloud', *args], capture_output=True, text=True, check=True).stdout.strip()


def _get(url, token):
    request = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def _rfc3339(t):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))


def metric_types(project, token):
    types = set(EXTRA)
    for prefix in PREFIXES:
        query = urllib.parse.urlencode({'filter': f'metric.type = starts_with("{prefix}")'})
        data = _get(API.format(project=project) + f'metricDescriptors?{query}', token)
        types.update(d['type'] for d in data.get('metricDescriptors', []))
    return sorted(types)


def fetch(vms, start, end, project=None, token=None):
    project = project or _gcloud('config', 'get-value', 'project')
    token = token or _gcloud('auth', 'print-access-token')
    out = {'project': project, 'start': start, 'end': end, 'vms': list(vms), 'series': {}}
    names = ' OR '.join(f'metric.labels.instance_name = "{vm}"' for vm in vms)
    for metric in metric_types(project, token):
        params = {'filter': f'metric.type = "{metric}" AND ({names})', 'interval.startTime': _rfc3339(start - 60),
                  'interval.endTime': _rfc3339(end + 120)}
        url = API.format(project=project) + 'timeSeries?' + urllib.parse.urlencode(params)
        series = []
        while url:
            try:
                data = _get(url, token)
            except urllib.error.HTTPError as exc:
                # Some metrics don't take an instance_name filter; record it rather than lose the rest.
                out.setdefault('errors', {})[metric] = f'{exc.code}: {exc.read()[:200].decode(errors="replace")}'
                break
            for s in data.get('timeSeries', []):
                points = [[p['interval']['endTime'], next(iter(p['value'].values()))] for p in s.get('points', [])]
                series.append({'labels': s.get('metric', {}).get('labels', {}), 'points': sorted(points)})
            page = data.get('nextPageToken')
            url = (API.format(project=project) + 'timeSeries?' + urllib.parse.urlencode({**params,
                                                                                          'pageToken': page})
                   if page else None)
        if series:
            out['series'][metric] = series
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--vm', action='append', required=True)
    ap.add_argument('--start', type=float, required=True)
    ap.add_argument('--end', type=float, required=True)
    ap.add_argument('--out', required=True)
    a = ap.parse_args(argv)
    data = fetch(a.vm, a.start, a.end)
    with open(a.out, 'w') as f:
        json.dump(data, f, indent=1)
    print(f"{len(data['series'])} metrics with points for {', '.join(a.vm)}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
