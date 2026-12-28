"""The library as the server knows it: index, checks, results, and everything that moves files.

A check lists all folders (cheap), compares that with the index, and reads only files that are new
or changed. Methods that take a ``job`` run on the job thread, one at a time. Other threads only
read ``view`` and friends, which are replaced as a whole, never modified.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import xxhash

from ..engine import grouping, paths, ranking
from ..engine.cache import Cache
from ..engine.config import Settings
from ..engine.ioutil import Cancelled, describe_error, run_io, stuck_calls
from ..engine.quarantine import (ActionLog, ActionResult, Plan, PlanEntry, QuarantineEntry, QuarantineManager, Selection,
                                 build_folder_plan, build_plan, folder_scope_check, is_unmounted)
from ..engine.scanner import Scanner, ScanResult
from ..engine.walker import DirListing, FileEntry
from . import arr
from .jobs import Job, JobFailed
from .store import Config, Index

log = logging.getLogger("dupdetect.library")

# Quality is equal when only these decided. Then the copy that Radarr or Sonarr tracks wins.
COSMETIC = ("metadata", "path", "tie")


def _digest(*parts) -> str:
    return xxhash.xxh3_64_hexdigest("\0".join(map(str, parts)).encode("utf-8", "surrogateescape"))


def group_id(g: grouping.DupGroup) -> str:
    return _digest(*sorted(paths.key(c.video.path) for c in g.copies))


def copy_id(v) -> str:
    """Changes when the file does, so a decision made on an old page can't hit a new file."""
    return _digest(paths.key(v.path), v.size, v.mtime_ns)


def parse_folders(scan: str, protected: str, config: str) -> tuple[list[str], list[str]]:
    """SCAN_FOLDERS and PROTECTED_FOLDERS from the compose file: separated by commas, or one per line.

    ValueError explains what is wrong. A protected folder that isn't scanned yet is scanned too.
    """
    def split(name: str, text: str) -> list[str]:
        out = []
        text = text.strip().strip("\"'")        # - NAME="value" in a compose list keeps the quotes
        for p in text.split("\n" if "\n" in text else ","):
            p = p.strip().removeprefix("- ").strip()
            if not p:
                continue
            if not p.startswith("/"):
                raise ValueError(f"{name}: {p!r} should be a full path inside the container, like /mnt/media/Movies")
            p = paths.normalize(p)
            if p == "/" or paths.is_same_or_within(p, config) or paths.is_within(config, p):
                raise ValueError(f"{name}: {p} can't be scanned")
            if Settings.quarantine_folder_name in p.split("/"):
                raise ValueError(f"{name}: {p} is the quarantine")
            if p not in out:
                out.append(p)
        return out
    folders, keep = split("SCAN_FOLDERS", scan), split("PROTECTED_FOLDERS", protected)
    folders += [p for p in keep if not any(paths.is_same_or_within(p, f) for f in folders)]
    return folders, keep


# --- What to suggest, given what else is known ------------------------------------------------------

class Tracked(dict):
    """Path key -> what Radarr or Sonarr says about that file."""

    _sorted: list[str] | None = None

    def under(self, folder: str) -> list[dict]:
        if self._sorted is None:
            self._sorted = sorted(self)
        prefix, out = paths.key(folder).rstrip("/") + "/", []
        i = bisect_left(self._sorted, prefix)
        while i < len(self._sorted) and self._sorted[i].startswith(prefix):
            out.append(self[self._sorted[i]])
            i += 1
        return out


def _in_any(p: str, folders: list[str]) -> bool:
    return any(paths.is_same_or_within(p, f) for f in folders)


def apply_rules(result: ScanResult, tracked: Tracked, protected: list[str], tol: float) -> None:
    """Never suggest removing a file that Radarr or Sonarr tracks, or one in a protected folder.

    A copy in a protected folder is no reason to remove one elsewhere either: a downloads folder is
    emptied sooner or later.
    """
    for g in result.groups:
        if g.keep_index is None:
            continue
        members = [c.video for c in g.copies]
        safe = {i for i, v in enumerate(members) if _in_any(v.path, protected)}
        mine = {i: tracked[paths.key(v.path)] for i, v in enumerate(members) if paths.key(v.path) in tracked}

        def best_of(pool: list[int]) -> int:
            return pool[ranking.pick_keeper([members[i] for i in pool], tol)]
        pool = [i for i in range(len(members)) if i not in safe]
        keep, why = g.keep_index, None
        if pool and keep in safe:
            keep, why = best_of(pool), "Keep: the best copy outside the protected folders"
        liked = [i for i in pool if i in mine]
        if liked and keep not in mine:
            best = best_of(liked)
            if ranking.compare(members[keep], members[best], tol)[1] in COSMETIC:
                keep, why = best, f"Keep: {mine[best]['app']} tracks this one; same quality as the best copy"
        if keep != g.keep_index:
            grouping.suggest_keeping(g, keep, tol)
            g.copies[keep].reason = why
        for i, c in enumerate(g.copies):
            if i == keep or c.suggestion != "DELETE":
                continue
            if i in safe:
                c.suggestion = None
                sign, by = ranking.compare(members[i], members[keep], tol)
                c.reason = "In a protected folder" + (
                    f"; better than the copy to keep ({by})" if sign > 0 and by not in COSMETIC else "")
            elif i in mine:
                c.suggestion = None
                c.reason = (f"{mine[i]['app']} tracks this copy, but another one is better. Import the better file in "
                            f"{mine[i]['app']} first (Manual Import), then remove this one") \
                    if keep not in mine else f"{mine[i]['app']} tracks this copy too"
        for c in g.copies:
            if c.suggestion == "DELETE" and any(g.copies[j].suggestion != "DELETE" for j in c.same_file_as):
                c.suggestion = None
                c.reason = "Same file as another copy that stays (hard link): deleting it frees no space"
    for p in result.folder_pairs:
        if not p.suggest:
            continue
        inside = tracked.under(p.folder)
        why = None
        if inside:
            why = (f"{inside[0]['app']} tracks {len(inside)} file(s) in this folder. It would report them as missing if "
                   "the folder is removed.")
        elif _in_any(p.folder, protected):
            why = "In a protected folder."
        elif p.other and _in_any(p.other, protected):
            why = "The other folder is a protected one, so its copies may not stay."
        if why:
            p.suggest, p.reason = False, f"{why} ({p.reason})"


def downloaded(v) -> float:
    """When a file was downloaded, as far as can be told.

    Re-encoding gives the file a new date, and adding the library to a new server gives the .nfo one.
    So the earlier of the two is the closest.
    """
    dates = [v.mtime_ns / 1e9]
    try:
        dates.append(time.mktime(time.strptime(v.added or "", "%Y-%m-%d %H:%M:%S")))
    except (ValueError, OverflowError):
        pass
    return min((d for d in dates if d > 946_684_800), default=dates[0])       # before 2000: not a real date


def _distinct(numbers: list[tuple]) -> int:
    """How many of these files Sonarr can link: one for each episode, or all if it has no number."""
    seen: set = set()
    n = 0
    for season, eps in sorted(numbers, key=lambda x: -len(x[1])):
        mine = {(season, e) for e in eps} or ({season} if isinstance(season, str) else set())
        if not mine or mine - seen:
            n += 1
        seen |= mine
    return n


_silent = ranking.silent


def _episodes(f: dict) -> set[tuple[int, int] | str]:
    """What ``Arr.episodes`` calls the episodes in this file: by number, or by date."""
    season, eps = f["number"]
    return {season} if isinstance(season, str) else {(season, e) for e in eps} if isinstance(season, int) else set()


def _names_of(files: list[dict]) -> str:
    """S37E16, S37E17 and 3 more"""
    every = sorted({k for f in files for k in _episodes(f)}, key=lambda k: (isinstance(k, str), k))
    return ", ".join(k if isinstance(k, str) else f"S{k[0]:02}E{k[1]:02}" for k in every[:3]) + (
        f" and {len(every) - 3} more" if len(every) > 3 else "")


def pair_id(p, folders) -> str:
    """Changes when a video in either folder does, like ``copy_id``."""
    parts = [p.folder, p.other, p.relation, p.size, p.files]
    for f in (p.folder, p.other):
        k = paths.key(f or "")
        inside = set(folders.videos_under.get(k, ())) | set(folders.small_under.get(k, ()))
        parts += [(x, folders.known_videos.get(x)) for x in sorted(inside)]
    return _digest(*parts)


class View:
    """Results in the form the pages use. Built once per check."""

    def __init__(self, result: ScanResult, tracked: Tracked, protected: list[str]) -> None:
        self.result, self.tracked, self.protected = result, tracked, protected
        self.stamp = str(time.time_ns())
        self.groups: list[dict] = []
        self.copies: dict[str, tuple[grouping.DupGroup, int]] = {}
        for g in result.groups:
            self.groups.append(self._group(g))
        self.pairs = {pair_id(p, result.folders): p for p in result.folder_pairs}

    def _group(self, g: grouping.DupGroup) -> dict:
        copies = []
        for i, c in enumerate(g.copies):
            v, m = c.video, c.video.media
            cid = copy_id(v)
            self.copies[cid] = (g, i)
            whole, why = folder_scope_check(g, i, self.result.folders)
            t = self.tracked.get(paths.key(v.path))
            copies.append({
                "id": cid, "path": v.path, "size": v.size, "mtime": v.mtime_ns / 1e9,
                "suggestion": c.suggestion, "reason": c.reason, "badges": c.badges,
                "resolution": m.res_label if m else None, "width": m.width if m else None,
                "height": m.height if m else None, "codec": m.codec if m else None, "hdr": m.hdr if m else None,
                "bitrate": m.bitrate if m else None, "audio": m.audio_desc if m else "",
                "audio_tracks": m.audio_tracks if m else 0, "sub_tracks": (m.sub_tracks if m else 0) + v.ext_subs,
                "runtime_s": m.duration_s if m else None, "error": m.error if m else None,
                "extras": [{"name": paths.name(e.path), "size": e.size, "kind": e.kind} for e in v.extras],
                "whole_folder": whole, "whole_folder_why": why,
                "tracked": {"app": t["app"], "title": t["title"]} if t else None,
                "protected": _in_any(v.path, self.protected),
            })
        return {"id": group_id(g), "title": g.title, "kind": g.kind, "flags": sorted(g.flags), "badges": g.badges,
                "notes": g.notes, "matched_by": sorted(g.matched_by), "size": g.total_size,
                # Only what is suggested. Without a suggestion the engine gives what the largest copy would leave.
                "reclaimable": g.reclaimable if any(c.suggestion == "DELETE" for c in g.copies) else 0,
                "copies": copies}

    def pair_json(self, pid: str) -> dict:
        p = self.pairs[pid]
        return {"id": pid, "folder": p.folder, "other": p.other, "relation": p.relation, "suggest": p.suggest,
                "reason": p.reason, "shared": p.shared, "only_here": p.only_here, "only_there": p.only_there,
                "here_better": p.here_better, "there_better": p.there_better, "same": p.same, "exact": p.exact,
                "needs_check": p.needs_check, "size": p.size, "files": p.files,
                "rows": [{"title": r.title, "verdict": r.verdict, "here": r.here.path if r.here else None,
                          "there": r.there.path if r.there else None} for r in p.rows]}


class Library:
    def __init__(self, cfg: Config, folder: str, scan: list[str], protected: list[str]) -> None:
        self.cfg = cfg
        self.folder = folder
        self.scan, self.protected = scan, protected
        self.index = Index(os.path.join(folder, "index.sqlite"))
        self.cache = Cache(os.path.join(folder, "cache.sqlite"))
        self.log = ActionLog(os.path.join(folder, "logs"))
        self.dirs: dict[str, DirListing] = self.index.load()
        self._roots: dict[str, str] = self.index.meta("roots", {})      # folder in the compose file -> real folder
        self._kept: dict[str, str] = self.index.meta("protected", {})   # the same for the protected folders
        self._remote: dict[str, dict] = self.index.meta("tracked", {})  # connection id -> last answer
        self.last_check: float | None = self.index.meta("last_check")
        self.next_check: float = 0.0
        self.waiting = 0                    # files that are still changing
        self.new_requests = 0               # goes up when Seerr's answer changes
        self.view: View | None = None
        self.problems: dict[str, str] = {}  # what needs the user's attention
        self.shrunk: dict[str, int] = {}    # connections that suddenly track far fewer files: not believed
        self.renewed: dict[str, int] = {}   # the numbers that are right, because the user saved it again after the warning
        self.issues: list[dict] = []
        self._seen: str | None = None       # what the current view was made from
        self._names: tuple[dict, arr.Names] | None = None
        self._restored: list[str] = []      # known to be complete, so they needn't settle again

    def settings(self) -> Settings:
        return Settings.from_dict(self.cfg.data["engine"])

    def close(self) -> None:
        self.cache.close()
        self.index.close()

    # --- start --------------------------------------------------------------------------------
    def startup(self, job: Job) -> str:
        """Finish interrupted moves, then show the results of the last check without reading the library."""
        found = QuarantineManager(self.settings(), self.log).reconcile()
        for f in found:
            log.warning(f)
        self._recheck_moves()
        if self.dirs:
            self._analyse(job)
        return "; ".join(found) or "Ready"

    def _recheck_moves(self) -> None:
        n = len(self.log.unfinished())
        self._problem("moves", n and f"{n} interrupted move(s) can't be confirmed yet, because the share doesn't "
                                     "answer or isn't mounted. They are checked again with every library check.")

    def _problem(self, key: str, text) -> None:
        p = dict(self.problems)
        p.pop(key, None)
        if text:
            p[key] = text
            if self.problems.get(key) != text:
                log.warning(text)
        self.problems = p

    # --- check ------------------------------------------------------------------------------------
    def check(self, job: Job) -> str:
        ok = False
        try:
            message = self._check(job)
            ok = True
            return message
        finally:
            schedule = self.cfg.data["schedule"]        # as it is now: it can have been changed meanwhile
            every = schedule["interval_min"] * 60
            wait = every if ok else min(every, 900)
            if self.waiting:
                wait = min(wait, schedule["settle_min"] * 60 + 30)
            self.next_check = time.time() + wait

    def _check(self, job: Job) -> str:
        folders = self.scan
        if stuck_calls() > 20:
            raise JobFailed("The file server doesn't answer, and earlier calls to it are still waiting")
        sc = Scanner(self.settings(), self.cache, cancel=job.cancel, progress=job.on_scan)
        QuarantineManager(self.settings(), self.log).reconcile(min_age_s=600)
        self._recheck_moves()

        online: dict[str, str] = {}
        for f in folders:
            r = sc.prepare_roots([f])
            if r:
                online[f] = r[0]
        roots = sc.prepare_roots(list(online.values()))
        walked = sc.list_folders(roots) if roots else None

        # An unmounted share leaves an empty folder behind. That isn't an empty library.
        files_in: dict[str, int] = defaultdict(int)
        for d in walked.dirs.values() if walked else ():
            files_in[d.root] += len(d.files)
        before: dict[str, int] = defaultdict(int)
        for d in self.dirs.values():
            before[d.root] += len(d.files)
        offline = {self._roots[f] for f in folders if f not in online and f in self._roots}
        emptied = {r for r in roots if not files_in[r] and before[r]}
        for f in folders:
            why = None
            kept = "Its last known contents are kept." if before[self._roots.get(f, f)] else \
                "Is it on one of the volumes in the compose file?"
            if f not in online:
                why = f"{f} can't be reached. {kept} If the share was mounted after this app started, restart the app."
            elif online[f] in emptied:
                why = (f"{f} is suddenly empty, so it probably isn't mounted. {kept} If the share is back, restart "
                       "the app.")
            self._problem(f"folder:{f}", why)
        for k in [k for k in self.problems if k.startswith("folder:") and k[7:] not in folders]:
            self._problem(k, None)
        if not walked or len(emptied) == len(roots):
            raise JobFailed("None of the library folders can be read right now")

        dirs, added, changed, removed = self._merge(walked, set(roots), offline | emptied)
        self.issues = [{"path": i.path, "problem": i.problem, "kind": i.kind} for i in sc.issues]
        if added or changed or removed or dirs.keys() != self.dirs.keys():
            self.index.save(dirs)
        self.dirs, self._restored = dirs, []
        self._roots = {**{k: v for k, v in self._roots.items() if k in folders}, **online}
        self.index.set_meta("roots", self._roots)
        self._find_protected(job, {f for f in online if online[f] not in emptied})

        self._lookup(job)
        read = self._analyse(job)
        self.last_check = time.time()
        self.index.set_meta("last_check", self.last_check)
        n = sum(len(d.files) for d in dirs.values())
        news = [f"{x} {w}" for x, w in ((added, "new"), (changed, "changed"), (removed, "gone")) if x]
        return (f"{n:,} files checked, " + (", ".join(news) or "nothing changed")
                + (f"; {read} read" if read else "") + (f"; {self.waiting} still being written" if self.waiting else ""))

    def _find_protected(self, job: Job, online: set[str]) -> None:
        """A misspelled protected folder would protect nothing, without anybody noticing."""
        for p in self.protected:
            if not any(paths.is_same_or_within(p, f) for f in online):
                continue
            try:
                real, there = run_io(lambda w, p=p: (paths.resolve_root(p), paths.is_dir(p)), stall_timeout=15,
                                     cancel=job.cancel)
            except OSError:
                continue
            if there:
                self._kept[p] = real
            self._problem(f"protected:{p}", None if there else f"{p} in PROTECTED_FOLDERS doesn't exist, so it "
                                                               "protects nothing. Upper and lower case matter.")
        self.index.set_meta("protected", self._kept)

    def _merge(self, walked, roots: set[str], keep_roots: set[str]) -> tuple[dict[str, DirListing], int, int, int]:
        """The new listing, plus what was known about folders that could not be read."""
        now, old = time.time(), self.dirs
        known_roots = {d.root for d in old.values()}
        failed = {paths.key(p) for p in walked.failed}
        dirs = {k: d for k, d in walked.dirs.items() if d.root not in keep_roots}

        def unreadable(d: DirListing) -> bool:
            """Is this folder, or one above it, among those that could not be listed?"""
            p = d.path
            while paths.key(p) not in failed:
                if paths.key(p) == paths.key(d.root) or paths.parent(p) == p:
                    return False
                p = paths.parent(p)
            return True
        for k, d in old.items():
            if k not in dirs and (d.root in keep_roots or (failed and d.root in roots and unreadable(d))):
                dirs[k] = d
        added = changed = 0
        for k, d in dirs.items():
            was = old.get(k)
            if was is d:
                continue
            prev = {f.name: f for f in was.files} if was else {}
            for f in d.files:
                p = prev.get(f.name)
                if p and (p.size, p.mtime_ns) == (f.size, f.mtime_ns):
                    f.since = p.since
                    continue
                # A folder's first check trusts the dates.
                f.since = now if d.root in known_roots and not _in_any(f.path, self._restored) else 0.0
                added, changed = added + (p is None), changed + (p is not None)
        total_old = sum(len(d.files) for d in old.values())
        total_new = sum(len(d.files) for d in dirs.values())
        return dirs, added, changed, total_old + added - total_new

    def _settled(self) -> dict[str, DirListing]:
        """The index without videos that are still being copied, downloaded or re-encoded."""
        now, settle = time.time(), self.cfg.data["schedule"]["settle_min"] * 60
        exts = {e.lower() for e in self.settings().video_extensions}
        waiting = 0

        def busy(f: FileEntry) -> bool:
            if os.path.splitext(f.name)[1].lower() not in exts:
                return False
            age = now - f.mtime_ns / 1e9
            return 0 <= age < settle or (f.since > 0 and now - f.since < settle)
        out = {}
        for k, d in self.dirs.items():
            files = [f for f in d.files if not busy(f)]
            if len(files) != len(d.files):
                waiting += len(d.files) - len(files)
                d = DirListing(d.path, d.root, files, d.subdirs)
            out[k] = d
        self.waiting = waiting
        return out

    # --- Radarr and Sonarr -----------------------------------------------------------------------------
    def _find(self, c: dict, p: str) -> str | None:
        """A path as Radarr or Sonarr writes it -> the file in the library, if it is there."""
        if self._names is None or self._names[0] is not self.dirs:
            self._names = self.dirs, arr.Names(f.path for d in self.dirs.values() for f in d.files)
        return self._names[1].find(arr.to_local(p, c["mappings"]))

    def _lookup(self, job: Job) -> list[str]:
        """Ask which files they track. Returns who didn't answer; their last answer is used."""
        conns = [c for c in self.cfg.data["connections"] if c["enabled"]]
        remote, silent, fine = {}, [], []
        for c in conns:
            old = self._remote.get(c["id"])
            job.on_item(0, 0, "", f"Asking {c['name']}")

            def step(n: int, total: int, c=c) -> None:
                if job.cancel.is_set():
                    raise Cancelled()
                job.on_item(n, total, "", f"Asking {c['name']}")
            try:
                new = arr.Arr(c, stopped=job.cancel.is_set).tracked(old, step, lambda p, c=c: self._find(c, p) is not None)
                # Compared with the most it ever had, or it could still lose them all in a few steps
                had, has = max(old.get("most", 0), len(old["files"])) if old else 0, len(new["files"])
                had = self.renewed.get(c["id"], had)
                if had and (not has or (had >= 20 and has < had / 2)):
                    # Reset, or its database is gone. Believing that would take the protection off all those files.
                    self.shrunk[c["id"]] = has
                    raise arr.ArrError(f"It tracks {has} files now, and it was {had}. If that is right, open it in Settings and save it again")
                new["most"] = max(had, has)
                fine.append(c["id"])
                remote[c["id"]] = new
                self._problem(f"conn:{c['id']}", None)
            except (arr.ArrError, ValueError) as e:
                silent.append(c["name"])
                if old:
                    remote[c["id"]] = old
                self._problem(f"conn:{c['id']}", f"{c['name']}: {e}. " + (
                    ("Its last known requests are used." if old else "It isn't known who requested what.")
                    if c["type"] == "seerr" else
                    "Its last known files are used." if old else "It isn't known which files it tracks."))
        for k in [k for k in self.problems if k.startswith("conn:") and k.split(":")[1] not in {c["id"] for c in conns}]:
            self._problem(k, None)
        if remote != self._remote:
            if [x.get("requests") for x in remote.values()] != [x.get("requests") for x in self._remote.values()]:
                self.new_requests += 1
            self._remote = remote
            self.index.set_meta("tracked", remote)
        for cid in fine:            # not before it is stored: this can be stopped while asking the next one
            self.renewed.pop(cid, None)
            self.shrunk.pop(cid, None)
        return silent

    def _tracked(self) -> Tracked:
        out = Tracked()
        for c in self.cfg.data["connections"]:
            files = self._remote.get(c["id"], {}).get("files", []) if c["enabled"] else []
            hits = 0
            for f in files:
                p = self._find(c, f["path"])
                hits += p is not None
                out[paths.key(p or arr.to_local(f["path"], c["mappings"]))] = {
                    "app": c["name"], "conn": c["id"], "title": f["title"], "kind": f["kind"], "ids": f["ids"],
                    "numbers": f.get("numbers")}
            self._problem(f"conn:{c['id']}:paths", files and hits < len(files) * 0.8 and (
                f"Only {hits} of {len(files)} files that {c['name']} tracks were found in the library folders. "
                "Check its path mapping in Settings."))
        return out

    def untracked(self) -> dict:
        """Videos that Radarr or Sonarr doesn't have, per movie or show: since when, and who requested them."""
        view, remote = self.view, self._remote
        conns = [c for c in self.cfg.data["connections"] if c["enabled"] and c["id"] in remote]
        apps = {k: next((c["name"] for c in conns if c["type"] == k), None) for k in arr.NAMES}
        known: dict[str, tuple[dict, dict]] = {}        # the title, and the connection it comes from
        asked: dict[str, list[dict]] = defaultdict(list)
        for c in conns:
            for t in remote[c["id"]].get("titles", []):
                for k, i in t["ids"].items():
                    known.setdefault(f"{t['kind']}:{k}:{i}", (t, c))
            for r in remote[c["id"]].get("requests", []):
                for k, i in r["ids"].items():
                    asked[f"{r['kind']}:{k}:{i}"].append(r)
        items: dict[str, dict] = {}
        for v in view.result.videos if view else ():
            p = v.parsed
            kind = "episode" if p and p.kind == "episode" else "movie"
            app = apps["sonarr" if kind == "episode" else "radarr"]
            if not app or paths.key(v.path) in view.tracked:
                continue
            names = [v.known_as] if v.known_as else []
            names += [f"{kind}:{k}:{v.ids[k]}" for k in ("tvdb", "tmdb", "imdb") if k in v.ids]
            t, conn = next((known[n] for n in names if n in known), (None, None))
            if t:
                names += [f"{kind}:{k}:{i}" for k, i in t["ids"].items()]
            by = {id(r): r for n in names for r in asked.get(n, ())
                  if not r["seasons"] or p.season is None or p.season in r["seasons"]}
            key = t["as"] if t else names[0] if names else f"{kind}:{p and p.norm_title or v.path}"
            x = items.setdefault(key, {"id": key, "kind": kind, "title": t and t.get("title"),
                                       "known": conn["name"] if t else None, "conn": conn["id"] if t else None,
                                       "names": Counter(), "years": Counter(), "by": {}, "files": [], "add_id": None})
            by_date = p and p.date and not (p.season is not None and p.episodes)      # some names have both
            number = (p.date, ()) if by_date else grouping.episode_numbers(v)
            x["names"][p and p.title or paths.name(v.path)] += 1
            if p and p.title and p.country:             # The Office (US). Counts for nothing in the title that is shown
                x["names"][f"{p.title} ({'UK' if p.country == 'GB' else p.country})"] += 0
            x["add_id"] = x["add_id"] or v.ids.get("tvdb" if kind == "episode" else "tmdb")     # what its app goes by
            if p and p.year:
                x["years"][p.year] += 1
            for r in sorted(by.values(), key=lambda r: r["when"] or ""):
                x["by"].setdefault((r.get("user"), r["by"], r.get("full", r["by"])), r["when"])
            x["files"].append({"path": v.path, "size": v.size, "added": downloaded(v), "silent": _silent(v),
                               "number": number, "by": sorted({r["by"] for r in by.values()})})
        for x in items.values():
            names, years = x["names"], x["years"]
            x["title"] = x["title"] or names.most_common(1)[0][0] + (f" ({years.most_common(1)[0][0]})" if years else "")
            x["names"], x["years"] = sorted(names), sorted(years)
            x["by"] = [{"user": u, "name": n, "full": full, "when": w} for (u, n, full), w in x["by"].items()]
            x["silent"] = sum(f["silent"] for f in x["files"])
            x["files"].sort(key=lambda f: f["path"])
            x["folder"] = os.path.commonpath([paths.parent(f["path"]) for f in x["files"]])
            x["size"] = sum(f["size"] for f in x["files"])
            x["first"], x["last"] = min(f["added"] for f in x["files"]), max(f["added"] for f in x["files"])
        return {"apps": apps, "items": sorted(items.values(), key=lambda x: -x["last"])}

    def plan_fixes(self, ids: list[str]) -> list[dict]:
        """What it takes for Sonarr and Radarr to track these titles, or why it can't be done. Changes nothing."""
        every = self.untracked()["items"]
        chosen = [x for x in every if x["id"] in set(ids)]
        if len(chosen) != len(set(ids)):
            raise JobFailed("The list has changed since this page was loaded. Look at it again first.")
        out = []
        for kind, app in (("episode", "sonarr"), ("movie", "radarr")):
            mine = [x for x in chosen if x["kind"] == kind]
            if not mine:
                continue
            c = next((c for c in self.cfg.data["connections"] if c["enabled"] and c["type"] == app), None)
            if c is None:
                raise JobFailed(f"{arr.NAMES[app]} isn't connected any more")
            a = arr.Arr(c, timeout=60)
            have = a.choices()
            with ThreadPoolExecutor(4) as pool:         # a show takes one more question
                rows = list(pool.map(lambda x: self._plan_fix(x, a, c, have, every), mine))
            for r in rows:                              # what the user agrees to
                r["plan"] = _digest(r["id"], r["action"], r["was"], r["folder"], r["moves"])
            out.append({"app": app, "name": c["name"], "arr": a, "have": have, "conn": c, "rows": rows})
        return out

    def _plan_fix(self, x: dict, a: arr.Arr, c: dict, have: dict, every: list[dict]) -> dict:
        """One title. ``action`` is what to do:

        add     the app doesn't have it
        link    the app looks in another folder, where there is nothing: point it to the right one
        move    the app's own folder holds other seasons: put these season folders there too
        rescan  the files are in the right folder already
        """
        sound = [f for f in x["files"] if not f["silent"]]
        row = {"id": x["id"], "title": x["title"], "kind": x["kind"], "files": len(x["files"]), "add_id": x["add_id"],
               "action": "add", "folder": None, "was": None, "moves": [], "app_id": None, "season_folder": False,
               "problem": None, "note": None, "names": x["names"], "years": x["years"],
               "want": _distinct([f["number"] for f in sound]) if x["kind"] == "episode" else 1,
               "expect": [f["path"] for f in sound],
               "tags": {arr.user_tag(b["user"], b["full"], have["tags"]): b["name"] for b in x["by"] if b["user"]}}
        if not sound:
            one = len(x["files"]) == 1
            row["problem"] = (f"{'Its file has' if one else 'Its files have'} no sound, so {c['name']} refuses "
                              f"{'it' if one else 'them'}. The No sound page can ask for a new copy")
            return row
        if x["silent"]:
            row["note"] = f"{x['silent']} of its files {'has' if x['silent'] == 1 else 'have'} no sound, so {c['name']} refuses that"
        if x["known"]:
            self._plan_mend(row, x, a, c, have, every)
        elif not x["add_id"]:
            row["problem"] = f"Its {'TVDB' if x['kind'] == 'episode' else 'TMDb'} ID isn't known. Add it in {c['name']} yourself"
        elif x["add_id"] in have["titles"]:
            row["problem"] = f"{c['name']} already has it"
        else:
            self._own_folder(row, x, a, c, have, every)
        return row

    def _own_folder(self, row: dict, x: dict, a: arr.Arr, c: dict, have: dict, every: list[dict], t: dict | None = None) -> None:
        """Set the folder that the app should use for a title, or the problem if its files don't have one of their own.

        ``t``: the title, if the app has it.
        """
        files = [arr.to_remote(f["path"], c["mappings"]) for f in x["files"]]
        root = next((r for r in sorted(have["roots"], key=len, reverse=True)
                     if all(p.startswith(r + "/") for p in files)), None)
        if root is None:
            row["problem"] = f"Its files aren't in a root folder of {c['name']}"
            return
        # A show's folder is directly in the root folder, a movie's is the one the file is in
        within = [p[len(root) + 1:] for p in files]
        tops = {p.split("/")[0] if x["kind"] == "episode" else p.rpartition("/")[0] for p in within if "/" in p}
        if any("/" not in p for p in within):
            row["problem"] = "Its files aren't in a folder of their own"
            return
        if len(tops) > 1:
            row["problem"] = "Its files are in more than one folder"
            return
        top = tops.pop()
        folder = f"{root}/{top}"
        row.update(folder=folder, season_folder=any("/" in p[len(top) + 1:] for p in within),
                   names=[*row["names"], paths.name(folder)])
        local = arr.to_local(folder, c["mappings"])
        other = next((y for y in every if y is not x and any(paths.is_within(f["path"], local) for f in y["files"])), None)
        inner = {p[len(top) + 1:].split("/")[0] for p in within if "/" in p[len(top) + 1:]}
        # The title itself can have this folder too, written with other capitals
        own = row["was"] is not None and arr._fold(row["was"]) == arr._fold(folder)
        at = self.dirs.get(paths.key(local))
        fits = x["kind"] != "episode" or arr.same_title(top, x["names"]) or bool(
            inner and all(ranking.LIBRARY_SEASON_DIR.match(i) for i in inner)) or (
            # Only a show's own folder has this file. PLUR1BUS is in the folder Pluribus
            not inner and at is not None and any(f.name.lower() == "tvshow.nfo" for f in at.files))
        if not fits:                                    # ask what the show is called
            try:
                fits = arr.differs(t or a.find(x["add_id"]), [top], []) is None
            except arr.ArrRefused:
                pass
        if not fits:
            row["problem"] = f"{folder} doesn't look like the folder of this show alone. Set it in {c['name']} yourself"
        elif have["folders"][arr._fold(folder)] > own:
            row["problem"] = f"{c['name']} uses its folder for another title"
        elif other or self.view.tracked.under(local):
            row["problem"] = f"Its folder also holds {other['title'] if other else 'files of another title'}"
        elif self._videos_in(local) - {f["path"] for f in x["files"]} - {p for p, _, _ in self.view.result.ignored}:
            row["problem"] = "Its folder also holds other videos, or some that are still being written"

    def _videos_in(self, folder: str) -> set[str]:
        """Every video in a folder as of the last check, also those that are still being written."""
        exts = {e.lower() for e in self.settings().video_extensions}
        return {f.path for d in list(self.dirs.values()) if paths.is_same_or_within(d.path, folder)
                for f in d.files if os.path.splitext(f.name)[1].lower() in exts}

    def _plan_mend(self, row: dict, x: dict, a: arr.Arr, c: dict, have: dict, every: list[dict]) -> None:
        """A title that the app has, but without these files."""
        name, t = c["name"], have["titles"].get(x["id"].rsplit(":", 1)[-1])
        if x["conn"] != c["id"]:
            row["problem"] = f"It is in {x['known']}. Only what is in {name} can be fixed from here"
            return
        if t is None:
            row["problem"] = f"{name} doesn't have it any more. Check the library first"
            return
        was = t["path"].rstrip("/")
        home = arr.to_local(was, c["mappings"])
        there = self._videos_in(home)
        row.update(app_id=t["id"], was=was, folder=was, action="rescan",
                   tags={k: v for k, v in row["tags"].items() if have["tags"].get(k) not in (t.get("tags") or [])})
        use = [f for f in x["files"] if not f["silent"]]
        by_now = f"{name} tracks {'it' if x['kind'] == 'movie' else 'its files'} by now. Check the library first"
        eps: dict = {}

        def tracked(f: dict, those: set[str]) -> bool:
            return arr._fold(arr.to_remote(f["path"], c["mappings"])) in those
        if x["kind"] == "episode":
            eps = a.episodes(t["id"])
            # A file that Sonarr remembers in a folder without videos is gone
            double = [f for f in use if there and _episodes(f) and all(eps.get(k) for k in _episodes(f))]
            if double:                                  # another file, or this one, found since the last check?
                those = {arr._fold(p) for p in a.file_paths(t["id"])}
                use = [f for f in use if not tracked(f, those)]
                double = [f for f in double if f in use]
                if not use:
                    row["problem"] = by_now
                    return
            wrong = [f for f in use if eps and _episodes(f) and not _episodes(f) & eps.keys()]
            has = double and f"{name} already has another file for {_names_of(double)}"
            # A second copy in the right folder is only left out. One elsewhere would be moved along
            if double and (len(double) == len(use) or any(not paths.is_within(f["path"], home) for f in double)):
                row["problem"] = f"{has}. Remove one of the two first"
                return
            if len(wrong) == len(use):
                row["problem"] = f"{name} doesn't know {_names_of(wrong)} of this show. The number in the file name may be wrong"
                return
            left_out = "; ".join(filter(None, (wrong and f"{name} doesn't know {_names_of(wrong)}", has)))
            use = [f for f in use if f not in wrong and f not in double]
            if not use:
                row["problem"] = left_out
                return
            row["note"] = "; ".join(filter(None, (row["note"], left_out))) or None
            row["want"] = _distinct([f["number"] for f in use])
        else:
            mf = t.get("movieFile") or {}
            p = mf.get("path") or (f"{was}/{mf['relativePath']}" if mf.get("relativePath") else None)
            # Radarr can remember a file that is gone
            if p and arr._fold(arr.to_local(p, c["mappings"])) in map(arr._fold, there):
                row["problem"] = by_now if any(tracked(f, {arr._fold(p)}) for f in x["files"]) else \
                    f"{name} already has another file for it: {p}. Remove one of the two first"
                return
        row["expect"] = [f["path"] for f in use]
        outside = [f for f in use if not paths.is_within(f["path"], home)]
        if not outside:
            return
        if not there:
            row["action"] = "link"
            if not any(paths.is_same_or_within(home, r) for f, r in self._roots.items() if f"folder:{f}" not in self.problems):
                row["problem"] = (f"{name} looks for it in {was}. That isn't in the folders this app can see now, so there may be "
                                  f"files in it. Set the folder in {name} yourself")
                return
            self._own_folder(row, x, a, c, have, every, t)
        elif x["kind"] == "movie":
            rest = there - {p for p, _, _ in self.view.result.ignored}
            row["problem"] = (f"There is already another video in {was}, the folder {name} uses for it. Remove one of the two first"
                              if rest else f"{was}, the folder {name} uses for it, still holds {paths.name(min(there))}, which isn't "
                              "the movie itself. Move that first")
        elif any(eps.values()) and not all(map(_episodes, use)):
            row["problem"] = f"Some file names have no episode number, so {name} may have those already. Move them yourself"
        else:
            row["action"] = "move"
            self._plan_moves(row, x, t, outside, home, c, have)
        row["problem"] = row["problem"] or arr.differs(t, row["names"], x["years"], name)

    def _plan_moves(self, row: dict, x: dict, t: dict, outside: list[dict], home: str, c: dict, have: dict) -> None:
        """Which season folders have to go to the folder that Sonarr uses, or why they can't."""
        mine = {f["path"] for f in x["files"]}
        # Trailers and samples go along, unless an app tracks them
        extras = {p for p, _, _ in self.view.result.ignored if paths.key(p) not in self.view.tracked}
        moves: dict[str, str] = {}
        for f in outside:
            src = paths.parent(f["path"])
            if src in moves:
                continue
            p = arr.to_remote(f["path"], c["mappings"])
            root = next((r for r in sorted(have["roots"], key=len, reverse=True) if p.startswith(r + "/")), None)
            parts = p[len(root) + 1:].split("/") if root else []
            dest = paths.join(home, paths.name(src))
            if len(parts) != 3 or not ranking.LIBRARY_SEASON_DIR.match(parts[1]):
                row["problem"] = f"{p} isn't in a season folder of a show in {c['name']}'s root folder. Move it yourself"
            elif arr._fold(f"{root}/{parts[0]}") in have["folders"]:
                row["problem"] = f"{c['name']} uses {root}/{parts[0]} for another title"
            elif arr.differs(t, [parts[0]], []):
                row["problem"] = f"{root}/{parts[0]} looks like the folder of another show. Move it yourself if it isn't"
            elif self._videos_in(src) - mine - extras:
                row["problem"] = f"{paths.parent(p)} also holds other videos, or some that are still being written"
            elif dest in moves.values() or paths.key(dest) in self.dirs:
                row["problem"] = f"{row['was']} already has a folder called {paths.name(src)}. Put the files together yourself"
            elif any(paths.is_same_or_within(src, k) or paths.is_within(k, src) for k in self.view.protected):
                row["problem"] = f"{paths.parent(p)} is in a protected folder"
            elif paths.share_root(src) != paths.share_root(home):
                row["problem"] = f"{paths.parent(p)} is on another disk than {row['was']}. Move it yourself"
            if row["problem"]:
                return
            moves[src] = dest
            row["names"] = [*row["names"], parts[0]]
        row["moves"] = sorted(moves.items())
        row["expect"] = [paths.join(moves[paths.parent(p)], paths.name(p)) if paths.parent(p) in moves else p
                         for p in row["expect"]]

    def _still_lost(self, r: dict, home: str, cancel) -> str | None:
        """Look at the disk itself before an app is pointed away from a folder. The last check can be hours old."""
        exts = {e.lower() for e in self.settings().video_extensions}

        def fail(e: OSError) -> None:
            raise e

        def look(w) -> str | None:
            if paths.exists(home):
                for d, subs, names in os.walk(home, onerror=fail):
                    w.tick()
                    if any(os.path.splitext(n)[1].lower() in exts for n in names) or any(
                            os.path.islink(paths.join(d, s)) for s in subs):
                        return f"There may be videos in {r['was']} by now. Check the library first"
            for p in r["expect"]:
                w.tick()
                if not paths.exists(p):
                    return f"{paths.name(p)} isn't there any more. Check the library first"
            return None
        try:
            return run_io(look, stall_timeout=self.settings().io_timeout_s, cancel=cancel)
        except Cancelled:
            return "Stopped before anything was changed"
        except OSError as e:
            return f"Its folders can't be read: {describe_error(e)}"

    def _mend(self, job: Job, g: dict, r: dict, tags: list[int]) -> tuple[str, str | None]:
        """Do what ``_plan_mend`` found. Returns what was done, and what went wrong with the rest."""
        a, name = g["arr"], g["name"]
        x = a.one(r["app_id"])
        if x["path"].rstrip("/") != r["was"]:
            raise arr.ArrRefused(f"{name} uses another folder for it now. Look at it again first")
        why = r["action"] == "link" and self._still_lost(r, arr.to_local(r["was"], g["conn"]["mappings"]), job.cancel)
        if why:
            raise arr.ArrRefused(why)
        moved, bad = [], None
        q = QuarantineManager(self.settings(), self.log)
        for src, dest in r["moves"]:
            job.on_item(0, 0, src, "Moving folders")
            res = q.relocate(src, dest, r["title"], self.view.result.folders, job.cancel)
            if not res.ok:
                bad = f"{paths.name(src)} was not moved: {res.message}"
                break
            moved.append(paths.name(src))
            self._restored.append(dest)
        self._recheck_moves()
        did = f"Moved {', '.join(moved)} to {r['folder']}." if moved else ""
        if bad and not moved:
            raise arr.ArrRefused(bad)
        try:
            every = list(dict.fromkeys([*(x.get("tags") or []), *tags]))
            if r["folder"] != r["was"] or every != (x.get("tags") or []):
                a.change(x, r["folder"], every)
            if r["action"] == "link":
                did = f"{name} now uses {r['folder']}."
            a.rescan(r["app_id"])
        except arr.ArrError as e:
            if not did:
                raise
            bad = f"{bad}. {e}" if bad else str(e)
        log.info("Fixed %s in %s (%s): %s", r["title"], name, r["action"], did or "read again")
        return did, bad

    def fix_titles(self, job: Job, plans: dict[str, str], how: dict) -> str:
        """Do what ``plan_fixes`` found for these titles, and see whether Sonarr and Radarr find the files.

        ``plans``: title -> the plan the user saw. If something else is needed by now, nothing is done.
        ``how``: {"monitor", "mark", "sonarr": {"profile", "tags"}, "radarr": {...}}. ``monitor`` and
        ``profile`` are for titles that are added; the others keep what they have.
        """
        try:
            groups = self.plan_fixes(list(plans))
        except arr.ArrError as e:
            raise JobFailed(str(e))
        for g in groups:
            for r in g["rows"]:
                if not r["problem"] and r["plan"] != plans[r["id"]]:
                    r["problem"] = "What it needs has changed since you looked at it. Look at it again first"
            mine = how[g["app"]]
            if mine["profile"] not in {p["id"] for p in g["have"]["profiles"]} and any(
                    r["action"] == "add" and not r["problem"] for r in g["rows"]):
                raise JobFailed(f"Choose a quality profile of {g['name']}")
            if set(mine["tags"]) - set(g["have"]["tags"]):
                raise JobFailed(f"The tags in {g['name']} have changed. Look at them again first.")
        todo, done = [(g, r) for g in groups for r in g["rows"]], []
        down: set[str] = set()
        for n, (g, r) in enumerate(todo):
            if job.cancel.is_set():
                break
            new = r["action"] == "add"
            job.on_item(n, len(todo), r["title"], f"Adding to {g['name']}" if new else f"Fixing in {g['name']}")
            a, tags, why = g["arr"], g["have"]["tags"], r["problem"]
            said = "Not added" if new else "Not fixed"
            if not why and g["app"] in down:
                said, why = "Not tried", f"{g['name']} stopped answering before this one"
            if not why:
                try:
                    found = a.find(r["add_id"]) if new else None
                    why = arr.differs(found, r["names"], r["years"]) if new else None
                    if not why:
                        labels = dict.fromkeys([*r["tags"], *how[g["app"]]["tags"], *([arr.MARK] if how["mark"] else [])])
                        for label in labels:
                            if label not in tags:
                                tags[label] = a.tag(label)
                        numbers = [tags[x] for x in labels]
                        if new:
                            i = a.add(found, r["folder"], profile=how[g["app"]]["profile"], tags=numbers, monitor=how["monitor"],
                                      season_folder=r["season_folder"], available=g["have"]["available"])
                            log.info("Added %s to %s: %s, tags %s", r["title"], g["name"], r["folder"], ", ".join(labels) or "none")
                            done.append((g, r, i, "Added.", None))
                        else:
                            done.append((g, r, r["app_id"], *self._mend(job, g, r, numbers)))
                except arr.ArrRefused as e:
                    why = str(e)
                except (arr.ArrError, KeyError, TypeError) as e:        # no use in trying the others
                    down.add(g["app"])
                    why = str(e) if isinstance(e, arr.ArrError) else f"Unexpected answer from {g['name']}"
                    if isinstance(e, arr.ArrUnsure):
                        said = f"It isn't known whether this was {'added' if new else 'changed'}, so look in {g['name']}"
            if why:
                job.results.append({"path": r["title"], "ok": False, "message": f"{said}. {why}."})

        # They read the folders by themselves. That can take a while for a long show.
        until = time.monotonic() + min(600, 60 + 15 * len(done))
        busy = {g["app"]: g["arr"] for g, *_ in done}
        while busy and time.monotonic() < until and not job.cancel.wait(arr.PAUSE):
            job.on_item(0, 0, "", "Waiting until the files are read")
            try:
                busy = {k: a for k, a in busy.items() if a.reading()}
            except arr.ArrError:
                break
        for g, r, i, did, bad in done:
            try:
                have = {arr._fold(p) for p in g["arr"].file_paths(i)}
                n = sum(arr._fold(arr.to_remote(p, g["conn"]["mappings"])) in have for p in r["expect"])
                want, copies = r["want"], len(r["expect"]) - r["want"]
                ok = n >= want and not bad
                text = f"{did} {g['name']} found {n} of {want} file{'s' if want != 1 else ''}".strip() + (
                    "." if n >= want else " so far. It may still be reading them. If not, use Manual Import there.")
                if copies > 0:
                    text += f" It keeps one file for each episode or movie. Other copies, still untracked: {copies}."
            except arr.ArrError as e:
                ok, text = False, f"{did} It isn't known whether the files were found. {e}.".strip()
            text += "".join(f" {t}." for t in (r["note"], bad) if t)
            job.results.append({"path": r["title"], "ok": ok, "message": text})
        word = "added" if all(r["action"] == "add" for _, r in todo) else "fixed"
        return f"{len(done)} of {len(todo)} title{'s' if len(todo) != 1 else ''} {word}" + (
            ", then stopped" if job.cancel.is_set() else "")

    # --- videos without sound ----------------------------------------------------------------------------
    def silent(self) -> dict:
        """Every video without sound, whether an app tracks it or not."""
        view, lost, asked = self.view, self._lost(), self.index.meta("again", {})
        videos = view.result.videos if view else []
        items = []
        for v in filter(_silent, videos):
            t, x = view.tracked.get(paths.key(v.path)), lost.get(v.path)
            show = bool(v.parsed and v.parsed.kind == "episode")
            app = arr.NAMES["sonarr" if show else "radarr"]
            why = None
            if not t and not x:
                why = f"Connect {app} in Settings first"
            elif not t and not x["known"]:
                why = f"It isn't in {app}. " + ("Add it there first" if x["silent"] == len(x["files"]) else
                                                "Fix it on the Untracked page first")
            number = t["numbers"] if t and t["numbers"] else None if t or not x else \
                next(f["number"] for f in x["files"] if f["path"] == v.path)
            title = t["title"] if t else x["title"] if x else v.parsed and v.parsed.title or paths.name(v.path)
            items.append({"id": copy_id(v), "path": v.path, "title": title, "episode": _names_of([{"number": number[:2]}]) if number else "",
                          "size": v.size, "added": downloaded(v), "tracked": t["app"] if t else None, "why": why,
                          "asked": asked.get(paths.key(v.path))})
        items.sort(key=lambda i: (i["title"].casefold(), i["episode"], i["path"]))
        return {"items": items, "ready": view is not None, "unread": sum(v.media is None for v in videos),
                "unreadable": sum(v.media is not None and not v.media.ok for v in videos)}

    def _lost(self) -> dict[str, dict]:
        """The untracked videos without sound: path -> the title it is part of."""
        return {f["path"]: x for x in self.untracked()["items"] for f in x["files"] if f["silent"]}

    def _with_sound(self, v, x: dict | None):
        """Another copy of this movie or episode that does have sound, tracked or not."""
        result = self.view.result
        same = {c.video.path: c.video for g in result.groups if any(c.video.path == v.path for c in g.copies) for c in g.copies}
        if x:
            mine = next(_episodes(f) for f in x["files"] if f["path"] == v.path)
            near = {f["path"] for f in x["files"] if x["kind"] == "movie" or _episodes(f) & mine}
            same.update((w.path, w) for w in result.videos if w.path in near)
        return next((w for w in same.values() if w.path != v.path and w.media and w.media.ok and w.media.audio_tracks), None)

    def plan_again(self, ids: list[str]) -> list[dict]:
        """What it takes to get a new copy of these videos, or why it can't be done. Changes nothing.

        Normally an app refuses to download what it has already. So first it is told that the silent file is of the
        lowest quality. It replaces that as soon as it has a better one, and leaves it alone until then.
        """
        view, lost = self.view, self._lost()
        here = {copy_id(v): v for v in filter(_silent, view.result.videos)} if view else {}
        if set(ids) - here.keys():
            raise JobFailed("The list has changed since this page was loaded. Look at it again first.")
        conns = {c["id"]: c for c in self.cfg.data["connections"] if c["enabled"]}
        groups: dict[str, dict] = {}
        for i in dict.fromkeys(ids):
            v = here[i]
            t, x = view.tracked.get(paths.key(v.path)), lost.get(v.path)
            c = conns.get(t["conn"] if t else x["conn"] if x else None)
            if c is None:
                raise JobFailed(f"{v.path} isn't in Radarr or Sonarr. Look at the list again first.")
            if c["id"] not in groups:
                a = arr.Arr(c, timeout=60)
                try:
                    groups[c["id"]] = {"name": c["name"], "arr": a, "conn": c, "titles": a.choices()["titles"], "below": a.below(),
                                       "coming": a.coming(), "inside": {}, "taken": set(), "rows": []}
                except (KeyError, TypeError, AttributeError) as e:
                    raise arr.ArrError(f"Unexpected answer from {c['name']} ({e.__class__.__name__}: {e})") from e
            g = groups[c["id"]]
            try:
                r = self._plan_again(g, i, v, t, x)
            except (KeyError, TypeError, AttributeError) as e:
                raise arr.ArrError(f"Unexpected answer from {c['name']} ({e.__class__.__name__}: {e})") from e
            r["plan"] = _digest(r["action"], r["app_id"], r["file_id"], r["episodes"], r["quality"])
            g["rows"].append(r)
        return list(groups.values())

    def _plan_again(self, g: dict, i: str, v, t: dict | None, x: dict | None) -> dict:
        """One video. ``action`` is "replace" if the app tracks it, or "take in" if it has to do that first."""
        a, name, maps = g["arr"], g["name"], g["conn"]["mappings"]
        movie = a.type == "radarr"
        row = {"id": i, "title": t["title"] if t else x["title"], "path": v.path, "remote": arr.to_remote(v.path, maps), "size": v.size,
               "mtime": v.mtime_ns, "action": "replace" if t else "take in", "problem": None, "note": None, "app_id": None, "file_id": None,
               "episodes": [], "quality": None, "was": None}

        def no(why: str) -> dict:
            return {**row, "problem": why}

        def same(p: str) -> bool:
            return arr._fold(arr.to_local(p, maps)) == arr._fold(v.path)
        m = g["titles"].get(t["ids"].get("tmdb" if movie else "tvdb") if t else x["id"].rsplit(":", 1)[-1])
        if m is None:
            return no(f"{name} doesn't have it any more. Check the library first")
        n = row["app_id"] = m["id"]
        if n not in g["inside"]:
            mf = m.get("movieFile") or {}
            g["inside"][n] = ([mf] if mf.get("id") else [], []) if movie else (
                a.get("episodefile", seriesId=n), a.get("episode", seriesId=n))
        files, episodes = g["inside"][n]
        paths_of = {f["id"]: f.get("path") or f"{m['path'].rstrip('/')}/{f.get('relativePath')}" for f in files}
        mine = next((f for f in files if same(paths_of[f["id"]])), None)
        if mine:
            eps = [e for e in episodes if e.get("episodeFileId") == mine["id"]]
            row.update(action="replace", file_id=mine["id"], remote=paths_of[mine["id"]], was=mine["quality"]["quality"]["name"])
            if not movie and not eps:
                return no(f"{name} doesn't say which episode it is")
        elif t:
            return no(f"{name} doesn't track it any more. Check the library first")
        else:
            home = arr.to_local(m["path"].rstrip("/"), maps)
            if not paths.is_within(v.path, home):
                return no(f"{name} uses the folder {m['path']} for this title. " + (
                    f"Set the right folder in {name} first" if x["silent"] == len(x["files"]) else
                    f"Fix it on the Untracked page first, or set the folder in {name} yourself"))
            wrong = arr.differs(m, x["names"], x["years"], name)
            if wrong:
                return no(wrong)
            f = next(f for f in x["files"] if f["path"] == v.path)
            want = _episodes(f)
            eps = [e for e in episodes if (e["seasonNumber"], e["episodeNumber"]) in want or e.get("airDate") in want]
            if not movie and (not eps or len(eps) < len(want)):
                return no(f"{name} doesn't know {_names_of([f]) or 'which episode this is'}" + (" of this show" if want else ""))
            if len(eps) > len(want) and not movie:
                return no(f"{name} has {len(eps)} episodes for that day, so it isn't clear which one this is")
            there = set(map(arr._fold, self._videos_in(home)))
            for p in [paths_of[f["id"]] for f in files if movie or f["id"] in {e.get("episodeFileId") for e in eps}]:
                if arr._fold(arr.to_local(p, maps)) in there:       # it can remember a file that is gone
                    return no(f"{name} already has another file for it, {p}, so it doesn't need this one")
        row["episodes"] = sorted(e["id"] for e in eps) if not movie else []
        what = set(row["episodes"]) or {n}
        profile, row["quality"], upgrades = g["below"].get(m.get("qualityProfileId"), ("?", None, False))
        if _in_any(v.path, self.view.protected):
            return no("It is in a protected folder, and a new copy would replace it")
        if what & g["coming"]:
            return no(f"{name} is downloading a new copy already")
        if what & g["taken"]:
            return no("Another silent file for the same title is in this list")
        good = self._with_sound(v, x)
        if good:
            return no(f"You already have a copy with sound: {good.path}. Let {name} track that one instead, with Manual Import there")
        if not upgrades:
            return no(f"Its quality profile in {name}, {profile}, doesn't allow upgrades, so the silent file would never be replaced. "
                      "Allow them there first")
        if row["quality"] is None:
            return no(f"Its quality profile in {name}, {profile}, accepts even the lowest quality, so the silent file wouldn't be replaced. "
                      "Untick that quality there first")
        g["taken"] |= what
        row["monitored"] = bool(m.get("monitored")) and all(e.get("monitored") for e in eps if not movie)
        notes = []
        if len(row["episodes"]) > 1:
            notes.append(f"This file holds {len(row['episodes'])} episodes, and {name} only replaces it with a release that has all of them. "
                         "To get them one by one, delete this file there first")
        if not row["monitored"]:
            notes.append(f"{name} doesn't monitor it, so it looks only this once")
        row["note"] = ". ".join(notes) or None
        return row

    def _still_silent(self, r: dict, cancel) -> str | None:
        """The new copy gets the same name. Never call that one bad, or ask for it again."""
        def look(w) -> bool:
            fd = os.open(paths.to_long(r["path"]), os.O_RDONLY)     # asks the server; a plain stat can be a minute old
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
            return (st.st_size, st.st_mtime_ns) == (r["size"], r["mtime"])
        try:
            return None if run_io(look, stall_timeout=self.settings().io_timeout_s, cancel=cancel) else \
                "The file has changed since the last check. Check the library first"
        except OSError as e:
            return f"The file can't be read: {describe_error(e)}"

    @staticmethod
    def _until_done(job: Job, a: arr.Arr, command: int, seconds: float) -> str | None:
        """"completed", "failed", or None if it takes too long or the user stops waiting."""
        until = time.monotonic() + seconds
        while (outcome := a.outcome(command)) is None:
            if time.monotonic() > until or job.cancel.wait(arr.PAUSE):
                return None
        return outcome

    def _again(self, job: Job, g: dict, r: dict) -> tuple[str | None, str, bool]:
        """Ask for a new copy of one video. Returns the release that is being downloaded, what to tell, and has it been searched?"""
        a, name = g["arr"], g["name"]
        why = self._still_silent(r, job.cancel)
        if why:
            raise arr.ArrRefused(why)
        if (set(r["episodes"]) or {r["app_id"]}) & a.coming():      # an earlier one in this list can have brought it along
            raise arr.ArrRefused(f"{name} is downloading a new copy already")
        before = a.grabbed(r["app_id"], r["episodes"])
        if r["action"] == "take in":
            done = self._until_done(job, a, a.take_in(r["remote"], r["app_id"], r["episodes"], r["quality"]), 120)
            if arr._fold(r["remote"]) not in map(arr._fold, a.file_paths(r["app_id"])):
                raise arr.ArrRefused(f"{name} " + ("didn't take in the silent file" if done else "is still busy taking in the silent file") +
                                     ", and that would block a new one. Nothing was searched for")
        else:
            a.worsen(r["file_id"], r["remote"], r["quality"])
        log.info("Asked %s for a new copy of %s. Its quality there was %s and is now %s", name, r["path"], r["was"] or "not known",
                 r["quality"]["name"])
        later = f"{name} keeps looking for one" if r["monitored"] else f"{name} doesn't monitor it, so try again later"
        if job.cancel.is_set():
            return None, f"Stopped before the search. {later}.", False
        done = self._until_done(job, a, a.search(r["app_id"], r["episodes"]), 240)
        new = [x for i, x in sorted(a.grabbed(r["app_id"], r["episodes"]).items()) if i not in before]
        if new:
            return new[-1], f"{name} is downloading {new[-1]}. The silent file stays until that arrives.", True
        if done == "completed":
            return None, f"Nothing was found that {name} accepts. {later}.", True
        return None, f"The search in {name} failed. Its log says why. Try again later." if done else \
            f"{name} is still searching. See Activity there.", False

    def get_again(self, job: Job, plans: dict[str, str]) -> str:
        """Ask for new copies, as ``plan_again`` found. ``plans``: video -> the plan the user saw."""
        try:
            groups = self.plan_again(list(plans))
        except arr.ArrError as e:
            raise JobFailed(str(e))
        todo = [(g, r) for g in groups for r in g["rows"]]
        down: set[str] = set()
        found = 0
        for n, (g, r) in enumerate(todo):
            if job.cancel.is_set():
                break
            job.on_item(n, len(todo), r["path"], f"Searching with {g['name']}")
            release, why = None, r["problem"]
            if not why and r["plan"] != plans[r["id"]]:
                why = "What it needs has changed since you looked at it. Look at it again first"
            if not why and g["conn"]["id"] in down:
                why = f"{g['name']} stopped answering before this one"
            if why:
                text = f"Not done. {why}."
            else:
                try:
                    release, text, searched = self._again(job, g, r)
                    if searched:
                        asked = self.index.meta("again", {})
                        asked[paths.key(r["path"])] = {"when": time.time(), "found": release}
                        self.index.set_meta("again", asked)
                except Cancelled:
                    break
                except arr.ArrRefused as e:
                    text = f"Not done. {e}."
                except (arr.ArrError, KeyError, TypeError, AttributeError) as e:
                    down.add(g["conn"]["id"])
                    text = f"{e if isinstance(e, arr.ArrError) else 'Unexpected answer from ' + g['name']}. Look in {g['name']} how far it got."
            found += release is not None
            job.results.append({"path": r["path"], "ok": release is not None, "message": text})
        return f"{found} of {len(todo)} new {'copy is' if found == 1 else 'copies are'} being downloaded" + (
            ", then stopped" if job.cancel.is_set() else "")

    def _protected(self) -> list[str]:
        """The protected folders, with the real path of the scanned folder they are in."""
        out = []
        for p in self.protected:
            base = next((f for f in self.scan if paths.is_same_or_within(p, f)), p)
            out += [self._roots.get(base, base) + p[len(base):], self._kept.get(p, p)]
        return list(dict.fromkeys(out))

    # --- results --------------------------------------------------------------------------------------------
    def _analyse(self, job: Job) -> int:
        """Find the duplicates in the index. Returns how many files had to be read."""
        dirs, tracked, s = self._settled(), self._tracked(), self.settings()
        titles = [t for c in self.cfg.data["connections"] if c["enabled"]
                  for t in self._remote.get(c["id"], {}).get("titles", [])]
        protected = self._protected()
        h = xxhash.xxh3_64()
        for k in sorted(dirs):
            h.update(k.encode("utf-8", "surrogateescape"))
            for f in sorted((f.name, f.size, f.mtime_ns) for f in dirs[k].files):
                h.update(repr(f).encode("utf-8", "surrogateescape"))
        h.update(json.dumps([s.to_dict(), tracked, sorted(protected), titles], sort_keys=True).encode())
        if self.view and h.hexdigest() == self._seen:
            return 0

        names = arr.Titles(titles)

        def add_ids(videos) -> None:
            for v in videos:
                t = tracked.get(paths.key(v.path))
                main = {"movie": "tmdb", "episode": "tvdb"}.get(t["kind"]) if t else None
                if main and t["ids"].get(main):
                    v.known_as = f"{t['kind']}:{main}:{t['ids'][main]}"
                elif not t:
                    v.known_as = names.find(v.parsed, v.ids)
                if t and v.parsed and v.parsed.kind == t["kind"]:
                    for kind, value in t["ids"].items():
                        v.ids.setdefault(kind, value)
                    if t["numbers"] and not v.parsed.date:      # what Sonarr knows goes before what the name looks like
                        season, episodes, title = t["numbers"]
                        v.parsed = dataclasses.replace(v.parsed, season=season, episodes=tuple(episodes),
                                                       episode_title=title or v.parsed.episode_title)
        sc = Scanner(s, self.cache, cancel=job.cancel, progress=job.on_scan)
        sc.enrich = add_ids
        result = sc.analyse(sorted({d.root for d in dirs.values()}), dirs)
        if result.cancelled:
            raise Cancelled()
        apply_rules(result, tracked, protected, s.bitrate_tolerance_pct / 100)
        self._seen = None           # if this is stopped below, the view isn't that of the last state any more
        self.view = View(result, tracked, protected)
        read = result.stats.get("media_read", 0) + self._listen(sc, result, tracked)
        problems = [{"path": i.path, "problem": i.problem, "kind": i.kind} for i in result.issues]
        known = {(i["path"], i["problem"]) for i in self.issues}
        self.issues = self.issues + [i for i in problems if (i["path"], i["problem"]) not in known]
        # Something could not be read: look again next time, even if nothing changes until then.
        self._seen = None if any(i.kind == "error" for i in result.issues) else h.hexdigest()
        return read

    def _listen(self, sc: Scanner, result: ScanResult, tracked: Tracked) -> int:
        """Find out which videos have no sound. After the results are shown: the first time takes a while."""
        todo = sorted((v for v in result.videos if v.media is None), key=lambda v: paths.key(v.path) in tracked)
        n = sc.read_media(todo) if todo else 0
        asked = self.index.meta("again", {})
        left = {paths.key(v.path) for v in filter(_silent, result.videos)}
        if asked.keys() - left:                     # replaced by a new copy, or gone
            self.index.set_meta("again", {k: x for k, x in asked.items() if k in left})
        self.view.stamp = str(time.time_ns())       # so that open pages show it
        return n

    # --- decisions -----------------------------------------------------------------------------------------------
    def plan_copies(self, wanted: list[dict], allow_all: bool = False, allow_tracked: bool = False) -> Plan:
        """``wanted``: [{"copy": id, "scope": "file" | "folder"}]. KeyError if the results have changed since."""
        view = self.view
        if view is None:
            raise KeyError("no results")
        picks = [Selection(*view.copies[w["copy"]], w.get("scope", "file")) for w in wanted]
        plan = build_plan(picks, view.result.folders, allow_all)
        self._guard(plan, view, allow_tracked)
        return plan

    def plan_folders(self, wanted: list[dict], allow_unique: bool = False, allow_tracked: bool = False) -> Plan:
        """``wanted``: [{"pair": id, "side": "folder" | "other"}]"""
        view = self.view
        if view is None:
            raise KeyError("no results")
        chosen = []
        for w in wanted:
            p = view.pairs[w["pair"]]
            if p.other is None:
                raise KeyError("not a pair of folders")
            a, b = (p.other, p.folder) if w.get("side") == "other" else (p.folder, p.other)
            chosen.append((a, f"{paths.name(a)} (duplicate of {b})"))
        plan = build_folder_plan(chosen, view.result.groups, view.result.folders, allow_unique)
        self._guard(plan, view, allow_tracked)
        return plan

    def _guard(self, plan: Plan, view: View, allow_tracked: bool) -> None:
        unsure = [t for k, t in self.problems.items() if k.startswith("conn:")]
        if unsure and not allow_tracked:
            plan.notes += [f"{t} If that is still so when the move starts, nothing is moved." for t in unsure]
        for item in plan.items:
            e = item.entries[0]
            if _in_any(e.src, view.protected) or (e.kind == "folder" and any(
                    paths.is_within(r, e.src) for r in view.protected)):
                plan.problems.append(f"{e.src} is in a protected folder (PROTECTED_FOLDERS in the compose file).")
            elif item.keepers and all(_in_any(p, view.protected) for p, _, _ in item.keepers):
                plan.notes.append(f"The only copies left of {item.video} are in a protected folder. If that is a "
                                  "downloads folder, they may not stay.")
            hits = self._tracked_in(e, view.tracked)
            if hits and not allow_tracked:
                plan.problems.append(
                    f"{hits[0]['app']} tracks {e.src if e.kind != 'folder' else f'{len(hits)} file(s) in {e.src}'}. It "
                    "would report that as missing, and may download it again. To do it anyway, tick \"Allow removing "
                    "files that Radarr or Sonarr track\".")

    @staticmethod
    def _tracked_in(e: PlanEntry, tracked: Tracked) -> list[dict]:
        if e.kind == "folder":
            return tracked.under(e.src)
        t = tracked.get(paths.key(e.src))
        return [t] if t else []

    def destinations(self, plan: Plan) -> list[str]:
        return QuarantineManager(self.settings(), self.log).destinations([i.entries[0].src for i in plan.items])

    # --- moving files (job thread) ------------------------------------------------------------------------------------
    def quarantine(self, job: Job, plan: Plan, allow_tracked: bool = False) -> str:
        if any(c["enabled"] for c in self.cfg.data["connections"]) and not allow_tracked:
            # What they track may have changed since the last check.
            silent = self._lookup(job)
            tracked = self._tracked()
            silent += [c["name"] for c in self.cfg.data["connections"] if f"conn:{c['id']}:paths" in self.problems]
            if silent:
                raise JobFailed(f"It isn't known which files {' and '.join(dict.fromkeys(silent))} tracks right now, so "
                                "nothing was moved. See the message at the top of the page")
            for item in list(plan.items):
                hits = self._tracked_in(item.entries[0], tracked)
                if hits:
                    plan.items.remove(item)
                    job.results.append(_line(ActionResult(item.entries[0].src, False, f"{hits[0]['app']} tracks this "
                                                          "file now. Nothing was moved", item.total_size)))
        kinds = {e.src: e.kind for i in plan.items for e in i.entries}
        res = QuarantineManager(self.settings(), self.log).quarantine(plan, job.on_item, job.cancel)
        job.results += [_line(r) for r in res]
        self._recheck_moves()
        moved = [r for r in res if r.ok]
        try:
            if moved:
                self._forget({r.path for r in moved if kinds[r.path] != "folder"},
                             {r.path for r in moved if kinds[r.path] == "folder"})
                self.index.save(self.dirs)
            else:
                self._seen = None
            if job.cancel.is_set():
                raise Cancelled()
            self._analyse(job)
        except Exception as e:  # noqa: BLE001 - what was moved was moved, so that is what has to be reported
            if not isinstance(e, Cancelled):
                log.exception("The results could not be refreshed after a move")
            self._seen, self.next_check = None, 0.0
        return _summary(job.results, "moved to quarantine")

    def _forget(self, files: set[str], folders: set[str]) -> None:
        """Take moved files out of the index right away, instead of waiting for the next check."""
        gone = {paths.key(f) for f in folders}
        dirs = {}
        for k, d in self.dirs.items():
            if any(k == g or k.startswith(g + paths.SEP) for g in gone):
                continue
            left = [f for f in d.files if f.path not in files]
            subs = [s for s in d.subdirs if paths.key(s) not in gone]
            dirs[k] = d if len(left) == len(d.files) and len(subs) == len(d.subdirs) \
                else DirListing(d.path, d.root, left, subs)
        self.dirs = dirs

    def items(self) -> dict[str, list[QuarantineEntry]]:
        """Everything in quarantine: a video with its subtitles etc. is one item."""
        out: dict[str, list[QuarantineEntry]] = defaultdict(list)
        for e in self.log.active():
            out[e.item or e.record_id].append(e)
        for es in out.values():
            es.sort(key=lambda e: e.kind == "extra")
        return dict(out)

    def items_json(self) -> list[dict]:
        items = self.items()

        def look(w) -> dict[str, str]:
            out = {}
            for i, es in items.items():
                e = es[0]
                out[i] = "ok" if paths.exists(e.qpath) else "unmounted" if is_unmounted(e) else "missing"
                w.tick()
            return out
        try:
            state = run_io(look, stall_timeout=8)
        except OSError:
            state = {}
        return [{"id": i, "original": es[0].original, "qpath": es[0].qpath, "kind": es[0].kind, "group": es[0].group,
                 "size": sum(e.size for e in es), "extras": len(es) - 1, "ts": es[0].ts,
                 "state": state.get(i, "unknown")} for i, es in items.items()]

    def _picked(self, ids: list[str]) -> list[QuarantineEntry]:
        items = self.items()
        return [e for i in ids for e in items.get(i, [])]

    def restore(self, job: Job, ids: list[str]) -> str:
        res = QuarantineManager(self.settings(), self.log).restore(self._picked(ids), job.on_item, job.cancel)
        job.results += [_line(r) for r in res]
        self._recheck_moves()
        self._restored += [r.path for r in res if r.ok]
        self.next_check = 0.0           # so that they show up again
        return _summary(job.results, "restored")

    def delete(self, job: Job, ids: list[str]) -> str:
        res = QuarantineManager(self.settings(), self.log).delete_permanently(self._picked(ids), job.on_item,
                                                                              job.cancel)
        job.results += [_line(r) for r in res]
        self._recheck_moves()
        return _summary(job.results, "permanently deleted")

    def forget_missing(self, job: Job, ids: list[str]) -> str:
        gone = run_io(lambda w: [e for e in self._picked(ids) if not is_unmounted(e) and not paths.exists(e.qpath)],
                      stall_timeout=30, cancel=job.cancel)
        QuarantineManager(self.settings(), self.log).forget_missing(gone)
        return f"{len(gone)} missing file(s) taken off the list"

    def history(self, limit: int = 300) -> list[dict]:
        keep = ("ts", "action", "result", "src", "dest", "size", "kind", "group", "error", "note", "original")
        out = [{k: r.get(k) for k in keep} for r in self.log.records() if r.get("result") != "started"]
        return out[::-1][:limit]


def _line(r: ActionResult) -> dict:
    return {"path": r.path, "ok": r.ok, "message": r.message, "size": r.size}


def _summary(results: list[dict], done: str) -> str:
    ok = [r for r in results if r["ok"]]
    bad = len(results) - len(ok)
    text = f"{len(ok)} {'file or folder' if len(ok) == 1 else 'files and folders'} {done}, {sum(r['size'] for r in ok) / 1e9:.1f} GB"
    return text + (f"; {bad} not, see the details" if bad else "")

