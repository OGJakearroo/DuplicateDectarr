"""Names as Radarr, Sonarr and release groups really write them."""
import os

import pytest
from helpers import native, video

from dupdetect.engine import paths
from dupdetect.engine.cache import Cache
from dupdetect.engine.config import Settings
from dupdetect.engine.grouping import FLAG_NAMES_DIFFER, build_groups
from dupdetect.engine.parsing import extra_video_reason, parse_video_path
from dupdetect.engine.ranking import path_score
from dupdetect.engine.scanner import Scanner

KW = ["sample", "trailer", "featurette"]
FOLDERS = ["sample", "samples", "trailers", "featurettes", "extras"]
R = "\\\\nas\\media\\Radarr\\"
S = "\\\\nas\\media\\Sonarr\\"


def p(path):
    return parse_video_path(native(path))


@pytest.mark.parametrize("a,b", [
    # Radarr folders duplicated after the colon-replacement setting changed.
    ("Avengers - Endgame (2019)", "Avengers Endgame (2019)"),
    ("Rogue One - A Star Wars Story (2016)", "Rogue One A Star Wars Story (2016)"),
    ("Spider-Man - Into the Spider-Verse (2018)", "Spider-Man Into the Spider-Verse (2018)"),
    ("Joker - Folie à Deux (2024)", "Joker Folie à Deux (2024)"),
    ("Dune - Part Two (2024)", "Dune Part Two (2024)"),
    ("The SpongeBob Musical - Live on Stage! (2019)", "The SpongeBob Musical Live on Stage! (2019)"),
    ("Motocrossed (2001)", "Motocrossed! (2001)"),
    ("Thunderbolts (2025)", "Thunderbolts- (2025)"),
])
def test_radarr_folder_variants_match(a, b):
    x, y = p(f"{R}{a}\\{a}.mkv"), p(f"{R}{b}\\{b}.mkv")
    assert (x.norm_title, x.year, x.part) == (y.norm_title, y.year, y.part)


def test_dune_part_is_kept_in_the_title():
    groups = build_groups([video("Radarr/Dune - Part Two (2024)/Dune - Part Two (2024).mkv"),
                           video("Radarr/Dune Part Two (2024)/Dune Part Two (2024).mkv", size=5)])
    assert groups[0].title == "Dune Part 2 (2024)"


@pytest.mark.parametrize("a,b", [
    ("Pirates of the Caribbean - On Stranger Tides (2011)",
     "Pirates of the Caribbean - Tales of the Code - Wedlocked (2011)"),
])
def test_films_sharing_a_franchise_prefix_do_not_match(a, b):
    assert p(f"{R}{a}\\{a}.mkv").norm_title != p(f"{R}{b}\\{b}.mkv").norm_title


def test_shows_sharing_a_prefix_do_not_match():
    a = p(S + "Monster - The Ed Gein Story\\Monster - The Ed Gein Story - S01E04 - Green.mkv")
    b = p(S + "Monster (2022)\\Season 1 (2022)\\Monster (2022) - S01E04 - The Good Boy Box.mp4")
    assert a.norm_title != b.norm_title


def test_show_subtitle_matches_scene_name():
    a = p(S + "Dexter - Resurrection\\Season 2 (2025)\\Dexter - Resurrection - S02E02 - Fallen.mkv")
    b = p("\\\\nas\\media\\Completed\\Dexter Resurrection S02E02 Fallen 2160p ATV "
          "WEB-DL DDP5 1 Atmos DV HDR10Plus H 265-GRP\\Dexter Resurrection S02E02 Fallen 2160p ATV WEB-DL DDP5 1 "
          "Atmos DV HDR10Plus H 265-GRP.mkv")
    assert (a.norm_title, a.season, a.episodes) == (b.norm_title, b.season, b.episodes)


def test_text_after_the_year_is_not_title():
    assert p(R + "Film (2001) A.mkv").norm_title == p(R + "Film.2001.B.mkv").norm_title == "film"
    assert p(R + "Ant-Man (2015)\\Ant-Man (2015) Remux-2160p.mkv").norm_title == "antman"


@pytest.mark.parametrize("rel", [
    "South Park (1997)\\Season 6 (1997)\\South Park - S06E05 - The New Terrance and Phillip Movie Trailer.mkv",
    "Six Feet Under\\Season 1 (2001)\\Six Feet Under - S01E09 - Life's Too Short.mp4",
    "The Summer I Turned Pretty\\Season 2 (2022)\\The Summer I Turned Pretty - S02E02 - Love Scene.mkv",
])
def test_episode_titles_are_not_mistaken_for_extras(rel):
    path = S + rel
    assert extra_video_reason(native(path), native(S).rstrip("\\/"), p(path), KW, FOLDERS) is None


def test_sonarr_season_folders_with_year_count_as_library():
    lib = video("Sonarr/Show/Season 1 (2001)/Show - S01E01 - Pilot.mkv")
    scene = video("Completed/Show.S01.1080p.WEB-DL.x265-GRP/Show.S01E01.1080p.WEB-DL.x265-GRP.mkv")
    assert path_score(lib) > path_score(scene)


def test_windows_copy_suffix_loses_to_the_original():
    a = video("Sonarr/Show/Season 1/Show - S01E04 - Familia.mp4", phash="p:1")
    b = video("Sonarr/Show/Season 1/Show - S01E04 - Familia (1).mp4", phash="p:1")
    (g,) = build_groups([b, a])
    assert g.copies[g.keep_index].video.path.endswith("Familia.mp4")


def test_same_file_under_two_titles_is_flagged_not_suggested():
    a = video("Sonarr/Free Bert/Season 1 (2026)/Free Bert - S01E01 - The Crowd Pleaser.mkv", phash="p:x")
    b = video("Sonarr/His & Hers (2026)/Season 1 (2026)/His & Hers (2026) - S01E01 - Episode 1.mkv", phash="p:x")
    (g,) = build_groups([a, b])
    assert FLAG_NAMES_DIFFER in g.flags and "Names differ" in g.badges
    assert g.keep_index is None and all(c.suggestion is None for c in g.copies)
    assert "Free Bert" in g.title and "His & Hers" in g.title


def test_garbled_exact_copy_is_not_names_differ():
    a = video("Movies/Matrix (1999)/Matrix (1999).mkv", phash="p:1")
    b = video("Unsorted/x7f9q2k.mkv", phash="p:1")
    (g,) = build_groups([a, b])
    assert FLAG_NAMES_DIFFER not in g.flags and g.keep_index is not None


def test_iso_trickplay_and_audio_only(tmp_path):
    """.iso files are not videos by default, Jellyfin .trickplay folders are extras of their
    video, and a file with no video track is dropped instead of grouped."""
    from fakemkv import FakeVideo, write_fake_mkv
    root = tmp_path / "Radarr"
    for d in ("Antz (1998)", "Antz! (1998)", "Games"):
        (root / d).mkdir(parents=True)
    write_fake_mkv(str(root / "Antz (1998)" / "Antz (1998).mkv"), 5 * 1024 ** 3, FakeVideo(1920, 1080, "hevc", 83), 1)
    write_fake_mkv(str(root / "Antz! (1998)" / "Antz! (1998).mkv"), 3 * 1024 ** 3, FakeVideo(1280, 720, "h264", 83), 2)
    trick = root / "Antz (1998)" / "Antz (1998).trickplay" / "320 - 10x10"
    trick.mkdir(parents=True)
    (trick / "0.jpg").write_bytes(b"x" * 5000)
    write_fake_mkv(str(root / "Games" / "Antz (1998).iso"), 4 * 1024 ** 3, FakeVideo(1920, 1080, "h264", 83), 3)
    # Same title, but no video track at all.
    write_fake_mkv(str(root / "Antz (1998)" / "Antz (1998) audio.mkv"), 2 * 1024 ** 3,
                   FakeVideo(1920, 1080, "h264", 83, video_track=False), 4)
    cache = Cache(str(tmp_path / "c.sqlite"))
    result = Scanner(Settings(), cache).run([str(root)])
    cache.close()
    (g,) = result.groups
    names = sorted(paths.name(c.video.path) for c in g.copies)
    assert names == ["Antz (1998).mkv", "Antz! (1998).mkv"]
    keep = g.copies[g.keep_index].video
    tp = [e for e in keep.extras if e.kind == "folder"]
    assert len(tp) == 1 and tp[0].path.endswith("Antz (1998).trickplay") and tp[0].size == 5000
    assert any("no video track" in why for _, _, why in result.ignored)
    assert not any(p_.endswith(".iso") for p_, _, _ in result.ignored)   # not even considered a video
    assert os.path.exists(root / "Games" / "Antz (1998).iso")
