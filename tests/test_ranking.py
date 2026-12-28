from helpers import video

from dupdetect.engine import paths, ranking
from dupdetect.engine.grouping import build_groups
from dupdetect.engine.ranking import path_score


def keeper(*vids):
    (g,) = build_groups(list(vids))
    assert g.keep_index is not None
    return g, g.copies[g.keep_index]


def name(c):
    return paths.name(c.video.path)


def test_resolution_first():
    g, k = keeper(video("M/Film (2001) 1080p.mkv", size=9, codec="HEVC", hdr="HDR10", audio=6),
                  video("M/Film.2001.2160p.mkv", size=5, w=3840, h=2160, codec="H.264"))
    assert name(k) == "Film.2001.2160p.mkv"
    other = next(c for c in g.copies if c is not k)
    assert other.suggestion == "DELETE" and "lower resolution (1080p vs 2160p)" in other.reason


def test_season_folders():
    for n in ("Season 1", "season 01", "S01", "Season 1 (2001)", "Specials", "Staffel 2", "Stagione 1", "Seizoen 3"):
        assert ranking.LIBRARY_SEASON_DIR.match(n), n
    for n in ("Show.S01.1080p", "S01E01", "Seasons", "Series", "Extras"):
        assert not ranking.LIBRARY_SEASON_DIR.match(n), n


def test_a_copy_without_sound_never_wins():
    g, k = keeper(video("M/Film (2001) 2160p.mkv", size=30, w=3840, h=2160, codec="HEVC", hdr="HDR10", audio=0, subs=9),
                  video("M/Film.2001.720p.mkv", size=2, w=1280, h=720))
    assert name(k) == "Film.2001.720p.mkv" and "the others have no sound" in k.reason
    other = next(c for c in g.copies if c is not k)
    assert (other.suggestion, other.reason) == ("DELETE", "Delete: no sound") and "No sound" in other.badges and "No sound" not in k.badges
    g, k = keeper(video("M/Film (2001) 2160p.mkv", size=30, w=3840, h=2160, audio=0), video("M/Film.2001.720p.mkv", size=2, w=1280, h=720, audio=0))
    assert name(k) == "Film (2001) 2160p.mkv"


def test_scope_crop_counts_as_1080p():
    g, k = keeper(video("M/Film (2001).mkv", size=5, w=1920, h=800, codec="HEVC"),
                  video("M/Film.2001.720p.mkv", size=4, w=1280, h=720, codec="HEVC"))
    assert name(k) == "Film (2001).mkv"


def test_codec_second():
    g, k = keeper(video("M/Film (2001) A.mkv", size=6, codec="H.264"),
                  video("M/Film.2001.B.mkv", size=4, codec="HEVC"))
    assert name(k) == "Film.2001.B.mkv"
    g, k = keeper(video("M/Film (2001) A.mkv", size=6, codec="MPEG-4"),
                  video("M/Film.2001.B.mkv", size=4, codec="H.264"))
    assert name(k) == "Film.2001.B.mkv"
    g, k = keeper(video("M/Film (2001) A.mkv", size=6, codec="HEVC"),
                  video("M/Film.2001.B.mkv", size=4, codec="AV1"))
    assert g.copies[0].reason  # same tier: decided by later criteria


def test_bitrate_third_with_tolerance():
    g, k = keeper(video("M/Film (2001) A.mkv", size=6, bitrate=8_000_000),
                  video("M/Film.2001.B.mkv", size=4, bitrate=12_000_000))
    assert name(k) == "Film.2001.B.mkv"
    # Within 10%: bitrate does not decide, HDR does.
    g, k = keeper(video("M/Film (2001) A.mkv", size=6, bitrate=12_000_000),
                  video("M/Film.2001.B.mkv", size=4, bitrate=11_500_000, hdr="HDR10"))
    assert name(k) == "Film.2001.B.mkv"
    assert "SDR" in next(c for c in g.copies if c is not k).reason


def test_tracks_then_metadata_then_path():
    g, k = keeper(video("M/Film (2001) A.mkv", size=6, audio=1),
                  video("M/Film.2001.B.mkv", size=6.02, audio=2, subs=2))
    assert name(k) == "Film.2001.B.mkv"
    g, k = keeper(video("M/Film.2001.A.mkv", size=6),
                  video("M/Film (2001)/Film (2001).mkv", size=6.01, extras=["M/Film (2001)/Film (2001).nfo"]))
    assert name(k) == "Film (2001).mkv" and "has NFO" in k.reason
    g, k = keeper(video("Downloads/Film.2001.1080p.BluRay.x264-GRP.mkv", size=6),
                  video("Movies/Film (2001)/Film (2001).mkv", size=6.01))
    assert name(k) == "Film (2001).mkv"


def test_keep_reason_text():
    g, k = keeper(video("M/Film (2001)/Film (2001).mkv", size=9, w=3840, h=2160, codec="HEVC", hdr="HDR10",
                        extras=["M/Film (2001)/Film (2001).nfo"]),
                  video("M/Film.2001.1080p.mkv", size=5))
    assert k.reason.startswith("Keep: 2160p HEVC HDR10, has NFO")


def test_exact_copy_reason():
    g, k = keeper(video("Movies/Film (2001)/Film (2001).mkv", size=6, phash="p:1"),
                  video("Unsorted/q8z.mkv", size=6, phash="p:1"))
    assert name(k) == "Film (2001).mkv"
    other = next(c for c in g.copies if c is not k)
    assert other.reason == "Delete: exact copy of the kept file"


def test_path_score_prefers_library_layout():
    lib = video("Movies/The Matrix (1999)/The Matrix (1999).mkv")
    scene = video("Downloads/The.Matrix.1999.1080p.BluRay.x264-GRP/The.Matrix.1999.1080p.BluRay.x264-GRP.mkv")
    assert path_score(lib) > path_score(scene)
    ep_lib = video("TV/Show/Season 01/Show - S01E01 - Pilot.mkv")
    ep_scene = video("TV/Show.S01.1080p.WEB-DL/Show.S01E01.1080p.WEB-DL.mkv")
    assert path_score(ep_lib) > path_score(ep_scene)
