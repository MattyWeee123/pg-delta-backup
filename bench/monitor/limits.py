"""Google's documented limits for a VM and its persistent disk, to set beside what calibration measures.

From https://docs.cloud.google.com/compute/docs/disks/performance (read November 27, 2026):
  pd-balanced: MIN(VM limit, 0.28 MiB/s per GiB + 140, 1,200) MiB/s, read and write each; MIN(VM limit,
               6 IOPS per GiB + 3,000, 80,000) IOPS, read and write sharing them.
  pd-ssd:      MIN(VM limit, 0.48 MiB/s per GiB + 240, 1,200) MiB/s; MIN(VM limit, 30 IOPS per GiB + 6,000,
               100,000) IOPS.
  N2 VM limits (all its persistent disks together), by vCPUs: 8-15: 800 MiB/s and 15,000 IOPS (pd-ssd the
  same); 16-31: 1,200 MiB/s, 20,000 IOPS (pd-ssd 25,000); 32-63: 1,200 MiB/s, 50,000 IOPS (pd-ssd 60,000).
And https://docs.cloud.google.com/compute/docs/network-bandwidth: VM egress inside a VPC is generally 2 Gbit/s
per vCPU, at most 32 Gbit/s for N2. A persistent disk's writes travel over the VM's network too.
"""
from __future__ import annotations

import re

DISK = {'pd-balanced': {'mib_per_gib': 0.28, 'mib_base': 140, 'mib_max': 1200,
                        'iops_per_gib': 6, 'iops_base': 3000, 'iops_max': 80000},
        'pd-ssd': {'mib_per_gib': 0.48, 'mib_base': 240, 'mib_max': 1200,
                   'iops_per_gib': 30, 'iops_base': 6000, 'iops_max': 100000}}
# (lowest vCPUs, highest vCPUs): (MiB/s, IOPS by disk type)
N2_VM = {(8, 15): (800, {'pd-balanced': 15000, 'pd-ssd': 15000}),
         (16, 31): (1200, {'pd-balanced': 20000, 'pd-ssd': 25000}),
         (32, 63): (1200, {'pd-balanced': 50000, 'pd-ssd': 60000})}
NET_PER_VCPU_GBIT, NET_MAX_GBIT = {'n2': 2}, {'n2': 32}
# Local NVMe SSDs, by how many are attached: (read MiB/s, read IOPS). https://docs.cloud.google.com/compute/docs/
# disks/local-ssd, "NVMe Local SSD performance" (read November 28, 2026); N2 needs 24 or more vCPUs to reach them.
LOCAL_SSD = {1: (660, 170000), 2: (1320, 340000), 4: (2650, 680000), 8: (2650, 680000),
             16: (6240, 1600000), 24: (9360, 2400000)}


def vcpus(machine):
    found = re.search(r'-(\d+)$', machine)
    return int(found.group(1)) if found else None


def expected(machine, disk_type, disk_gib, local_ssds=0):
    """{'disk_mib_s', 'disk_iops', 'net_gbit_s', 'notes'}: Google's stated ceilings; None where not on file.
    With local_ssds, the disk figures are those of that many local SSDs (the run's /data), not the data disk's."""
    family, cores, notes = machine.split('-')[0], vcpus(machine), []
    spec = DISK.get(disk_type)
    mib = iops = None
    if local_ssds:
        mib, iops = LOCAL_SSD.get(local_ssds, (None, None))
        if family == 'n2' and cores and cores < 24:
            notes.append(f'Google gives local SSD figures for N2 with 24 or more vCPUs; this one has {cores}')
    elif spec:
        mib = min(spec['mib_per_gib'] * disk_gib + spec['mib_base'], spec['mib_max'])
        iops = min(spec['iops_per_gib'] * disk_gib + spec['iops_base'], spec['iops_max'])
        row = next(((m, i) for (lo, hi), (m, i) in N2_VM.items() if family == 'n2' and cores and lo <= cores <= hi),
                   None)
        if row:
            if row[0] < mib:
                notes.append(f'the VM limit ({row[0]} MiB/s) is below the disk\'s ({mib:.0f})')
            mib, iops = min(mib, row[0]), min(iops, row[1][disk_type])
        else:
            notes.append(f'no VM disk limit on file for {machine}')
    else:
        notes.append(f'no disk formula on file for {disk_type}')
    net = None
    if family in NET_PER_VCPU_GBIT and cores:  # small VMs still get 10 Gbit/s (n2-standard-4 measured 9.7)
        net = min(max(NET_PER_VCPU_GBIT[family] * cores, 10), NET_MAX_GBIT[family])
    return {'disk_mib_s': None if mib is None else round(mib), 'disk_iops': None if iops is None else round(iops),
            'net_gbit_s': net, 'notes': notes}
