"""Scan pipeline: list -> parse names -> .nfo IDs -> same-size hashes ->
candidate groups -> media info (group members only) -> final groups.

Only files that end up in a candidate group have their media info read, and
only files that share an exact size with another file are hashed, so very
little is read over the network.
"""
from __future__ import annotations

import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Callable

from . import grouping, hashing, media, parsing, paths
from .cache import Cache
from .config import Settings
from .ioutil import Cancelled, ShareHealth, describe_error, run_io, run_io_retry
from .models import ExtraFile, MediaFacts, ParsedName, ScanIssue, VideoFile
from .walker import DirListing, WalkResult, walk

SHORT_EPISODE = 5 * 1024 * 1024     # numbered episodes are compared from this size, also below the size limit

PHASES = ["Listing folders", "Reading file names", "Reading .nfo files", "Checking same-size files",
          "Reading media info", "Grouping"]


@dataclass
class ScanProgress:
    phase: str
    phase_index: int
    phase_count: int
    done: int
    total: int          # 0 = unknown
    current: str
    files_found: int
    eta_s: float | None = None


@dataclass
class FolderIndex:
    """What is inside each folder, for the "whole folder" delete scope."""
    roots: list[str] = field(default_factory=list)
    videos_under: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    size_under: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    files_under: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    video_paths: dict[str, str] = field(default_factory=dict)   # path key -> display path
    video_titles: dict[str, str] = field(default_factory=dict)  # path key -> normalised title / show
    # Videos under the size limit that aren't samples or trailers, e.g. short episodes. They are not
    # compared, so a folder holding one must not be removed as a duplicate.
    small_under: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    known_videos: dict[str, tuple[int, int]] = field(default_factory=dict)  # path key -> (size, mtime_ns), all

    def ancestors(self, file_path: str, root: str):
        p = paths.parent(file_path)
        rk = paths.key(root)
        while True:
            yield p
            if paths.key(p) == rk or len(p) <= len(root):
                return
            nxt = paths.parent(p)
            if nxt == p:
                return
            p = nxt

    def root_of(self, p: str) -> str | None:
        best = None
        for r in self.roots:
            if paths.is_same_or_within(p, r) and (best is None or len(r) > len(best)):
                best = r
        return best

    def forget_file(self, path: str, size: int) -> None:
        """Update the index after a file was moved away (quarantined)."""
        root = self.root_of(path)
        if root is None:
            return
        k = paths.key(path)
        for a in self.ancestors(path, root):
            ak = paths.key(a)
            self.size_under[ak] = max(0, self.size_under.get(ak, 0) - size)
            self.files_under[ak] = max(0, self.files_under.get(ak, 0) - 1)
            if ak in self.videos_under:
                self.videos_under[ak].discard(k)

    def forget_folder(self, folder: str) -> None:
        """Update the index after a whole folder was moved away."""
        root = self.root_of(folder)
        fk = paths.key(folder)
        size = self.size_under.get(fk, 0)
        files = self.files_under.get(fk, 0)
        vids = set(self.videos_under.get(fk, set()))
        if root is not None and fk != paths.key(root):
            for a in self.ancestors(folder, root):
                ak = paths.key(a)
                self.size_under[ak] = max(0, self.size_under.get(ak, 0) - size)
                self.files_under[ak] = max(0, self.files_under.get(ak, 0) - files)
                if ak in self.videos_under:
                    self.videos_under[ak] -= vids
        for d in (self.videos_under, self.size_under, self.files_under, self.small_under):
            for k in [k for k in d if k == fk or k.startswith(fk + paths.SEP)]:
                del d[k]


@dataclass
class ScanResult:
    roots: list[str]
    groups: list[grouping.DupGroup] = field(default_factory=list)
    videos: list[VideoFile] = field(default_factory=list)
    ignored: list[tuple[str, int, str]] = field(default_factory=list)
    issues: list[ScanIssue] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    cancelled: bool = False
    folders: FolderIndex = field(default_factory=FolderIndex)
    full_hash: bool = False
    folder_pairs: list = field(default_factory=list)   # list[folders.FolderPair]


class _Eta:
    def __init__(self) -> None:
        self.samples: deque = deque()

    def update(self, done: int, total: int) -> float | None:
        now = time.monotonic()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > 20:
            self.samples.popleft()
        t0, d0 = self.samples[0]
        if total <= 0 or done <= d0 or now - t0 < 0.5:
            return None
        rate = (done - d0) / (now - t0)
        return max(0.0, (total - done) / rate) if rate > 0 else None


class Scanner:
    def __init__(self, settings: Settings, cache: Cache, *, cancel: threading.Event | None = None,
                 progress: Callable[[ScanProgress], None] | None = None) -> None:
        self.s = settings
        self.cache = cache
        self.cancel = cancel or threading.Event()
        self._progress_cb = progress
        self._last_emit = 0.0
        self.issues: list[ScanIssue] = []
        self.health = ShareHealth(self.cancel)
        self.files_found = 0
        self.stats: Counter = Counter()
        # Server: called with all videos before grouping, to add IDs from other sources.
        self.enrich: Callable[[list[VideoFile]], None] | None = None

    # --- progress -------------------------------------------------------
    def _emit(self, phase: int, done: int, total: int, current: str, eta=None, force: bool = False) -> None:
        if not self._progress_cb:
            return
        now = time.monotonic()
        if not force and now - self._last_emit < 0.1:
            return
        self._last_emit = now
        self._progress_cb(ScanProgress(PHASES[phase], phase + 1, len(PHASES), done, total, current,
                                       self.files_found, eta))

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()

    def _issue(self, path: str, problem: str, kind: str = "error") -> None:
        self.issues.append(ScanIssue(path, problem, kind))

    # --- main -------------------------------------------------------------
    def run(self, roots: list[str]) -> ScanResult:
        """List the folders and find the duplicates."""
        return self._guarded(lambda result: self._run(roots, result))

    def analyse(self, roots: list[str], dirs: dict[str, DirListing]) -> ScanResult:
        """Find the duplicates in folders that were listed before (the server's index).

        ``dirs`` must hold the whole library: a new file can match any other file in it.
        """
        def fn(result: ScanResult) -> None:
            result.roots = result.folders.roots = list(roots)
            self._analyse(dirs, result)
        return self._guarded(fn)

    def read_media(self, videos: list[VideoFile]) -> int:
        """Media info for videos that aren't in any group. Returns how many had to be read."""
        try:
            self._run_media(videos)
        finally:
            self.cache.commit()
        return self.stats["media_read"]

    def _guarded(self, fn: Callable[[ScanResult], None]) -> ScanResult:
        t0 = time.monotonic()
        self.cache.hits = 0
        result = ScanResult(roots=[], full_hash=self.s.full_hash)
        try:
            fn(result)
        except Cancelled:
            result.cancelled = True
        finally:
            self.cache.commit()
        result.issues = self.issues
        for share, why in self.health.down_shares().items():
            result.issues.append(ScanIssue(share, f"Share disconnected: {why}. Remaining files on it were skipped.",
                                           "error"))
        self.stats["elapsed_s"] = round(time.monotonic() - t0, 1)
        result.stats = dict(self.stats)
        return result

    def prepare_roots(self, roots: list[str]) -> list[str]:
        """Normalise, drop duplicates/nested roots and unreachable ones."""
        normed = []
        for r in roots:
            if not r or not r.strip():
                continue
            try:
                normed.append(paths.normalize(r))
            except Exception as e:  # noqa: BLE001
                self._issue(r, f"Not a valid path: {e}")
        reachable = []
        for r in normed:
            self._check_cancel()
            try:
                ok = run_io(lambda w, p=r: paths.is_dir(p), stall_timeout=min(self.s.io_timeout_s, 15),
                            cancel=self.cancel)
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                ok = False
                self._issue(r, f"Folder not reachable: {describe_error(e)}")
                continue
            if not ok:
                self._issue(r, "Folder not found or share not reachable")
                continue
            reachable.append(r)
        out: list[str] = []
        for r in (paths.resolve_root(r) for r in reachable):
            dup = next((o for o in out if paths.covers(o, r)), None)
            if dup:
                self._issue(r, f"Skipped: already covered by {dup}", "warning")
                continue
            for inner in [o for o in out if paths.covers(r, o)]:
                self._issue(inner, f"Skipped: already covered by {r}", "warning")
                out.remove(inner)
            out.append(r)
        return out

    def _run(self, roots: list[str], result: ScanResult) -> None:
        self._emit(0, 0, 0, "Checking folders...", force=True)
        roots = self.prepare_roots(roots)
        result.roots = roots
        result.folders.roots = roots
        if not roots:
            return

        self._analyse(self.list_folders(roots).dirs, result)

    def list_folders(self, starts: list) -> WalkResult:
        """Step 1. ``starts``: folders, or (folder, scan root it belongs to)."""
        s = self.s

        def on_dir(listing: DirListing, ndirs: int, nfiles: int) -> None:
            self.files_found = nfiles
            self._emit(0, ndirs, 0, listing.path)

        skip = set(s.skip_folders) | {s.quarantine_folder_name}
        walked = walk(starts, workers=s.workers, timeout=s.listing_timeout_s, retries=s.retries,
                      skip_names=skip, cancel=self.cancel, on_dir=on_dir, health=self.health)
        if walked.cancelled:
            raise Cancelled()
        for p, err in walked.errors:
            self._issue(p, f"Could not list folder: {err}")
        return walked

    def _analyse(self, dirs: dict[str, DirListing], result: ScanResult) -> None:
        s = self.s
        override = paths.resolve_root(paths.normalize(s.quarantine_override)) if s.quarantine_override else None
        self.stats["folders"] = len(dirs)
        self.stats["files"] = sum(len(d.files) for d in dirs.values())

        # 2. Classify + parse names
        listings = [d for d in dirs.values()                    if not (override and paths.is_same_or_within(d.path, override))]
        self.video_exts = {e.lower() for e in s.video_extensions} or set(parsing.VIDEO_EXTS)
        video_entries = [(d, f) for d in listings for f in d.files if parsing.ext_of(f.name) in self.video_exts]
        min_bytes = s.min_video_mb * 1024 * 1024
        candidates: list[VideoFile] = []
        eta = _Eta()
        total = len(video_entries)
        self.stats["videos"] = total
        by_dir: dict[str, list[VideoFile]] = defaultdict(list)
        for d, f in video_entries:
            result.folders.known_videos[paths.key(f.path)] = (f.size, f.mtime_ns)
        for n, (d, f) in enumerate(video_entries):
            if n % 50 == 0:
                self._check_cancel()
                self._emit(1, n, total, f.path, eta.update(n, total))
            parsed = self._parse(f.path)
            why = parsing.extra_video_reason(f.path, d.root, parsed, s.ignore_keywords, s.extras_folders)
            numbered = parsed.kind == "episode" and bool(parsed.date or (parsed.season is not None and parsed.episodes))
            if f.size < min_bytes and (why or not numbered or f.size < SHORT_EPISODE):
                result.ignored.append((f.path, f.size, f"smaller than {s.min_video_mb} MB"))
                if not why:
                    for a in result.folders.ancestors(f.path, d.root):
                        result.folders.small_under[paths.key(a)].add(paths.key(f.path))
                continue
            if why:
                result.ignored.append((f.path, f.size, why))
                continue
            v = VideoFile(path=f.path, size=f.size, mtime_ns=f.mtime_ns, root=d.root, parsed=parsed,
                          ids=dict(parsed.ids), listed_id=(f.dev, f.ino) if f.ino else None)
            candidates.append(v)
            by_dir[paths.key(d.path)].append(v)
        self.stats["candidates"] = len(candidates)
        self.stats["ignored"] = len(result.ignored)
        self._emit(1, total, total, "", force=True)

        # Folder index (for "whole folder" scope) and extras
        folders = result.folders
        for d in listings:
            for f in d.files:
                for a in folders.ancestors(f.path, d.root):
                    k = paths.key(a)
                    folders.size_under[k] += f.size
                    folders.files_under[k] += 1
        for v in candidates:
            folders.video_paths[paths.key(v.path)] = v.path
            folders.video_titles[paths.key(v.path)] = v.parsed.norm_title or ""
            for a in folders.ancestors(v.path, v.root):
                folders.videos_under[paths.key(a)].add(paths.key(v.path))
        nfo_jobs: list[tuple[VideoFile, str, int, int, str]] = []
        dir_by_key = {paths.key(d.path): d for d in listings}
        for dk, vids in by_dir.items():
            self._attach_extras(dir_by_key[dk], vids, dir_by_key, nfo_jobs, folders)

        # 3. NFO files
        self._run_nfo(nfo_jobs)
        if self.enrich:
            self.enrich(candidates)

        # 4. Same-size files: identity + partial hash (+ full hash)
        self._run_hashes(candidates)

        # 5. Candidate groups -> media info for members only
        comps = grouping.find_components(candidates, s.full_hash)
        members = sorted({i for idx, _ in comps for i in idx})
        self._run_media([candidates[i] for i in members])

        # Files with a video extension but no video track (audio-only, broken or fake releases)
        # are not videos: take them out instead of showing groups that can never be judged.
        not_video = [v for v in candidates if v.media and v.media.error == "No video track found"]
        if not_video:
            drop = {id(v) for v in not_video}
            candidates = [v for v in candidates if id(v) not in drop]
            for v in not_video:
                result.ignored.append((v.path, v.size, "no video track (not a playable video)"))
                k = paths.key(v.path)
                folders.video_paths.pop(k, None)
                for a in folders.ancestors(v.path, v.root):
                    folders.videos_under.get(paths.key(a), set()).discard(k)
            self.stats["candidates"] = len(candidates)
            self.stats["ignored"] = len(result.ignored)

        # 6. Final grouping
        self._emit(5, 0, 1, "Grouping...", force=True)
        self._check_cancel()
        result.groups = grouping.build_groups(
            candidates, full_hash=s.full_hash, runtime_tolerance_min=s.runtime_tolerance_min,
            bitrate_tolerance_pct=s.bitrate_tolerance_pct)
        result.videos = candidates
        from .folders import find_folder_pairs
        result.folder_pairs = find_folder_pairs(result.groups, result.folders, full_hash=s.full_hash,
                                                bitrate_tolerance_pct=s.bitrate_tolerance_pct)
        self.stats["groups"] = len(result.groups)
        self.stats["folder_pairs"] = sum(1 for p in result.folder_pairs if p.other)
        self.stats["cache_hits"] = self.cache.hits
        self._emit(5, 1, 1, "Done", force=True)

    # --- steps ------------------------------------------------------------
    def _parse(self, path: str) -> ParsedName:
        cached = self.cache.get_name(path, parsing.PARSER_VERSION)
        if cached is not None:
            self.stats["names_cached"] += 1
            return ParsedName.from_json(cached)
        pn = parsing.parse_video_path(path)
        self.stats["names_parsed"] += 1
        self.cache.put_name(path, parsing.PARSER_VERSION, pn.to_json())
        return pn

    def _attach_extras(self, d: DirListing, vids: list[VideoFile], dir_by_key: dict, nfo_jobs: list,
                       folders: FolderIndex) -> None:
        exts = getattr(self, "video_exts", parsing.VIDEO_EXTS)
        others = [f for f in d.files if parsing.ext_of(f.name) not in exts]
        by_stem: dict[str, list[VideoFile]] = defaultdict(list)     # Heat.mp4 and Heat.mkv share their extras
        for v in vids:
            by_stem[parsing.stem_of(v.path).casefold()].append(v)
        stems = sorted(by_stem, key=len, reverse=True)
        # Per-video folders made by media servers, e.g. Jellyfin's "<video name>.trickplay\".
        for sub in d.subdirs:
            sname = paths.name(sub).casefold()
            for suffix in (".trickplay",):
                if sname.endswith(suffix) and sname[:-len(suffix)] in by_stem:
                    for v in by_stem[sname[:-len(suffix)]]:
                        v.extras.append(ExtraFile(sub, folders.size_under.get(paths.key(sub), 0), "folder"))
        unassigned = []
        for f in others:
            lname = f.name.casefold()
            owners: list[VideoFile] = []
            for stem in stems:
                if lname.startswith(stem) and (len(lname) == len(stem) or lname[len(stem)] in ".-_ [("):
                    owners = by_stem[stem]
                    break
            kind = parsing.classify_extra(f.name)
            for owner in owners:
                owner.extras.append(ExtraFile(f.path, f.size, kind))
                if kind == "nfo" and parsing.stem_of(f.name).casefold() == parsing.stem_of(owner.path).casefold():
                    owner.nfo_path = f.path
                    nfo_jobs.append((owner, f.path, f.size, f.mtime_ns, "own"))
            if not owners:
                unassigned.append((f, kind))
        if len(vids) == 1:
            v = vids[0]
            nfos = [f for f, k in unassigned if k == "nfo" and f.name.casefold() != "tvshow.nfo"]
            for f, kind in unassigned:
                if parsing.stem_of(f.name).casefold().split("-")[-1] in parsing.FOLDER_META_STEMS or \
                        parsing.stem_of(f.name).casefold() in parsing.FOLDER_META_STEMS:
                    v.folder_art.append(ExtraFile(f.path, f.size, kind))
            if v.nfo_path is None and nfos:
                pick = next((f for f in nfos if f.name.casefold() == "movie.nfo"), None)
                if pick is None and len(nfos) == 1:
                    pick = nfos[0]
                if pick is not None:
                    v.nfo_path = pick.path
                    if not any(e.path == pick.path for e in v.folder_art):
                        v.folder_art.append(ExtraFile(pick.path, pick.size, "nfo"))
                    nfo_jobs.append((v, pick.path, pick.size, pick.mtime_ns, "own"))
        # tvshow.nfo in this folder or up to two levels above (Show/Season 1/ep.mkv)
        if any(v.parsed and v.parsed.kind == "episode" for v in vids):
            p = d.path
            for _ in range(3):
                listing = dir_by_key.get(paths.key(p))
                if listing:
                    show = next((f for f in listing.files if f.name.casefold() == "tvshow.nfo"), None)
                    if show:
                        for v in vids:
                            if v.parsed and v.parsed.kind == "episode":
                                v.show_nfo_path = show.path
                                nfo_jobs.append((v, show.path, show.size, show.mtime_ns, "show"))
                        break
                if paths.key(p) == paths.key(d.root):
                    break
                p = paths.parent(p)

    def _pool_run(self, phase: int, jobs: list, fn: Callable, label: Callable) -> None:
        """Run IO jobs on the worker pool with progress, ETA and immediate cancel."""
        total = len(jobs)
        if not total:
            self._emit(phase, 0, 0, "", force=True)
            return
        eta = _Eta()
        pool = ThreadPoolExecutor(max_workers=max(1, self.s.workers), thread_name_prefix=f"io{phase}")
        pending: dict[Future, object] = {}
        it = iter(jobs)
        done = 0
        try:
            for job in it:
                pending[pool.submit(fn, job)] = job
                if len(pending) >= self.s.workers * 2:
                    break
            while pending:
                self._check_cancel()
                finished, _ = wait(list(pending), timeout=0.1, return_when=FIRST_COMPLETED)
                for fut in finished:
                    job = pending.pop(fut)
                    try:
                        fut.result()
                    except Cancelled:
                        raise
                    except Exception as e:  # noqa: BLE001 - per-file failure, reported
                        self._issue(label(job), f"Unexpected error: {describe_error(e)}")
                    done += 1
                    nxt = next(it, None)
                    if nxt is not None:
                        pending[pool.submit(fn, nxt)] = nxt
                    self._emit(phase, done, total, label(job), eta.update(done, total))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        self._emit(phase, total, total, "", force=True)

    def _io(self, path: str, fn: Callable, what: str):
        """Run one IO call with share health, timeout and one retry. None on failure (reported)."""
        try:
            self.health.check(path)
            out = run_io_retry(fn, stall_timeout=self.s.io_timeout_s, cancel=self.cancel, retries=self.s.retries)
            self.health.record_ok(path)
            return out
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            self.health.record_failure(path, e)
            self._issue(path, f"{what}: {describe_error(e)} (skipped)")
            return None

    def _run_nfo(self, jobs: list) -> None:
        by_path: dict[str, list] = defaultdict(list)
        meta: dict[str, tuple[int, int]] = {}
        for v, p, size, mtime, role in jobs:
            by_path[paths.key(p)].append((v, role))
            meta[paths.key(p)] = (p, size, mtime)
        results: dict[str, dict] = {}
        todo = []
        for k, (p, size, mtime) in meta.items():
            c = self.cache.get_nfo(p, size, mtime)
            if c is not None:
                results[k] = c
            if c is None or "added" not in c:       # read by an older version: still good if it can't be read now
                todo.append((k, p, size, mtime))

        def read(job):
            k, p, size, mtime = job

            def fn(w):
                with open(paths.to_long(p), "rb") as f:
                    data = f.read(512 * 1024)
                w.tick(len(data))
                return data
            data = self._io(p, fn, "Could not read .nfo")
            if data is None:
                return
            info = parsing.parse_nfo_text(parsing.decode_nfo(data))
            self.cache.put_nfo(p, size, mtime, info)
            results[k] = info

        self._pool_run(2, todo, read, lambda j: j[1])
        for k, users in by_path.items():
            info = results.get(k)
            if not info:
                continue
            for v, role in users:
                kind = v.parsed.kind if v.parsed else "unknown"
                if role == "show":
                    if info["root"] in (None, "tvshow"):
                        for t, val in info["ids"].items():
                            v.ids.setdefault(t, val)
                elif kind == "episode":
                    if info["root"] == "episodedetails":
                        v.ep_ids.update(info["ids"])
                        v.nfo_season = info.get("season")
                        v.nfo_episode = info.get("episode")
                        v.added = info.get("added")
                elif info["root"] in (None, "movie"):
                    v.added = info.get("added")
                    for t, val in info["ids"].items():
                        v.ids.setdefault(t, val)

    def _run_hashes(self, candidates: list[VideoFile]) -> None:
        s = self.s
        by_size: dict[int, list[VideoFile]] = defaultdict(list)
        for v in candidates:
            by_size[v.size].append(v)
        same = [v for vs in by_size.values() if len(vs) > 1 for v in vs]
        self.stats["same_size_files"] = len(same)
        chunk = s.partial_hash_chunk_mb * 1024 * 1024

        def work(v: VideoFile):
            cached = self.cache.get_file(v.path, v.size, v.mtime_ns)
            v.file_id = v.listed_id or self._io(v.path, lambda w: hashing.file_identity(v.path, w),
                                                "Could not read file info")
            if cached and cached["phash"] and cached["phash_chunk"] == chunk:
                v.phash = cached["phash"]
                v.fhash = cached["fhash"]
                self.cache.hits += 1
                return
            ph = self._io(v.path, lambda w: hashing.partial_hash(v.path, v.size, chunk, w), "Could not hash")
            if ph:
                v.phash = ph
                self.cache.put_phash(v.path, v.size, v.mtime_ns, ph, chunk)
                self.stats["bytes_hashed"] += min(v.size, 3 * chunk)

        self._pool_run(3, same, work, lambda v: v.path)
        if not s.full_hash:
            return
        by_ph: dict[str, list[VideoFile]] = defaultdict(list)
        for v in same:
            if v.phash:
                by_ph[v.phash].append(v)
        verify = [v for vs in by_ph.values() if len(vs) > 1 for v in vs if not v.fhash]

        def full(v: VideoFile):
            fh = self._io(v.path, lambda w: hashing.full_hash(v.path, w), "Could not compute full hash")
            if fh:
                v.fhash = fh
                self.cache.put_fhash(v.path, v.size, v.mtime_ns, fh)
                self.stats["bytes_hashed"] += v.size

        self._pool_run(3, verify, full, lambda v: v.path)

    def _run_media(self, vids: list[VideoFile]) -> None:
        todo = []
        for v in vids:
            cached = self.cache.get_file(v.path, v.size, v.mtime_ns)
            if cached and cached["media"] and cached["media"].get("ver", 0) >= media.MEDIA_VERSION:
                v.media = MediaFacts.from_json(cached["media"])
                self.cache.hits += 1
            else:
                todo.append(v)
        self.stats["media_read"] = len(todo)

        def work(v: VideoFile):
            facts = self._io(v.path, lambda w: media.probe(v.path, v.size, w, self.s.mediainfo_probe_mb),
                             "Could not read media info")
            if facts is None:
                v.media = MediaFacts(error="Could not read the file")
                return
            v.media = facts
            if facts.error:
                self._issue(v.path, f"Media info: {facts.error}", "warning")
            self.cache.put_media(v.path, v.size, v.mtime_ns, facts.to_json())

        self._pool_run(4, todo, work, lambda v: v.path)
