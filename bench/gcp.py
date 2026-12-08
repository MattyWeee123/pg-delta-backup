"""Cloud runs: two Google Cloud VMs (source and destination), created for the run and always deleted after.

Each VM runs Debian 13 (PostgreSQL 17 from its own packages) with a separate data disk at /data, as in the
first phase's experiments. The source builds the database, the destination takes the old copy with
pg_basebackup, then the source changes 1% of the rows. Each lane runs with both VMs' caches dropped,
the link capped if asked (infra/gcp/throttle.sh on both), and the 0.1-second sampler
(experiments/network/util_series.py) on both VMs; its link and disk rates become the lane's gauges.

Guardrails: quota is checked before anything is created, and an unusually expensive run asks first; a run refuses to start
while another benchmark's VMs exist; every VM is labelled purpose=pg-delta-benchmark with an expiry time
(`python -m bench cleanup` deletes expired ones); and the VMs are deleted when the run ends, whatever happens.
"""
from __future__ import annotations

import io
import json
import os
import pwd
import re
import secrets
import subprocess
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import cost, engine
from bench.monitor import limits as gcp_limits
from bench.monitor.session import INSTALL as MONITOR_INSTALL, Monitor, merge_calibration, write_json
from bench.config import RunConfig
from bench.lanes import copy_events, error_lines, merge_gauges, pump_pg_basebackup
from bench.steps import no_steps
from pgdelta.events import EventLog
from viz import sampler

REPO = Path(__file__).resolve().parents[1]
IMAGE = ('debian-13', 'debian-cloud')
PGBIN = '/usr/lib/postgresql/17/bin'
BASE_LABELS = 'purpose=pg-delta-benchmark,owner=pg-delta-backup'
FAMILY_QUOTA = {'n2d': 'N2D_CPUS', 'n2': 'N2_CPUS', 'e2': 'E2_CPUS', 'c2d': 'C2D_CPUS', 'c2': 'C2_CPUS',
                'c3': 'C3_CPUS', 'n1': 'CPUS'}
CODE = ('pgdelta', 'experiments/network/util_series.py', 'infra/gcp/throttle.sh', 'bench/__init__.py',
        'bench/monitor', 'benchmarks/workloads/hammerdb')  # the last for the HammerDB driver VM


def gcloud(*args, check=True, timeout=None) -> subprocess.CompletedProcess:
    return subprocess.run(['gcloud', *map(str, args)], capture_output=True, text=True, check=check, timeout=timeout)


def delete_vms(vms, log, zone=None) -> list:
    """Delete the VMs at once; any delete gcloud refuses is logged by name with the command to finish it by hand
    (an expired sign-in once left a whole session's VMs running). Returns the names left running."""
    def delete(vm):
        z = zone or vm.zone
        try:
            out = gcloud('compute', 'instances', 'delete', vm.name, '--zone', z, '--quiet', check=False)
        except Exception as e:  # gcloud missing or hung: the VM is still running
            return vm.name, z, str(e)
        reason = (out.stderr or '').strip().splitlines()
        return (vm.name, z, reason[0] if reason else f'exit {out.returncode}') if out.returncode else None

    with ThreadPoolExecutor(max(1, len(vms))) as pool:
        left = [r for r in pool.map(delete, vms) if r]
    for name, z, reason in left:
        log(f'VM NOT DELETED, still running: {name} ({reason}); '
            f'delete it by hand: gcloud compute instances delete {name} --zone {z} --quiet')
    return [name for name, _, _ in left]


def _quotas(region: str) -> dict:
    out = gcloud('compute', 'regions', 'describe', region, '--format=json(quotas)')
    quotas = {q['metric']: (q['usage'], q['limit']) for q in json.loads(out.stdout).get('quotas', [])}
    project = gcloud('compute', 'project-info', 'describe', '--format=json(quotas)', check=False)
    if project.returncode == 0:
        for q in json.loads(project.stdout).get('quotas', []):
            if q['metric'] == 'CPUS_ALL_REGIONS':
                quotas['CPUS_ALL_REGIONS'] = (q['usage'], q['limit'])
    return quotas


def active_benchmarks() -> list[dict]:
    out = gcloud('compute', 'instances', 'list', '--filter=labels.purpose=pg-delta-benchmark',
                 '--format=json(name,zone.basename(),status,labels)', check=False)
    return json.loads(out.stdout or '[]') if out.returncode == 0 else []


def preflight(cfg: RunConfig, alongside: bool = False) -> dict:
    """Everything to know before creating VMs: the estimate, problems that block the run, warnings."""
    from viz.runs import DEFAULT_ROOTS
    report = {'estimate': cost.estimate(cfg, root=DEFAULT_ROOTS[0]), 'problems': [], 'warnings': [], 'quota': {}}
    try:
        account = gcloud('config', 'get-value', 'account').stdout.strip()
        project = gcloud('config', 'get-value', 'project').stdout.strip()
        report.update(account=account, project=project)
        if gcloud('auth', 'print-access-token', check=False).returncode:
            report['problems'].append('gcloud is not signed in: run `gcloud auth login`')
            return report
    except FileNotFoundError:
        report['problems'].append('gcloud is not installed: see https://cloud.google.com/sdk/docs/install')
        return report
    family = cfg.machine.split('-')[0]
    need_cpus = report['estimate']['vcpus']
    ssd = cfg.disk_type in ('pd-balanced', 'pd-ssd')
    spare_ssd = cfg.spare_disk_type in ('pd-balanced', 'pd-ssd')
    driver_boot = 50 if cfg.workload == 'hammerdb' else 0  # the HammerDB VM's pd-balanced boot disk
    need_ssd = 2 * cost.BOOT_GB + driver_boot + (2 * cfg.disk_gb if ssd else 0) + (2 * cfg.spare_disk_gb if spare_ssd else 0)
    need_hdd = (0 if ssd else 2 * cfg.disk_gb) + (0 if spare_ssd else 2 * cfg.spare_disk_gb)
    try:
        quotas = _quotas(cfg.region)
    except (subprocess.CalledProcessError, ValueError) as exc:
        report['problems'].append(f'could not read quotas: {exc}')
        return report
    checks = [('CPUS', need_cpus), (FAMILY_QUOTA.get(family, 'CPUS'), need_cpus), ('CPUS_ALL_REGIONS', need_cpus),
              ('SSD_TOTAL_GB', need_ssd)] + ([('DISKS_TOTAL_GB', need_hdd)] if need_hdd else []) \
        + ([('LOCAL_SSD_TOTAL_GB', 2 * cfg.local_ssds * cost.LOCAL_SSD_GIB)] if cfg.local_ssds else [])
    for metric, need in checks:
        if metric in quotas:
            used, limit = quotas[metric]
            report['quota'][metric] = {'used': used, 'limit': limit, 'need': need}
            if used + need > limit:
                report['problems'].append(f'quota {metric}: {used:.0f} used of {limit:.0f}, this run needs {need}')
    others = active_benchmarks()
    if others:
        names = ', '.join(f"{o['name']} ({o.get('status')})" for o in others)
        if alongside:  # --alongside: in parallel, within the quota checked above against what they use
            report['warnings'].append(f'running alongside another benchmark: {names}')
        else:
            report['problems'].append(f'another benchmark is running (one at a time): {names}. '
                                      f'If it is stale, `python -m bench cleanup --all` deletes benchmark VMs; '
                                      f'--alongside runs in parallel within the quota.')
    if not report['estimate']['machine_known']:
        report['warnings'].append(f'no price on file for {cfg.machine}: the dollar estimate assumes $0.30/hour')
    return report


def cleanup(all_benchmarks: bool = False, now: float | None = None) -> list[str]:
    """Delete benchmark VMs whose expiry label has passed (or every benchmark VM with all_benchmarks)."""
    now = now or time.time()
    deleted = []
    for vm in active_benchmarks():
        labels = vm.get('labels', {})
        expires = labels.get('pgd-expires', '')
        if all_benchmarks or (expires.isdigit() and int(expires) < now):
            gcloud('compute', 'instances', 'delete', vm['name'], '--zone', vm['zone'], '--quiet', check=False)
            deleted.append(vm['name'])
    return deleted


def login() -> str:
    """The user to log in to the VMs as: this computer's account name, from the system rather than $LOGNAME
    or $USER, which gcloud would otherwise use and which some launchers set to root (refused by the VMs)."""
    name = re.sub(r'[^a-z0-9_-]', '', pwd.getpwuid(os.getuid()).pw_name.lower())
    return name if name and name != 'root' else 'pgdbench'


class VM:
    def __init__(self, name: str, zone: str):
        self.name, self.zone, self.ip = name, zone, None
        self.target = f'{login()}@{name}'

    def ssh_argv(self, command: str) -> list[str]:
        return ['gcloud', 'compute', 'ssh', self.target, '--zone', self.zone, '--quiet',
                '--ssh-flag=-oServerAliveInterval=30', '--ssh-flag=-oStrictHostKeyChecking=no', '--command', command]

    def ssh(self, command: str, check=True, timeout=None) -> str:
        out = subprocess.run(self.ssh_argv(command), capture_output=True, text=True, timeout=timeout)
        if check and out.returncode:
            raise RuntimeError(f'{self.name}: `{command[:80]}` failed: {out.stderr.strip()[-400:]}')
        return out.stdout

    def popen(self, command: str, **kw) -> subprocess.Popen:
        return subprocess.Popen(self.ssh_argv(command), **kw)

    def scp_to(self, local: Path, remote: str) -> None:
        subprocess.run(['gcloud', 'compute', 'scp', '--zone', self.zone, '--quiet', str(local), f'{self.target}:{remote}'],
                       check=True, capture_output=True)

    def scp_from(self, remote: str, local: Path) -> None:
        subprocess.run(['gcloud', 'compute', 'scp', '--zone', self.zone, '--quiet', f'{self.target}:{remote}', str(local)],
                       check=True, capture_output=True)


def _code_tarball(path: Path) -> None:
    with tarfile.open(path, 'w:gz') as tar:
        for item in CODE:
            tar.add(REPO / item, arcname=item,  # not this machine's build of pgdelta/native.c: each VM builds its own
                    filter=lambda t: None if '__pycache__' in t.name or '/_native.' in t.name else t)


PROVISION = f"""set -e
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq update > /dev/null
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y postgresql-17 postgresql-client-17 python3 iperf3 gcc > /dev/null
sudo systemctl stop postgresql > /dev/null 2>&1 || true
sudo systemctl disable postgresql > /dev/null 2>&1 || true
# With local NVMe SSDs (bench/config.py local_ssds) the run works on them, striped at /data, and the data disk,
# restored from the snapshot, is mounted at /snap to copy from (bench/hammer.py STAGE). Otherwise the data
# disk is /data.
nvme=$(ls /dev/disk/by-id/google-local-nvme-ssd-* 2>/dev/null | grep -v part || true)
if [ -n "$nvme" ]; then data=/snap; else data=/data; fi
# A data disk created from a snapshot (bench/hammer_build.py) already holds a filesystem and the database: keep
# it, grow the filesystem to the disk, and give its files to this VM's user. A new disk gets a filesystem.
# -m 0: no blocks held back for root (ext4 keeps 5% by default, which the database can't use)
if sudo blkid /dev/disk/by-id/google-data > /dev/null 2>&1; then restored=1; else
  restored=0; sudo mkfs.ext4 -q -F -m 0 /dev/disk/by-id/google-data; fi
sudo mkdir -p $data && sudo mount -o noatime /dev/disk/by-id/google-data $data && sudo chown "$USER" $data
if [ "$restored" = 1 ]; then
  sudo resize2fs /dev/disk/by-id/google-data > /dev/null 2>&1
  sudo chown -R "$USER": $data
fi
if [ -n "$nvme" ]; then
  # One striped volume (RAID 0) over every local SSD. The inode tables and journal are written now
  # (lazy_*_init=0), not by a kernel thread in the background during the measurements; no discard pass.
  sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y --no-install-recommends mdadm > /dev/null
  sudo mdadm --create /dev/md0 --level=0 --raid-devices=$(echo $nvme | wc -w) $nvme --run > /dev/null 2>&1
  sudo mkfs.ext4 -q -F -m 0 -E nodiscard,lazy_itable_init=0,lazy_journal_init=0 /dev/md0
  sudo mkdir -p /data && sudo mount -o noatime /dev/md0 /data && sudo chown "$USER" /data
fi
if [ -e /dev/disk/by-id/google-spare ]; then  # the HammerDB run's spare disk: the pristine copies (bench/hammer.py)
  sudo mkfs.ext4 -q -F -m 0 /dev/disk/by-id/google-spare
  sudo mkdir -p /spare && sudo mount -o noatime /dev/disk/by-id/google-spare /spare && sudo chown "$USER" /spare
fi
mkdir -p ~/pgd && tar -xzf ~/code.tgz -C ~/pgd
# pgdelta's native core (pgdelta/native.c): one call per run of pages for the digests and page checksums.
(cd ~/pgd && python3 -m pgdelta.native > /dev/null)
{PGBIN}/postgres --version
"""


def run_gcp(cfg: RunConfig, run_dir: Path, log=print, keep: bool = False, steps=None) -> dict:
    if cfg.workload == 'hammerdb':
        from bench.hammer import run
        return run(cfg, run_dir, log=log, keep=keep, steps=steps)
    step = steps.step if steps else no_steps
    tag = (re.sub(r'[^a-z0-9]', '', cfg.name.lower())[-10:] or 'run') + secrets.token_hex(2)
    expires = int(time.time() + cfg.ttl_minutes * 60)
    labels = f'{BASE_LABELS},pgd-bench={tag},pgd-expires={expires}'
    src, dst = VM(f'pgd-bench-{tag}-src', cfg.zones[0]), VM(f'pgd-bench-{tag}-dst', cfg.zones[1])
    facts = {'vms': {'source': src.name, 'destination': dst.name, 'zones': cfg.zones, 'machine': cfg.machine,
                     'disk': f'{cfg.disk_gb} GB {cfg.disk_type}', 'image': IMAGE[0]}, 'lanes': {}}
    created = []
    lock = threading.Lock()
    mon = Monitor(cfg.monitor, psql=f'{PGBIN}/psql')
    lane_ends = []

    def create(vm: VM):
        out = gcloud('compute', 'instances', 'create', vm.name, '--zone', vm.zone, '--machine-type', cfg.machine,
                     '--image-family', IMAGE[0], '--image-project', IMAGE[1], '--boot-disk-size', f'{cost.BOOT_GB}GB',
                     '--boot-disk-type', 'pd-balanced',
                     f'--create-disk=name={vm.name}-data,size={cfg.disk_gb},type={cfg.disk_type},device-name=data,auto-delete=yes',
                     *(['--min-cpu-platform', cfg.cpu_platform] if cfg.cpu_platform else []),
                     '--labels', labels, '--format=json')
        with lock:
            created.append(vm)
        vm.ip = json.loads(out.stdout)[0]['networkInterfaces'][0]['networkIP']

    try:
        log(f'creating {src.name} ({src.zone}) and {dst.name} ({dst.zone}), {cfg.machine} …')
        with step('vms'):
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(create, (src, dst)))
            for vm in (src, dst):
                for _ in range(40):
                    attempt = subprocess.run(vm.ssh_argv('true'), capture_output=True, text=True)
                    if attempt.returncode == 0:
                        break
                    time.sleep(5)
                else:
                    raise RuntimeError(f'{vm.name}: ssh never became ready: {attempt.stderr.strip()[-300:]}')
        log('installing PostgreSQL 17 and the code on both VMs …')
        with step('install'):
            tarball = run_dir / 'code.tgz'
            _code_tarball(tarball)
            with ThreadPoolExecutor(2) as pool:
                versions = list(pool.map(lambda vm: (vm.scp_to(tarball, 'code.tgz'), vm.ssh(PROVISION))[1], (src, dst)))
            tarball.unlink()
            found = re.search(r'\d+\.\d+', versions[0])
            facts['postgres'] = found.group(0) if found else 'unknown'
            facts['rtt_ms'] = _rtt(src, dst)
        if mon.on:
            log('profiling: installing the tools, measuring the ceilings …')
            with step('calibrate'):
                _monitor_session(mon, cfg, src, dst, run_dir)

        rows = cfg.scale * 100_000
        where = 'aid % 100 = 0' if cfg.change == 'uniform' else f'aid <= {rows // 100}'
        psql = f'{PGBIN}/psql -h /tmp -U postgres -qAt postgres'
        log(f'building the database (scale {cfg.scale}) and the old copy …')
        with step('build'):
            src.ssh(f"""set -e
{PGBIN}/initdb -D /data/S -U postgres --data-checksums -A trust -E UTF8 --locale=C.UTF-8 > /dev/null
echo "listen_addresses = '*'" >> /data/S/postgresql.conf
printf 'host all all {dst.ip}/32 trust\\nhost replication all {dst.ip}/32 trust\\n' >> /data/S/pg_hba.conf
{PGBIN}/pg_ctl -D /data/S -l /data/S.log -w start -o '-p 5432 -c unix_socket_directories=/tmp' > /dev/null
{PGBIN}/pgbench -i -s {cfg.scale} -h /tmp -U postgres postgres > /dev/null 2>&1""")
        with step('copy'):
            dst.ssh(f'{PGBIN}/pg_basebackup -h {src.ip} -U postgres -D /data/B -X stream -c fast')
            src.ssh(f'{psql} -c "UPDATE pgbench_accounts SET abalance = abalance + 7 WHERE {where}" -c CHECKPOINT')
            expect = src.ssh(f'{psql} -c "SELECT count(*), sum(abalance) FROM pgbench_accounts"').strip()
            facts['database_bytes'] = int(src.ssh('du -sb /data/S | cut -f1').split()[0])
            if mon.on:  # PostgreSQL's settings, from the running server
                src.ssh(mon.facts('source', PGBIN, _commit(), conn='host=/tmp user=postgres dbname=postgres'))
                src.scp_from('/data/mon/facts-source.json', run_dir / 'facts-source.json')

        running = True
        raw = run_dir / 'raw'
        for lane in cfg.lanes():
            with step('lane:' + lane['id']):
                lane_id, path = lane['id'], run_dir / f"events-{lane['id']}.jsonl"
                if lane['method'] == 'pg_basebackup' and not running:
                    src.ssh(f"{PGBIN}/pg_ctl -D /data/S -l /data/S.log -w start -o '-p 5432 -c unix_socket_directories=/tmp' > /dev/null")
                    running = True
                if lane['method'] != 'pg_basebackup' and running:
                    src.ssh(f'{PGBIN}/pg_ctl -D /data/S -m fast -w stop > /dev/null')
                    running = False
                if lane['method'] == 'pgdelta-inplace':  # a fresh copy of B to patch, before caches drop
                    dst.ssh('rm -rf /data/Bw && cp -a /data/B /data/Bw')
                log(f'lane {lane_id} …')
                for vm, role, peer in ((src, 'source', dst.ip), (dst, 'dest', src.ip)):
                    vm.ssh(f'sync; echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null; '
                           f'nohup python3 ~/pgd/experiments/network/util_series.py > /data/util.txt 2> /dev/null '
                           f'< /dev/null & echo $! > /data/util.pid')
                    if mon.on:
                        vm.ssh(mon.start(role, lane_id, peers=[peer]))
                    if cfg.link != 'full':
                        vm.ssh(f'sudo bash ~/pgd/infra/gcp/throttle.sh {cfg.link} > /dev/null')
                if mon.on and running:
                    src.ssh(mon.start_pgpoll(lane_id))
                time.sleep(1.0 if mon.on else 0.5)
                if lane['method'] == 'pg_basebackup':
                    times, result = _lane_pg_basebackup(src, dst, path, lane_id)
                else:
                    times, result = _lane_pgdelta(src, dst, path, lane, run_dir, facts['database_bytes'], expect,
                                                  mon)
                lane_ends.append(times.get('t1') or time.time())
                lane_raw = raw / lane_id
                lane_raw.mkdir(parents=True, exist_ok=True)
                for vm, side in ((src, 'source'), (dst, 'dest')):
                    if cfg.link != 'full':
                        vm.ssh('sudo bash ~/pgd/infra/gcp/throttle.sh off > /dev/null', check=False)
                    vm.ssh('kill $(cat /data/util.pid); sleep 0.4', check=False)
                    vm.scp_from('/data/util.txt', lane_raw / f'util-{side}.txt')
                (lane_raw / 'meta.json').write_text(json.dumps({**times, 'status': 0 if result.get('ok') else 1,
                                                                'arm': lane_id}))
                if mon.on:
                    _monitor_lane_end(mon, cfg, src, dst, lane, times, path, run_dir, inplace_target='/data/Bw')
                gauges = [e | {'method': lane_id} for e in sampler.lane_events(lane_raw) if e['kind'] == 'gauges']
                merge_gauges(path, gauges)
                facts['lanes'][lane_id] = result
        if running:
            src.ssh(f'{PGBIN}/pg_ctl -D /data/S -m fast -w stop > /dev/null', check=False)
        checked = [lane for lane in facts['lanes'].values() if 'match' in lane]
        facts['verify'] = {'source': expect, 'copy': checked[0]['copy'] if checked else None,
                           'checked': bool(checked), 'match': all(lane['match'] for lane in checked)}
        log(f"copy check: source {expect}, {len(checked)} pgdelta copies: "
            f"{'all MATCH' if facts['verify']['match'] else 'MISMATCH'}")
        return facts
    finally:
        if created and not keep:
            log('deleting the VMs …')
            with step('delete'):
                left = delete_vms(created, log)
            facts['vms']['deleted'] = not left
        elif steps:
            steps.skip('delete')
        if mon.on and lane_ends:
            with step('analyze'):
                _monitor_finish(mon, cfg, [vm.name for vm in created], lane_ends, run_dir, log)


def _commit() -> str:
    out = subprocess.run(['git', '-C', str(REPO), 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True)
    dirty = subprocess.run(['git', '-C', str(REPO), 'status', '--porcelain', '--untracked-files=no'],
                           capture_output=True, text=True).stdout.strip()
    return (out.stdout.strip() or 'unknown') + ('-dirty' if dirty else '')


def _monitor_session(mon: Monitor, cfg: RunConfig, src: VM, dst: VM, run_dir: Path) -> None:
    """Profiling's session start (bench/monitor/session.py): tools, which VM is which, Google's limits, the
    machines' facts, and the ceilings measured on them (disk on both at once, then the link from the source)."""
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda vm: vm.ssh(MONITOR_INSTALL, timeout=900), (src, dst)))
    write_json(run_dir / 'roles.json', {'source': src.name, 'dest': dst.name, 'source_ip': src.ip,
                                        'dest_ip': dst.ip})
    write_json(run_dir / 'limits.json', gcp_limits.expected(cfg.machine, cfg.disk_type, cfg.disk_gb, cfg.local_ssds))
    commit = _commit()
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda pair: (pair[0].ssh(mon.facts(pair[1], PGBIN, commit)),
                                    pair[0].scp_from(f'/data/mon/facts-{pair[1]}.json',
                                                     run_dir / f'facts-{pair[1]}.json')),
                      ((src, 'source'), (dst, 'dest'))))
    if not mon.opts['calibrate']:
        return
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda vm: vm.ssh(mon.calibrate_disk(), timeout=600), (src, dst)))
    dst.ssh('pkill -x iperf3; iperf3 -s -D > /dev/null 2>&1; sleep 0.5', check=False)
    try:
        src.ssh(mon.calibrate_link(dst.ip), timeout=600)
    finally:
        dst.ssh('pkill -x iperf3', check=False)
    # The language check: pgdelta's whole pipeline between two identical copies in memory, on this CPU.
    out = subprocess.run(src.ssh_argv(mon.pipeline_check(PGBIN)), capture_output=True, text=True, timeout=900)
    if out.returncode:  # a cross-check of the language, not a reason to stop the run
        (run_dir / 'pipeline-check.err').write_text(out.stdout[-2000:] + out.stderr[-2000:])
    parts = {}
    for vm, role in ((src, 'source'), (dst, 'dest')):
        local = run_dir / f'calibration-{role}.json'
        vm.scp_from('/data/mon/calibration.json', local)
        parts[role] = json.loads(local.read_text())
    write_json(run_dir / 'calibration.json', merge_calibration(parts))


def _fetch_profiles(mon: Monitor, vms, lane_id: str, run_dir: Path, log=print) -> list[str]:
    """Fetch each VM's profiling tarball; one that can't be fetched is logged and named, not fatal: the copy's
    time, its check and its share don't depend on it."""
    def one(pair):
        vm, role = pair
        try:
            mon.fetch(vm, role, lane_id, run_dir)
            return None
        except Exception as exc:
            said = (getattr(exc, 'stderr', None) or b'')
            said = said.decode(errors='replace') if isinstance(said, bytes) else str(said)
            miss = f'{role}: {type(exc).__name__} {said.strip()[-300:]}'.strip()
            log(f'  profiling: the {role} profiles were not fetched ({miss}); going on without them')
            return miss
    with ThreadPoolExecutor(2) as pool:
        return [m for m in pool.map(one, vms) if m]


def _monitor_lane_end(mon: Monitor, cfg: RunConfig, src: VM, dst: VM, lane: dict, times: dict, path: Path,
                      run_dir: Path, inplace_target: str, log=print) -> None:
    """After a copy: stop and fetch the profiling on both VMs, record the lane's timing and progress events
    beside them, and the optional extras (true changed pages, pg_verifybackup's time)."""
    lane_id = lane['id']
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda pair: pair[0].ssh(mon.stop(pair[1], lane_id), timeout=1800),
                      ((src, 'source'), (dst, 'dest'))))
    missing = _fetch_profiles(mon, ((src, 'source'), (dst, 'dest')), lane_id, run_dir, log)
    lane_dir = run_dir / 'lanes' / lane_id
    lane_dir.mkdir(parents=True, exist_ok=True)
    meta = {**times, 'method': lane['method'], 'arm': lane_id}
    if missing:
        meta['profiles_missing'] = missing
    if lane['method'] == 'pg_basebackup' and mon.opts['verify_backup']:
        out = dst.ssh(f'S=$(date +%s.%N); {PGBIN}/pg_verifybackup -q /data/full; E=$(date +%s.%N); '
                      f'echo "$S $E"', check=False, timeout=7200).split()
        if len(out) == 2:
            meta['verify_s'] = round(float(out[1]) - float(out[0]), 2)
    write_json(lane_dir / 'meta.json', meta)
    if path.exists():
        (lane_dir / 'events.jsonl').write_text(path.read_text())


def _monitor_finish(mon: Monitor, cfg: RunConfig, vms: list[str], lane_ends: list[float], run_dir: Path,
                    log) -> None:
    """Google's per-minute metrics (they appear up to 4 minutes late) and the analysis."""
    if mon.opts['cloud_metrics'] and vms:
        from bench.monitor import gcp_metrics
        wait = lane_ends[-1] + 240 - time.time()
        if wait > 0:
            log(f'profiling: waiting {wait:.0f} s for Google\'s metrics …')
            time.sleep(wait)
        try:
            meta = [json.loads(p.read_text()) for p in (run_dir / 'lanes').glob('*/meta.json')]
            start = min(m['t0'] for m in meta) if meta else lane_ends[0] - 3600
            write_json(run_dir / 'gcp-metrics.json', gcp_metrics.fetch(vms, start, lane_ends[-1]))
        except Exception as exc:  # the metrics are a cross-check; the run's own data stands without them
            log(f'profiling: Google\'s metrics not fetched: {exc}')
    from bench.monitor import analyze
    try:
        for lane in analyze.analyze(run_dir):
            log(f"profile {lane['lane']}: {lane['elapsed_s']} s, best possible {lane['best_possible']['seconds']} s "
                f"({lane['best_possible']['limited_by']}), bottleneck {lane['bottleneck_share']}")
    except Exception as exc:
        log(f'profiling: analysis failed ({exc}); the raw files are in {run_dir}')


def _rtt(src: VM, dst: VM) -> float | None:
    out = src.ssh(f'ping -c 5 -q {dst.ip} | tail -1', check=False)
    found = re.search(r'= [\d.]+/([\d.]+)/', out)
    return float(found.group(1)) if found else None


def _times(stderr_text: str) -> dict:
    found = dict(re.findall(r'^(T[01]) ([\d.]+)$', stderr_text, re.M))
    return {'t0': float(found['T0']), 't1': float(found['T1'])} if 'T0' in found and 'T1' in found else {}


def _lane_pg_basebackup(src: VM, dst: VM, path: Path, lane_id: str, pgbin: str = PGBIN):
    events = EventLog(path, method=lane_id)
    events.emit('start')
    command = (f'rm -rf /data/full; echo T0 $(date +%s.%N); '
               f'{pgbin}/pg_basebackup -h {src.ip} -U postgres -D /data/full -X stream -c fast -P; rc=$?; '
               f'echo T1 $(date +%s.%N); exit $rc')
    proc = dst.popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out_text = io.StringIO()
    reader = threading.Thread(target=lambda: out_text.write(proc.stdout.read().decode()), daemon=True)
    reader.start()
    stderr_path = path.with_suffix('.stderr')  # everything pg_basebackup printed: its errors come here
    with open(stderr_path, 'wb') as raw:
        total = pump_pg_basebackup(proc.stderr, events, raw)
    rc = proc.wait()
    reader.join()
    times = _times(out_text.getvalue())
    # Timed on the VM, like every lane: the clock here also counts ssh's start-up, about 2.7 s, which made
    # pg_basebackup look that much slower in every cloud run published before this fix.
    elapsed = round(times['t1'] - times['t0'], 4) if times else round(time.perf_counter() - events.started, 4)
    events.emit('done', ok=rc == 0, elapsed=elapsed, bytes_sent=total, total_bytes=total)
    events.close()
    if rc:
        said = error_lines(stderr_path.read_text(errors='replace'))
        raise RuntimeError(f'pg_basebackup failed on the destination (exit {rc}): {said or "it printed no error"}')
    return times, {'elapsed': elapsed, 'bytes_sent': total, 'total_bytes': total, 'ok': True}


def _lane_pgdelta(src: VM, dst: VM, path: Path, lane: dict, run_dir: Path, total: int, expect: str,
                  mon: Monitor | None = None):
    """One pgdelta lane (bench/engine.py): its progress streams back over ssh as it runs, it is timed on the
    source VM like every lane, and then its copy is started and checked, and removed to keep the disk free."""
    lane_id, method = lane['id'], lane['method']
    inplace = method == 'pgdelta-inplace'
    target = '/data/Bw' if inplace else '/data/O'
    control = f'{PGBIN}/pg_controldata'
    output = '' if inplace else f'--output {target} '
    mon = mon or Monitor({'enabled': False})
    receiver = dst.popen(f"{'' if inplace else f'rm -rf {target}; '}cd ~/pgd && {mon.pyspy('dest', lane_id)}"
                         f"python3 -m pgdelta receive "
                         f"--basis {target if inplace else '/data/B'} {output}--listen 0.0.0.0:{engine.PORT} "
                         f"{' '.join(engine.receiver_args(method, control))} {mon.receiver_events(lane_id)}",
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(60):
        if f':{engine.PORT} ' in dst.ssh(f"ss -ltn | grep ':{engine.PORT} ' || true"):
            break
        time.sleep(0.5)
    else:
        receiver.kill()
        raise RuntimeError('the pgdelta receiver never started listening')
    command = (f"cd ~/pgd && echo T0 $(date +%s.%N) >&2; {mon.pyspy('source', lane_id)}python3 -m pgdelta send "
               f"--source /data/S "
               f"--connect {dst.ip}:{engine.PORT} {' '.join(engine.sender_args(control))} --events - "
               f"--stats-json /data/send.json; rc=$?; echo T1 $(date +%s.%N) >&2; exit $rc")
    sender = src.popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err = io.StringIO()
    reader = threading.Thread(target=lambda: err.write(sender.stderr.read().decode(errors='replace')), daemon=True)
    reader.start()
    copy_events(sender.stdout, path, lane_id)
    rc = sender.wait()
    reader.join()
    receiver_err = receiver.communicate(timeout=300)[1].decode(errors='replace')
    if rc or receiver.returncode:
        raise RuntimeError(f'pgdelta failed: {err.getvalue().strip()[-300:]} {receiver_err.strip()[-300:]}')
    times = _times(err.getvalue())
    stats = run_dir / f'stats-{lane_id}.json'
    src.scp_from('/data/send.json', stats)
    result = engine.facts(stats, times['t1'] - times['t0'], total)
    result['copy'] = dst.ssh(f"""set -e
{PGBIN}/pg_ctl -D {target} -l /data/check.log -w start -o '-p 5434 -c listen_addresses= -c unix_socket_directories=/tmp' > /dev/null
{PGBIN}/psql -h /tmp -p 5434 -U postgres -qAt postgres -c "SELECT count(*), sum(abalance) FROM pgbench_accounts"
{PGBIN}/pg_ctl -D {target} -m fast -w stop > /dev/null""").strip()
    result['match'] = result['copy'] == expect
    if inplace and mon.on and mon.opts['pagediff']:  # before the copy goes: B against the refreshed copy
        dst.ssh(f'python3 ~/pgd/bench/monitor/pagediff.py --old /data/B --new {target} '
                f'--out {mon.lane_dir(lane_id)}/pagediff.json > /dev/null', timeout=7200)
    dst.ssh(f'rm -rf {target}')
    return times, result

