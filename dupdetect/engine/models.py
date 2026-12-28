"""Data classes shared by the engine and the GUI."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class ParsedName:
    kind: str = "unknown"            # "movie", "episode" or "unknown"
    title: str | None = None         # movie title or show name, as parsed
    norm_title: str | None = None
    year: int | None = None
    season: int | None = None
    episodes: tuple[int, ...] = ()
    date: str | None = None          # daily shows
    edition: str | None = None
    country: str | None = None
    part: int | None = None          # CD1/CD2, Part 1/Part 2
    episode_title: str | None = None
    other: tuple[str, ...] = ()
    ids: dict[str, str] = field(default_factory=dict)   # from {imdb-tt..} style tags

    def to_json(self) -> dict:
        d = asdict(self)
        d["episodes"] = list(self.episodes)
        d["other"] = list(self.other)
        return d

    @classmethod
    def from_json(cls, d: dict) -> "ParsedName":
        d = dict(d)
        d["episodes"] = tuple(d.get("episodes") or ())
        d["other"] = tuple(d.get("other") or ())
        return cls(**d)

    @property
    def matchable(self) -> bool:
        if not self.norm_title:
            return False
        if self.kind == "episode":
            return bool(self.episodes) or bool(self.date)
        return self.kind == "movie"


@dataclass
class MediaFacts:
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    video_bitrate: int | None = None
    overall_bitrate: int | None = None
    hdr: str | None = None
    bit_depth: int | None = None
    audio_tracks: int = 0
    sub_tracks: int = 0
    audio_desc: str = ""
    container: str | None = None
    error: str | None = None
    truncated: bool = False     # the file ends before its contents do, e.g. an unfinished download
    ver: int = 0                # MEDIA_VERSION of media.py when this was read

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict) -> "MediaFacts":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.width) and bool(self.height)

    @property
    def own_video_bitrate(self) -> int | None:
        """The bitrate of the video track, unless it can't be true: a re-encoded file often still
        carries the number of its source, which is higher than that of the whole file."""
        if self.video_bitrate and self.overall_bitrate and self.video_bitrate > self.overall_bitrate * 1.02:
            return None
        return self.video_bitrate

    @property
    def bitrate(self) -> int | None:
        return self.own_video_bitrate or self.overall_bitrate

    @property
    def res_tier(self) -> int:
        """Resolution class. Uses width too, so a 1920x800 scope encode is 1080p."""
        if not self.width or not self.height:
            return -1
        h = max(self.height, round(self.width * 9 / 16))
        for tier, min_h in ((6, 4000), (5, 1900), (4, 1300), (3, 950), (2, 650), (1, 400)):
            if h >= min_h:
                return tier
        return 0

    @property
    def res_label(self) -> str:
        return {6: "4320p", 5: "2160p", 4: "1440p", 3: "1080p", 2: "720p", 1: "SD", 0: "Low", -1: "?"}[self.res_tier]


@dataclass
class ExtraFile:
    path: str
    size: int
    kind: str   # "nfo", "subtitle", "image", "other"


@dataclass
class VideoFile:
    path: str
    size: int
    mtime_ns: int
    root: str
    parsed: ParsedName | None = None
    ids: dict[str, str] = field(default_factory=dict)       # movie IDs, or show IDs for episodes
    ep_ids: dict[str, str] = field(default_factory=dict)    # episode-level IDs from an episode .nfo
    known_as: str | None = None     # the movie or show this is, from Radarr's or Sonarr's list of titles
    nfo_season: int | None = None
    nfo_episode: int | None = None
    nfo_path: str | None = None
    show_nfo_path: str | None = None
    added: str | None = None        # when it came into the library, according to its .nfo
    extras: list[ExtraFile] = field(default_factory=list)
    folder_art: list[ExtraFile] = field(default_factory=list)  # poster.jpg etc. when it is the folder's only video
    media: MediaFacts | None = None
    phash: str | None = None
    fhash: str | None = None
    file_id: tuple[int, int] | None = None   # (volume serial, file index) when the server reports it
    listed_id: tuple[int, int] | None = None    # the same, from the folder listing (Linux)
    issues: list[str] = field(default_factory=list)

    @property
    def has_nfo(self) -> bool:
        return self.nfo_path is not None or any(e.kind == "nfo" for e in self.extras)

    @property
    def has_art(self) -> bool:
        return any(e.kind == "image" for e in self.extras) or any(e.kind == "image" for e in self.folder_art)

    @property
    def ext_subs(self) -> int:
        return sum(1 for e in self.extras if e.kind == "subtitle")

    @property
    def extras_size(self) -> int:
        return sum(e.size for e in self.extras)


@dataclass
class ScanIssue:
    path: str
    problem: str
    kind: str = "error"   # "error", "skipped", "warning"
