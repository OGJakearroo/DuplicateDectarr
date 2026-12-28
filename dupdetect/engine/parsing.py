"""File-name parsing (guessit), extra-file rules and .nfo ID extraction."""
from __future__ import annotations

import os
import re

from . import paths
from .models import ParsedName
from .normalize import canonical_edition, normalize_title, title_tokens

# Bump when parsing logic changes so cached parses are refreshed.
PARSER_VERSION = 7

# .iso and .vob are left out on purpose: on real NAS shares .iso files are mostly game/disc
# images (and episode-named .iso files are a common fake-release trick), and loose .vob files
# are DVD chunks. Both can be added back in Settings.
VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".mts",
    ".webm", ".flv", ".ogm", ".divx", ".3gp", ".asf", ".rmvb",
}
_COPY_ALT = re.compile(r"^(copy( \(\d+\))?|\d+|part \d+)$", re.I)
SUB_EXTS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt", ".sup", ".smi", ".usf"}
IMG_EXTS = {".jpg", ".jpeg", ".png", ".tbn", ".webp", ".gif", ".bmp"}
NFO_EXTS = {".nfo"}
# Names of folder-level artwork / metadata (Kodi, Plex, Jellyfin, Emby).
FOLDER_META_STEMS = {
    "poster", "fanart", "folder", "banner", "clearlogo", "clearart", "landscape", "logo", "disc",
    "discart", "thumb", "backdrop", "background", "cover", "keyart", "movie", "default", "art",
}

# Every repeat below has a limit. Without that, a made-up name or .nfo file can keep a search busy for hours.
_ID_TAG_RE = re.compile(r"[\[{]\s{0,9}(imdb|tmdb|tvdb)(?:id)?\s{0,9}[-=: ]\s{0,9}(tt\d{6,10}|\d{1,10})\s{0,9}[\]}]", re.I)
_PLEX_EDITION_RE = re.compile(r"\{\s{0,9}edition\s{0,9}[-=: ]\s{0,9}([^{}]{1,250})\}", re.I)


def ext_of(p: str) -> str:
    return os.path.splitext(p)[1].lower()


def stem_of(p: str) -> str:
    return os.path.splitext(os.path.basename(p))[0]


def classify_extra(p: str) -> str:
    e = ext_of(p)
    if e in NFO_EXTS:
        return "nfo"
    if e in SUB_EXTS:
        return "subtitle"
    if e in IMG_EXTS:
        return "image"
    return "other"


def _first(v):
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _strip_tags(component: str, ids: dict[str, str], editions: list[str]) -> str:
    for m in _ID_TAG_RE.finditer(component):
        kind, value = m.group(1).lower(), m.group(2).lower()
        ids.setdefault(kind, value)
    for m in _PLEX_EDITION_RE.finditer(component):
        editions.append(m.group(1).strip())
    component = _ID_TAG_RE.sub(" ", component)
    component = _PLEX_EDITION_RE.sub(" ", component)
    return re.sub(r"\s{2,}", " ", component).strip()


def _repair_title(title: str | None, other: list[str], folders: list[str]) -> tuple[str | None, list[str]]:
    """Undo guessit eating words of a title as tags.

    "Trailer Park Boys/Season 1/Trailer.Park.Boys.S01E01.mkv" parses as title
    "Park Boys" + other "Trailer". If a parent folder reads "<tag words> <title>",
    take the folder's title and drop the tag.
    """
    if not title:
        return title, other
    tt = title_tokens(title)
    if not tt:
        return title, other
    tags = {o.casefold() for o in other}
    for comp in reversed(folders):
        base = re.sub(r"\((19|20)\d{2}\)|\[[^\]]*\]|\{[^}]*\}", " ", comp).strip()
        ft = title_tokens(base)
        if len(ft) > len(tt) and ft[-len(tt):] == tt:
            missing = ft[:-len(tt)]
            if missing and all(m in tags for m in missing):
                return base, [o for o in other if o.casefold() not in missing]
    return title, other


_MARKER_RE = re.compile(r"(?i)(?<![a-z0-9])(s\d{1,3}\s?e\d{1,4}|\d{1,2}x\d{2,4}|(19|20)\d{2})(?![a-z0-9])")


def _before_marker(alt: str, components: list[str]) -> bool:
    """Is this alternative title part of the name itself, i.e. before the year (movies) or the
    S01E01 / 1x01 marker (TV)? Text after them ("Film (2001) A", "Remux-2160p") is not."""
    needle = re.sub(r"[\W_]+", " ", alt).strip().casefold()
    if not needle:
        return False
    for comp in reversed(components):
        hay = re.sub(r"[\W_]+", " ", comp).casefold()
        pos = hay.find(needle)
        if pos < 0:
            continue
        m = _MARKER_RE.search(hay)
        return m is None or pos < m.start()
    return False


# Halves of one file that guessit doesn't know: "Film (2001)-disc2" and "Show S01E05b"
_DISC_RE = re.compile(r"(?i)[ ._\-\[(](?:cd|dvd|disc|disk)[ ._-]?(\d{1,2})[\])]?$")
_HALF_RE = re.compile(r"(?i)(?<![a-z0-9])s\d{1,3}[ ._-]?e\d{1,4}([a-d])(?![a-z0-9])")
_OWN_EPISODE_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,3})[ ._-]?e(\d{1,4})(?!\d)")
_OWN_X_RE = re.compile(r"(?i)(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![a-z0-9])")


def _episode_ints(value) -> tuple[int, ...]:
    eps = value if isinstance(value, list) else [value]
    return tuple(sorted({int(e) for e in eps if isinstance(e, int)}))


def _own_numbers(name: str, season: int | None, episodes: tuple[int, ...]) -> tuple[int | None, tuple[int, ...]]:
    """What the file name itself says goes before its folder: every file in "Show.S01E01-E10/" would
    otherwise count as episodes 1 to 10, and as a copy of the others."""
    from guessit import guessit
    m = _OWN_EPISODE_RE.search(name)
    if len(episodes) < 2 and (not m or (int(m.group(1)) == season and int(m.group(2)) in episodes)):
        return season, episodes
    try:
        g = guessit(name, {"type": "episode"})
    except Exception:  # noqa: BLE001 - guessit can raise on odd input
        g = {}
    own, s = _episode_ints(g.get("episode")), _first(g.get("season"))
    if own:
        return (s if isinstance(s, int) else season), own
    if m:
        return int(m.group(1)), (int(m.group(2)),)
    if x := _OWN_X_RE.findall(name):                    # "1x03-1x04"
        return int(x[0][0]), tuple(sorted({int(e) for _, e in x}))
    return season, ()           # only the folder has numbers, so which one this is isn't known


def parse_video_path(path: str, levels: int = 3) -> ParsedName:
    """Parse the last ``levels`` path components (folder names help guessit)."""
    from guessit import guessit  # imported lazily: slow to import

    # Without the server and share name, the drive letter or (Linux) the mount point.
    parts = [p for p in paths.rel_to_share(path).split(paths.SEP) if p][-levels:]
    ids: dict[str, str] = {}
    editions: list[str] = []
    cleaned = [_strip_tags(p, ids, editions) for p in parts]
    cleaned = [c for c in cleaned[:-1] if c] + [cleaned[-1] if cleaned else ""]
    rel = "/".join(cleaned)
    try:
        g = guessit(rel)
    except Exception:  # noqa: BLE001 - guessit can raise on odd input
        g = {}
    kind = g.get("type") or "unknown"
    title = _first(g.get("title"))
    if title is not None:
        title = str(title)
    episodes: tuple[int, ...] = ()
    ep = g.get("episode")
    if ep is not None:
        episodes = _episode_ints(ep)
    season = _first(g.get("season"))
    if kind == "episode" and len(cleaned) > 1:
        season, episodes = _own_numbers(cleaned[-1], season, episodes)
    date = g.get("date")
    year = _first(g.get("year"))
    edition = canonical_edition(editions or g.get("edition"))
    country = g.get("country")
    other = g.get("other") or []
    if not isinstance(other, list):
        other = [other]
    other = [str(o) for o in other]
    title, other = _repair_title(title, other, cleaned[:-1])
    # guessit splits "Pirates of the Caribbean - On Stranger Tides" into title + alternative
    # title, and "Monster - The Ed Gein Story - S01E04" the same way (episode titles go to
    # episode_title instead). Without the subtitle, different films/shows would collide.
    alts = g.get("alternative_title")
    if title and alts:
        alts = [str(a).strip() for a in (alts if isinstance(alts, list) else [alts])]
        alts = [a for a in alts if a and not _COPY_ALT.match(a) and _before_marker(a, cleaned)]
        if alts:
            title = " - ".join([title] + alts)
    part = _first(g.get("cd")) or _first(g.get("part"))
    if part is None:
        stem = os.path.splitext(cleaned[-1])[0]
        if m := _DISC_RE.search(stem):
            part = int(m.group(1))
        elif m := _HALF_RE.search(stem):
            part = "abcd".index(m.group(1).lower()) + 1
    if kind == "episode" and not episodes and not date and season is None and year:
        # guessit sometimes calls a plain movie an episode (e.g. odd brackets)
        kind = "movie"
    pn = ParsedName(
        kind=kind if kind in ("movie", "episode") else "unknown",
        title=title,
        norm_title=normalize_title(title) if title else None,
        year=int(year) if isinstance(year, int) else None,
        season=int(season) if isinstance(season, int) else None,
        episodes=episodes,
        date=date.isoformat() if hasattr(date, "isoformat") else None,
        edition=edition,
        country=str(country) if country else None,
        part=int(part) if isinstance(part, int) else None,
        episode_title=str(_first(g.get("episode_title"))) if g.get("episode_title") else None,
        other=tuple(str(o) for o in other),
        ids=ids,
    )
    if pn.kind == "episode" and pn.season is None and pn.episodes:
        # Absolute numbering (anime): keep season None so it only matches the same style.
        pass
    return pn


# --- Ignore rules -----------------------------------------------------------

# Plex local extras: "Movie (2010)-trailer.mkv". A hyphen right before the word, no space, so
# episode titles such as "Life's Too Short" or "Love Scene" are not mistaken for extras.
_PLEX_EXTRA_SUFFIX = re.compile(
    r"\S-(trailer|featurette|behindthescenes|deleted|deletedscene|interview|scene|short|sample|other|extra)s?$",
    re.I)


def extra_video_reason(path: str, root: str, parsed: ParsedName | None, keywords: list[str],
                       extras_folders: list[str]) -> str | None:
    """Why a video is an extra (sample/trailer/featurette) rather than the feature, or None."""
    keywords = [k.casefold() for k in keywords if k]
    folders = {f.casefold() for f in extras_folders if f}
    stem = stem_of(path)
    # Folders between the scan root and the file named "Sample", "Featurettes", "Extras", ...
    for comp in paths.rel_parts(path, root)[:-1]:
        if comp.casefold().strip() in folders:
            return f'inside a "{comp}" folder'
    tokens = [t for t in re.split(r"[\W_]+", stem.casefold()) if t]
    # Only the main title (before any " - subtitle") excuses a keyword: "Trailer Park Boys" is a
    # show, but "Matrix - Featurette Bullet Time" is still a featurette.
    main_title = parsed.title.split(" - ")[0] if parsed and parsed.title else ""
    title_toks = set(title_tokens(main_title))
    if parsed and parsed.episode_title:
        title_toks |= set(title_tokens(parsed.episode_title))
    # A numbered episode ("S06E05 - The New Terrance and Phillip Movie Trailer") is an episode,
    # whatever its title says. Only "sample" still applies to it.
    numbered_episode = bool(parsed and parsed.kind == "episode" and parsed.episodes)
    if numbered_episode:
        keywords = [k for k in keywords if k == "sample"]
    for kw in keywords:
        for tok in tokens:
            if tok in (kw, kw + "s") and tok not in title_toks:
                return f'name contains "{kw}"'
    if parsed:
        for o in parsed.other:
            if o.casefold() in keywords and o.casefold() not in title_toks:
                return f'name contains "{o.lower()}"'
    m = _PLEX_EXTRA_SUFFIX.search(stem)
    if m and m.group(1).casefold() not in title_toks:
        return f'extra ("-{m.group(1).lower()}" suffix)'
    return None


# --- NFO parsing ------------------------------------------------------------

_UNIQUEID_RE = re.compile(r"<uniqueid\b([^<>]{0,200})>\s{0,50}([^<\s]{1,60})\s{0,50}</uniqueid>", re.I)
_TYPE_ATTR_RE = re.compile(r"type\s{0,9}=\s{0,9}[\"']?(\w+)", re.I)
_SIMPLE_TAG_RES = {
    "imdb": re.compile(r"<(?:imdbid|imdb_id|imdb)>\s{0,50}(tt\d{6,10})\s{0,50}</", re.I),
    "tmdb": re.compile(r"<(?:tmdbid|tmdb_id|tmdb)>\s{0,50}(\d{1,10})\s{0,50}</", re.I),
    "tvdb": re.compile(r"<(?:tvdbid|tvdb_id|tvdb)>\s{0,50}(\d{1,10})\s{0,50}</", re.I),
}
_ID_TAG_TT_RE = re.compile(r"<id>\s{0,50}(tt\d{6,10})\s{0,50}</id>", re.I)
_URL_RES = {
    "imdb": re.compile(r"imdb\.[a-z.]{2,20}/title/(tt\d{6,10})", re.I),
    "tmdb": re.compile(r"themoviedb\.org/(?:movie|tv)/(\d{1,10})", re.I),
    "tvdb": re.compile(r"thetvdb\.com/\S{0,200}?(?:[?&]id=|series/|/)(\d{3,10})", re.I),
}
_BARE_TT_RE = re.compile(r"\b(tt\d{7,10})\b")
_ROOT_RE = re.compile(r"<\s{0,9}(movie|tvshow|episodedetails)\b", re.I)
_SEASON_RE = re.compile(r"<season>\s{0,50}(\d{1,6})\s{0,50}</season>", re.I)
_EPISODE_RE = re.compile(r"<episode>\s{0,50}(\d{1,6})\s{0,50}</episode>", re.I)
_ADDED_RE = re.compile(r"<dateadded>\s{0,50}(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", re.I)


def parse_nfo_text(text: str) -> dict:
    """IDs and season/episode from a Kodi-style XML .nfo or a scene .nfo with URLs.

    Returns {"root": "movie"|"tvshow"|"episodedetails"|None, "ids": {...},
    "season": int|None, "episode": int|None, "added": "2024-03-07 10:00:00"|None}
    """
    ids: dict[str, str] = {}
    root_m = _ROOT_RE.search(text)
    root = root_m.group(1).lower() if root_m else None
    # Only look at the first <episodedetails> block: multi-episode nfos repeat it.
    if root == "episodedetails":
        end = text.lower().find("</episodedetails>")
        if end > 0:
            text = text[:end]
    for attrs, value in _UNIQUEID_RE.findall(text):
        tm = _TYPE_ATTR_RE.search(attrs)
        kind = tm.group(1).lower() if tm else ""
        value = value.strip().lower()
        if kind == "imdb" and re.fullmatch(r"tt\d{6,10}", value):
            ids.setdefault("imdb", value)
        elif kind in ("tmdb", "tvdb") and value.isdigit():
            ids.setdefault(kind, value)
    for kind, rx in _SIMPLE_TAG_RES.items():
        m = rx.search(text)
        if m:
            ids.setdefault(kind, m.group(1).lower())
    m = _ID_TAG_TT_RE.search(text)
    if m:
        ids.setdefault("imdb", m.group(1).lower())
    for kind, rx in _URL_RES.items():
        m = rx.search(text)
        if m:
            ids.setdefault(kind, m.group(1).lower())
    if "imdb" not in ids:
        m = _BARE_TT_RE.search(text)
        if m:
            ids["imdb"] = m.group(1).lower()
    season = episode = None
    if root == "episodedetails":
        sm, em = _SEASON_RE.search(text), _EPISODE_RE.search(text)
        season = int(sm.group(1)) if sm else None
        episode = int(em.group(1)) if em else None
    am = _ADDED_RE.search(text)
    return {"root": root, "ids": ids, "season": season, "episode": episode, "added": am.group(1) if am else None}


def decode_nfo(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            if enc == "utf-16" and not data[:2] in (b"\xff\xfe", b"\xfe\xff"):
                continue
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("cp1252", errors="replace")
