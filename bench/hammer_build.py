"""Build a HammerDB TPROC-C database once and save it as a Google snapshot, so experiments start from it.

    python -m bench.hammer_build --name hdb480 --warehouses 480 --disk-gb 200 [--zone us-east1-b]
                                 [--machine n2-highmem-16] [--driver-machine n2-standard-16] [--build-vus 64]

Two VMs: the source (PostgreSQL 17 with the benchmark's settings, bench/hammer.py DEFAULTS['pg']) and a
HammerDB driver. Steps: install, initdb, HammerDB's schema build, VACUUM (FREEZE, ANALYZE), a checkpoint, then a
clean shutdown (so the data directory needs no recovery), sync, and a snapshot of the source's data disk. The VMs
are deleted only after Google reports the snapshot READY; on any failure before that they are left running (and
labelled to expire) so nothing built is lost. The record (snapshot name, warehouses, sizes, settings) goes to
runs/<name>/snapshot.json. One snapshot per database size: each experiment restores it on both machines.
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import cost, gcp, hammer

REPO = Path(__file__).resolve().parents[1]


def _log(path):
    def log(message):
        line = time.strftime('%H:%M:%S ') + message
        print(line, flush=True)
        with open(path, 'a') as f:
            f.write(line + '\n')
    return log


def build(name, warehouses, disk_gb, zone, machine, driver_machine, build_vus, cpu_platform, log, run_dir: Path):
    tag = (re.sub(r'[^a-z0-9]', '', name.lower())[-10:] or 'bld') + secrets.token_hex(2)
    labels = f'{gcp.BASE_LABELS},pgd-bench={tag},pgd-expires={int(time.time() + 10 * 3600)}'
    src, drv = gcp.VM(f'pgd-bld-{tag}-src', zone), gcp.VM(f'pgd-bld-{tag}-drv', zone)
    snapshot = f'pgd-hdb{warehouses}-s0-{tag}'
    region = zone.rsplit('-', 1)[0]
    created, ready, record = [], False, {}

    def create(vm, kind, data_disk):
        disk = ([f'--create-disk=name={vm.name}-data,size={disk_gb},type=pd-ssd,device-name=data,auto-delete=yes']
                if data_disk else [])
        out = gcp.gcloud('compute', 'instances', 'create', vm.name, '--zone', zone, '--machine-type', kind,
                         '--image-family', gcp.IMAGE[0], '--image-project', gcp.IMAGE[1],
                         '--boot-disk-size', f'{cost.BOOT_GB if data_disk else 50}GB', '--boot-disk-type', 'pd-balanced',
                         *disk, *(['--min-cpu-platform', cpu_platform] if cpu_platform else []),
                         '--labels', labels, '--format=json')
        created.append(vm)
        vm.ip = json.loads(out.stdout)[0]['networkInterfaces'][0]['networkIP']

    try:
        log(f'creating {src.name} ({machine}, {disk_gb} GB pd-ssd) and {drv.name} ({driver_machine}) in {zone} …')
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda args: create(*args), ((src, machine, True), (drv, driver_machine, False))))
        for vm in (src, drv):
            for _ in range(60):
                if subprocess.run(vm.ssh_argv('true'), capture_output=True).returncode == 0:
                    break
                time.sleep(5)
            else:
                raise RuntimeError(f'{vm.name}: ssh never became ready')
        log('installing PostgreSQL 17, the code and HammerDB …')
        tarball = run_dir / 'code.tgz'
        gcp._code_tarball(tarball)
        h = hammer.DEFAULTS

        def install(vm):
            vm.scp_to(tarball, 'code.tgz')
            vm.ssh(hammer.INSTALL_DRIVER.format(image=h['image']) if vm is drv else gcp.PROVISION, timeout=1800)

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(install, (src, drv)))
        tarball.unlink()
        record['image_digest'] = drv.ssh(f"sudo docker image inspect {h['image']} --format '{{{{index .RepoDigests 0}}}}'",
                                         check=False).strip()
        settings = '\n'.join(f'{k} = {v}' for k, v in h['pg'].items())
        hba = f'host all all {drv.ip}/32 trust\\nhost replication all {drv.ip}/32 trust\\n'
        PG = hammer.PG17
        src.ssh(f"""set -e
{PG}/initdb -D /data/S -U postgres --data-checksums -A trust -E UTF8 --locale=C.UTF-8 > /dev/null
printf "listen_addresses = '*'\\n{settings}\\n" >> /data/S/postgresql.conf
printf '{hba}' >> /data/S/pg_hba.conf""")
        hammer._start(src, PG, '/data/S')
        src.ssh(f"{hammer._psql(PG)} -c \"ALTER USER postgres PASSWORD '{hammer.PASSWORD}'\"")
        log(f'building {warehouses} warehouses with {build_vus} HammerDB users …')
        started = time.time()
        driver = hammer.Driver(drv.ssh, '$HOME/pgd/benchmarks/workloads/hammerdb')
        driver.start('pgd-build', 'build_schema.tcl', {'PGBENCH_HOST': src.ip, 'PGBENCH_PASS': hammer.PASSWORD,
                                                       'TPCC_WAREHOUSES': warehouses, 'TPCC_BUILD_VU': build_vus},
                     h['image'])
        out = driver.wait('pgd-build', timeout=24 * 3600)
        (run_dir / 'hammerdb-build.log').write_text(out)
        if 'SCHEMA BUILD COMPLETED' not in out:
            raise RuntimeError(f'the HammerDB build did not complete: {out[-600:]}')
        record['load_s'] = round(time.time() - started, 1)
        log(f"loaded in {record['load_s'] / 60:.0f} min; VACUUM (FREEZE, ANALYZE) and a checkpoint …")
        started = time.time()
        src.ssh(f'{hammer._psql(PG, db="tpcc")} -c "VACUUM (FREEZE, ANALYZE)" && {hammer._psql(PG)} -c CHECKPOINT',
                timeout=24 * 3600)
        record['vacuum_s'] = round(time.time() - started, 1)
        record['version'] = src.ssh(f'{hammer._psql(PG)} -c "SELECT version()"').strip()
        hammer._stop(src, PG, '/data/S')
        sizes = src.ssh('sync; du -sb /data/S | cut -f1; du -sb /data/S/pg_wal | cut -f1').split()
        record.update(total_bytes=int(sizes[0]), wal_bytes=int(sizes[1]), data_bytes=int(sizes[0]) - int(sizes[1]))
        log(f"database {record['data_bytes'] / 1e9:.1f} GB of data, {record['total_bytes'] / 1e9:.1f} GB with pg_wal; "
            f'stopped cleanly; saving snapshot {snapshot} …')
        started = time.time()
        gcp.gcloud('compute', 'snapshots', 'create', snapshot, '--source-disk', f'{src.name}-data',
                   '--source-disk-zone', zone, '--storage-location', region,
                   '--labels', f'{gcp.BASE_LABELS},pgd-warehouses={warehouses},pgd-pg=17,pgd-run={tag}',
                   '--description', f'pgdelta benchmark: HammerDB {warehouses} warehouses at /data/S, PostgreSQL 17, '
                                    f'{record["data_bytes"] / 1e9:.0f} GB of data, stopped cleanly', timeout=8 * 3600)
        status = gcp.gcloud('compute', 'snapshots', 'describe', snapshot, '--format=value(status)').stdout.strip()
        if status != 'READY':
            raise RuntimeError(f'snapshot {snapshot} is {status}, not READY')
        ready = True
        record.update(snapshot=snapshot, snapshot_s=round(time.time() - started, 1), warehouses=warehouses,
                      disk_gb=disk_gb, disk_type='pd-ssd', machine=machine, zone=zone, pg=h['pg'],
                      path='/data/S', created=time.time(), source_vm=src.name)
        (run_dir / 'snapshot.json').write_text(json.dumps(record, indent=1))
        log(f'snapshot {snapshot} READY in {record["snapshot_s"] / 60:.0f} min')
        return record
    finally:
        if ready:
            log('deleting the VMs (the snapshot is saved) …')
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda vm: gcp.gcloud('compute', 'instances', 'delete', vm.name, '--zone', zone,
                                                    '--quiet', check=False), created))
            log('VMs deleted')
        elif created:
            log(f'NOT deleting the VMs: no snapshot is saved yet. They are {", ".join(vm.name for vm in created)} '
                f'in {zone}; the data is on {src.name}-data at /data/S.')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--name', required=True)
    ap.add_argument('--warehouses', type=int, required=True)
    ap.add_argument('--disk-gb', type=int, required=True)
    ap.add_argument('--zone', default='us-east1-b')
    ap.add_argument('--machine', default='n2-highmem-16')
    ap.add_argument('--driver-machine', default='n2-standard-16')
    ap.add_argument('--build-vus', type=int, default=64)
    ap.add_argument('--cpu-platform', default='Intel Ice Lake')
    a = ap.parse_args(argv)
    run_dir = REPO / 'runs' / a.name
    run_dir.mkdir(parents=True, exist_ok=True)
    log = _log(run_dir / 'build.log')
    try:
        build(a.name, a.warehouses, a.disk_gb, a.zone, a.machine, a.driver_machine, min(a.build_vus, a.warehouses),
              a.cpu_platform, log, run_dir)
    except Exception as exc:
        log(f'FAILED: {exc}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
