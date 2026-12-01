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
VERSION = 1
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


def hmac_sha256_leaves(library, key, data, block, digest_size):
    """HMAC-SHA256(key, piece)[:digest_size] for each `block`-byte piece of `data`, concatenated."""
    length = memoryview(data).nbytes
    count = -(-length // block)
    out = ctypes.create_string_buffer(count * digest_size)
    pointer, holder = _address(data)
    done = library.pgd_hmac_sha256_leaves(key, len(key), pointer, length, block, out, digest_size)
    del holder
    if done != count:
        raise RuntimeError(f'pgd_hmac_sha256_leaves hashed {done} pieces, not {count}')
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


if __name__ == '__main__':
    print(build())
