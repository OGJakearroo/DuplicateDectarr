"""Turn parsed videos into duplicate groups.

Matching, in order of strength:
1. A shared IMDb/TMDb/TVDB ID (from a .nfo or an {imdb-tt...} tag) always links files.
2. Name match: same normalised title (+ part) for movies, same show + season +
   episode for TV. Inside each name bucket files are split when they disagree on
   year, country or ID, so remakes with a different year never match.
3. Byte-identical content (same partial hash, or full hash when enabled) always
   links files, even with garbled names.
Runtime is a sanity check afterwards: a mismatch flags the group.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from . import paths, ranking
from .normalize import title_tokens
from .models import VideoFile

FLAG_EDITION = "edition"
FLAG_MULTI_EP = "multi_episode"
FLAG_RUNTIME = "runtime"
FLAG_METADATA = "metadata"
FLAG_EXACT = "exact"
FLAG_HASH_ONLY = "hash_only"
FLAG_SAME_FILE = "same_file"
FLAG_SAME_FOLDER = "same_folder"   # two or more copies sit side by side in one folder
FLAG_NAMES_DIFFER = "names_differ"  # identical files filed under different titles (wrong import?)
FLAG_PARTS = "parts"                # halves of one episode, not copies of it
FLAG_EP_TITLES = "episode_titles"   # same number, other episode title (DVD order against aired order)
FLAG_TRUNCATED = "truncated"        # a copy is cut off

# Groups with any of these flags get no automatic suggestion.
NO_SUGGEST_FLAGS = {FLAG_EDITION, FLAG_MULTI_EP, FLAG_RUNTIME, FLAG_METADATA, FLAG_NAMES_DIFFER, FLAG_PARTS,
                    FLAG_EP_TITLES, FLAG_TRUNCATED}
_GENERIC_TITLE = re.compile(r"(?i)^(episode|part|chapter|tba|tbd|to be announced)?[\W_]*\d*$")


def titles_differ(a: str | None, b: str | None) -> bool:
    """Are these clearly the titles of two different episodes? Unknown and generic ones are not."""
    if not a or not b or _GENERIC_TITLE.match(a.strip()) or _GENERIC_TITLE.match(b.strip()):
        return False
    ta, tb = title_tokens(a), title_tokens(b)
    if not ta or not tb or {t for t in ta if len(t) > 3} & {t for t in tb if len(t) > 3}:
        return False
    return SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio() < 0.5


@dataclass
class Copy:
    video: VideoFile
    suggestion: str | None = None     # "KEEP", "DELETE" or None
    reason: str = ""
    exact_of: list[int] = field(default_factory=list)   # indexes of byte-identical copies
    same_file_as: list[int] = field(default_factory=list)  # indexes of hard links / same file
    badges: list[str] = field(default_factory=list)


@dataclass
class DupGroup:
    gid: int
    kind: str                 # "movie" / "episode"
    title: str
    copies: list[Copy]
    flags: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    matched_by: set[str] = field(default_factory=set)
    keep_index: int | None = None

    @property
    def badges(self) -> list[str]:
        out = []
        if FLAG_EXACT in self.flags:
            out.append("Exact copy")
        if FLAG_EDITION in self.flags:
            out.append("Different edition")
        if FLAG_MULTI_EP in self.flags:
            out.append("Multi-episode")
        if FLAG_PARTS in self.flags:
            out.append("Different parts")
        if FLAG_EP_TITLES in self.flags:
            out.append("Episode titles differ")
        if FLAG_TRUNCATED in self.flags:
            out.append("Cut off")
        if FLAG_RUNTIME in self.flags:
            out.append("Runtime differs")
        if FLAG_METADATA in self.flags:
            out.append("Metadata missing")
        if FLAG_SAME_FILE in self.flags:
            out.append("Hard link")
        if FLAG_SAME_FOLDER in self.flags:
            out.append("Same folder")
        if FLAG_NAMES_DIFFER in self.flags:
            out.append("Names differ")
        return out

    @property
    def total_size(self) -> int:
        return sum(c.video.size for c in self.copies)

    def unique_size(self, indexes) -> int:
        """Size of these copies, counting hard-linked files once."""
        seen: set = set()
        total = 0
        for i in indexes:
            v = self.copies[i].video
            ident = v.file_id or ("path", paths.key(v.path))
            if ident in seen:
                continue
            seen.add(ident)
            total += v.size
        return total

    @property
    def reclaimable(self) -> int:
        if self.keep_index is not None:
            keeper = self.copies[self.keep_index].video
            dels = [i for i, c in enumerate(self.copies) if c.suggestion == "DELETE"
                    and not (keeper.file_id and c.video.file_id == keeper.file_id)]
            return self.unique_size(dels)
        # No suggestion: what could be reclaimed by keeping the largest copy.
        if not self.copies:
            return 0
        largest = max(range(len(self.copies)), key=lambda i: self.copies[i].video.size)
        lf = self.copies[largest].video.file_id
        others = [i for i in range(len(self.copies)) if i != largest
                  and not (lf and self.copies[i].video.file_id == lf)]
        return self.unique_size(others)


class _UF:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def episode_numbers(v: VideoFile) -> tuple[int | None, tuple[int, ...]]:
    p = v.parsed
    season = p.season if p and p.season is not None else v.nfo_season
    eps = (p.episodes if p else ()) or ((v.nfo_episode,) if v.nfo_episode else ())
    return season, tuple(eps)


def _suffixes(v: VideoFile) -> list[str]:
    p = v.parsed
    if p.date:
        return [f"d{p.date}"]
    season, eps = episode_numbers(v)
    if season is None and not eps:
        return []
    return [f"s{season}e{e}" for e in eps]


def id_tokens(v: VideoFile) -> list[str]:
    p = v.parsed
    if not p:
        return []
    if p.kind == "movie":
        return [f"m|{k}:{val}|pt{p.part}" for k, val in v.ids.items()]
    if p.kind == "episode":
        toks = []
        for s in _suffixes(v):
            toks += [f"e|show:{k}:{val}|{s}" for k, val in v.ids.items()]
            toks += [f"e|ep:{k}:{val}|{s}" for k, val in v.ep_ids.items()]
        return toks
    return []


def known_tokens(v: VideoFile) -> list[str]:
    p = v.parsed
    if not p or not v.known_as:
        return []
    if p.kind == "movie":
        return [f"{v.known_as}|pt{p.part}"]
    return [f"{v.known_as}|{s}" for s in _suffixes(v)]


def name_buckets(v: VideoFile) -> list[tuple]:
    p = v.parsed
    if not p or not p.norm_title:
        return []
    if p.kind == "movie":
        return [("m", p.norm_title, p.part)]
    if p.kind == "episode":
        if p.date:
            return [("e", p.norm_title, "d", p.date)]
        season, eps = episode_numbers(v)
        return [("e", p.norm_title, season, e) for e in eps]
    return []


def attrs(v: VideoFile) -> dict:
    p = v.parsed
    a: dict = {}
    if p.year:
        a["year"] = p.year
    if p.kind == "episode" and p.country:
        a["country"] = p.country
    for k, val in v.ids.items():
        a[f"id:{k}"] = val
    for k, val in v.ep_ids.items():
        a[f"ep:{k}"] = val
    return a


def _compatible(cluster_attrs: dict, a: dict) -> bool:
    return all(cluster_attrs.get(k, val) == val for k, val in a.items())


def _cluster_bucket(items: list[int], videos: list[VideoFile]) -> list[list[int]]:
    """Split one name bucket into sub-groups that agree on year, country and IDs.

    Files that fit more than one sub-group (e.g. no year, when both a 1990 and a
    2012 version exist) are not guessed into either; they form their own group.
    """
    a_of = {i: attrs(videos[i]) for i in items}
    order = sorted(items, key=lambda i: (-len(a_of[i]), paths.key(videos[i].path)))
    clusters: list[tuple[dict, list[int]]] = []
    ambiguous: list[int] = []
    for i in order:
        compat = [c for c in clusters if _compatible(c[0], a_of[i])]
        if len(compat) == 1:
            compat[0][0].update(a_of[i])
            compat[0][1].append(i)
        elif not compat:
            clusters.append((dict(a_of[i]), [i]))
        else:
            ambiguous.append(i)
    out = [m for _, m in clusters]
    rest: list[tuple[dict, list[int]]] = []
    for i in ambiguous:
        for c in rest:
            if _compatible(c[0], a_of[i]):
                c[0].update(a_of[i])
                c[1].append(i)
                break
        else:
            rest.append((dict(a_of[i]), [i]))
    return out + [m for _, m in rest]


def exact_key(v: VideoFile, full_hash: bool) -> str | None:
    if not v.phash:
        return None
    if full_hash:
        return v.fhash  # None if the full hash could not be computed
    return v.phash


def find_components(videos: list[VideoFile], full_hash: bool = False) -> list[tuple[list[int], set[str]]]:
    """Index lists of linked videos (size >= 2), each with how they were linked."""
    uf = _UF(len(videos))
    how: dict[tuple[int, int], set[str]] = defaultdict(set)

    def link(a: int, b: int, reason: str) -> None:
        uf.union(a, b)
        how[(min(a, b), max(a, b))].add(reason)

    by_id: dict[str, list[int]] = defaultdict(list)
    by_known: dict[str, list[int]] = defaultdict(list)
    buckets: dict[tuple, list[int]] = defaultdict(list)
    by_hash: dict[str, list[int]] = defaultdict(list)
    by_file: dict[tuple, list[int]] = defaultdict(list)
    for i, v in enumerate(videos):
        if v.parsed:
            for t in id_tokens(v):
                by_id[t].append(i)
            for t in known_tokens(v):
                by_known[t].append(i)
            for b in name_buckets(v):
                buckets[b].append(i)
        k = exact_key(v, full_hash)
        if k:
            by_hash[k].append(i)
        if v.file_id:
            by_file[v.file_id].append(i)
    for members in by_id.values():
        for j in members[1:]:
            link(members[0], j, "id")
    for members in by_known.values():
        for j in members[1:]:
            link(members[0], j, "title")
    for members in buckets.values():
        if len(members) < 2:
            continue
        for sub in _cluster_bucket(members, videos):
            for j in sub[1:]:
                link(sub[0], j, "name")
    for members in by_hash.values():
        for j in members[1:]:
            link(members[0], j, "hash")
    for members in by_file.values():
        for j in members[1:]:
            link(members[0], j, "same_file")
    comps: dict[int, list[int]] = defaultdict(list)
    for i in range(len(videos)):
        comps[uf.find(i)].append(i)
    why: dict[int, set[str]] = defaultdict(set)
    for (a, _), r in how.items():
        why[uf.find(a)] |= r
    out = []
    for top, members in comps.items():
        if len(members) < 2:
            continue
        out.append((sorted(members, key=lambda i: paths.key(videos[i].path)), why[top]))
    return out


def _year(v: VideoFile) -> int | None:
    """The year in the name, but not one that only the season folder has: "Season 5 (2003)" of a show from 1998."""
    year = v.parsed.year
    if year and v.parsed.kind == "episode" and not any(
            str(year) in x for x in v.path.split(paths.SEP) if not ranking.LIBRARY_SEASON_DIR.match(x)):
        return None
    return year


def _clear(v: VideoFile) -> bool:
    """Does the name say what it is? A garbled one (a movie without a year) doesn't."""
    p = v.parsed
    return bool(p and p.norm_title and ((p.kind == "movie" and p.year) or (p.kind == "episode" and (p.episodes or p.date))))


def _misfiled(a: VideoFile, b: VideoFile) -> bool:
    """For the same contents: do the files have two different titles, that no ID or other title brings together?"""
    return (_clear(a) and _clear(b) and a.parsed.norm_title != b.parsed.norm_title
            and not (a.known_as and a.known_as == b.known_as)
            and not a.ids.items() & b.ids.items() and not a.ep_ids.items() & b.ep_ids.items())


def _apart(a: VideoFile, b: VideoFile) -> bool:
    """Do the names say that these are two different titles, although they have the same ID?

    That ID can come from an .nfo file that somebody else made. A movie with another name but the same year is
    left alone: that is what a translated title looks like.
    """
    p, q = a.parsed, b.parsed
    if not p or not q or p.kind != q.kind or not p.norm_title or not q.norm_title:
        return False
    if a.known_as and b.known_as:
        return a.known_as != b.known_as
    y, z = _year(a), _year(b)
    if y and z and abs(y - z) > 1:
        return True
    return p.kind == "episode" and p.norm_title != q.norm_title


def _display_title(members: list[VideoFile], kind: str) -> str:
    named = [m for m in members if m.parsed and m.parsed.title and m.parsed.kind == kind]
    parsed = [m.parsed for m in named]
    if not parsed:
        return paths.name(members[0].path)
    common = Counter((p.norm_title, p.year) for p in parsed).most_common(1)[0][0]
    cands = [m for m in named if (m.parsed.norm_title, m.parsed.year) == common] or named
    # Prefer a properly capitalised title ("The Matrix" over "the matrix"), then
    # the most common spelling, then the one from the tidiest, library-style path
    # ("Amélie (2001)/" over "Amelie.2001.720p"), then the fuller one.
    counts = Counter(m.parsed.title for m in cands)
    best = max(cands, key=lambda m: (m.parsed.title != m.parsed.title.lower(), counts[m.parsed.title],
                                     len(m.parsed.title.split()), ranking.path_score(m),
                                     len(m.parsed.title))).parsed
    if kind == "episode":
        p = best
        years = [q.year for q in parsed if q.year]
        show = p.title + (f" ({years[0]})" if years else "")
        if p.date:
            return f"{show} {p.date}"
        season, eps = None, ()
        for m in members:
            if m.parsed is p:
                season, eps = episode_numbers(m)
        all_eps = sorted({e for m in members for e in episode_numbers(m)[1]})
        s = f"S{season:02d}" if season is not None else ""
        if not all_eps:
            return show
        if len(all_eps) == 1:
            return f"{show} {s}E{all_eps[0]:02d}"
        return f"{show} {s}E{all_eps[0]:02d}-E{all_eps[-1]:02d}"
    years = [p.year for p in parsed if p.year]
    year = Counter(years).most_common(1)[0][0] if years else None
    part = f" Part {best.part}" if best.part else ""
    return best.title + part + (f" ({year})" if year else "")


def build_group(gid: int, members: list[VideoFile], reasons: set[str], *, full_hash: bool,
                runtime_tolerance_min: float, bitrate_tolerance_pct: float) -> DupGroup:
    kinds = Counter(m.parsed.kind for m in members if m.parsed and m.parsed.kind != "unknown")
    kind = kinds.most_common(1)[0][0] if kinds else "movie"
    copies = [Copy(video=m) for m in members]
    g = DupGroup(gid=gid, kind=kind, title=_display_title(members, kind), copies=copies,
                 matched_by=set(reasons))

    # Exact copies and same-file (hard link) detection.
    by_exact: dict[str, list[int]] = defaultdict(list)
    by_file: dict[tuple, list[int]] = defaultdict(list)
    for i, c in enumerate(copies):
        k = exact_key(c.video, full_hash)
        if k:
            by_exact[k].append(i)
        if c.video.file_id:
            by_file[c.video.file_id].append(i)
    for idx in by_file.values():
        if len(idx) > 1:
            g.flags.add(FLAG_SAME_FILE)
            for i in idx:
                copies[i].same_file_as = [j for j in idx if j != i]
                copies[i].badges.append("Hard link")
    for idx in by_exact.values():
        if len(idx) > 1:
            for i in idx:
                others = [j for j in idx if j != i and j not in copies[i].same_file_as]
                if others:
                    copies[i].exact_of = others
                    copies[i].badges.append("Exact copy")
                    g.flags.add(FLAG_EXACT)
    if FLAG_EXACT in g.flags and not full_hash:
        g.notes.append("Exact copy: first, middle and last 4 MB match (turn on full hash to verify every byte).")
    if FLAG_SAME_FILE in g.flags:
        g.notes.append("Some paths are the same file (hard link, or the same share reached two ways). "
                       "Deleting one of them frees no space.")

    # Copies side by side in one folder (e.g. a show downloaded twice into the same season folder).
    parents = Counter(paths.key(paths.parent(c.video.path)) for c in copies)
    if any(n > 1 for n in parents.values()):
        g.flags.add(FLAG_SAME_FOLDER)

    # Editions. A byte-identical copy whose name has no edition is the same cut
    # as its twin, and an unparseable (garbled) name says nothing either.
    editions = set()
    for c in copies:
        p = c.video.parsed
        ed = p.edition if p else None
        if not (p and p.matchable) or (c.exact_of and ed is None):
            continue
        editions.add(ed or "Standard")
    if len(editions) > 1:
        g.flags.add(FLAG_EDITION)
        g.notes.append("Different edition: check before deleting (" + ", ".join(sorted(editions)) + ").")
        for c in copies:
            ed = c.video.parsed.edition if c.video.parsed else None
            if ed:
                c.badges.append(ed)

    # Multi-episode overlap.
    if kind == "episode":
        ep_sets = {episode_numbers(c.video)[1] for c in copies}
        if len({e for e in ep_sets if e}) > 1:
            g.flags.add(FLAG_MULTI_EP)
            g.notes.append("Some copies contain more episodes than others: check before deleting.")
            for c in copies:
                eps = episode_numbers(c.video)[1]
                if len(eps) > 1:
                    c.badges.append(f"E{eps[0]:02d}-E{eps[-1]:02d}")

        parts = {c.video.parsed.part for c in copies if c.video.parsed and c.video.parsed.part}
        if len(parts) > 1:
            g.flags.add(FLAG_PARTS)
            g.notes.append("These look like different parts of one episode, not copies of it.")

        names = sorted({c.video.parsed.episode_title for c in copies if c.video.parsed and c.video.parsed.episode_title
                        and not c.exact_of and len(episode_numbers(c.video)[1]) == 1})
        if any(titles_differ(a, b) for i, a in enumerate(names) for b in names[i + 1:]):
            g.flags.add(FLAG_EP_TITLES)
            g.notes.append("The episode titles differ (" + " / ".join(names[:3]) + "), so these may be different "
                           "episodes with the same number.")

    for c in copies:
        if c.video.media and c.video.media.truncated:
            g.flags.add(FLAG_TRUNCATED)
            c.badges.append("Cut off")
        elif ranking.silent(c.video):
            c.badges.append("No sound")
        if c.video.media and c.video.media.truncated:
            g.notes.append(f"{paths.name(c.video.path)} ends too early, like a download or copy that didn't finish.")

    # Metadata and runtime sanity check.
    missing = [c for c in copies if not (c.video.media and c.video.media.ok)]
    if missing:
        g.flags.add(FLAG_METADATA)
        g.notes.append(f"Could not read media info for {len(missing)} cop{'y' if len(missing) == 1 else 'ies'}; "
                       "no suggestion made.")
    durations = [c.video.media.duration_s for c in copies if c.video.media and c.video.media.duration_s]
    if len(durations) >= 2:
        spread = (max(durations) - min(durations)) / 60
        if spread > runtime_tolerance_min:
            g.flags.add(FLAG_RUNTIME)
            g.notes.append(f"Runtimes differ by {spread:.0f} min ({min(durations) / 60:.0f}-{max(durations) / 60:.0f} "
                           "min): maybe a different cut or a broken file. Check before deleting.")
    if reasons == {"hash"} or (reasons <= {"hash", "same_file"} and "hash" in reasons):
        g.flags.add(FLAG_HASH_ONLY)
        g.notes.append("Grouped because the files are byte-identical, although their names differ.")
    # Identical content under two clear but different titles (e.g. "Free Bert S01E01" and
    # "His & Hers S01E01") is usually a wrong import: one of the names is wrong, so don't guess.
    # Garbled names (a movie without a year) don't count, and an ID match settles it.
    if "id" not in reasons:
        # Another title of the same movie or show is not a different name
        same = {c.video.parsed.norm_title: c.video.known_as for c in copies if c.video.parsed and c.video.known_as}
        clear = {(c.video.parsed.kind, c.video.parsed.norm_title) for c in copies if _clear(c.video)}
        if len({same.get(t, t) for _, t in clear}) > 1:
            g.flags.add(FLAG_NAMES_DIFFER)
            by_name: dict[str, list[VideoFile]] = defaultdict(list)
            for c in copies:
                p = c.video.parsed
                if p and p.norm_title and (p.kind, p.norm_title) in clear:
                    by_name[p.norm_title].append(c.video)
            g.title = " / ".join(sorted(_display_title(ms, kind) for ms in by_name.values()))
            names = sorted({c.video.parsed.title for c in copies if c.video.parsed and c.video.parsed.title})
            g.notes.append("Names differ (" + " / ".join(names[:3]) + "): the same file is filed under different "
                           "titles, which usually means a wrong import. Check which name is right.")
    else:
        pairs = [(c.video, copies[j].video, j in c.exact_of or j in c.same_file_as) for i, c in enumerate(copies) for j in range(i)]
        if any(_misfiled(a, b) for a, b, same in pairs if same):
            g.flags.add(FLAG_NAMES_DIFFER)
            g.notes.append("The same file is filed under different titles, which usually means a wrong import. Check which name is right.")
        elif any(_apart(a, b) for a, b, same in pairs if not same):
            g.flags.add(FLAG_NAMES_DIFFER)
            g.notes.append("The names or years don't match, although the .nfo files or names have the same ID. One of those IDs may be "
                           f"wrong. Check that these are really the same {'movie' if kind == 'movie' else 'show'}.")
    if "title" in reasons and not reasons & {"id", "name"}:
        g.notes.append("Matched by another title that Radarr or Sonarr knows for this.")
    if "id" in reasons:
        g.notes.append("Matched by IMDb/TMDb/TVDB ID from .nfo or file name.")

    _suggest(g, bitrate_tolerance_pct / 100.0)
    return g


def _suggest(g: DupGroup, tol: float) -> None:
    blocking = g.flags & NO_SUGGEST_FLAGS
    if blocking:
        why = {FLAG_EDITION: "different edition", FLAG_MULTI_EP: "episodes differ",
               FLAG_RUNTIME: "runtimes differ", FLAG_METADATA: "media info missing",
               FLAG_NAMES_DIFFER: "names differ", FLAG_PARTS: "different parts",
               FLAG_EP_TITLES: "episode titles differ", FLAG_TRUNCATED: "a copy is cut off"}
        text = "No suggestion: " + ", ".join(why[f] for f in sorted(blocking))
        for c in g.copies:
            c.suggestion = None
            c.reason = text
        g.keep_index = None
        return
    suggest_keeping(g, ranking.pick_keeper([c.video for c in g.copies], tol), tol)


def suggest_keeping(g: DupGroup, k: int, tol: float) -> None:
    """Suggest keeping copy ``k`` and removing the others."""
    members = [c.video for c in g.copies]
    g.keep_index = k
    keeper = members[k]
    others = [i for i in range(len(members)) if i != k]
    runner = None
    for i in others:
        if runner is None or ranking.compare(members[i], members[runner], tol)[0] > 0:
            runner = i
    g.copies[k].suggestion = "KEEP"
    g.copies[k].reason = ranking.keep_reason(keeper, members[runner] if runner is not None else None, tol)
    for i in others:
        c = g.copies[i]
        if i in g.copies[k].same_file_as:
            c.suggestion = None
            c.reason = "Same file as the kept copy (hard link): deleting it frees no space"
        elif k in c.exact_of:
            c.suggestion = "DELETE"
            c.reason = "Delete: exact copy of the kept file"
        else:
            c.suggestion = "DELETE"
            c.reason = ranking.delete_reason(c.video, keeper, tol)


def build_groups(videos: list[VideoFile], *, full_hash: bool = False, runtime_tolerance_min: float = 3.0,
                 bitrate_tolerance_pct: float = 10.0) -> list[DupGroup]:
    groups = []
    for n, (idx, reasons) in enumerate(find_components(videos, full_hash), start=1):
        groups.append(build_group(n, [videos[i] for i in idx], reasons, full_hash=full_hash,
                                  runtime_tolerance_min=runtime_tolerance_min,
                                  bitrate_tolerance_pct=bitrate_tolerance_pct))
    groups.sort(key=lambda g: (-g.reclaimable, g.title.casefold()))
    for n, g in enumerate(groups, start=1):
        g.gid = n
    return groups
