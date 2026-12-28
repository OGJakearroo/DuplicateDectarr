"""Title normalisation used for name matching."""
from __future__ import annotations

import re
import unicodedata

_ROMAN_RE = re.compile(r"^(x{0,3})(ix|iv|v?i{0,3})$")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10}
_TRAILING_THE = re.compile(r",\s*the\s*$", re.IGNORECASE)
_APOSTROPHES = re.compile(r"['’‘`´]")
_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)


def roman_to_int(s: str) -> int | None:
    """Value of a roman numeral from I to XXXIX, else None."""
    s = s.lower()
    if not s or not _ROMAN_RE.match(s):
        return None
    total, prev = 0, 0
    for ch in reversed(s):
        v = _ROMAN_VALUES[ch]
        total = total - v if v < prev else total + v
        prev = max(prev, v)
    return total or None


def strip_accents(s: str) -> str:
    decomposed = unicodedata.normalize("NFKD", s)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def title_tokens(title: str) -> list[str]:
    """Normalised tokens: lower case, no accents or punctuation, & -> and,
    no leading/trailing "The", roman numerals as digits."""
    if not title:
        return []
    trailing_the = bool(_TRAILING_THE.search(title))
    t = strip_accents(title).casefold()
    t = t.replace("&", " and ").replace("+", " and ")
    t = _APOSTROPHES.sub("", t)
    t = _NON_WORD.sub(" ", t)
    tokens = t.split()
    if len(tokens) > 1 and tokens[0] == "the":
        tokens = tokens[1:]
    elif trailing_the and len(tokens) > 1 and tokens[-1] == "the":
        tokens = tokens[:-1]
    out = []
    for tok in tokens:
        n = roman_to_int(tok)
        out.append(str(n) if n is not None else tok)
    return out


def normalize_title(title: str) -> str:
    """Comparison key. Spaces are dropped too, so "Spider-Man" == "Spiderman"."""
    return "".join(title_tokens(title))


_EDITION_CANON = [
    (re.compile(r"director", re.I), "Director's Cut"),
    (re.compile(r"extended|special extended", re.I), "Extended"),
    (re.compile(r"theatrical", re.I), "Theatrical"),
    (re.compile(r"unrated", re.I), "Unrated"),
    (re.compile(r"uncut", re.I), "Uncut"),
    (re.compile(r"uncensored", re.I), "Uncensored"),
    (re.compile(r"final", re.I), "Final Cut"),
    (re.compile(r"ultimate", re.I), "Ultimate"),
    (re.compile(r"imax", re.I), "IMAX"),
    (re.compile(r"remaster", re.I), "Remastered"),
    (re.compile(r"criterion", re.I), "Criterion"),
    (re.compile(r"collector", re.I), "Collector's"),
    (re.compile(r"alternat", re.I), "Alternative Cut"),
    (re.compile(r"special", re.I), "Special Edition"),
    (re.compile(r"fan", re.I), "Fan Edit"),
]


def canonical_edition(raw) -> str | None:
    """Map guessit / Plex edition text to one label. None = standard release."""
    if not raw:
        return None
    if isinstance(raw, (list, tuple)):
        labels = sorted({canonical_edition(r) for r in raw if r} - {None})
        return " + ".join(labels) if labels else None
    raw = str(raw).strip()
    for rx, label in _EDITION_CANON:
        if rx.search(raw):
            return label
    return raw.title()
