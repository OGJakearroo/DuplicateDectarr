"""Partial and full content hashes (xxHash XXH3-128)."""
from __future__ import annotations

import os

import xxhash

from . import paths
from .ioutil import Watch

READ_BLOCK = 1024 * 1024


def _read_exact(f, n: int, watch: Watch) -> bytes:
    out = bytearray()
    while len(out) < n:
        block = f.read(min(READ_BLOCK, n - len(out)))
        if not block:
            break
        out += block
        watch.tick(len(block))
    return bytes(out)


def partial_hash(path: str, size: int, chunk: int, watch: Watch) -> str:
    """Hash of the first, middle and last ``chunk`` bytes, plus the size.

    Files up to 3 chunks long are hashed whole.
    """
    h = xxhash.xxh3_128()
    h.update(size.to_bytes(8, "little"))
    with open(paths.to_long(path), "rb", buffering=0) as f:
        if size <= 3 * chunk:
            h.update(_read_exact(f, size, watch))
        else:
            for offset in (0, (size - chunk) // 2, size - chunk):
                f.seek(offset)
                h.update(_read_exact(f, chunk, watch))
    return "p:" + h.hexdigest()


def full_hash(path: str, watch: Watch) -> str:
    h = xxhash.xxh3_128()
    with open(paths.to_long(path), "rb", buffering=0) as f:
        while True:
            block = f.read(8 * READ_BLOCK)
            if not block:
                break
            h.update(block)
            watch.tick(len(block))
    return "f:" + h.hexdigest()


def file_identity(path: str, watch: Watch) -> tuple[int, int] | None:
    """(volume serial, file index) if the server reports them, else None.

    Two paths with the same identity are the same file (hard link, or the same
    share reached through two different paths).
    """
    st = os.stat(paths.to_long(path))
    watch.tick()
    if not st.st_ino or not st.st_dev:
        return None
    return (int(st.st_dev), int(st.st_ino))
