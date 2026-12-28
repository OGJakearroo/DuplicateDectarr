r"""Duplicate folders: whole folders that hold the same episodes (or movies) as another folder.

Typical cases this finds:
- a show downloaded twice into the same series folder:
  `Show\Season 1\` next to `Show\Show.S01.720p.WEB-DL-GRP\`, or `Season 2\` next to `Season 2 (1)\`
- the same show in two places: `TV\Show\` and `TV\Show (2008)\`
- a partial re-download: `Show\Redownload\` holding a few episodes that `Show\Season 4\` already has
- doubled episodes inside one folder (two copies side by side)

It is built on the duplicate groups: two folders are compared episode by episode, using the
best copy of each episode on each side.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from . import paths, ranking
from .grouping import NO_SUGGEST_FLAGS, DupGroup, exact_key
from .models import VideoFile
from .scanner import FolderIndex

REL_SAME = "Same episodes"
REL_CONTAINED = "Contained"
REL_PARTIAL = "Partial overlap"
REL_DOUBLED = "Doubled inside"

V_HERE = "Better here"
V_THERE = "Better there"
V_SAME = "Same quality"
V_EXACT = "Exact copy"
V_CHECK = "Check"
V_LINK = "Hard link"
V_ONLY_HERE = "Only here"
V_ONLY_THERE = "Only there"

_COPY_NAME = re.compile(r"(\s*-\s*copy(\s*\(\d+\))?|\s*\(\d+\)|\bcopy of\b|\s+copy)\s*$", re.I)


@dataclass
class EpisodeRow:
    title: str
    here: VideoFile | None
    there: VideoFile | None
    verdict: str
    extra_here: int = 0       # more copies of the same episode inside this folder


@dataclass
class FolderPair:
    pid: int
    folder: str                  # the folder that would be removed (or side A when there is no suggestion)
    other: str | None            # the folder it duplicates; None for "doubled inside" rows
    relation: str
    shared: int = 0
    only_here: int = 0
    only_there: int = 0
    here_better: int = 0
    there_better: int = 0
    same: int = 0
    exact: int = 0
    needs_check: int = 0
    size: int = 0
    files: int = 0
    suggest: bool = False
    reason: str = ""
    rows: list[EpisodeRow] = field(default_factory=list)
    group_ids: list[int] = field(default_factory=list)

    def swapped(self, other_size: int, other_files: int) -> "FolderPair":
        flip = {V_HERE: V_THERE, V_THERE: V_HERE, V_ONLY_HERE: V_ONLY_THERE, V_ONLY_THERE: V_ONLY_HERE}
        rel = self.relation
        return FolderPair(
            pid=self.pid, folder=self.other or self.folder, other=self.folder, relation=rel,
            shared=self.shared, only_here=self.only_there, only_there=self.only_here,
            here_better=self.there_better, there_better=self.here_better, same=self.same, exact=self.exact,
            needs_check=self.needs_check, size=other_size, files=other_files, suggest=False,
            reason="Swapped by you: " + _remove_text(self.only_there, self.there_better, self.needs_check),
            rows=[EpisodeRow(r.title, r.there, r.here, flip.get(r.verdict, r.verdict)) for r in self.rows],
            group_ids=list(self.group_ids))


def _remove_text(only_here: int, here_better: int, needs_check: int) -> str:
    bits = []
    if only_here:
        bits.append(f"{only_here} episode(s) exist only in this folder")
    if here_better:
        bits.append(f"this folder has the better copy of {here_better}")
    if needs_check:
        bits.append(f"{needs_check} need checking")
    return "; ".join(bits) if bits else "every episode here is also in the other folder at equal or better quality"


def folder_score(folder: str, root: str) -> int:
    """Higher = tidier, library-style folder. Copy-like names ("Season 2 (1)", "- Copy") score low."""
    name = paths.name(folder).strip()
    score = 0
    if _COPY_NAME.search(name):
        score -= 3
    base = _COPY_NAME.sub("", name).strip()
    if ranking.LIBRARY_SEASON_DIR.match(name):
        score += 2
    elif ranking.LIBRARY_MOVIE_DIR.match(ranking.TAG_RE.sub("", name).strip()):
        score += 2
    if ranking.RELEASE_TOKENS.search(base):
        score -= 1
    if "." in base and " " not in base:
        score -= 1
    for comp in paths.rel_parts(folder, root):
        if comp.casefold().strip() in ranking.JUNK_DIRS:
            score -= 2
    return score


def _episode_title(g: DupGroup) -> str:
    return g.title


def find_folder_pairs(groups: list[DupGroup], folders: FolderIndex, *, full_hash: bool = False,
                      bitrate_tolerance_pct: float = 10.0, min_shared: int = 2) -> list[FolderPair]:
    tol = bitrate_tolerance_pct / 100.0
    roots = {paths.key(r) for r in folders.roots}
    by_gid = {g.gid: g for g in groups}
    # folder key -> gid -> copies of that group inside the folder (recursive)
    inside: dict[str, dict[int, list[VideoFile]]] = defaultdict(lambda: defaultdict(list))
    display: dict[str, str] = {}
    # direct parent folder -> gid -> copies directly in that folder
    direct: dict[str, dict[int, list[VideoFile]]] = defaultdict(lambda: defaultdict(list))
    for g in groups:
        for c in g.copies:
            v = c.video
            pk = paths.key(paths.parent(v.path))
            direct[pk][g.gid].append(v)
            display[pk] = paths.parent(v.path)
            for a in folders.ancestors(v.path, v.root):
                ak = paths.key(a)
                if ak in roots or ak == paths.key(paths.share_root(a)):
                    break
                inside[ak][g.gid].append(v)
                display[ak] = a

    def nested(a: str, b: str) -> bool:
        return a == b or a.startswith(b + paths.SEP) or b.startswith(a + paths.SEP)

    def canon(k: str) -> str:
        """Climb to the topmost folder holding exactly the same videos, so a single-season show
        is compared as "Show\\" rather than once as "Show\\" and once as "Show\\Season 1\\"."""
        vids = folders.videos_under.get(k, set())
        while True:
            parent_disp = paths.parent(display[k])
            pk = paths.key(parent_disp)
            if pk == k or pk in roots or pk not in inside or folders.videos_under.get(pk, set()) != vids:
                return k
            display.setdefault(pk, parent_disp)
            k = pk

    # Best partner for every folder: shares the most groups; ties -> the most specific folder.
    candidates: dict[frozenset, tuple[str, str]] = {}
    for xk, gmap in inside.items():
        if len(gmap) < min_shared:
            continue
        counts: dict[str, int] = defaultdict(int)
        for gid in gmap:
            seen: set[str] = set()
            for c in by_gid[gid].copies:
                v = c.video
                if paths.is_within(v.path, display[xk]):
                    continue
                for a in folders.ancestors(v.path, v.root):
                    ak = paths.key(a)
                    if ak in roots or ak == paths.key(paths.share_root(a)):
                        break
                    if ak not in seen and not nested(ak, xk):
                        seen.add(ak)
                        counts[ak] += 1
        if not counts:
            continue
        best = max(counts, key=lambda k: (counts[k], -len(folders.videos_under.get(k, ())), len(k), k))
        if counts[best] >= min_shared:
            a, b = canon(xk), canon(best)
            if not nested(a, b):
                candidates.setdefault(frozenset((a, b)), (a, b))

    def mixed(k: str) -> bool:
        """A folder holding several different titles (a downloads/dump folder, not a library folder)."""
        titles = {folders.video_titles.get(v) for v in folders.videos_under.get(k, set())}
        titles.discard(None)
        titles.discard("")
        return len(titles) > 1

    pairs: list[FolderPair] = []
    for xk, yk in candidates.values():
        pairs.append(_compare(display[xk], display[yk], inside[xk], inside[yk], folders, by_gid, full_hash, tol,
                              mixed(xk), mixed(yk)))
    pairs = _prune(pairs)

    # Doubled episodes inside one folder.
    for fk, gmap in direct.items():
        doubled = {gid: vs for gid, vs in gmap.items() if len(vs) > 1}
        if not doubled:
            continue
        rows = []
        for gid, vs in doubled.items():
            g = by_gid[gid]
            best = ranking.pick_keeper(vs, tol)
            for i, v in enumerate(vs):
                if i != best:
                    rows.append(EpisodeRow(g.title, vs[best], v, V_EXACT if _exact(vs[best], v, full_hash) else
                                           V_SAME if ranking.compare(vs[best], v, tol)[1] in ("path", "tie")
                                           else "Lower quality", len(vs) - 1))
        rows.sort(key=lambda r: r.title.casefold())
        pairs.append(FolderPair(
            pid=0, folder=display[fk], other=None, relation=REL_DOUBLED, shared=len(doubled),
            size=folders.size_under.get(fk, 0), files=folders.files_under.get(fk, 0),
            reason=f"{len(doubled)} episode(s)/movie(s) appear more than once in this folder. "
                   "Pick them on the Duplicates page.",
            rows=rows, group_ids=sorted(doubled)))

    order = {REL_SAME: 0, REL_CONTAINED: 1, REL_PARTIAL: 2, REL_DOUBLED: 3}
    pairs.sort(key=lambda p: (not p.suggest, order[p.relation], -p.size, paths.key(p.folder)))
    for n, p in enumerate(pairs, start=1):
        p.pid = n
    return pairs


def _exact(a: VideoFile, b: VideoFile, full_hash: bool) -> bool:
    ka, kb = exact_key(a, full_hash), exact_key(b, full_hash)
    return bool(ka) and ka == kb


def _compare(x: str, y: str, gx: dict, gy: dict, folders: FolderIndex, by_gid: dict, full_hash: bool,
             tol: float, mixed_x: bool = False, mixed_y: bool = False) -> FolderPair:
    xk, yk = paths.key(x), paths.key(y)
    grouped_x = {paths.key(v.path) for vs in gx.values() for v in vs}
    grouped_y = {paths.key(v.path) for vs in gy.values() for v in vs}
    # Videos with no duplicate anywhere, and short ones that were not compared.
    loose_x = len(folders.videos_under.get(xk, set()) - grouped_x) + len(folders.small_under.get(xk, ()))
    loose_y = len(folders.videos_under.get(yk, set()) - grouped_y) + len(folders.small_under.get(yk, ()))
    shared = sorted(set(gx) & set(gy))
    only_x = len(set(gx) - set(gy)) + loose_x
    only_y = len(set(gy) - set(gx)) + loose_y
    x_better = y_better = same = exact = check = links = 0
    tidy_x = tidy_y = 0
    rows: list[EpisodeRow] = []
    for gid in shared:
        g = by_gid[gid]
        bx = gx[gid][ranking.pick_keeper(gx[gid], tol)]
        by = gy[gid][ranking.pick_keeper(gy[gid], tol)]
        tidy_x += ranking.path_score(bx)
        tidy_y += ranking.path_score(by)
        if bx.file_id and bx.file_id == by.file_id:
            verdict = V_LINK
            links += 1
        elif g.flags & NO_SUGGEST_FLAGS:
            verdict = V_CHECK
            check += 1
        elif _exact(bx, by, full_hash):
            verdict = V_EXACT
            exact += 1
        else:
            sign, crit = ranking.compare(bx, by, tol)
            if crit in ("path", "tie"):
                verdict = V_SAME
                same += 1
            elif sign > 0:
                verdict = V_HERE
                x_better += 1
            else:
                verdict = V_THERE
                y_better += 1
        rows.append(EpisodeRow(g.title, bx, by, verdict, len(gx[gid]) - 1))
    for gid in sorted(set(gx) - set(gy)):
        g = by_gid[gid]
        rows.append(EpisodeRow(g.title, gx[gid][0], None, V_ONLY_HERE))
    for gid in sorted(set(gy) - set(gx)):
        g = by_gid[gid]
        rows.append(EpisodeRow(g.title, None, gy[gid][0], V_ONLY_THERE))
    rows.sort(key=lambda r: r.title.casefold())

    root_x = folders.root_of(x) or x
    root_y = folders.root_of(y) or y
    # Tidiness: the folder's own name, then how library-like the file names inside it are
    # (Sonarr/Radarr names beat scene release names in a downloads folder).
    sx = (folder_score(x, root_x), tidy_x)
    sy = (folder_score(y, root_y), tidy_y)

    def make(remove_x: bool, relation: str, suggest: bool, reason: str) -> FolderPair:
        p = FolderPair(pid=0, folder=x, other=y, relation=relation, shared=len(shared), only_here=only_x,
                       only_there=only_y, here_better=x_better, there_better=y_better, same=same, exact=exact,
                       needs_check=check, size=folders.size_under.get(xk, 0), files=folders.files_under.get(xk, 0),
                       suggest=suggest, reason=reason, rows=rows, group_ids=shared)
        if not remove_x:
            p = p.swapped(folders.size_under.get(yk, 0), folders.files_under.get(yk, 0))
            p.suggest, p.reason = suggest, reason
        return p

    n_same = f"{exact} byte-identical" if exact == len(shared) else \
        f"{same + exact} at the same quality" + (f" ({exact} byte-identical)" if exact else "")
    if links and links == len(shared):
        relation = REL_SAME if not only_x and not only_y else REL_CONTAINED if (not only_x or not only_y) \
            else REL_PARTIAL
        return make(only_x <= only_y, relation, False,
                    f"All {links} shared episodes are the same files (hard links, e.g. a downloads folder linked "
                    "into the library): removing either folder frees no space.")
    if mixed_x != mixed_y and (not only_x or not only_y):
        # One side is a downloads/dump folder with many titles; never suggest removing the tidy
        # library folder because of it.
        return make(mixed_x, REL_CONTAINED, False,
                    "This is a mixed downloads folder (several titles) that overlaps a library folder. Remove its "
                    "copies per episode on the Duplicates page rather than moving either whole folder.")
    if check:
        relation = REL_SAME if not only_x and not only_y else REL_CONTAINED if (not only_x or not only_y) \
            else REL_PARTIAL
        remove_x = only_x <= only_y
        return make(remove_x, relation, False,
                    f"{check} shared episode(s) need checking (different edition, runtime or episodes): "
                    "compare them on the Duplicates page.")
    if not only_x and not only_y:
        if x_better and y_better:
            return make(sx <= sy, REL_SAME, False,
                        f"Each folder has better copies of some episodes ({x_better} vs {y_better}): pick per "
                        "episode on the Duplicates page.")
        rest = f", the rest {n_same}" if same + exact else ""
        if x_better:
            return make(False, REL_SAME, True, f"Same episodes; the other folder has better copies of "
                                               f"{x_better}{rest}.")
        if y_better:
            return make(True, REL_SAME, True, f"Same episodes; the other folder has better copies of "
                                              f"{y_better}{rest}.")
        if sx != sy:
            return make(sx < sy, REL_SAME, True, f"Same episodes, same quality ({n_same}); the other folder "
                                                 "has the tidier, library-style name.")
        remove_x = (len(x), xk) > (len(y), yk)
        return make(remove_x, REL_SAME, True, f"Same episodes, same quality ({n_same}).")
    if not only_x or not only_y:
        # One folder is contained in the other. "inner" is the contained one.
        inner_is_x = not only_x
        inner_better = x_better if inner_is_x else y_better
        outer_better = y_better if inner_is_x else x_better
        s_in, s_out = (sx, sy) if inner_is_x else (sy, sx)
        if inner_better:
            return make(inner_is_x, REL_CONTAINED, False,
                        f"Every episode here is also in the other folder, but this folder has the better copy of "
                        f"{inner_better}: pick per episode on the Duplicates page.")
        if outer_better or s_out >= s_in:
            return make(inner_is_x, REL_CONTAINED, True,
                        "Every episode here is also in the other folder, at equal or better quality"
                        + (f" (better for {outer_better})." if outer_better else "."))
        return make(inner_is_x, REL_CONTAINED, False,
                    "Every episode here is also in the other folder at the same quality, but this is the tidier "
                    "folder: consider removing the copies in the other folder on the Duplicates page instead.")
    return make(only_x <= only_y, REL_PARTIAL, False,
                f"Each folder has episodes the other lacks ({only_x} vs {only_y}); {len(shared)} are in both. "
                "Remove single episodes on the Duplicates page.")


def _prune(pairs: list[FolderPair]) -> list[FolderPair]:
    """Drop a pair of subfolders when a pair of their parent folders already covers it,
    unless the subfolder pair offers a removal the parent pair does not."""
    def within(a: str, b: str) -> bool:
        return paths.is_same_or_within(a, b)

    out = []
    for p in pairs:
        redundant = False
        for q in pairs:
            if q is p:
                continue
            covers = ((within(p.folder, q.folder) and within(p.other, q.other))
                      or (within(p.folder, q.other) and within(p.other, q.folder)))
            if not covers:
                continue
            if paths.key(p.folder) == paths.key(q.folder) and paths.key(p.other) == paths.key(q.other):
                continue
            if p.suggest and not (q.suggest and within(p.folder, q.folder)):
                continue
            redundant = True
            break
        if not redundant:
            out.append(p)
    return out


def videos_index(groups: list[DupGroup]) -> dict[str, tuple[DupGroup, VideoFile]]:
    return {paths.key(c.video.path): (g, c.video) for g in groups for c in g.copies}
