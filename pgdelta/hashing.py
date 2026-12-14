"""Keyed digests for pages (leaves), 1 MiB nodes and whole files: BLAKE2b, BLAKE3 or SHA-256.

The key is random per session, so page contents chosen by a database user
cannot be crafted in advance to collide. Each level has its own BLAKE2b
personalization, so a leaf digest can never be confused with a node digest.
BLAKE3 (EXP-29: 4.8 times BLAKE2b's pages per core on the x86 VMs) has no
personalization: each level gets its own key instead, derived from the
session key in BLAKE3's key-derivation mode. It needs the blake3 package.
SHA-256 (--hash sha256) is HMAC-SHA256 truncated to DIGEST_SIZE bytes, each
level with its own key, HMAC-SHA256(session key, the level's context): on
CPUs with SHA instructions (x86 SHA-NI, as on Ice Lake; ARMv8) OpenSSL hashes
it faster than BLAKE2b. --hash auto (the CLI default) prefers SHA-256 where
pgdelta's native core is built and the CPU has SHA instructions: the
December 7-8, 2026 benchmarks against pg_basebackup hashed with it.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import platform
import subprocess
import sys

from pgdelta import pagemask

BLOCK = 8192
NODE_BLOCKS = 128
DIGEST_SIZE = 16
KEY_SIZE = 32
LEAF_PERSON = b'pgdelta-leaf'
NODE_PERSON = b'pgdelta-node'
FILE_PERSON = b'pgdelta-file'
# --subpage (pgdelta.subpage): a page's 512-byte blocks, each with an 8-byte keyed digest, always BLAKE2b (faster
# than BLAKE3 at this size through Python, EXP-55). A wrong match only costs a failed verification, never a
# wrong copy: the page and file digests still have to match S's.
SUB_BLOCK = 512
SUB_DIGEST_SIZE = 8
SUB_PERSON = b'pgdelta-subblock'
ALGORITHMS = ('blake2b', 'blake3', 'sha256')
DEFAULT_ALGORITHM = 'blake2b'
BLAKE3_CONTEXTS = ('pgdelta 2026-10-25 leaf digest key', 'pgdelta 2026-10-25 node digest key',
                   'pgdelta 2026-10-25 file digest key')
SHA256_CONTEXTS = (b'pgdelta 2026-11-30 sha256 leaf digest key', b'pgdelta 2026-11-30 sha256 node digest key',
                   b'pgdelta 2026-11-30 sha256 file digest key')


def usable(algorithm):
    """Whether `algorithm` can hash here: BLAKE2b always, BLAKE3 with the blake3 package."""
    if algorithm == 'blake3':
        try:
            blake3_module()
        except ImportError:
            return False
    return algorithm in ALGORITHMS


def sha_instructions():
    """Whether this CPU has SHA-256 instructions (x86 SHA-NI, ARMv8 SHA2), which OpenSSL uses: without them SHA-256
    hashes slower than BLAKE2b."""
    machine = platform.machine().lower()
    try:
        if sys.platform == 'darwin':
            if machine == 'arm64':
                return True  # every Apple silicon CPU has them
            features = subprocess.run(['sysctl', '-n', 'machdep.cpu.leaf7_features'], capture_output=True,
                                      text=True, timeout=5).stdout
            return 'SHA' in features.upper().split()
        if sys.platform.startswith('linux'):
            flags = set()
            with open('/proc/cpuinfo', encoding='ascii', errors='replace') as cpuinfo:
                for line in cpuinfo:
                    name, _, value = line.partition(':')
                    if name.strip().lower() in ('flags', 'features'):
                        flags.update(value.split())
            return 'sha_ni' in flags or 'sha2' in flags
    except (OSError, subprocess.SubprocessError):
        return False
    return False


def native_built():
    """Whether pgdelta's native core is built and loads here (python -m pgdelta.native)."""
    from pgdelta import native
    return native.load() is not None


def fast(algorithm):
    """Whether `algorithm` hashes at full speed here, as --hash auto wants: SHA-256 only with the native core (one C
    call per run of pages) on a CPU with SHA instructions, BLAKE3 with the blake3 package, BLAKE2b always."""
    if algorithm == 'sha256':
        return usable(algorithm) and native_built() and sha_instructions()
    return usable(algorithm)


def offer():
    """What a sender asked for --hash auto offers, preferred first: SHA-256, BLAKE3 and BLAKE2b, each where it hashes
    at full speed here (fast)."""
    return [algorithm for algorithm in ('sha256', 'blake3', 'blake2b') if fast(algorithm)]


def blake3_module():
    """The blake3 package, or ImportError saying how to get it."""
    try:
        import blake3
    except ImportError as exc:
        raise ImportError('the blake3 hash needs the blake3 package (pip install blake3)') from exc
    return blake3


def new_key():
    return os.urandom(KEY_SIZE)


class Hasher:
    """Digests for one session key. Copies pre-keyed states instead of re-keying per page."""

    def __init__(self, key, algorithm=DEFAULT_ALGORITHM):
        if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_SIZE:
            raise ValueError(f'hash key must be {KEY_SIZE} bytes')
        if algorithm not in ALGORITHMS:
            raise ValueError(f'hash algorithm must be one of {", ".join(ALGORITHMS)}, not {algorithm!r}')
        # A process hash pool checks that its workers use this key and algorithm.
        self.key, self.algorithm = bytes(key), algorithm
        self._blake3 = algorithm == 'blake3'
        self._sha256 = algorithm == 'sha256'
        self._native = None
        if self._sha256:
            keys = [hmac.digest(self.key, context, 'sha256') for context in SHA256_CONTEXTS]
            self._leaf, self._node, self._file = (hmac.new(key, digestmod='sha256') for key in keys)
            self._leaf_key = keys[0]
            from pgdelta import native
            self._native = native.load()  # None: the Python loop in leaves()
        elif self._blake3:
            blake3 = blake3_module()
            self._leaf, self._node, self._file = (
                blake3.blake3(key=blake3.blake3(self.key, derive_key_context=context).digest())
                for context in BLAKE3_CONTEXTS)
        else:
            self._leaf = hashlib.blake2b(key=key, person=LEAF_PERSON, digest_size=DIGEST_SIZE)
            self._node = hashlib.blake2b(key=key, person=NODE_PERSON, digest_size=DIGEST_SIZE)
            self._file = hashlib.blake2b(key=key, person=FILE_PERSON, digest_size=DIGEST_SIZE)
        self._sub = hashlib.blake2b(key=key, person=SUB_PERSON, digest_size=SUB_DIGEST_SIZE)

    def _digest(self, state):
        if self._sha256:
            return state.digest()[:DIGEST_SIZE]
        return state.digest(length=DIGEST_SIZE) if self._blake3 else state.digest()

    def leaf(self, page, mask=None):
        """A page's digest; with `mask` (kind, level), of its canonical form (pgdelta.pagemask)."""
        if mask is not None and len(page) == BLOCK:
            page = pagemask.mask_run(page, *mask)
        state = self._leaf.copy()
        state.update(page)
        return self._digest(state)

    def leaves(self, data, block, mask=None):
        """The leaf digests of each `block`-byte page of `data` (the last may be short), concatenated: one native
        call for the run where pgdelta.native is built (sha256), else leaf() page by page. With `mask` (kind, level),
        each whole page is hashed in its canonical form (pgdelta.pagemask); a short last piece is hashed as it is."""
        if mask is not None and mask[0] != pagemask.NONE:
            if block != BLOCK:
                raise ValueError(f'masked leaves are {BLOCK}-byte pages, not {block}-byte blocks')
            if self._native is not None and len(data):  # masked page by page inside the native leaf loop
                from pgdelta import native
                if mask[1] not in pagemask.LEVELS:
                    raise ValueError(f'mask level must be one of {pagemask.LEVELS}, not {mask[1]!r}')
                return native.hmac_sha256_leaves(self._native, self._leaf_key, data, block, DIGEST_SIZE, *mask)
            view = memoryview(data)
            whole = len(view) - len(view) % BLOCK
            data = pagemask.mask_run(view[:whole], *mask) + bytes(view[whole:])
        if self._native is not None and len(data):
            from pgdelta import native
            return native.hmac_sha256_leaves(self._native, self._leaf_key, data, block, DIGEST_SIZE)
        view = memoryview(data)
        return b''.join([self.leaf(view[start:start + block]) for start in range(0, len(view), block)])

    def node(self, leaf_digests):
        """Digest of the concatenated leaf digests of one node."""
        state = self._node.copy()
        state.update(leaf_digests)
        return self._digest(state)

    def blocks(self, page):
        """The concatenated digests of `page`'s SUB_BLOCK-byte blocks (a short page: of the blocks it has)."""
        parts = []
        for start in range(0, len(page), SUB_BLOCK):
            state = self._sub.copy()
            state.update(page[start:start + SUB_BLOCK])
            parts.append(state.digest())
        return b''.join(parts)

    def file(self, size, node_digests):
        """Digest of the file size (8 bytes, big-endian) and the concatenated node digests."""
        state = self._file.copy()
        state.update(size.to_bytes(8, 'big'))
        state.update(node_digests)
        return self._digest(state)


def leaf_digest(page, key):
    return Hasher(key).leaf(page)


def node_digest(leaf_digests, key):
    return Hasher(key).node(leaf_digests)


def file_digest(size, node_digests, key):
    return Hasher(key).file(size, node_digests)

