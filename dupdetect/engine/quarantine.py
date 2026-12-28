r"""Quarantine, restore and permanent delete, with an append-only action log.

Quarantine moves files to <share root>\_DuplicateQuarantine\<original relative path>
(on Linux: the highest writable folder on the same mount, see paths_posix.quarantine_root).
On the same share that is a server-side rename: instant, nothing is copied.
Every action is appended to logs/actions.jsonl in the app data folder (plus a readable
actions.log). The Quarantine tab and Restore are rebuilt from that log, so they work
after a restart.
"""
from __future__ import annotations

import datetime as _dt
import errno
import json
import os
import shutil
import stat
import threading
import uuid
from dataclasses import dataclass, field
from typing import Callable

from . import parsing, paths
from .config import Settings, logs_dir
from .grouping import DupGroup
from .ioutil import Cancelled, IOTimeout, ShareHealth, Watch, describe_error, run_io, run_io_retry, stuck_calls
from .scanner import FolderIndex

SCOPE_FILE = "file"
UNFINISHED = (".fftemp", ".part", ".partial", ".partial~", ".!qb", ".tmp")   # FileFlows, Radarr, downloads
SCOPE_FOLDER = "folder"
MANIFEST_NAME = "_quarantine_log.jsonl"


# --- Planning -----------------------------------------------------------------

@dataclass
class PlanEntry:
    src: str
    size: int
    kind: str            # "video", "extra" or "folder"
    hash: str | None = None


@dataclass
class PlanItem:
    item_id: str
    group_title: str
    video: str
    scope: str
    entries: list[PlanEntry]
    # As they were when scanned, (path, size, mtime_ns). Checked again right before the move.
    expect: list[tuple[str, int, int]] = field(default_factory=list)       # what is moved
    keepers: list[tuple[str, int, int]] = field(default_factory=list)      # the copies that stay

    @property
    def total_size(self) -> int:
        return sum(e.size for e in self.entries)


@dataclass
class Plan:
    items: list[PlanItem] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)   # blocking
    notes: list[str] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        return sum(i.total_size for i in self.items)

    @property
    def entry_count(self) -> int:
        return sum(len(i.entries) for i in self.items)


@dataclass
class Selection:
    group: DupGroup
    index: int
    scope: str = SCOPE_FILE


def folder_scope_check(group: DupGroup, index: int, folders: FolderIndex) -> tuple[bool, str]:
    """Is "whole folder" allowed for this copy? (allowed, reason if not)."""
    v = group.copies[index].video
    folder = paths.parent(v.path)
    if not paths.is_within(folder, v.root):
        return False, "The folder is a scan root"
    if paths.key(folder) == paths.key(paths.share_root(folder)):
        return False, "The folder is the root of the share"
    inside = folders.videos_under.get(paths.key(folder), set())
    members = {paths.key(c.video.path) for c in group.copies}
    outside = inside - members
    if outside:
        return False, f"The folder contains {len(outside)} other video(s) outside this group"
    small = folders.small_under.get(paths.key(folder))
    if small:
        return False, f"The folder contains {len(small)} short video(s) that were not compared"
    return True, ""


def _hash_of(v) -> str | None:
    return v.fhash or v.phash


def _as_scanned(v) -> tuple[str, int, int]:
    return v.path, v.size, v.mtime_ns


def _videos_in(folder: str, folders: FolderIndex) -> list[tuple[str, int, int]]:
    """Every file with a video extension that the scan saw in a folder, ignored ones included."""
    return [(k, *v) for k, v in folders.known_videos.items() if paths.is_within(k, folder)]


def _name_key(path_key: str) -> tuple[str, str]:
    return paths.parent(path_key), parsing.stem_of(path_key).casefold()


def build_plan(selections: list[Selection], folders: FolderIndex, allow_all_copies: bool = False) -> Plan:
    plan = Plan()
    by_group: dict[int, list[Selection]] = {}
    for sel in selections:
        by_group.setdefault(id(sel.group), []).append(sel)
    # Heat.mp4 next to Heat.mkv: Heat.srt belongs to both, and stays as long as one of them does.
    leaving = {paths.key(sel.group.copies[sel.index].video.path) for sel in selections}
    staying = {_name_key(k) for k in folders.known_videos if k not in leaving}
    taken: set[str] = set()
    for sels in by_group.values():
        g = sels[0].group
        chosen = {s.index for s in sels}
        if len(chosen) >= len(g.copies) and not allow_all_copies:
            plan.problems.append(
                f'Every copy of "{g.title}" is selected. Untick at least one copy, or tick '
                '"Allow removing every copy of a group".')
            continue
        for s in sels:
            c = g.copies[s.index]
            v = c.video
            entries: list[PlanEntry]
            if s.scope == SCOPE_FOLDER:
                ok, why = folder_scope_check(g, s.index, folders)
                if not ok:
                    plan.problems.append(f'"Whole folder" is not allowed for {v.path}: {why}.')
                    continue
                folder = paths.parent(v.path)
                kept_inside = [o.video.path for i, o in enumerate(g.copies)
                               if i not in chosen and paths.is_within(o.video.path, folder)]
                if kept_inside:
                    plan.problems.append(f"The folder {folder} also contains {kept_inside[0]}, which is not "
                                         "selected. Use \"File + extras\" instead.")
                    continue
                entries = [PlanEntry(folder, folders.size_under.get(paths.key(folder), v.size), "folder",
                                     None)]
            else:
                entries = [PlanEntry(v.path, v.size, "video", _hash_of(v))]
                if _name_key(paths.key(v.path)) not in staying:
                    entries += [PlanEntry(e.path, e.size, "extra") for e in v.extras if paths.key(e.path) not in taken]
                    taken |= {paths.key(e.path) for e in v.extras}
            keepers = [_as_scanned(o.video) for i, o in enumerate(g.copies) if i not in chosen]
            expect = _videos_in(entries[0].src, folders) if s.scope == SCOPE_FOLDER else [_as_scanned(v)]
            plan.items.append(PlanItem(uuid.uuid4().hex, g.title, v.path, s.scope, entries, expect, keepers))
    # A file inside a folder that is moved whole goes with the folder.
    folder_items = [i for i in plan.items if i.scope == SCOPE_FOLDER]
    kept = []
    for item in plan.items:
        src = item.entries[0].src
        container = next((f for f in folder_items if f is not item and (
            paths.is_within(src, f.entries[0].src)
            or (paths.key(src) == paths.key(f.entries[0].src) and any(k is f for k in kept)))), None)
        if container:
            plan.notes.append(f"{item.video} is moved together with the folder {container.entries[0].src}.")
            continue
        kept.append(item)
    plan.items = kept
    return plan


def build_folder_plan(folders_to_remove: list[tuple[str, str]], groups: list[DupGroup], folders: FolderIndex,
                      allow_unique: bool = False) -> Plan:
    """Plan for moving whole duplicate folders. ``folders_to_remove`` = [(folder, description)].

    Blocks a folder if it would take away the last copy of any video (a video with no
    duplicate, or whose other copies are all inside folders being removed too), unless
    ``allow_unique`` is set.
    """
    plan = Plan()
    chosen = []
    for f, desc in folders_to_remove:
        if any(paths.is_within(f, o) for o, _ in folders_to_remove if paths.key(o) != paths.key(f)):
            plan.notes.append(f"{f} is inside another selected folder and moves with it.")
            continue
        if paths.key(f) in {paths.key(c) for c, _ in chosen}:
            continue
        chosen.append((f, desc))
    copies_of: dict[str, DupGroup] = {paths.key(c.video.path): g for g in groups for c in g.copies}
    removed = [f for f, _ in chosen]

    def leaving(p: str) -> bool:
        return any(paths.is_same_or_within(p, r) for r in removed)

    for f, desc in chosen:
        root = folders.root_of(f)
        fk = paths.key(f)
        if root is None or fk == paths.key(root):
            plan.problems.append(f"{f} is a scan root (or outside the scanned folders) and can't be moved whole.")
            continue
        if fk == paths.key(paths.share_root(f)):
            plan.problems.append(f"{f} is the root of a share and can't be moved.")
            continue
        last_copies = sorted(folders.small_under.get(fk, ()))       # not compared, so not known to be duplicates
        keepers = {}
        for vk in folders.videos_under.get(fk, set()):
            g = copies_of.get(vk)
            staying = [c.video for c in g.copies if not leaving(c.video.path)] if g else []
            if not staying:
                last_copies.append(vk)
            keepers.update({v.path: _as_scanned(v) for v in staying})
        if last_copies and not allow_unique:
            plan.problems.append(
                f"Removing {f} would remove the only copy of {len(last_copies)} video(s), for example "
                f"{folders.video_paths.get(sorted(last_copies)[0], sorted(last_copies)[0])}. Untick it, or tick "
                "\"Allow removing videos that have no other copy\".")
            continue
        plan.items.append(PlanItem(uuid.uuid4().hex, desc, f, SCOPE_FOLDER,
                                   [PlanEntry(f, folders.size_under.get(fk, 0), "folder")],
                                   _videos_in(f, folders), list(keepers.values())))
    return plan


# --- Action log -----------------------------------------------------------------

def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class QuarantineEntry:
    record_id: str
    original: str
    qpath: str
    size: int
    ts: str
    kind: str
    item: str
    group: str
    hash: str | None = None
    qroot: str | None = None     # quarantine folder it was moved to
    mount: str | None = None     # Linux: the mount point it was on
    copied: bool = False         # moved with an override location, so restoring may need a copy too
    fs: str | None = None        # Linux: what was mounted there


def _share_gone(p: str, mount: str | None, fs: str | None, qroot: str | None) -> bool:
    """Linux: the share this was on isn't mounted now, so files on it only look missing.

    In a container the mount point always exists. What is mounted there tells, unless the quarantine
    folder can be seen: then it is the same share at another address.
    """
    if paths.WINDOWS or not mount:
        return False
    if paths.share_root(p) != mount:
        return True
    return bool(fs) and paths.share_identity(p) != fs and not (qroot and paths.exists(qroot))


def is_unmounted(e: QuarantineEntry) -> bool:
    return _share_gone(e.qpath, e.mount, e.fs, e.qroot)


# File names on Linux can hold bytes that aren't UTF-8. They are written to the log as they are:
# failing here would lose track of a file that has already been moved.
_LOG_TEXT = {"encoding": "utf-8", "errors": "surrogateescape"}


class ActionLog:
    def __init__(self, folder: str | None = None) -> None:
        self.folder = folder or logs_dir()
        os.makedirs(self.folder, exist_ok=True)
        self.jsonl = os.path.join(self.folder, "actions.jsonl")
        self.text = os.path.join(self.folder, "actions.log")
        self._lock = threading.Lock()
        self._read, self._records = 0, []       # how far the file has been read, and what was in it
        self._end_last_line()

    def _end_last_line(self) -> None:
        """After a power cut the last line can be incomplete. Don't let the next record run into it."""
        try:
            with open(self.jsonl, "rb+") as f:
                if f.seek(0, os.SEEK_END) and (f.seek(-1, os.SEEK_END), f.read(1))[1] != b"\n":
                    f.write(b"\n")
        except FileNotFoundError:
            pass

    def append(self, record: dict) -> dict:
        record = {"id": uuid.uuid4().hex, "ts": _now(), **record}
        line = json.dumps(record, ensure_ascii=False)
        human = (f"{record['ts']}  {record.get('action', '?').upper():<10} {record.get('result', '?'):<6} "
                 f"{record.get('size', '')!s:>14}  {record.get('src', '')}"
                 + (f"  ->  {record['dest']}" if record.get("dest") else "")
                 + (f"  [{record['error']}]" if record.get("error") else "")
                 + (f"  hash={record['hash']}" if record.get("hash") else ""))
        with self._lock:
            with open(self.jsonl, "a", **_LOG_TEXT) as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())
            with open(self.text, "a", **_LOG_TEXT) as f:
                f.write(human + "\n")
        return record

    def records(self) -> list[dict]:
        with self._lock:
            try:
                with open(self.jsonl, "rb") as f:
                    if os.fstat(f.fileno()).st_size < self._read:
                        self._read, self._records = 0, []
                    f.seek(self._read)
                    data = f.read()
            except FileNotFoundError:
                self._read, self._records = 0, []
                return []
            data = data[:data.rfind(b"\n") + 1]
            self._read += len(data)
            for line in data.split(b"\n"):
                try:
                    self._records.append(json.loads(line.decode(**_LOG_TEXT)))
                except ValueError:
                    continue            # empty, or cut off by a power failure
            return list(self._records)

    def active(self) -> list[QuarantineEntry]:
        """Everything currently in quarantine, rebuilt by replaying the log."""
        live: dict[str, QuarantineEntry] = {}
        for r in self.records():
            if r.get("result") != "ok":
                continue
            act = r.get("action")
            if act == "quarantine" and r.get("dest"):
                live[paths.key(r["dest"])] = QuarantineEntry(
                    r["id"], r["src"], r["dest"], int(r.get("size") or 0), r["ts"], r.get("kind", "video"),
                    r.get("item", ""), r.get("group", ""), r.get("hash"), r.get("qroot"), r.get("mount"),
                    bool(r.get("copied")), r.get("fs"))
            elif act in ("restore", "delete") and r.get("qpath"):
                live.pop(paths.key(r["qpath"]), None)
        return sorted(live.values(), key=lambda e: e.ts, reverse=True)

    def unfinished(self) -> list[dict]:
        """Moves and deletes that were started, but whose outcome was never written."""
        out: dict[str, dict] = {}
        for r in self.records():
            if r.get("result") == "started":
                out[r["id"]] = r
            elif r.get("start"):
                out.pop(r["start"], None)
        return list(out.values())


# --- Execution ------------------------------------------------------------------

@dataclass
class ActionResult:
    path: str
    ok: bool
    message: str
    size: int = 0
    dest: str | None = None


ProgressFn = Callable[[int, int, str], None]


def _unique(dest: str) -> str:
    if not paths.exists(dest):
        return dest
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    base, ext = os.path.splitext(dest) if not paths.is_dir(dest) else (dest, "")
    n = 1
    while True:
        cand = f"{base} (dupq {stamp}{'-' + str(n) if n > 1 else ''}){ext}"
        if not paths.exists(cand):
            return cand
        n += 1


SYNC_EVERY = 64 * 1024 * 1024


def _copy_file(src: str, dest: str, w: Watch) -> None:
    """Copy one file and check its size. Never overwrites; a partial copy is removed."""
    ls, ld = paths.to_long(src), paths.to_long(dest)
    with open(ls, "rb") as fi, open(ld, "xb") as fo:
        try:
            unsynced = 0
            while True:
                b = fi.read(8 * 1024 * 1024)
                if not b:
                    break
                fo.write(b)
                unsynced += len(b)
                if not paths.WINDOWS and unsynced >= SYNC_EVERY:
                    # Linux reports a failed write only on sync. In steps, so that one long sync
                    # doesn't look like a dead share.
                    fo.flush()
                    os.fsync(fo.fileno())
                    unsynced = 0
                w.tick(len(b))
            fo.flush()
            if not paths.WINDOWS:
                os.fsync(fo.fileno())
            if fo.tell() != os.fstat(fi.fileno()).st_size:
                raise OSError("Copy verification failed (size differs); original kept")
        except BaseException:
            fo.close()
            os.remove(ld)
            raise
    if not paths.WINDOWS:
        st = os.stat(ls)
        try:
            os.chown(ld, st.st_uid, st.st_gid)
        except OSError:
            pass            # only root can give files away
    try:
        shutil.copystat(ls, ld)
    except OSError:
        if paths.WINDOWS:
            raise           # on Linux, some mounted shares refuse to set times or modes


def _rmtree(p: str, w=None) -> None:
    """Delete a folder. Reports progress per file, so that a long delete doesn't look like a dead share."""
    if not paths.WINDOWS:
        def fail(e: OSError) -> None:
            raise e
        for _, dirs, files, fd in os.fwalk(p, topdown=False, onerror=fail):
            for n in files + dirs:
                try:
                    (os.rmdir if n in dirs else os.unlink)(n, dir_fd=fd)
                except NotADirectoryError:
                    os.unlink(n, dir_fd=fd)         # a link to a folder
                except FileNotFoundError:
                    pass
                if w is not None:
                    w.tick()
        os.rmdir(p)
        return

    def onerror(func, path, exc):
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except OSError:
            raise exc
    shutil.rmtree(paths.to_long(p), onexc=onerror)


def _remove_file(p: str) -> None:
    lp = paths.to_long(p)
    try:
        os.remove(lp)
    except PermissionError:
        if not paths.WINDOWS:
            raise           # a chmod wouldn't help, and would change hard-linked copies too
        os.chmod(lp, stat.S_IWRITE)
        os.remove(lp)


def _is_cross_device(e: OSError) -> bool:
    return getattr(e, "winerror", None) == 17 or (not paths.WINDOWS and e.errno == errno.EXDEV)


def _is_name_refused(e: OSError) -> bool:
    return isinstance(e, PermissionError) or (not paths.WINDOWS and e.errno == errno.ENAMETOOLONG)


LONG_TARGET = 400


def short_dest(src: str, qroot: str) -> str:
    r"""Fallback target for very deep paths: <qroot>\_long-paths\<id>\<file name>."""
    import xxhash
    return paths.join(qroot, "_long-paths", xxhash.xxh3_64_hexdigest(paths.key(src).encode("utf-8", "surrogateescape"))[:12],
                      paths.name(src))


class Refused(Exception):
    """The files are no longer what the user decided on. Nothing was touched."""


class Unconfirmed(Exception):
    """The share stopped answering in the middle of a move or delete, so its outcome isn't known yet."""


class _Tick:
    """Stops a long copy when the user cancels, but never leaves a rename half-observed."""

    def __init__(self, w: Watch, cancel: threading.Event) -> None:
        self.w, self.cancel = w, cancel

    def tick(self, nbytes: int = 0) -> None:
        self.w.tick(nbytes)
        if self.cancel.is_set():
            raise Cancelled()


def move_path(src: str, dest: str, *, allow_copy: bool, w: Watch, fallback: str | None = None,
              exact: bool = False) -> str:
    """Rename src to dest (creating folders). Falls back to copy+delete only if allowed.

    Windows SMB servers refuse renames to very long targets (about 540
    characters) with "access denied". If that happens and ``fallback`` is
    given, the file goes to the shorter fallback path instead.
    ``exact``: fail if something exists at dest (or fallback), instead of choosing another name.
    """
    os.makedirs(paths.to_long(paths.parent(dest)), exist_ok=True)
    w.tick()
    dest = dest if exact else _unique(dest)
    try:
        paths.rename(src, dest)
        return dest
    except OSError as e:
        if _is_name_refused(e):
            if not fallback or len(dest) < LONG_TARGET:
                raise
            _prune_empty_dirs(paths.parent(dest), paths.parent(paths.parent(paths.parent(fallback))))
            os.makedirs(paths.to_long(paths.parent(fallback)), exist_ok=True)
            fb = fallback if exact else _unique(fallback)
            paths.rename(src, fb)
            return fb
        if not _is_cross_device(e) or not allow_copy:
            raise
    # Different volume (override location on another drive): copy, verify, delete.
    if paths.is_dir(src):
        os.mkdir(paths.to_long(dest))       # fails if it exists, so the cleanup below only removes our own copy
        try:
            shutil.copytree(paths.to_long(src), paths.to_long(dest), symlinks=not paths.WINDOWS, dirs_exist_ok=True,
                            copy_function=lambda s, d: _copy_file(paths.to_display(s), paths.to_display(d), w))
        except BaseException:
            shutil.rmtree(paths.to_long(dest), ignore_errors=True)      # our own partial copy
            raise
        remove = _rmtree
    else:
        _copy_file(src, dest, w)
        remove = _remove_file
    try:
        remove(src)
    except OSError as e:
        raise OSError(f"Copied to {dest}, but the original could not be removed completely: "
                      f"{describe_error(e)}") from e
    return dest


def _prune_empty_dirs(start: str, stop: str) -> None:
    """Remove empty folders from ``start`` up to (not including) ``stop``."""
    p = start
    while paths.is_within(p, stop):
        try:
            os.rmdir(paths.to_long(p))
        except OSError:
            return
        p = paths.parent(p)


class QuarantineManager:
    def __init__(self, settings: Settings, log: ActionLog | None = None) -> None:
        self.s = settings
        self.log = log or ActionLog()
        self.lock = threading.RLock()       # one operation at a time: they share folders and the log

    def qroot(self, p: str) -> str:
        return paths.quarantine_root(p, self.s.quarantine_folder_name, self.s.quarantine_override)

    def destinations(self, srcs: list[str]) -> list[str]:
        """Quarantine folders these files would go to, for the confirmation. Empty if the share is stuck."""
        one_per_folder = {paths.parent(s): s for s in srcs}

        def fn(w):
            out = set()
            for s in one_per_folder.values():
                try:
                    out.add(self.qroot(s))
                except OSError:
                    pass            # reported per file when it is moved
                w.tick()
            return sorted(out)
        try:
            return run_io(fn, stall_timeout=min(10.0, self.s.io_timeout_s))
        except OSError:
            return []

    def _manifest(self, record: dict, qroot: str) -> None:
        """Best-effort copy of the log record inside the quarantine folder on the share."""
        try:
            def fn(w):
                with open(paths.to_long(paths.join(qroot, MANIFEST_NAME)), "a", **_LOG_TEXT) as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            run_io_retry(fn, stall_timeout=min(10.0, self.s.io_timeout_s), retries=0)
        except Exception:  # noqa: BLE001 - the local log is the source of truth
            pass

    def _after_removal(self, record: dict, e: QuarantineEntry) -> None:
        """Something left the quarantine: note it on the share and tidy up empty folders."""
        qroot = e.qroot or self.qroot(e.original)
        self._manifest(record, qroot)
        _prune_empty_dirs(paths.parent(e.qpath), qroot)

    def _do(self, path: str, fn, health: ShareHealth, cancel, retries: int | None = None):
        health.check(path)
        try:
            out = run_io_retry(fn, stall_timeout=self.s.io_timeout_s, cancel=cancel,
                               retries=self.s.retries if retries is None else retries)
            health.record_ok(path)
            return out
        except Cancelled:
            raise
        except Exception as e:
            health.record_failure(path, e)
            raise

    # --- checks right before a move ----------------------------------------------------
    def _precheck(self, item: PlanItem, w: Watch) -> None:
        """Other programs change the library too. Go ahead only if everything is as it was scanned."""
        src = item.entries[0].src
        waiting = [r["src"] for r in self.log.unfinished()]
        for q in [src, *(p for p, _, _ in item.keepers)]:
            if any(paths.is_same_or_within(q, p) or paths.is_within(p, q) for p in waiting):
                raise Refused(f"An earlier move of {'this file' if q == src else f'the copy to keep, {q},'} was "
                              "interrupted and isn't confirmed yet")

        def same(p: str, size: int, mtime_ns: int) -> bool:
            # Opening asks the server. A plain stat can be answered from the NFS cache, a minute old.
            fd = os.open(paths.to_long(p), os.O_RDONLY)
            try:
                st = os.fstat(fd)
                os.read(fd, 4096)               # and it can really be read
            finally:
                os.close(fd)
            w.tick()
            return (st.st_size, st.st_mtime_ns) == (size, mtime_ns)

        beside = [p for p, _, _ in item.keepers] + ([src] if item.scope != SCOPE_FOLDER else [])
        for folder in {paths.parent(p) for p in beside}:
            try:
                busy = [n for n in os.listdir(paths.to_long(folder)) if n.lower().endswith(".fftemp")]
            except FileNotFoundError:
                continue                        # reported below
            for p in beside:
                stem = os.path.splitext(paths.name(p))[0]
                if busy and paths.parent(p) == folder and any(n.startswith(stem) for n in busy):
                    raise Refused(f"FileFlows is replacing {p} right now. Nothing was moved")
        for p, size, mtime_ns in item.keepers:
            try:
                ok = same(p, size, mtime_ns)
            except FileNotFoundError:
                raise Refused(f"The copy to keep is gone: {p}. Nothing was moved; scan again") from None
            if not ok:
                raise Refused(f"The copy to keep has changed since the scan: {p}. Nothing was moved; scan again")
        if item.scope != SCOPE_FOLDER:
            for p, size, mtime_ns in item.expect:
                if not same(p, size, mtime_ns):
                    raise Refused("The file has changed since the scan. Nothing was moved; scan again")
            return
        os.stat(paths.to_long(src))         # a missing folder is reported as such
        known = {paths.key(p): (size, mtime_ns) for p, size, mtime_ns in item.expect}
        exts = {e.lower() for e in self.s.video_extensions}

        missing = set(known)

        def fail(e: OSError) -> None:
            raise e
        for folder, _, names in os.walk(paths.to_long(src), onerror=fail):
            for n in names:
                if n.lower().endswith(UNFINISHED):
                    raise Refused(f"Another program is still writing in this folder ({n}). Nothing was moved")
                if parsing.ext_of(n) in exts:
                    p = paths.join(paths.to_display(folder), n)
                    if paths.key(p) not in known or not same(p, *known[paths.key(p)]):
                        raise Refused(f"The folder has changed since the scan ({n}). Nothing was moved; scan again")
                    missing.discard(paths.key(p))
        if missing:
            raise Refused(f"The folder has changed since the scan ({paths.name(min(missing))} is gone). Nothing was "
                          "moved; scan again")

    # --- one move or delete, with a note in the log before it starts ----------------------------
    def _tracked(self, rec: dict, fn, health: ShareHealth, cancel: threading.Event) -> str:
        """Run ``fn`` so that its outcome can always be found out later, even after a crash.

        It is not retried: an answer that got lost doesn't mean that nothing happened.
        """
        start = self.log.append({**rec, "result": "started"})
        rec["start"] = start["id"]
        try:
            return self._do(rec["src"], lambda w: fn(_Tick(w, cancel)), health, None, retries=0)
        except IOTimeout as e:
            raise Unconfirmed("The share stopped answering. Whether this went through is checked again later") from e
        except Cancelled:
            self.log.append({**rec, "result": "failed", "error": "Cancelled"})
            raise
        except Exception:
            # NFS can answer "not found" to a repeated request although the first one worked.
            try:
                src_there, dest = run_io(lambda w: self._state(start), stall_timeout=self.s.io_timeout_s)
            except OSError as e:
                raise Unconfirmed(f"The outcome could not be checked: {describe_error(e)}") from e
            if not src_there and dest:
                return dest
            raise

    @staticmethod
    def _state(start: dict) -> tuple[bool, str | None]:
        """(is the source still there, where it arrived)"""
        src = start["src"]
        dests = (start.get("dest"), start.get("fallback")) if start["action"] != "delete" else ()
        dest = next((d for d in dests if d and paths.exists(d)), None)
        there = paths.exists(src)
        if there and dest:
            a, b = os.lstat(paths.to_long(src)), os.lstat(paths.to_long(dest))
            if stat.S_ISREG(a.st_mode) and os.path.samestat(a, b) and a.st_nlink > 1:
                try:
                    os.unlink(paths.to_long(src))   # stopped halfway: it had both names. Finish it
                except FileNotFoundError:
                    pass
                there = False
        return there, dest

    def reconcile(self, min_age_s: float = 0) -> list[str]:
        """Finish the log for everything that was interrupted. Returns what was found, for the user.

        Run at startup, and with ``min_age_s`` while running: a call that is stuck on a dead share can
        still go through when the share comes back.
        """
        found = []
        with self.lock:
            for s in self.log.unfinished():
                age = (_dt.datetime.now().astimezone() - _dt.datetime.fromisoformat(s["ts"])).total_seconds()
                if age < min_age_s:
                    continue
                # Before looking, because such a call can go through at any moment
                stuck = min_age_s > 0 and stuck_calls() > 0

                def look(w, s=s):
                    gone = _share_gone(s["src"], s.get("mount"), s.get("fs"), s.get("qroot"))
                    return None if gone else self._state(s)
                try:
                    state = run_io(look, stall_timeout=self.s.io_timeout_s)
                except OSError:
                    continue
                if state is None:
                    continue                    # not mounted: files only look missing
                src_there, dest = state
                rec = {k: v for k, v in s.items() if k not in ("id", "ts", "result")}
                rec["start"] = s["id"]
                what = f"{s['action']} of {s.get('original') or s['src']}"
                renamed = s.get("copied") is False      # so what arrived is the file itself, not a part of it
                if (s["action"] == "delete" and not src_there) or (not src_there and dest) or (
                        s["action"] == "quarantine" and renamed and dest and dest == s["dest"]):
                    if dest:
                        rec["dest"] = dest
                    self.log.append({**rec, "result": "ok", "note": "interrupted, found to be complete"})
                    found.append(f"Interrupted {what}: it was completed")
                    continue
                if stuck:
                    continue
                if src_there and dest and s["action"] == "restore" and renamed:
                    why = "Interrupted. It is still in quarantine, and another file is at its original place"
                elif src_there and dest and s["action"] == "move":      # always a rename, so that is something else
                    why = f"Interrupted. The folder is still where it was, and something else is at {dest}"
                elif src_there and dest:
                    why = f"Interrupted. The original is still there; an incomplete copy may be left at {dest}"
                elif src_there and s["action"] == "delete":
                    why = "Interrupted. Part of it may already be deleted"
                elif src_there:
                    why = "Interrupted. The file is still where it was"
                else:
                    why = "Interrupted. The file is in neither place any more"
                self.log.append({**rec, "result": "failed", "error": why})
                found.append(f"{why} ({what})")
        return found

    # --- the three actions -------------------------------------------------------------------------
    def quarantine(self, plan: Plan, progress: ProgressFn | None = None,
                   cancel: threading.Event | None = None) -> list[ActionResult]:
        if plan.problems:
            raise ValueError(plan.problems[0])
        with self.lock:
            return self._quarantine(plan, progress, cancel or threading.Event())

    def _quarantine(self, plan: Plan, progress: ProgressFn | None, cancel: threading.Event) -> list[ActionResult]:
        health = ShareHealth(cancel)
        batch = uuid.uuid4().hex
        results: list[ActionResult] = []
        allow_copy = bool(self.s.quarantine_override)
        total = plan.entry_count
        n = 0
        # Nothing may be put inside something that is already in quarantine: it would be deleted along with it.
        taken = {paths.key(a.qpath) for a in self.log.active()}
        taken |= {paths.key(d) for r in self.log.unfinished() for d in (r.get("dest"), r.get("fallback")) if d}

        def places(src: str, item: PlanItem) -> tuple[str, str, str]:
            qroot = self.qroot(src)
            dest = up = paths.quarantine_dest(src, self.s.quarantine_folder_name, self.s.quarantine_override)
            while paths.is_within(up := paths.parent(up), qroot):
                if paths.key(up) in taken:
                    dest = paths.join(qroot, "_more", item.item_id, paths.name(src))
                    break
            return qroot, _unique(dest), _unique(short_dest(src, qroot))
        for item in plan.items:
            first_failed = False
            for e in item.entries:
                n += 1
                if cancel.is_set():
                    results.append(ActionResult(e.src, False, "Not attempted (cancelled)", e.size))
                    continue
                if first_failed:
                    results.append(ActionResult(e.src, False, "Not attempted: the video itself could not be moved",
                                                e.size))
                    continue
                if progress:
                    progress(n, total, e.src)
                rec = {"action": "quarantine", "src": e.src, "dest": "", "size": e.size, "hash": e.hash,
                       "kind": e.kind, "item": item.item_id, "batch": batch, "group": item.group_title,
                       "scope": item.scope, "copied": allow_copy}
                try:
                    if e is item.entries[0]:
                        self._do(e.src, lambda w, i=item: self._precheck(i, w), health, cancel)
                    qroot, dest, fallback = self._do(e.src, lambda w, s=e.src, i=item: places(s, i), health, cancel)
                    rec.update(dest=dest, fallback=fallback, qroot=qroot)
                    if not paths.WINDOWS:
                        rec.update(mount=paths.share_root(e.src), fs=paths.share_identity(e.src))
                    final = self._tracked(rec, lambda w, s=e.src, r=rec: move_path(
                        s, r["dest"], allow_copy=allow_copy, w=w, fallback=r["fallback"], exact=True), health, cancel)
                    taken.add(paths.key(final))
                except Cancelled:
                    results.append(ActionResult(e.src, False, "Not attempted (cancelled)", e.size))
                    first_failed = e is item.entries[0]
                    continue
                except Exception as ex:  # noqa: BLE001
                    msg = describe_error(ex)
                    if not isinstance(ex, Unconfirmed):
                        self.log.append({**rec, "result": "failed", "error": msg})
                    results.append(ActionResult(e.src, False, msg, e.size))
                    first_failed = e is item.entries[0]
                    continue
                # Not inside the try: if the log can't be written, stop here. The start record is enough
                # to find the file again.
                if not paths.WINDOWS:
                    rec.update(mount=paths.share_root(qroot), fs=paths.share_identity(qroot))
                r = self.log.append({**rec, "dest": final, "result": "ok"})
                self._manifest(r, qroot)
                results.append(ActionResult(e.src, True, "Moved to quarantine", e.size, final))
        return results

    def relocate(self, src: str, dest: str, title: str, folders: FolderIndex, cancel: threading.Event) -> ActionResult:
        """Move a folder to another place in the library, where nothing is yet. Always a rename, never a copy."""
        size = folders.size_under.get(paths.key(src), 0)
        item = PlanItem(uuid.uuid4().hex, title, src, SCOPE_FOLDER, [PlanEntry(src, size, "folder")],
                        _videos_in(src, folders), [])
        rec = {"action": "move", "src": src, "dest": dest, "size": size, "kind": "folder", "item": item.item_id,
               "group": title, "copied": False}
        health = ShareHealth(cancel)

        def check(w: Watch) -> None:
            self._precheck(item, w)
            if paths.exists(dest):
                raise Refused(f"There is already something at {dest}. Nothing was moved")
            if not paths.is_dir(paths.parent(dest)):
                raise Refused(f"{paths.parent(dest)} is gone. Nothing was moved")
        with self.lock:
            try:
                self._do(src, check, health, cancel)
                if not paths.WINDOWS:
                    rec.update(mount=paths.share_root(src), fs=paths.share_identity(src))
                self._tracked(rec, lambda w: move_path(src, dest, allow_copy=False, w=w, exact=True), health, cancel)
            except Cancelled:
                return ActionResult(src, False, "Not attempted (cancelled)", size)
            except Exception as ex:  # noqa: BLE001
                msg = describe_error(ex)
                if not isinstance(ex, Unconfirmed):
                    self.log.append({**rec, "result": "failed", "error": msg})
                return ActionResult(src, False, msg, size)
            self.log.append({**rec, "result": "ok"})
            return ActionResult(src, True, "Moved", size, dest)

    def restore(self, entries: list[QuarantineEntry], progress: ProgressFn | None = None,
                cancel: threading.Event | None = None) -> list[ActionResult]:
        cancel = cancel or threading.Event()

        def check(e: QuarantineEntry) -> None:
            if not paths.exists(e.qpath):
                raise FileNotFoundError(f"The share is not mounted at {e.mount}" if is_unmounted(e)
                                        else f"No longer in quarantine: {e.qpath}")
            if paths.exists(e.original):
                raise FileExistsError("Something already exists at the original path; not overwritten")

        def act(e: QuarantineEntry, w) -> str:
            return move_path(e.qpath, e.original, allow_copy=bool(self.s.quarantine_override) or e.copied, w=w,
                             exact=True)
        out, failed = [], set()
        with self.lock:
            for n, e in enumerate(sorted(entries, key=lambda e: e.kind == "extra"), start=1):
                if e.kind == "extra" and e.item and e.item in failed:
                    out.append(ActionResult(e.original, False, "Not attempted: the video itself could not be restored",
                                            e.size))
                    continue
                r = self._leave("restore", e, n, len(entries), check, act, progress, cancel)
                if not r.ok and e.kind != "extra":
                    failed.add(e.item)
                out.append(r)
        return out

    def delete_permanently(self, entries: list[QuarantineEntry], progress: ProgressFn | None = None,
                           cancel: threading.Event | None = None) -> list[ActionResult]:
        cancel = cancel or threading.Event()

        def check(e: QuarantineEntry) -> None:
            if not paths.exists(e.qpath):
                raise FileNotFoundError(f"The share is not mounted at {e.mount}" if is_unmounted(e)
                                        else f"Not found in quarantine: {e.qpath}")

        def act(e: QuarantineEntry, w) -> str:
            if os.path.isdir(paths.to_long(e.qpath)) and not os.path.islink(paths.to_long(e.qpath)):
                try:
                    _rmtree(e.qpath, w)
                except Cancelled:
                    raise OSError("Stopped halfway. Part of this folder is already deleted; delete it again to "
                                  "finish") from None
            else:
                _remove_file(e.qpath)
            return e.qpath
        with self.lock:
            return [self._leave("delete", e, n, len(entries), check, act, progress, cancel)
                    for n, e in enumerate(entries, start=1)]

    def _leave(self, action: str, e: QuarantineEntry, n: int, total: int, check, act, progress: ProgressFn | None,
               cancel: threading.Event) -> ActionResult:
        """Restore or delete one quarantined file or folder."""
        shown = e.original if action == "restore" else e.qpath
        if cancel.is_set():
            return ActionResult(shown, False, "Not attempted (cancelled)", e.size)
        if progress:
            progress(n, total, shown)
        rec = {"action": action, "src": e.qpath, "qpath": e.qpath, "original": e.original, "size": e.size,
               "hash": e.hash, "kind": e.kind, "item": e.item, "group": e.group, "ref": e.record_id, "mount": e.mount,
               "fs": e.fs, "qroot": e.qroot, "copied": bool(self.s.quarantine_override) or e.copied}
        if action == "restore":
            rec["dest"] = e.original
        health = ShareHealth(cancel)
        try:
            self._do(e.qpath, lambda w: check(e), health, cancel)
            self._tracked(rec, lambda w: act(e, w), health, cancel)
        except Cancelled:
            return ActionResult(shown, False, "Not attempted (cancelled)", e.size)
        except Exception as ex:  # noqa: BLE001
            own_text = isinstance(ex, (FileExistsError, FileNotFoundError)) and not ex.errno
            msg = str(ex) if own_text else describe_error(ex)
            if not isinstance(ex, Unconfirmed):
                self.log.append({**rec, "result": "failed", "error": msg})
            return ActionResult(shown, False, msg, e.size)
        r = self.log.append({**rec, "result": "ok"})
        self._after_removal(r, e)
        if action == "restore":
            return ActionResult(shown, True, "Restored", e.size, e.original)
        return ActionResult(shown, True, "Permanently deleted", e.size)

    def forget_missing(self, entries: list[QuarantineEntry]) -> None:
        """Mark entries whose quarantined file is gone (deleted by hand) as deleted in the log."""
        for e in entries:
            self.log.append({"action": "delete", "result": "ok", "src": e.qpath, "qpath": e.qpath,
                             "original": e.original, "size": e.size, "note": "missing from quarantine; forgotten",
                             "ref": e.record_id})
