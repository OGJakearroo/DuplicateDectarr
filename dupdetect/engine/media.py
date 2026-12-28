"""Read video metadata with pymediainfo, reading as little of the file as possible.

pymediainfo is given a file object rather than a path. That lets us use
extended-length paths, report progress to the stall watchdog, and cap how
much is read: MediaInfo otherwise keeps reading (64 MB+) until it is
"finished". We first allow 1 MB, which covers MKV/MP4/AVI headers, and only
retry with a larger budget if essential fields are missing.
"""
from __future__ import annotations

import io

from . import paths
from .ioutil import Watch
from .models import MediaFacts

CODEC_LABELS = [
    ("av1", "AV1"), ("hevc", "HEVC"), ("h265", "HEVC"), ("vp9", "VP9"), ("avc", "H.264"), ("h264", "H.264"),
    ("vc-1", "VC-1"), ("vc1", "VC-1"), ("mpeg-4 visual", "MPEG-4"), ("xvid", "MPEG-4"), ("divx", "MPEG-4"),
    ("mpeg video", "MPEG-2"), ("mpeg-2", "MPEG-2"), ("wmv", "WMV"), ("vp8", "VP8"), ("realvideo", "RealVideo"),
]
# Spec: AV1/HEVC over H.264 over older codecs.
CODEC_TIER = {"AV1": 3.0, "HEVC": 3.0, "VP9": 2.5, "H.264": 2.0, "VC-1": 1.0, "MPEG-4": 1.0, "MPEG-2": 1.0,
              "WMV": 1.0, "VP8": 1.0, "RealVideo": 0.5}


def codec_label(fmt: str | None) -> str | None:
    if not fmt:
        return None
    f = fmt.lower()
    for needle, label in CODEC_LABELS:
        if needle in f:
            return label
    return fmt


def codec_tier(label: str | None) -> float:
    return CODEC_TIER.get(label or "", 0.0)


class _BudgetReader(io.RawIOBase):
    """File wrapper that reports EOF after ``budget`` bytes per region read."""

    def __init__(self, f, budget: int, watch: Watch) -> None:
        super().__init__()
        self.f = f
        self.budget = budget
        self.region = 0
        self.watch = watch
        self.mode = "rb"
        self.total = 0
        self.seeks = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        if self.region >= self.budget:
            return b""
        if n is None or n < 0:
            n = self.budget - self.region
        n = min(n, self.budget - self.region)
        data = self.f.read(n)
        self.region += len(data)
        self.total += len(data)
        self.watch.tick(len(data))
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        pos = self.f.seek(offset, whence)
        if whence == 0 and offset != 0:
            # MediaInfo asked to jump (e.g. MP4 moov atom at the end). Fresh budget,
            # but at most a few jumps.
            self.seeks += 1
            if self.seeks <= 4:
                self.region = 0
        self.watch.tick()
        return pos

    def tell(self) -> int:
        return self.f.tell()


def _hdr_label(v: dict) -> str | None:
    fmt = " ".join(str(v.get(k) or "") for k in ("hdr_format", "hdr_format_commercial", "hdr_format_compatibility"))
    fl = fmt.lower()
    if "dolby vision" in fl:
        return "Dolby Vision"
    if "hdr10+" in fl or "2094" in fl:
        return "HDR10+"
    if "2086" in fl or "hdr10" in fl:
        return "HDR10"
    tc = str(v.get("transfer_characteristics") or "").lower()
    if "pq" in tc or "2084" in tc:
        return "HDR10"
    if "hlg" in tc or "arib std-b67" in tc:
        return "HLG"
    return None


# Bump when more is read from the files, so that they are read again.
MEDIA_VERSION = 1


def facts_from_mediainfo(mi, file_size: int) -> MediaFacts:
    general = next((t.to_data() for t in mi.tracks if t.track_type == "General"), {})
    videos = [t.to_data() for t in mi.tracks if t.track_type == "Video"]
    audios = [t.to_data() for t in mi.tracks if t.track_type == "Audio"]
    texts = [t.to_data() for t in mi.tracks if t.track_type == "Text"]
    v = videos[0] if videos else {}

    def num(x):
        try:
            return int(float(str(x).split(" / ")[0]))
        except (TypeError, ValueError):
            return None

    duration_ms = num(general.get("duration")) or num(v.get("duration"))
    duration_s = duration_ms / 1000 if duration_ms else None
    overall = num(general.get("overall_bit_rate"))
    if not overall and duration_s:
        overall = int(file_size * 8 / duration_s)
    audio_desc = []
    for a in audios[:6]:
        ch = a.get("channel_s") or a.get("channels")
        audio_desc.append(f"{a.get('format') or '?'}{f' {ch}ch' if ch else ''}")
    return MediaFacts(
        duration_s=duration_s,
        width=num(v.get("width")),
        height=num(v.get("height")),
        codec=codec_label(v.get("format") or v.get("codec_id")),
        video_bitrate=num(v.get("bit_rate")),
        overall_bitrate=overall,
        hdr=_hdr_label(v) if v else None,
        bit_depth=num(v.get("bit_depth")),
        audio_tracks=len(audios),
        sub_tracks=len(texts),
        audio_desc=", ".join(audio_desc),
        container=general.get("format"),
        error=None if videos else "No video track found",
        truncated=str(general.get("istruncated") or general.get("is_truncated") or "").casefold() == "yes",
        ver=MEDIA_VERSION,
    )


def probe(path: str, size: int, watch: Watch, budgets_mb: list[int] | None = None) -> MediaFacts:
    """Media facts for one file. Runs inside ioutil.run_io (may block on the network)."""
    from pymediainfo import MediaInfo

    budgets = [max(1, int(b)) for b in (budgets_mb or [1, 16, 64])]
    facts = MediaFacts(error="Not read")
    for i, mb in enumerate(budgets):
        with open(paths.to_long(path), "rb", buffering=0) as raw:
            reader = _BudgetReader(raw, mb * 1024 * 1024, watch)
            mi = MediaInfo.parse(reader, buffer_size=256 * 1024)
        facts = facts_from_mediainfo(mi, size)
        # Done when the essentials are there. An MP4 whose index ("moov") is bigger than the
        # budget shows the video track but not the audio tracks after it, so a missing audio
        # track also means "read more" (real videos almost always have audio).
        if facts.ok and facts.duration_s and facts.audio_tracks > 0:
            return facts
        if i == len(budgets) - 1 or (mb * 1024 * 1024 >= size):
            break
    if facts.error is None and not facts.ok:
        facts.error = "Could not read the video resolution"
    return facts
