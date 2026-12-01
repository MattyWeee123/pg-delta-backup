"""OS names for pgdelta's threads, for per-thread profiling (perf, bpftrace, top -H).

The kernel names every thread of a Python process after the program ("python3") until 3.14, which names them
itself, so a kernel profiler cannot tell the sending thread from the read-ahead threads. install(), called by
the command line, gives each thread started from then on its Python name, cut to the kernel's 15 bytes
("pgdelta-read_3", "pgdelta-plan", "pgdelta-inbox", ...); the main thread keeps the program's name. Linux only;
anything that fails leaves the names as they were.
"""
from __future__ import annotations

import ctypes
import sys
import threading

PR_SET_NAME = 15
NAME_BYTES = 15


def install():
    """Name each thread started after this call in the OS, as threading names it. Returns whether it did."""
    if not sys.platform.startswith('linux') or sys.version_info >= (3, 14):
        return False
    if getattr(threading.Thread.run, 'pgdelta_names', False):
        return True
    try:
        prctl = ctypes.CDLL(None, use_errno=True).prctl
    except (OSError, AttributeError):
        return False
    original = threading.Thread.run

    def run(self):
        try:
            prctl(PR_SET_NAME, ctypes.c_char_p(self.name.encode('utf-8', 'replace')[:NAME_BYTES]), 0, 0, 0)
        except Exception:  # profiling help only: never fail a thread for it
            pass
        return original(self)

    run.pgdelta_names = True
    run.pgdelta_original = original
    threading.Thread.run = run
    return True
