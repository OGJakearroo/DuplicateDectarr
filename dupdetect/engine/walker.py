"""Parallel directory listing for slow shares."""
from __future__ import annotations

import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from queue import Empty, SimpleQueue
from typing import Callable

from . import paths
from .ioutil import Cancelled, ShareDown, ShareHealth, Watch, describe_error, is_network_error, run_io_retry


@dataclass
class FileEntry:
    path: str
    name: str
    size: int
    mtime_ns: int
    dev: int = 0
    ino: int = 0
    since: float = 0.0      # server: when it was first seen like this


@dataclass
class DirListing:
    path: str
    root: str
    files: list[FileEntry] = field(default_factory=list)
    subdirs: list[str] = field(default_factory=list)


@dataclass
class WalkResult:
    dirs: dict[str, DirListing] = field(default_factory=dict)   # key(path) -> listing
    errors: list[tuple[str, str]] = field(default_factory=list)
    skipped_dirs: list[tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False
    gone: list[str] = field(default_factory=list)       # folders that don't exist (any more)
    failed: list[str] = field(default_factory=list)     # folders that could not be read: contents unknown


def _list_dir(path: str, root: str, watch: Watch) -> DirListing:
    listing = DirListing(path=path, root=root)
    with os.scandir(paths.to_long(path)) as it:
        for entry in it:
            watch.tick()
            name = entry.name
            try:
                if entry.is_symlink() or entry.is_junction():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    listing.subdirs.append(paths.join(path, name))
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)  # from the directory listing on Windows
                    listing.files.append(FileEntry(paths.join(path, name), name, st.st_size, st.st_mtime_ns,
                                                   st.st_dev, st.st_ino))
            except OSError as e:
                if is_network_error(e):     # retry and report, rather than silently missing files
                    raise
                continue
    return listing


def walk(roots: list, *, workers: int, timeout: float, retries: int, skip_names: set[str],
         cancel: threading.Event, on_dir: Callable[[DirListing, int, int], None] | None = None,
         health: ShareHealth | None = None) -> WalkResult:
    """List every folder under ``roots`` using ``workers`` threads.

    A root is a folder, or (folder, scan root it belongs to) to list only part of a library.
    With ``health``, a share that stops answering is given up on instead of waiting for each folder.
    """
    result = WalkResult()
    skip = {s.casefold() for s in skip_names}
    seen: set[str] = set()
    files_found = 0
    pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="list")
    pending: dict[Future, tuple[str, str]] = {}
    done: SimpleQueue[Future] = SimpleQueue()   # wait() on thousands of folders would take longer than listing them

    def submit(path: str, root: str) -> None:
        k = paths.key(path)
        if k in seen:
            return
        seen.add(k)

        def call() -> DirListing:
            if health is not None:
                health.check(path)
            try:
                return run_io_retry(lambda w: _list_dir(path, root, w), stall_timeout=timeout, cancel=cancel,
                                    retries=retries)
            except Exception as e:
                if health is not None:      # here, so that the next folder in this thread already knows
                    health.record_failure(path, e)
                raise
        fut = pool.submit(call)
        pending[fut] = (path, root)
        fut.add_done_callback(done.put)

    try:
        for r in roots:
            submit(*(r if isinstance(r, tuple) else (r, r)))
        while pending:
            if cancel.is_set():
                result.cancelled = True
                break
            try:
                fut = done.get(timeout=0.2)
            except Empty:
                continue
            path, root = pending.pop(fut)
            try:
                listing = fut.result()
            except Cancelled:
                result.cancelled = True
                continue
            except Exception as e:  # noqa: BLE001
                if isinstance(e, (FileNotFoundError, NotADirectoryError)):
                    result.gone.append(path)
                else:
                    result.failed.append(path)
                if not isinstance(e, ShareDown):        # reported once per share, not per folder
                    result.errors.append((path, describe_error(e)))
                continue
            if health is not None:
                health.record_ok(path)
            result.dirs[paths.key(path)] = listing
            files_found += len(listing.files)
            if on_dir:
                on_dir(listing, len(result.dirs), files_found)
            for sub in listing.subdirs:
                sname = paths.name(sub).casefold()
                if sname in skip or sname.startswith(".trash-"):    # .Trash-1000: Linux trash on a share
                    result.skipped_dirs.append((sub, "skipped folder name"))
                    continue
                if paths.is_pseudo_mount(sub):
                    result.skipped_dirs.append((sub, "not a storage folder"))
                    continue
                submit(sub, root)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if cancel.is_set():
        result.cancelled = True
    return result
