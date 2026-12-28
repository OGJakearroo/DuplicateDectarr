"""Which copy to keep: ranking, suggestions and reasons."""
from __future__ import annotations

import re

from . import paths
from .media import codec_tier
from .models import VideoFile

JUNK_DIRS = {
    "downloads", "download", "complete", "completed", "incomplete", "temp", "tmp", "new folder", "unsorted",
    "_unpack", "torrents", "torrent", "nzbget", "sabnzbd", "usenet", "staging", "to sort", "tosort", "misc",
    "unprocessed", "dump", "old", "backup", "copy", "finished", "done",
}
RELEASE_TOKENS = re.compile(
    r"(?i)(?<![a-z0-9])(480p|576p|720p|1080p|2160p|4k|uhd|x264|x265|h\.?264|h\.?265|hevc|avc|web-?dl|webrip|"
    r"bluray|blu-ray|brrip|bdrip|dvdrip|hdtv|remux|proper|repack|aac|ac3|dts|atmos|truehd|10bit|hdr|hdr10|"
    r"yify|yts|rarbg|xvid|divx)(?![a-z0-9])")
TAG_RE = re.compile(r"[\[{]\s*(imdb|tmdb|tvdb|edition)[^\]}]*[\]}]", re.I)
LIBRARY_MOVIE_DIR = re.compile(r"^.+ \((19|20)\d{2}\)( \{[^}]*\}| \[[^\]]*\])*$")
# "Season 1", "Season 01", "S01", Sonarr's "Season 1 (2001)", "Specials"
LIBRARY_SEASON_DIR = re.compile(r"^((season|series|staffel|saison|temporada|stagione|seizoen|säsong|sæson|sesong|sezon|"
                                r"kausi|s) ?\d+( \((19|20)\d{2}\))?|specials)$", re.I)

COPY_SUFFIX = re.compile(r"(\s\(\d{1,2}\)|\s-\s?copy(\s\(\d+\))?|\scopy)$", re.I)

CRITERIA = ("sound", "resolution", "codec", "bitrate", "hdr", "tracks", "metadata", "path", "tie")


def silent(v: VideoFile) -> bool:
    """A video without any sound. Radarr and Sonarr refuse those, and only say so in Manual Import."""
    m = v.media
    return bool(m and m.ok and not m.audio_tracks and not m.truncated)


def path_score(v: VideoFile) -> int:
    """Higher = tidier, library-style path."""
    score = 0
    folder = paths.name(paths.parent(v.path))
    stem = paths.name(v.path).rsplit(".", 1)[0]
    stem_clean = TAG_RE.sub("", stem).strip()
    kind = v.parsed.kind if v.parsed else "unknown"
    if kind == "episode":
        if LIBRARY_SEASON_DIR.match(folder):
            score += 2
    elif LIBRARY_MOVIE_DIR.match(TAG_RE.sub("", folder).strip()):
        score += 2
    if not RELEASE_TOKENS.search(stem_clean):
        score += 1
    if " " in stem_clean or "." not in stem_clean:
        score += 1
    if re.search(r"[\[\]{}]", stem_clean):
        score -= 1
    if COPY_SUFFIX.search(stem_clean):      # "Familia (1).mp4", "Movie - Copy.mkv"
        score -= 2
    for comp in paths.rel_parts(v.path, v.root)[:-1]:
        if comp.casefold().strip() in JUNK_DIRS:
            score -= 2
    return score


def _tracks(v: VideoFile) -> int:
    m = v.media
    return (m.audio_tracks + m.sub_tracks if m else 0) + v.ext_subs


def _meta(v: VideoFile) -> int:
    return int(v.has_nfo) + int(v.has_art)


def compare(a: VideoFile, b: VideoFile, bitrate_tol: float = 0.10) -> tuple[int, str]:
    """>0 if ``a`` is the better copy, <0 if ``b`` is, with the deciding criterion."""
    ma, mb = a.media, b.media
    if ma and mb and ma.ok and mb.ok and (silent(a) and mb.audio_tracks or silent(b) and ma.audio_tracks):
        return (1 if silent(b) else -1), "sound"        # no resolution makes up for that
    ra = ma.res_tier if ma else -1
    rb = mb.res_tier if mb else -1
    if ra != rb:
        return (1 if ra > rb else -1), "resolution"
    ca = codec_tier(ma.codec if ma else None)
    cb = codec_tier(mb.codec if mb else None)
    if ca != cb:
        return (1 if ca > cb else -1), "codec"
    ba = (ma.bitrate if ma else None) or 0
    bb = (mb.bitrate if mb else None) or 0
    if ma and mb and not (ma.own_video_bitrate and mb.own_video_bitrate) and ma.overall_bitrate and mb.overall_bitrate:
        ba, bb = ma.overall_bitrate, mb.overall_bitrate     # not video alone against video with audio
    if max(ba, bb) > 0 and abs(ba - bb) / max(ba, bb) > bitrate_tol:
        return (1 if ba > bb else -1), "bitrate"
    ha = 1 if (ma and ma.hdr) else 0
    hb = 1 if (mb and mb.hdr) else 0
    if ha != hb:
        return (1 if ha > hb else -1), "hdr"
    ta, tb = _tracks(a), _tracks(b)
    if ta != tb:
        return (1 if ta > tb else -1), "tracks"
    xa, xb = _meta(a), _meta(b)
    if xa != xb:
        return (1 if xa > xb else -1), "metadata"
    pa, pb = path_score(a), path_score(b)
    if pa != pb:
        return (1 if pa > pb else -1), "path"
    # Deterministic tie-break: bigger file, then shorter path, then alphabetical.
    if a.size != b.size:
        return (1 if a.size > b.size else -1), "tie"
    if len(a.path) != len(b.path):
        return (1 if len(a.path) < len(b.path) else -1), "tie"
    return (1 if paths.key(a.path) < paths.key(b.path) else -1), "tie"


def pick_keeper(members: list[VideoFile], bitrate_tol: float = 0.10) -> int:
    order = sorted(range(len(members)), key=lambda i: paths.key(members[i].path))
    best = order[0]
    for i in order[1:]:
        if compare(members[i], members[best], bitrate_tol)[0] > 0:
            best = i
    return best


def mbps(bps: int | None) -> str:
    return f"{bps / 1_000_000:.1f} Mb/s" if bps else "?"


def describe(v: VideoFile) -> str:
    m = v.media
    bits = []
    if m:
        bits.append(m.res_label)
        if m.codec:
            bits.append(m.codec)
        if m.hdr:
            bits.append(m.hdr)
    tech = " ".join(bits) if bits else "unknown quality"
    extras = []
    if v.has_nfo:
        extras.append("NFO")
    if v.has_art:
        extras.append("artwork")
    return tech + (f", has {' + '.join(extras)}" if extras else "")


def keep_reason(keeper: VideoFile, runner_up: VideoFile | None, bitrate_tol: float) -> str:
    text = "Keep: " + describe(keeper)
    if runner_up is not None:
        _, crit = compare(keeper, runner_up, bitrate_tol)
        hint = {"sound": "the others have no sound",
                "bitrate": f"higher bitrate ({mbps(keeper.media.bitrate if keeper.media else None)})",
                "tracks": "more audio/subtitle tracks", "path": "tidier path",
                "tie": "same quality as the others"}.get(crit)
        if hint:
            text += f"; {hint}"
    return text


def delete_reason(v: VideoFile, keeper: VideoFile, bitrate_tol: float) -> str:
    _, crit = compare(keeper, v, bitrate_tol)
    mv, mk = v.media, keeper.media
    if crit == "sound":
        return "Delete: no sound"
    if crit == "resolution":
        return f"Delete: lower resolution ({mv.res_label if mv else '?'} vs {mk.res_label if mk else '?'})"
    if crit == "codec":
        return f"Delete: older codec ({(mv.codec if mv else None) or '?'} vs {(mk.codec if mk else None) or '?'})"
    if crit == "bitrate":
        return f"Delete: lower bitrate ({mbps(mv.bitrate if mv else None)} vs {mbps(mk.bitrate if mk else None)})"
    if crit == "hdr":
        return f"Delete: SDR (kept copy is {mk.hdr if mk else 'HDR'})"
    if crit == "tracks":
        return f"Delete: fewer audio/subtitle tracks ({_tracks(v)} vs {_tracks(keeper)})"
    if crit == "metadata":
        return "Delete: no NFO/artwork (kept copy has them)"
    if crit == "path":
        return "Delete: same quality, less tidy path"
    return "Delete: same quality as kept copy"
