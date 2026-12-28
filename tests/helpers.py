from dupdetect.engine import paths
from dupdetect.engine.models import ExtraFile, MediaFacts, VideoFile
from dupdetect.engine.parsing import parse_video_path

GB = 1024 ** 3


def native(p: str) -> str:
    r"""\\nas\media\x as it looks on this platform: /nas/media/x on Linux."""
    return p if paths.WINDOWS else "/" + p.replace("\\", "/").lstrip("/")


ROOT = native("\\\\nas\\media")


def video(rel: str, *, size: float = 4.0, w: int = 1920, h: int = 1080, codec: str = "H.264",
          minutes: float = 120.0, bitrate: int | None = None, hdr: str | None = None, audio: int = 1,
          subs: int = 0, ids: dict | None = None, ep_ids: dict | None = None, phash: str | None = None,
          extras: list[str] | None = None, file_id=None, media: bool = True) -> VideoFile:
    path = paths.join(ROOT, *rel.split("/"))
    parsed = parse_video_path(path)
    size_b = int(size * GB)
    m = None
    if media:
        m = MediaFacts(duration_s=minutes * 60, width=w, height=h, codec=codec,
                       video_bitrate=bitrate, overall_bitrate=bitrate or int(size_b * 8 / (minutes * 60)),
                       hdr=hdr, audio_tracks=audio, sub_tracks=subs)
    v = VideoFile(path=path, size=size_b, mtime_ns=0, root=ROOT, parsed=parsed,
                  ids={**parsed.ids, **(ids or {})}, ep_ids=dict(ep_ids or {}), media=m, phash=phash,
                  file_id=file_id)
    for e in extras or []:
        kind = "nfo" if e.endswith(".nfo") else "subtitle" if e.endswith(".srt") else "image"
        v.extras.append(ExtraFile(paths.join(ROOT, *e.split("/")), 1000, kind))
        if kind == "nfo":
            v.nfo_path = v.extras[-1].path
    return v
