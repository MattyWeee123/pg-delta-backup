"""<run>/live.json: what a HammerDB lane is doing right now, for the viewer (viz/static/index.html).

The run writes it as it goes; the viewer reads it with the rest of the run. Fields: the lane and its label; the
phase (ramp-up, baseline, falling behind, copying, ...), when it started and, if known, when it ends; the cut's
time and the meter's readings with when the copy is due; and HammerDB's new orders, polled from the source
every 10 seconds as [time, orders placed so far]. Every time is on this computer's clock, like steps.json.
Nothing here is scored: the analysis reads the profiling fetched after each lane.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

ORDERS = 'SELECT sum(d_next_o_id) FROM district'  # every new order takes the next order id of its district
KEEP = 720  # order samples kept: two hours at one every 10 s


class Live:
    def __init__(self, run_dir: Path | None, every: float = 10.0):
        self.path = Path(run_dir) / 'live.json' if run_dir else None
        self.every = every
        self.state: dict = {}
        self._lock = threading.Lock()
        self._poll = None

    def update(self, **fields) -> None:
        with self._lock:
            self.state.update(fields)
            self.state['updated'] = time.time()
            self._write()

    def lane(self, lane_id: str, label: str, **extra) -> None:
        with self._lock:
            self.state = {'lane': lane_id, 'label': label, 'phase': None, 'phase_started': None, 'phase_ends': None,
                          'cut': None, 'readings': [], 'copy_due': None, 'orders': [], **extra}
        self.update()

    def phase(self, name: str, ends: float | None = None, **extra) -> None:
        self.update(phase=name, phase_started=time.time(), phase_ends=ends, **extra)

    def meter(self, readings: list, copy_due: float | None) -> None:
        self.update(readings=list(readings), copy_due=copy_due)

    def watch_orders(self, vm, psql: str, hours: float = 6.0) -> None:
        """Poll the source's new orders over one long ssh session (one psql every `every` seconds, ending by
        itself after `hours`), keeping each count with this computer's time of arrival."""
        self.stop_orders()
        n = max(1, int(hours * 3600 / self.every))
        command = f"for i in $(seq {n}); do {psql} -c '{ORDERS}' 2>/dev/null || echo; sleep {self.every:g}; done"
        try:
            proc = vm.popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        except Exception:
            return
        thread = threading.Thread(target=self._read, args=(proc,), daemon=True)
        self._poll = (proc, thread)
        thread.start()

    def _read(self, proc) -> None:
        for line in proc.stdout:
            line = line.strip()
            if not line.isdigit():
                continue
            with self._lock:
                orders = self.state.setdefault('orders', [])
                orders.append([round(time.time(), 2), int(line)])
                del orders[:-KEEP]
                self.state['updated'] = time.time()
                self._write()

    def stop_orders(self) -> None:
        if self._poll:
            proc, thread = self._poll
            self._poll = None
            try:
                proc.terminate()
                proc.wait(timeout=30)
            except Exception:
                proc.kill()
            thread.join(timeout=5)

    def _write(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(self.state, separators=(',', ':')))
            tmp.replace(self.path)
        except OSError:
            pass  # the viewer misses one update; the run goes on
