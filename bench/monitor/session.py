"""The controller's side of profiling: the shell commands bench/gcp.py runs on the VMs, and what it fetches.

Per session (once, after install): host facts, calibration (disk on both VMs, the link both ways with 1 and 8
connections, round trip, hashing), Google's documented limits, and which VM is which (roles.json).
Per copy (lane), on both VMs: the host sampler, system-wide CPU samples (perf, 49 Hz), off-CPU time of the copy's
own processes (bpftrace), and, while the source's server runs, the PostgreSQL poller; pgdelta runs under py-spy
(99 Hz, not pausing it, idle stacks included) and its receiver writes progress events. After the copy everything
is stopped, profiles are folded into stacks on the VM, and the lane's directory comes back as one tarball.
At the end: Google's per-minute metrics, and the analysis (bench/monitor/analyze.py).

`monitor` options (RunConfig.monitor), all true/false: see OPTIONS.
"""
from __future__ import annotations

import json
import shlex
import tarfile
from pathlib import Path

MON = '/data/mon'
CODE = '~/pgd/bench/monitor'
OPTIONS = {'enabled': True,         # everything below; off: only the 0.1 s gauges the live viewer shows
           'calibrate': True,       # fio, iperf3, ping and hashing speed at the session's start
           'perf': True,            # system-wide on-CPU samples on both VMs during each copy
           'pyspy': True,           # pgdelta's Python stacks, on- and off-CPU, during each copy
           'offcpu': True,          # where pg_basebackup and pgdelta block, from the kernel (bpftrace)
           'symbols': False,        # fetch PostgreSQL's debug symbols for perf (debuginfod; slower to fold)
           'pagediff': False,       # count the true changed pages after each in-place copy (reads both copies)
           'verify_backup': False,  # time pg_verifybackup after each pg_basebackup copy, separately
           'cloud_metrics': True}   # Google's per-minute disk, CPU and network metrics, after the run
PERF_HZ, PYSPY_HZ = 49, 49  # py-spy at 99 Hz cost about a fifth of a vCPU in the smoke test
# Map entries for the off-CPU trace: bpftrace's default (4096) overflowed on Dec 1, with the native reader
# threads and the hash workers all named python3. Both spellings, for older and newer bpftrace.
OFFCPU_MAP_KEYS = 1 << 20
# The device behind /data; a bind mount or volume prints as '/dev/vdb1[/path]', so the bracket goes.
DATA_DEVICE = "$(basename \"$(realpath \"$(findmnt -no SOURCE /data | sed 's/\\[.*//')\")\")"
# python3 is a pgdelta main thread (or a hashing process); pgdelta-* its other threads (pgdelta.threadnames).
OFFCPU_COMMS = ('pg_basebackup', 'python3', 'pgdelta-*', 'pg_receivewal', 'postgres')
# Under a HammerDB load the source runs hundreds of postgres backends: tracing them all filled 16 GB of off-CPU
# stacks in one 50 GB run and broke the fetch. So only the copies' own client processes are traced there.
OFFCPU_COMMS_UNDER_LOAD = ('pg_basebackup', 'python3', 'pgdelta-*', 'pg_receivewal')
INSTALL = """set -e
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y fio iperf3 linux-perf bpftrace python3-pip > /dev/null
python3 -m pip install -q --user --break-system-packages py-spy > /dev/null
sudo ln -sf "$HOME/.local/bin/py-spy" /usr/local/bin/py-spy
mountpoint -q /sys/kernel/tracing || sudo mount -t tracefs nodev /sys/kernel/tracing || true
"""


def options(given: dict | None) -> dict:
    given = given or {}
    unknown = set(given) - set(OPTIONS)
    if unknown:
        raise ValueError(f'monitor: unknown options {", ".join(sorted(unknown))}; known: {", ".join(OPTIONS)}')
    if any(not isinstance(v, bool) for v in given.values()):
        raise ValueError('monitor: every option is true or false')
    return {**OPTIONS, **given}


class Monitor:
    def __init__(self, opts: dict | None = None, psql='psql', offcpu_comms=OFFCPU_COMMS):
        self.opts, self.psql, self.offcpu_comms = options(opts), psql, tuple(offcpu_comms)

    @property
    def on(self):
        return self.opts['enabled']

    def lane_dir(self, lane):
        return f'{MON}/{lane}'

    # ---- per lane -------------------------------------------------------------------------------------------

    def start(self, role, lane, peers=(), profilers=True):
        """Start the sampler, and the profilers asked for, on one VM (returns at once). One command per line:
        `a && b &` would put the whole chain, mkdir included, in the background. profilers=False starts the
        sampler alone (cheap, for a long warm-up); start_profilers adds the rest later."""
        d = self.lane_dir(lane)
        cmd = [f'mkdir -p {d}',
               f'sudo nohup python3 {CODE}/sampler.py --out {d}/host-{role}.jsonl --peers {",".join(peers) or "-"} '
               f'> {d}/sampler.log 2>&1 < /dev/null &', f'echo $! > {d}/sampler.pid']
        if profilers:
            cmd.append(self.start_profilers(role, lane))
        return '\n'.join(cmd)

    def start_profilers(self, role, lane):
        """perf and bpftrace (those asked for) on one VM, waiting until bpftrace is attached."""
        d = self.lane_dir(lane)
        cmd = [f'mkdir -p {d}']
        if self.opts['perf']:
            cmd += [f'sudo nohup perf record -F {PERF_HZ} -g -a -o {d}/perf-{role}.data > {d}/perf.log 2>&1 '
                    f'< /dev/null &', f'echo $! > {d}/perf.pid']
        if self.opts['offcpu']:
            comms = ' '.join(f'--comm {shlex.quote(c)}' for c in self.offcpu_comms)  # 'pgdelta-*' unglobbed
            cmd += [f'python3 {CODE}/collapse.py offcpu-script {comms} > {d}/offcpu.bt',
                    f'sudo env BPFTRACE_MAX_MAP_KEYS={OFFCPU_MAP_KEYS} BPFTRACE_MAP_KEYS_MAX={OFFCPU_MAP_KEYS} nohup bpftrace '
                    f'-o {d}/offcpu-{role}.txt {d}/offcpu.bt > {d}/bpftrace.log 2>&1 < /dev/null &',
                    f'echo $! > {d}/bpftrace.pid',
                    # bpftrace compiles its program first (seconds of CPU): the copy waits until it is attached.
                    f'for i in $(seq 120); do grep -q Attaching {d}/bpftrace.log {d}/offcpu-{role}.txt 2>/dev/null '
                    f'&& break; sleep 0.5; done']
        return '\n'.join(cmd)

    def start_pgpoll(self, lane, conn='host=/tmp user=postgres dbname=postgres', orders_conn=None):
        """The PostgreSQL poller; with `orders_conn` (a TPROC-C database) also the new-orders poller, every 5 s."""
        d = self.lane_dir(lane)
        cmd = (f'mkdir -p {d}\nnohup python3 {CODE}/pgpoll.py --out {d}/pg-source.jsonl --psql {self.psql} '
               f'--conn {shlex.quote(conn)} > {d}/pgpoll.log 2>&1 < /dev/null &\necho $! > {d}/pgpoll.pid')
        if orders_conn:
            cmd += (f'\nnohup python3 {CODE}/pgpoll.py --orders --every 5 --out {d}/orders-source.jsonl '
                    f'--psql {self.psql} --conn {shlex.quote(orders_conn)} > {d}/orders.log 2>&1 < /dev/null &\n'
                    f'echo $! > {d}/orders.pid')
        return cmd

    def pyspy(self, role, lane):
        """A prefix for the pgdelta command line: py-spy launches it, so needs no extra rights to read it."""
        if not (self.on and self.opts['pyspy']):
            return ''
        return (f'py-spy record --nonblocking --idle --threads --subprocesses --rate {PYSPY_HZ} --format raw '
                f'--output {self.lane_dir(lane)}/pyspy-{role}.folded -- ')

    def receiver_events(self, lane):
        return f'--events {self.lane_dir(lane)}/recv-events.jsonl' if self.on else ''

    def stop(self, role, lane):
        """Stop everything on one VM, fold the profiles there, and pack the lane's directory."""
        d = self.lane_dir(lane)
        symbols = 'env DEBUGINFOD_URLS=https://debuginfod.debian.net ' if self.opts['symbols'] else ''
        return f"""D={d}
for f in sampler pgpoll orders; do [ -f $D/$f.pid ] && sudo kill -TERM $(cat $D/$f.pid) 2>/dev/null; done
for f in perf bpftrace; do [ -f $D/$f.pid ] && sudo kill -INT $(cat $D/$f.pid) 2>/dev/null; done
for i in $(seq 240); do alive=0; for f in sampler pgpoll orders perf bpftrace; do  # a zombie (Z) has exited
  [ -f $D/$f.pid ] && ps -o stat= -p $(cat $D/$f.pid) 2>/dev/null | grep -qv '^Z' && alive=1; done
  [ $alive = 0 ] && break; sleep 0.5; done
if [ -f $D/perf-{role}.data ]; then
  sudo {symbols}timeout 900 perf script -i $D/perf-{role}.data 2> $D/perf-script.log | python3 {CODE}/collapse.py perf > $D/oncpu-{role}.folded
  sudo rm -f $D/perf-{role}.data
fi
[ -f $D/offcpu-{role}.txt ] && python3 {CODE}/collapse.py bpftrace < $D/offcpu-{role}.txt > $D/offcpu-{role}.folded
sudo tar -C {MON} -czf {MON}/{lane}-{role}.tgz {lane} && sudo chown "$(id -un)" {MON}/{lane}-{role}.tgz
"""

    def fetch(self, vm, role, lane, run_dir: Path):
        """The lane's tarball from one VM, unpacked into run_dir/lanes/<lane>/."""
        local = run_dir / f'{lane}-{role}.tgz'
        vm.scp_from(f'{MON}/{lane}-{role}.tgz', local)
        target = run_dir / 'lanes'
        target.mkdir(parents=True, exist_ok=True)
        with tarfile.open(local) as tar:
            tar.extractall(target, filter='data')
        local.unlink()
        vm.ssh(f'rm -rf {self.lane_dir(lane)} {MON}/{lane}-{role}.tgz', check=False)

    # ---- per session ----------------------------------------------------------------------------------------

    def facts(self, role, pgbin, commit='', conn=None):
        server = f'--psql {pgbin}/psql --conn {shlex.quote(conn)} ' if conn else ''
        return (f'mkdir -p {MON} && python3 {CODE}/facts.py --out {MON}/facts-{role}.json --pgbin {pgbin} '
                f'{server}--device "{DATA_DEVICE}" --commit {commit or "-"}')

    def calibrate_disk(self):
        return f'mkdir -p {MON} && python3 {CODE}/calibrate.py --out {MON}/calibration.json disk --dir /data'

    def calibrate_link(self, peer):
        return (f'mkdir -p {MON} && python3 {CODE}/calibrate.py --out {MON}/calibration.json net --peer {peer} && '
                f'python3 {CODE}/calibrate.py --out {MON}/calibration.json ping --peer {peer} && '
                f'python3 {CODE}/calibrate.py --out {MON}/calibration.json hash')

    def pipeline_check(self, pgbin, scale=100):
        """The language check: pgdelta's whole pipeline between two identical copies in memory (/dev/shm)."""
        # Two copies at about 25 MB per pgbench scale unit, in at most 40% of free memory and of /dev/shm (a
        # small machine gets a smaller database; below scale 5 the check is skipped).
        return f"""set -e
SHM=$(df -m --output=avail /dev/shm | tail -1); MEM=$(awk '/MemAvailable/ {{print int($2 / 1024)}}' /proc/meminfo)
ROOM=$(( SHM < MEM * 4 / 10 ? SHM : MEM * 4 / 10 )); SCALE=$(( ROOM / 50 ))
[ $SCALE -gt {scale} ] && SCALE={scale}
[ $SCALE -lt 5 ] && {{ echo "pipeline check skipped: $ROOM MB of room"; exit 0; }}
P=/dev/shm/pgd-pipeline; rm -rf $P; mkdir -p $P
{pgbin}/initdb -D $P/S -U postgres -A trust > /dev/null
{pgbin}/pg_ctl -D $P/S -l $P/log -w start -o "-p 5499 -c listen_addresses= -c unix_socket_directories=$P" > /dev/null
{pgbin}/pgbench -i -s $SCALE -h $P -p 5499 -U postgres postgres > /dev/null 2>&1
{pgbin}/pg_ctl -D $P/S -m fast -w stop > /dev/null
cp -a $P/S $P/B
mkdir -p {MON} && python3 {CODE}/calibrate.py --out {MON}/calibration.json pipeline --source $P/S --basis $P/B --pg-controldata {pgbin}/pg_controldata
rm -rf $P"""


def merge_calibration(parts: dict) -> dict:
    """calibration.json from each VM, keyed by role, into one: the session's ceilings take the slower VM's
    disk (both read and write a copy), the source's link, ping and hashing."""
    merged = {'by_role': parts}
    disks = [p.get('disk') for p in parts.values() if p.get('disk')]
    if disks:
        merged['disk'] = {kind: min((d[kind] for d in disks), key=lambda x: x['mib_s']) for kind in disks[0]}
    source = parts.get('source', {})
    for key in ('net', 'ping', 'hash', 'pipeline'):
        if key in source:
            merged[key] = source[key]
    return merged


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=1))
