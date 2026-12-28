"""CSV export of scan results."""
from __future__ import annotations

import csv
import re

from .grouping import DupGroup

COLUMNS = ["group_id", "group_title", "type", "group_badges", "group_notes", "copies", "reclaimable_bytes",
           "suggestion", "reason", "selected", "scope", "path", "size_bytes", "resolution", "width", "height",
           "codec", "bitrate_kbps", "runtime_min", "hdr", "audio_tracks", "subtitle_tracks", "external_subs",
           "extra_files", "has_nfo", "has_artwork", "copy_badges", "edition", "partial_hash", "full_hash"]


def _cell(v):
    """Text from a file name can look like a formula, and a spreadsheet would run that.

    In many countries it also starts a new cell at every semicolon.
    """
    if not isinstance(v, str):
        return v
    v = re.sub(r'([;\t\r\n][\s"]*)(?=[=+\-@])', r"\1'", v)
    return "'" + v if v.startswith(("\t", "\r")) or v.lstrip(' "').startswith(("=", "+", "-", "@")) else v


def write_csv(path: str, groups: list[DupGroup], selected: dict[str, bool] | None = None,
              scopes: dict[str, str] | None = None) -> int:
    """Write one row per copy. ``selected``/``scopes`` are keyed by path key. Returns rows written."""
    from . import paths
    selected = selected or {}
    scopes = scopes or {}
    rows = 0
    with open(path, "w", newline="", encoding="utf-8-sig", errors="surrogateescape") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for g in groups:
            for c in g.copies:
                v = c.video
                m = v.media
                k = paths.key(v.path)
                w.writerow([_cell(x) for x in (
                    g.gid, g.title, "TV" if g.kind == "episode" else "Movie", "; ".join(g.badges),
                    " ".join(g.notes), len(g.copies), g.reclaimable,
                    c.suggestion or "", c.reason, "yes" if selected.get(k) else "no",
                    scopes.get(k, "file"), v.path, v.size,
                    m.res_label if m else "", m.width if m else "", m.height if m else "",
                    (m.codec or "") if m else "",
                    round(m.bitrate / 1000) if m and m.bitrate else "",
                    round(m.duration_s / 60, 1) if m and m.duration_s else "",
                    (m.hdr or "SDR") if m and m.ok else "",
                    m.audio_tracks if m else "", m.sub_tracks if m else "", v.ext_subs,
                    len(v.extras), "yes" if v.has_nfo else "no", "yes" if v.has_art else "no",
                    "; ".join(c.badges), (v.parsed.edition or "") if v.parsed else "",
                    v.phash or "", v.fhash or "",
                )])
                rows += 1
    return rows
