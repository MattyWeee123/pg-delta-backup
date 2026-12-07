"""pgdelta's native core (pgdelta/native.c), through ctypes: per-page work in one call per run of pages.

Owner decision, December 1, 2026: the 50 GB HammerDB profile of November 30 had the read-ahead threads in
Python's per-page hashing calls most of their time, queued for the interpreter's lock. One call per run
(128 pages of 8 KiB) instead of per page pays the interpreter, and its lock, once a run: ctypes releases the
lock for the whole call.

The library is built from native.c with the platform's C compiler, linked to its libcrypto (OpenSSL):
`python -m pgdelta.native` (the bench runs it on each VM). Without it, pgdelta computes the same digests in
Python, only slower: load() returns None and every caller falls back.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
import sysconfig

SOURCE = Path(__file__).with_name('native.c')
LIBRARY = Path(__file__).with_name('_native' + ('.dylib' if sys.platform == 'darwin' else '.so'))
DISABLE_ENV = 'PGDELTA_NO_NATIVE'  # set to 1: the Python code paths only (tests compare the two)
VERSION = 4  # 2: pgd_send_runs; 3: pgd_mask_page, pgd_mask_run; 4: pgd_hmac_sha256_masked_leaves
BLCKSZ = 8192

_library = None
_loaded = False


def _crypto_flags():
    """Linker flags for libcrypto: Homebrew's OpenSSL on macOS, else the system's (no -dev package needed)."""
    if sys.platform == 'darwin':
        for prefix in ('/opt/homebrew/opt/openssl@3', '/usr/local/opt/openssl@3'):
            if Path(prefix, 'lib', 'libcrypto.dylib').exists():
                return [f'-L{prefix}/lib', '-lcrypto', f'-Wl,-rpath,{prefix}/lib']
        return ['-lcrypto']
    for directory in (sysconfig.get_config_var('LIBDIR') or '', '/usr/lib/x86_64-linux-gnu', '/usr/lib/aarch64-linux-gnu',
                      '/usr/lib64', '/usr/lib'):
        if directory and Path(directory, 'libcrypto.so.3').exists():
            return [str(Path(directory, 'libcrypto.so.3'))]
    return ['-lcrypto']


def build(compiler=None):
    """Compile native.c into LIBRARY; return its path. Raises RuntimeError with the compiler's output."""
    compiler = compiler or os.environ.get('CC') or 'cc'
    temporary = LIBRARY.with_name(LIBRARY.name + f'.{os.getpid()}.tmp')
    command = [compiler, '-O3', '-shared', '-fPIC', '-Wall', '-Wno-deprecated-declarations', '-o', str(temporary),
               str(SOURCE)] + _crypto_flags()
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'{" ".join(command)}\n{result.stdout}{result.stderr}')
    os.replace(temporary, LIBRARY)
    global _loaded
    _loaded = False
    return LIBRARY


def load():
    """The loaded library, or None (not built, too old, or PGDELTA_NO_NATIVE=1)."""
    global _library, _loaded
    if _loaded:
        return _library
    _loaded, _library = True, None
    if os.environ.get(DISABLE_ENV) == '1' or not LIBRARY.exists():
        return None
    try:
        library = ctypes.CDLL(str(LIBRARY))
    except OSError:
        return None
    if library.pgd_version() != VERSION:
        return None
    library.pgd_hmac_sha256_leaves.restype = ctypes.c_long
    library.pgd_hmac_sha256_leaves.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
                                               ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
    library.pgd_checksum_pages.restype = ctypes.c_long
    library.pgd_checksum_pages.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint64,
                                           ctypes.POINTER(ctypes.c_uint32), ctypes.c_size_t,
                                           ctypes.POINTER(ctypes.c_uint32)]
    library.pgd_page_checksum.restype = ctypes.c_uint16
    library.pgd_page_checksum.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    library.pgd_send_runs.restype = ctypes.c_int
    library.pgd_send_runs.argtypes = [ctypes.POINTER(SendJob)]
    library.pgd_mask_page.restype = ctypes.c_int
    library.pgd_mask_page.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    library.pgd_mask_run.restype = ctypes.c_long
    library.pgd_mask_run.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    library.pgd_hmac_sha256_masked_leaves.restype = ctypes.c_long
    library.pgd_hmac_sha256_masked_leaves.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p,
                                                      ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p,
                                                      ctypes.c_size_t, ctypes.c_int, ctypes.c_int]
    _library = library
    return library


def _address(buffer):
    """(address of a bytes-like object's data, the object keeping it alive): no copy for bytes or a writable
    buffer (a bytearray, or a memoryview of one); a read-only slice is copied once."""
    if isinstance(buffer, bytes):
        return ctypes.cast(ctypes.c_char_p(buffer), ctypes.c_void_p), buffer
    view = memoryview(buffer)
    if view.readonly or not view.contiguous:
        data = view.tobytes()
        return ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p), data
    holder = (ctypes.c_char * view.nbytes).from_buffer(view)
    return ctypes.c_void_p(ctypes.addressof(holder)), holder


def hmac_sha256_leaves(library, key, data, block, digest_size, kind=0, level=1):
    """HMAC-SHA256(key, piece)[:digest_size] for each `block`-byte piece of `data`, concatenated; with `kind` (heap
    or btree), of each 8 KiB page's canonical form at `level`, masked page by page inside the loop (a short last
    piece as it is)."""
    length = memoryview(data).nbytes
    count = -(-length // block)
    out = ctypes.create_string_buffer(count * digest_size)
    pointer, holder = _address(data)
    if kind:
        done = library.pgd_hmac_sha256_masked_leaves(key, len(key), pointer, length, block, out, digest_size, kind,
                                                     level)
    else:
        done = library.pgd_hmac_sha256_leaves(key, len(key), pointer, length, block, out, digest_size)
    del holder
    if done != count:
        raise RuntimeError(f'pgd_hmac_sha256_leaves hashed {done} pieces, not {count}')
    return out.raw


def mask_run(library, data, kind, level):
    """`data` (whole 8 KiB pages) with each page in the masked comparison's canonical form (pgdelta.pagemask)."""
    length = memoryview(data).nbytes
    out = ctypes.create_string_buffer(length)
    pointer, holder = _address(data)
    done = library.pgd_mask_run(pointer, length, out, kind, level)
    del holder
    if done < 0:
        raise ValueError(f'pgd_mask_run: {length} bytes are not whole pages, or level {level} is not 1 or 2')
    return out.raw


def checksum_pages(library, data, first_blkno, skip_lsn, max_bad=64):
    """(failures, [index of a failing page, at most max_bad], skipped) for whole pages, pg_basebackup's rules."""
    bad, skipped = (ctypes.c_uint32 * max_bad)(), ctypes.c_uint32()
    pointer, holder = _address(data)
    failures = library.pgd_checksum_pages(pointer, memoryview(data).nbytes, first_blkno, skip_lsn, bad, max_bad,
                                          ctypes.byref(skipped))
    del holder
    if failures < 0:
        raise ValueError('checksum_pages needs whole pages')
    return failures, list(bad[:min(failures, max_bad)]), skipped.value


class Run(ctypes.Structure):
    _fields_ = [('first', ctypes.c_uint64), ('length', ctypes.c_uint64)]


class SendJob(ctypes.Structure):
    """native.c's pgd_send_job, field for field."""
    _fields_ = [('file_fd', ctypes.c_int), ('out_fd', ctypes.c_int), ('file_index', ctypes.c_uint32),
                ('block', ctypes.c_uint32), ('runs', ctypes.POINTER(Run)), ('nruns', ctypes.c_size_t),
                ('check', ctypes.c_int), ('checksum_base', ctypes.c_uint32), ('skip_lsn', ctypes.c_uint64),
                ('window', ctypes.c_size_t), ('threads', ctypes.c_int),
                ('frames', ctypes.c_uint64), ('bytes', ctypes.c_uint64), ('pages_checked', ctypes.c_uint64),
                ('pages_skipped', ctypes.c_uint64), ('failures', ctypes.c_uint64),
                ('failed_blocks', ctypes.c_uint32 * 8), ('failed_shown', ctypes.c_uint32),
                ('read_ns', ctypes.c_uint64), ('check_ns', ctypes.c_uint64), ('write_ns', ctypes.c_uint64),
                ('err', ctypes.c_int), ('err_run', ctypes.c_long), ('err_stage', ctypes.c_int)]


ERR_STAGES = {1: 'reading the file', 2: 'writing the stream', 3: 'starting (memory or threads)'}


def send_runs(library, file_fd, out_fd, file_index, block, runs, *, check=False, checksum_base=0, skip_lsn=0,
              window=64 << 20, threads=8):
    """A file's runs [(first page, bytes)] read, checked and written to `out_fd` as PAGE_DATA frames in one call,
    with the interpreter's lock released throughout (native.c pgd_send_runs). Returns the job's results as a dict;
    'err' is non-zero when it stopped early ('err_run', 'err_stage' say where), after 'frames' frames."""
    array = (Run * max(1, len(runs)))(*[Run(first, length) for first, length in runs])
    job = SendJob(file_fd=-1 if file_fd is None else file_fd, out_fd=out_fd, file_index=file_index, block=block,
                  runs=array, nruns=len(runs), check=1 if check else 0, checksum_base=checksum_base,
                  skip_lsn=skip_lsn, window=window, threads=threads)
    library.pgd_send_runs(ctypes.byref(job))
    return {'frames': job.frames, 'bytes': job.bytes, 'pages_checked': job.pages_checked,
            'pages_skipped': job.pages_skipped, 'failures': job.failures,
            'failed_blocks': list(job.failed_blocks[:job.failed_shown]),
            'read_s': job.read_ns / 1e9, 'check_s': job.check_ns / 1e9, 'write_s': job.write_ns / 1e9,
            'err': job.err, 'err_run': job.err_run, 'err_stage': job.err_stage}


if __name__ == '__main__':
    print(build())
