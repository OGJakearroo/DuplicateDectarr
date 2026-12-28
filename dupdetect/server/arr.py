"""Radarr and Sonarr: which files they track, and the movie or show those belong to.
Seerr (also Jellyseerr and Overseerr), read-only: who requested what.

Only GET requests are made, except by ``add``, ``change``, ``rescan`` and ``tag``, when the user fixes a title on the
Untracked page, and by ``worsen``, ``take_in`` and ``search``, when the user asks for a new copy on the No sound page.
Paths are as those apps see them and need translating (``to_local``, ``to_remote``).
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from typing import Callable, Iterable

from ..engine import parsing
from ..engine.ioutil import Cancelled
from ..engine.normalize import normalize_title

NAMES = {"radarr": "Radarr", "sonarr": "Sonarr", "seerr": "Seerr"}
DECLINED = 3        # a request in Seerr
MARK = "duplicatedectarr"     # tag for the titles this app added
MAX_REPLY = 128 * 1024 * 1024
MAX_VALUES = 8_000_000      # in one answer: each takes far more memory than the few bytes it can be written in
MAX_WAIT = 300.0    # seconds for a whole answer, however slowly it comes in
PAUSE = 3.0         # seconds between looks at what Radarr or Sonarr is doing


class ArrError(Exception):
    pass


class ArrRefused(ArrError):
    """The app works, but not for this one thing."""


class ArrUnsure(ArrError):
    """It stopped answering while adding something, so that may or may not have worked."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the API key to another address."""

    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def check_url(url: str) -> str:
    """The address without trailing slash; ValueError if it can't be one."""
    try:
        u = urllib.parse.urlsplit(url.strip())
        good = (u.scheme in ("http", "https") and u.hostname and u.port != 0
                and not (u.username or u.password or u.query or u.fragment))
    except ValueError:              # e.g. a port that isn't a number
        good = False
    if not good:
        raise ValueError("The address should look like http://192.168.1.10:7878")
    return url.strip().rstrip("/")


class Arr:
    def __init__(self, conn: dict, timeout: float = 30.0, stopped: Callable[[], bool] = lambda: False) -> None:
        self.stopped = stopped
        self.type = conn["type"]
        self.app = NAMES[self.type]
        self.url = check_url(conn["url"])
        self._key = conn["api_key"]
        self.timeout = timeout

    def get(self, what: str, **params):
        return self._call(what + (f"?{urllib.parse.urlencode(params)}" if params else ""))

    def _call(self, what: str, body: dict | None = None, method: str | None = None):
        """GET, or POST if there is a body.

        In a thread of its own, that is given up on if need be: the time-out of a connection is only about one
        piece of the answer. Something that was sent is waited for, because it may have worked.
        """
        box: list[tuple] = []

        def ask() -> None:
            try:
                box.append((self._ask(what, body, method), None))
            except BaseException as e:
                box.append((None, e))
        t = threading.Thread(target=ask, name="ask", daemon=True)
        end = time.monotonic() + MAX_WAIT
        t.start()
        while True:
            t.join(0.25)
            if not t.is_alive():
                break
            if body is None and self.stopped():
                raise Cancelled()
            if time.monotonic() > end:
                raise ArrError(f"{self.app} did not answer in time")
        answer, problem = box[0]
        if problem:
            raise problem
        return answer

    def _ask(self, what: str, body: dict | None, method: str | None):
        req = urllib.request.Request(
            f"{self.url}/api/{'v1' if self.type == 'seerr' else 'v3'}/{what}",
            data=None if body is None else json.dumps(body).encode(), method=method,
            headers={"X-Api-Key": self._key, "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with _opener.open(req, timeout=self.timeout) as r:
                body = self._read(r)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ArrError(f"{self.app} did not accept the API key") from None
            if 300 <= e.code < 400:
                raise ArrError(f"This address redirects to {e.headers.get('Location', 'another one')}. "
                               "Enter that address instead") from None
            raise ArrRefused(f"{self.app} answered with error {e.code}" + (_why(e) if body is not None else "")) from None
        except (urllib.error.URLError, OSError) as e:
            why = getattr(e, "reason", e)
            if isinstance(why, (TimeoutError, socket.timeout)):
                raise ArrError(f"{self.app} did not answer in time") from None
            raise ArrError(f"{self.app} can't be reached: {getattr(why, 'strerror', None) or why}") from None
        except http.client.IncompleteRead:
            raise ArrError(f"{self.app} broke off its answer") from None
        except (http.client.HTTPException, ValueError, OverflowError):      # something else listens there
            raise ArrError(f"The answer doesn't come from {self.app}. Check the address") from None
        if sum(map(body.count, (b"[", b"{", b","))) > MAX_VALUES:
            raise ArrError(f"The answer from {self.app} is too large")
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise ArrError(f"The answer doesn't come from {self.app}. Check the address") from None

    def _read(self, r: http.client.HTTPResponse) -> bytes:
        """The whole answer, unless ``_call`` has given up on it."""
        if len(r.headers.get_all("Content-Length") or []) > 1:      # Python 3.15.3 just takes one of them (CVE-2026-147483)
            raise ArrError(f"The answer doesn't come from {self.app}. Check the address")
        out, end = bytearray(), time.monotonic() + MAX_WAIT
        while piece := r.read1(1 << 18):
            out += piece
            if len(out) > MAX_REPLY:
                raise ArrError(f"The answer from {self.app} is too large")
            if time.monotonic() > end:
                raise ArrError(f"{self.app} did not answer in time")
        if r.length:
            raise ArrError(f"{self.app} broke off its answer")
        return bytes(out)

    def version(self) -> str:
        if self.type == "seerr":
            s = self.get("status")
            if not isinstance(s, dict) or "commitTag" not in s:
                raise ArrError("This is something else, not Seerr")
            return str(s.get("version", ""))
        s = self.get("system/status")
        app = s.get("appName") if isinstance(s, dict) else None
        if app != self.app:
            raise ArrError(f"This is {app or 'something else'}, not {self.app}")
        return str(s.get("version", ""))

    def tracked(self, before: dict | None = None, step: Callable[[int, int], None] | None = None,
                known: Callable[[str], bool] = lambda p: False) -> dict:
        """{"files": [{"path", "title", "kind", "ids", "numbers"}], "series": {...}}, or from Seerr
        {"files": [], "requests": [{"kind", "ids", "by", "when", "seasons"}]}.

        ``before``: the previous answer. ``known``: is this path (as the app sees it) in the library?
        """
        try:
            if self.type == "seerr":
                return {"files": [], "requests": self._requests()}
            return self._radarr() if self.type == "radarr" else self._sonarr(before or {}, step, known)
        except (KeyError, TypeError, AttributeError) as e:
            raise ArrError(f"Unexpected answer from {self.app} ({e.__class__.__name__}: {e})") from e

    def _requests(self, per_page: int = 250) -> list[dict]:
        out = []
        for skip in range(0, 200_000, per_page):
            found = self.get("request", take=per_page, skip=skip, filter="all")["results"]
            for r in found:
                user, ids = r.get("requestedBy") or {}, _ids(r.get("media") or {}, "tmdb", "tvdb")
                name = next((user[k] for k in ("displayName", "username", "jellyfinUsername", "plexUsername")
                             if user.get(k)), None)
                if name and ids and r.get("status") != DECLINED:
                    out.append({"kind": "movie" if r["type"] == "movie" else "episode", "ids": ids, "user": user.get("id"),
                                "by": name.split("@")[0] or name,       # without a name, Seerr shows the mail address
                                "full": name,                           # and makes the tag from all of it
                                "when": r.get("createdAt"),
                                "seasons": sorted(s["seasonNumber"] for s in r.get("seasons") or [])})
            if len(found) < per_page:
                break
        return out

    def _radarr(self) -> dict:
        files, titles = [], []
        for m in self.get("movie", excludeLocalCovers="true"):
            titles.append(_titles(m, "movie", "tmdb", [m.get("originalTitle"), *(
                t.get("title") for t in m.get("alternateTitles") or [])]))
            f = m.get("movieFile") or {}
            p = f.get("path") or (f"{m['path'].rstrip('/')}/{f['relativePath']}" if f.get("relativePath") else None)
            if p:
                files.append({"path": p, "title": _title(m), "kind": "movie", "ids": _ids(m, "tmdb", "imdb")})
        return {"files": files, "titles": [t for t in titles if t]}

    def _sonarr(self, before: dict, step: Callable[[int, int], None] | None, known: Callable[[str], bool]) -> dict:
        """Two calls per show, but only for shows whose files changed since the last time.

        Renaming files changes neither their number nor their size, so the old names must still exist.
        """
        old, new = before.get("series") or {}, {}
        shows = self.get("series")
        # A title for one season only has its own episode numbers: "Show 2" E05 is S02E05
        titles = [_titles(s, "episode", "tvdb", [t.get("title") for t in s.get("alternateTitles") or [] if all(
            t.get(k) in (None, -1) for k in ("seasonNumber", "sceneSeasonNumber"))]) for s in shows]
        for n, s in enumerate(shows):
            if step:
                step(n, len(shows))
            st = s.get("statistics") or {}
            sig = [s["path"], st.get("episodeFileCount"), st.get("sizeOnDisk")]
            if st.get("episodeFileCount") == 0:
                continue
            prev = old.get(str(s["id"]))
            # An answer saved by an older version has a list of paths here
            same = (prev and prev[0] == sig and None not in sig and isinstance(prev[1], dict)
                    and all(map(known, prev[1])))
            found = prev[1] if same else self._episode_files(s["id"])
            new[str(s["id"])] = [sig, found, _title(s), _ids(s, "tvdb", "imdb", "tmdb")]
        return {"series": new, "titles": [t for t in titles if t],
                "files": [{"path": p, "title": title, "kind": "episode", "ids": ids, "numbers": numbers}
                          for _, found, title, ids in new.values() for p, numbers in found.items()]}

    def _episode_files(self, series: int) -> dict[str, list | None]:
        """Path -> [season, [episodes], episode title] as Sonarr has them, or None if it doesn't say."""
        files = {f["id"]: f["path"] for f in self.get("episodefile", seriesId=series) if f.get("path")}
        episodes = defaultdict(list)
        for e in self.get("episode", seriesId=series) if files else []:
            if e.get("episodeFileId") in files:
                episodes[e["episodeFileId"]].append((e["seasonNumber"], e["episodeNumber"], e.get("title") or ""))
        out: dict[str, list | None] = {}
        for i, p in files.items():
            eps = sorted(episodes[i])
            one_season = len({s for s, _, _ in eps}) == 1
            out[p] = [eps[0][0], [n for _, n, _ in eps], eps[0][2] if len(eps) == 1 else ""] if one_season else None
        return out


    # --- adding and correcting titles ---------------------------------------------------------
    def choices(self) -> dict:
        """What there is to choose from when adding a title, and what is there already."""
        movie = self.type == "radarr"
        try:
            have = self.get("movie", excludeLocalCovers="true") if movie else self.get("series")
            profiles = [{"id": p["id"], "name": p["name"]} for p in self.get("qualityprofile")]
            used = Counter(x.get("qualityProfileId") for x in have)
            available = Counter(x["minimumAvailability"] for x in have if x.get("minimumAvailability")).most_common(1)
            return {"profiles": profiles,
                    "profile": max(profiles, key=lambda p: used[p["id"]])["id"] if profiles else None,
                    "tags": {t["label"]: t["id"] for t in self.get("tag")},
                    "roots": [r["path"].rstrip("/") for r in self.get("rootfolder")],
                    "folders": Counter(_fold(x["path"].rstrip("/")) for x in have if x.get("path")),
                    "titles": {str(x.get("tmdbId" if movie else "tvdbId")): x for x in have},
                    "available": available[0][0] if available else "released"}
        except (KeyError, TypeError, AttributeError) as e:
            raise ArrError(f"Unexpected answer from {self.app} ({e.__class__.__name__}: {e})") from e

    def find(self, main_id: str) -> dict:
        """The movie with this TMDb ID, or the show with this TVDB ID."""
        kind = "tmdbId" if self.type == "radarr" else "tvdbId"
        found = self.get("movie/lookup/tmdb", tmdbId=main_id) if self.type == "radarr" else \
            self.get("series/lookup", term=f"tvdb:{main_id}")
        for x in found if isinstance(found, list) else [found]:
            if isinstance(x, dict) and str(x.get(kind)) == main_id and x.get("title"):
                return x
        raise ArrRefused(f"{self.app} finds nothing with {'TMDb' if kind == 'tmdbId' else 'TVDB'} ID {main_id}")

    def tag(self, label: str) -> int:
        return self._call("tag", {"label": label})["id"]

    def add(self, found: dict, folder: str, *, profile: int, tags: list[int], monitor: bool, season_folder: bool,
            available: str) -> int:
        """Add what ``find`` gave, with the folder it is in already. Nothing is searched for.

        Without ``monitor`` nothing is ever downloaded for it either: other apps, such as Huntarr, only
        look for what is monitored.
        """
        body = {**found, "path": folder, "qualityProfileId": profile, "tags": tags, "monitored": monitor}
        for k in ("id", "rootFolderPath"):
            body.pop(k, None)
        if self.type == "radarr":
            body |= {"minimumAvailability": available,
                     "addOptions": {"monitor": "movieOnly" if monitor else "none", "searchForMovie": False}}
        else:
            body |= {"seasonFolder": season_folder, "monitorNewItems": "all" if monitor else "none",
                     "seasons": [{**s, "monitored": monitor and bool(s.get("monitored"))} for s in found.get("seasons") or []],
                     "addOptions": {"monitor": "existing" if monitor else "none", "searchForMissingEpisodes": False,
                                    "searchForCutoffUnmetEpisodes": False}}
        try:
            return self._call("movie" if self.type == "radarr" else "series", body)["id"]
        except ArrRefused:
            raise
        except (ArrError, KeyError, TypeError) as e:
            raise ArrUnsure(str(e) if isinstance(e, ArrError) else f"Unexpected answer from {self.app}") from e

    def _kind(self) -> str:
        return "movie" if self.type == "radarr" else "series"

    def one(self, i: int) -> dict:
        x = self.get(f"{self._kind()}/{i}")
        if not isinstance(x, dict) or x.get("id") != i or not x.get("path"):
            raise ArrError(f"Unexpected answer from {self.app}")
        return x

    def change(self, x: dict, folder: str, tags: list[int]) -> None:
        """Give what ``one`` gave another folder and other tags. The app is told not to move any files."""
        body = {**x, "path": folder, "tags": tags}
        body.pop("rootFolderPath", None)
        try:
            self._call(f"{self._kind()}/{x['id']}?moveFiles=false", body, "PUT")
        except ArrRefused:
            raise
        except ArrError as e:
            raise ArrUnsure(str(e)) from e

    def rescan(self, i: int) -> None:
        """Look for files in the folder of this movie or show again."""
        self._call("command", {"name": "RescanMovie", "movieId": i} if self.type == "radarr" else
                   {"name": "RescanSeries", "seriesId": i})

    def episodes(self, i: int) -> dict[tuple[int, int] | str, bool]:
        """(season, episode), and also the date it was on TV -> does it have a file? A date: do all of that day?"""
        out: dict[tuple[int, int] | str, bool] = {}
        for e in self.get("episode", seriesId=i):
            out[e["seasonNumber"], e["episodeNumber"]] = bool(e.get("hasFile"))
            if e.get("airDate"):
                out[e["airDate"]] = out.get(e["airDate"], True) and bool(e.get("hasFile"))
        return out

    def file_paths(self, i: int) -> list[str]:
        found = self.get("moviefile", movieId=i) if self.type == "radarr" else self.get("episodefile", seriesId=i)
        return [f["path"] for f in found if f.get("path")]

    def reading(self) -> bool:
        """Is it still looking up titles or going through their files?"""
        return any(c.get("status") in ("queued", "started") and re.match("(Refresh|Rescan)(Series|Movie)", c.get("name", ""))
                   for c in self.get("command"))

    def file_count(self, i: int) -> int:
        return len(self.get("moviefile", movieId=i) if self.type == "radarr" else self.get("episodefile", seriesId=i))

    # --- a new copy of a file it has ----------------------------------------------------------
    def below(self) -> dict[int, tuple[str, dict | None, bool]]:
        """Quality profile -> its name, a quality below all that it accepts, and does it allow upgrades?"""
        out = {}
        for p in self.get("qualityprofile"):
            low = p["items"][0] if p["items"] and not p["items"][0]["allowed"] else None       # from low to high
            out[p["id"]] = p["name"], low and (low.get("quality") or low["items"][0]["quality"]), bool(p["upgradeAllowed"])
        return out

    def worsen(self, i: int, path: str, quality: dict) -> None:
        """Say that a file has this quality, so that any normal copy is better. The file itself isn't touched."""
        what = f"{'moviefile' if self.type == 'radarr' else 'episodefile'}/{i}"
        f = self.get(what)
        if _fold(f["path"]) != _fold(path):
            raise ArrRefused(f"{self.app} tracks another file for it by now")
        if f["quality"]["quality"]["id"] != quality["id"]:
            self._call(what, {**f, "quality": _quality(quality)}, "PUT")

    def take_in(self, path: str, i: int, episodes: list[int], quality: dict) -> int:
        """Track a file that is in the right folder, although it has no sound. It stays where it is."""
        f = {"path": path, "folderName": path.split("/")[-2], "quality": _quality(quality), "releaseGroup": "", "indexerFlags": 0,
             "languages": [{"id": 0, "name": "Unknown"}]}
        f |= {"movieId": i} if self.type == "radarr" else {
            "seriesId": i, "episodeIds": episodes, "releaseType": "singleEpisode" if len(episodes) == 1 else "multiEpisode"}
        return self._call("command", {"name": "ManualImport", "importMode": "auto", "files": [f]})["id"]

    def search(self, i: int, episodes: list[int]) -> int:
        return self._call("command", {"name": "MoviesSearch", "movieIds": [i]} if self.type == "radarr" else
                          {"name": "EpisodeSearch", "episodeIds": episodes})["id"]

    def outcome(self, command: int) -> str | None:
        """How a command ended, or None if it is still busy."""
        status = self.get(f"command/{command}").get("status")
        return None if status in ("queued", "started") else "failed" if status in ("failed", "aborted", "cancelled", "orphaned") else "completed"

    def grabbed(self, i: int, episodes: list[int]) -> dict[int, str]:
        """Every download it ever started for this: number in its history -> name of the release."""
        found = self.get("history/movie", movieId=i) if self.type == "radarr" else self.get("history/series", seriesId=i)
        return {h["id"]: h.get("sourceTitle") or "a new copy" for h in found
                if h.get("eventType") == "grabbed" and (self.type == "radarr" or h.get("episodeId") in episodes)}

    def coming(self) -> set[int]:
        """The movies or episodes it is downloading now."""
        return {x["movieId" if self.type == "radarr" else "episodeId"] for x in self.get("queue/details")
                if x.get("movieId" if self.type == "radarr" else "episodeId")}


def _quality(q: dict) -> dict:
    return {"quality": q, "revision": {"version": 1, "real": 0, "isRepack": False}}


def _why(e: urllib.error.HTTPError) -> str:
    """What was wrong with what we sent: [{"errorMessage": ...}] or {"message": ...}."""
    out, end = b"", time.monotonic() + 10
    try:
        while len(out) < 100_000 and time.monotonic() < end and (piece := e.read1(100_000)):
            out += piece
        d = json.loads(out)
        texts = [x.get("errorMessage") for x in d] if isinstance(d, list) else [d.get("message")]
        return "".join(f": {t}" for t in texts if t)[:500]
    except (ValueError, AttributeError, OSError, RecursionError, http.client.HTTPException):
        return ""


def _title(x: dict) -> str:
    title, year = x.get("title") or "?", x.get("year")
    return title if not year or title.endswith(f"({year})") else f"{title} ({year})"


def same_title(a: str, names: Iterable[str]) -> bool:
    return bool(_spellings(a) & set().union(*map(_spellings, names)))


_YEAR_AT_END = re.compile(r"\s*\(?\b(?:19|20)\d\d\)?\s*$")


def _spellings(title: str) -> set[str]:
    """The title in the form names are compared in, with and without the years at its end.

    A tag such as {tvdb-55} isn't part of it: many folders have one.
    """
    title = parsing._PLEX_EDITION_RE.sub(" ", parsing._ID_TAG_RE.sub(" ", title[:300])).strip()
    out = set()
    while title:
        out.add(normalize_title(title))
        shorter = _YEAR_AT_END.sub("", title)
        if shorter == title:
            break
        title = shorter
    return out - {""}


def differs(found: dict, names: Iterable[str], years: Iterable[int], known_to: str | None = None) -> str | None:
    """Is this another movie or show than the files are? An .nfo file can have the wrong ID.

    ``known_to``: the app that has it already.
    """
    theirs = [found.get("title"), found.get("originalTitle"), *(t.get("title") for t in found.get("alternateTitles") or [])]
    same = set().union(*(_spellings(str(t)) for t in theirs if t)) & set().union(*map(_spellings, names))
    year, both = found.get("year"), [y for y in (found.get("year"), found.get("secondaryYear")) if y]
    off = [min(abs(y - z) for z in both) for y in years] if both else []
    # A year in the title itself tells it apart from another one with the same name, so then all have to fit
    if same and (not any(off) if f"({year})" in found["title"] else min(off, default=0) <= 1):
        return None
    return f"The ID in the .nfo file or file name belongs to {_title(found)}" + (
        f", but the files look like something else. If the ID is right, set the folder in {known_to} yourself" if known_to
        else ". If that is right, add it there yourself")


def user_tag(user: int, name: str, tags: Iterable[str]) -> str:
    """The tag that Seerr gives this user's requests: 3-robin, or 3 - robin if an older version made it.

    Seerr goes by the number alone. After Seerr was set up again, old tags with that number can be
    someone else's, so here the name has to fit as well. User 1 is the owner, often called admin.
    """
    def slug(s: str) -> str:
        s = "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))
        return re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "", re.sub(r"\s+", "-", s.casefold()))).strip("-")
    want = slug(name)
    for label in tags:
        m = re.fullmatch(r"(\d+) ?- ?(.+)", label)
        if m and int(m[1]) == user and (slug(m[2]) == want or (user == 1 and slug(m[2]) == "admin")):
            return label
    return f"{user}-{want}" if want else str(user)


def _titles(x: dict, kind: str, main_id: str, others: list) -> dict | None:
    """Every name of a movie or show, in the form names are compared in."""
    if not x.get(f"{main_id}Id"):
        return None
    names = {normalize_title(str(t)) for t in [x.get("title"), *others] if t}
    return {"as": f"{kind}:{main_id}:{x[f'{main_id}Id']}", "kind": kind, "title": _title(x),
            "names": sorted(n for n in names if n),
            "years": sorted({y for y in (x.get("year"), x.get("secondaryYear")) if y}),
            "ids": _ids(x, "tmdb", "imdb", "tvdb")}


class Titles:
    """Which movie or show a file is, going by its name. Only if exactly one fits."""

    def __init__(self, titles: Iterable[dict]) -> None:
        self._by_name: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
        for t in titles:
            for n in t["names"]:
                self._by_name[t["kind"], n][t["as"]] = t

    def find(self, parsed, ids: dict[str, str]) -> str | None:
        if not parsed or not parsed.norm_title or parsed.country:
            return None
        fits = []
        for t in self._by_name.get((parsed.kind, parsed.norm_title), {}).values():
            if any(t["ids"].get(k, v) != v for k, v in ids.items()):
                continue
            # Radarr's own rule: a movie needs one of its years. A show often has none in its name
            if parsed.year not in t["years"] if parsed.kind == "movie" or parsed.year else False:
                continue
            fits.append(t["as"])
        return fits[0] if len(fits) == 1 else None


def _ids(x: dict, *kinds: str) -> dict[str, str]:
    return {k: str(x[f"{k}Id"]) for k in kinds if x.get(f"{k}Id")}


# --- Paths ---------------------------------------------------------------------------------

def to_local(p: str, mappings: list[dict]) -> str:
    """Translate a path with the most specific mapping; unchanged if none applies."""
    best = None
    for m in mappings:
        r = m["remote"].rstrip("/")
        if (p == r or p.startswith(r + "/")) and (best is None or len(r) > len(best[0])):
            best = (r, m["local"].rstrip("/"))
    return best[1] + p[len(best[0]):] if best else p


def to_remote(p: str, mappings: list[dict]) -> str:
    """The opposite of ``to_local``."""
    return to_local(p, [{"remote": m["local"], "local": m["remote"]} for m in mappings])


def _fold(p: str) -> str:
    return unicodedata.normalize("NFC", p).casefold()


class Names:
    """Finds a path among the library's files, also when it is written a little differently.

    Radarr may see the share over SMB, where Heat and HEAT are the same. A tracked file that isn't
    recognised would lose its protection.
    """

    def __init__(self, files: Iterable[str]) -> None:
        self.exact = set(files)
        self._folded: dict[str, str] | None = None

    def find(self, p: str) -> str | None:
        if p in self.exact:
            return p
        if self._folded is None:
            self._folded = {_fold(x): x for x in self.exact}
        return self._folded.get(_fold(p))


def detect_mappings(remote: list[str], local: Iterable[str]) -> list[dict]:
    """Find the mappings by looking for the same folder and file names in the library."""
    by_tail: dict[tuple, list[list[str]]] = defaultdict(list)
    for p in local:
        parts = p.split("/")
        by_tail[tuple(parts[-2:])].append(parts)
    votes: Counter = Counter()
    for p in remote[::max(1, len(remote) // 500)]:
        rp = p.split("/")
        for lp in by_tail.get(tuple(rp[-2:]), [])[:5]:
            n = 2
            while n < min(len(rp), len(lp)) - 1 and rp[-1 - n] == lp[-1 - n]:
                n += 1
            votes["/".join(rp[:-n]) or "/", "/".join(lp[:-n]) or "/"] += 1
    best: dict[str, tuple[str, int]] = {}
    for (r, l), n in votes.most_common():
        best.setdefault(r, (l, n))
    total = sum(n for _, n in best.values())
    return [{"remote": r, "local": l} for r, (l, n) in best.items() if n >= total * 0.05]
