# Two of these stand in for the source and destination VMs in bench/monitor/selftest/run.py: Debian 13 with
# PostgreSQL 17 and the profiling tools, and a `bench` user with sudo, as on the cloud VMs.
FROM debian:trixie
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      postgresql-17 postgresql-client-17 python3 python3-pip fio iperf3 linux-perf bpftrace procps iproute2 \
      iputils-ping sudo util-linux ca-certificates
RUN useradd -m bench && echo 'bench ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/bench && mkdir /data && chown bench /data
USER bench
RUN python3 -m pip install -q --user --break-system-packages py-spy && sudo ln -sf /home/bench/.local/bin/py-spy /usr/local/bin/py-spy
WORKDIR /home/bench
