"""End-to-end engine tests against the fake library from tools/make_fixtures.py."""
import csv
import os
import threading
import time

import pytest

from dupdetect.engine import export, paths
from dupdetect.engine.cache import Cache
from dupdetect.engine.config import Settings
from dupdetect.engine.grouping import FLAG_EDITION, FLAG_EXACT, FLAG_MULTI_EP
from dupdetect.engine.scanner import Scanner


def run_scan(root, tmp, **overrides):
    s = Settings(**overrides)
    cache = Cache(os.path.join(tmp, "cache.sqlite"))
    try:
        return Scanner(s, cache).run([os.path.join(root, "Movies"), os.path.join(root, "TV")])
    finally:
        cache.close()


@pytest.fixture(scope="module")
def scanned(library, tmp_path_factory):
    root, named = library
    tmp = str(tmp_path_factory.mktemp("cache"))
    return run_scan(root, tmp), named, tmp


def group_of(result, path):
    k = paths.key(path)
    for g in result.groups:
        if any(paths.key(c.video.path) == k for c in g.copies):
            return g
    return None


def copy_of(group, path):
    return next(c for c in group.copies if paths.key(c.video.path) == paths.key(path))


def test_no_scan_errors(scanned):
    result, named, _ = scanned
    assert not result.cancelled
    assert [i for i in result.issues if i.kind == "error"] == []


def test_same_movie_three_qualities_plus_exact_copy(scanned):
    result, n, _ = scanned
    g = group_of(result, n["matrix_2160"])
    members = {paths.key(c.video.path) for c in g.copies}
    expected = {paths.key(n[k]) for k in ("matrix_720", "matrix_1080", "matrix_2160", "matrix_garbled")}
    assert expected <= members
    assert len(g.copies) == 5  # plus "Matrix, The (1999).avi"
    assert g.title == "The Matrix (1999)"
    assert copy_of(g, n["matrix_2160"]).suggestion == "KEEP"
    assert copy_of(g, n["matrix_2160"]).reason.startswith("Keep: 2160p HEVC HDR10")
    assert FLAG_EXACT in g.flags
    assert "Exact copy" in copy_of(g, n["matrix_garbled"]).badges
    assert "Exact copy" in copy_of(g, n["matrix_1080"]).badges
    assert "Exact copy" not in copy_of(g, n["matrix_720"]).badges
    for k in ("matrix_720", "matrix_1080", "matrix_garbled"):
        assert copy_of(g, n[k]).suggestion == "DELETE"


def test_media_info_read_from_fixture(scanned):
    result, n, _ = scanned
    c = copy_of(group_of(result, n["matrix_2160"]), n["matrix_2160"])
    m = c.video.media
    assert (m.width, m.height, m.codec, m.hdr, m.audio_tracks, m.sub_tracks) == (3840, 2160, "HEVC", "HDR10", 2, 2)
    assert abs(m.duration_s / 60 - 136.3) < 0.1


def test_extras_counted(scanned):
    result, n, _ = scanned
    c = copy_of(group_of(result, n["matrix_1080"]), n["matrix_1080"])
    kinds = sorted(e.kind for e in c.video.extras)
    assert kinds == ["nfo", "subtitle"]          # movie.nfo, movie.en.srt
    assert c.video.has_art                       # poster.jpg / fanart.jpg next to it
    assert c.video.ids.get("imdb") == "tt0133093"


def test_remake_not_matched(scanned):
    result, n, _ = scanned
    assert group_of(result, n["recall_1990"]) is None
    g = group_of(result, n["recall_2012"])
    assert g is not None and len(g.copies) == 2
    assert paths.key(n["recall_2012_720"]) in {paths.key(c.video.path) for c in g.copies}


def test_directors_cut_grouped_and_flagged(scanned):
    result, n, _ = scanned
    g = group_of(result, n["blade_dc"])
    assert g is not None and len(g.copies) == 2
    assert FLAG_EDITION in g.flags and "Different edition" in g.badges
    assert all(c.suggestion is None for c in g.copies)


def test_normalisation_cases(scanned):
    result, n, _ = scanned
    for a, b in (("amelie_1080", "amelie_720"), ("fast_amp", "fast_and"), ("rocky_roman", "rocky_digit")):
        g = group_of(result, n[a])
        assert g is not None and paths.key(n[b]) in {paths.key(c.video.path) for c in g.copies}, a
    assert group_of(result, n["amelie_1080"]).title == "Amélie (2001)"


def test_ids(scanned):
    result, n, _ = scanned
    g = group_of(result, n["spirited_en"])
    assert g is not None and paths.key(n["spirited_jp"]) in {paths.key(c.video.path) for c in g.copies}
    assert "id" in g.matched_by
    assert group_of(result, n["crash_2004"]) is None
    assert group_of(result, n["crash_1996"]) is None


def test_ignored_files(scanned):
    result, n, _ = scanned
    ignored = {paths.key(p): why for p, _, why in result.ignored}
    assert "sample" in ignored[paths.key(n["matrix_sample"])].lower()
    assert "trailer" in ignored[paths.key(n["matrix_trailer"])]
    assert "smaller than 100 MB" in ignored[paths.key(n["short_a"])]
    assert "smaller than 100 MB" in ignored[paths.key(n["short_b"])]
    assert paths.key(n["tpb_a"]) not in ignored


def test_long_path(scanned):
    result, n, _ = scanned
    assert len(n["inception_long"]) > 260
    g = group_of(result, n["inception_long"])
    assert g is not None and len(g.copies) == 2
    c = copy_of(g, n["inception_long"])
    assert c.video.media and c.video.media.ok
    assert c.video.has_nfo
    assert c.suggestion == "KEEP"


def test_tv_cases(scanned):
    result, n, _ = scanned
    g = group_of(result, n["bb_s01e02_sxe"])
    assert g is not None and paths.key(n["bb_s01e02_x"]) in {paths.key(c.video.path) for c in g.copies}
    assert g.kind == "episode" and "S01E02" in g.title
    assert copy_of(g, n["bb_s01e02_x"]).video.ids.get("tvdb") == "81189"     # from tvshow.nfo
    m = group_of(result, n["bb_multi_sxe"])
    assert len(m.copies) == 2 and FLAG_MULTI_EP not in m.flags and m.keep_index is not None
    o = group_of(result, n["bb_s02_multi"])
    assert FLAG_MULTI_EP in o.flags and o.keep_index is None
    p = group_of(result, n["bb_pack_e05"])
    assert p is not None and paths.key(n["bb_lib_e05"]) in {paths.key(c.video.path) for c in p.copies}
    assert group_of(result, n["bsg_1978"]) is None
    t = group_of(result, n["tpb_a"])
    assert t is not None and len(t.copies) == 2


def test_expected_group_count(scanned):
    result, _, _ = scanned
    assert len(result.groups) == 21


def test_only_group_members_get_media_info_and_only_same_size_files_get_hashed(scanned):
    result, _, _ = scanned
    members = sum(len(g.copies) for g in result.groups)
    assert result.stats["media_read"] == members
    assert result.stats["same_size_files"] == 6


def test_rescan_uses_cache(scanned, library):
    result, _, tmp = scanned
    root, _ = library
    again = run_scan(root, tmp)
    assert again.stats.get("media_read", 0) == 0
    assert again.stats.get("names_parsed", 0) == 0
    assert again.stats.get("names_cached") >= again.stats["candidates"]
    assert [g.title for g in again.groups] == [g.title for g in result.groups]


def test_full_hash_mode(library, tmp_path):
    root, n = library
    result = run_scan(root, str(tmp_path), full_hash=True)
    g = group_of(result, n["matrix_garbled"])
    assert "Exact copy" in copy_of(g, n["matrix_garbled"]).badges
    assert copy_of(g, n["matrix_garbled"]).video.fhash


def test_min_size_is_configurable(library, tmp_path):
    root, n = library
    result = run_scan(root, str(tmp_path), min_video_mb=10)
    g = group_of(result, n["short_a"])
    assert g is not None and paths.key(n["short_b"]) in {paths.key(c.video.path) for c in g.copies}


def test_cancel_returns_quickly(library, tmp_path):
    root, _ = library
    cancel = threading.Event()
    cancel.set()
    cache = Cache(str(tmp_path / "c.sqlite"))
    t = time.monotonic()
    result = Scanner(Settings(), cache, cancel=cancel).run([root])
    cache.close()
    assert result.cancelled and time.monotonic() - t < 2


def test_unreachable_root_is_reported_not_fatal(library, tmp_path):
    root, _ = library
    cache = Cache(str(tmp_path / "c.sqlite"))
    result = Scanner(Settings(), cache).run([os.path.join(root, "Movies"), str(tmp_path / "does-not-exist")])
    cache.close()
    assert result.groups
    assert any("not found" in i.problem.lower() for i in result.issues)


def test_nested_roots_deduplicated(library, tmp_path):
    root, _ = library
    cache = Cache(str(tmp_path / "c.sqlite"))
    result = Scanner(Settings(), cache).run([root, os.path.join(root, "Movies")])
    cache.close()
    assert len(result.roots) == 1
    assert any("already covered" in i.problem for i in result.issues)


def test_csv_cells_are_never_formulas():
    from dupdetect.engine.export import _cell
    assert [_cell(v) for v in ("=HYPERLINK(1)", "+1", "-1", "@a", "\t=1", "Heat", "", 5, -5)] == \
        ["'=HYPERLINK(1)", "'+1", "'-1", "'@a", "'\t'=1", "Heat", "", 5, -5]
    # Where a semicolon separates the cells, these would be cells of their own
    assert [_cell(v) for v in ("/m/Film (2001);=1+1;.mkv", '/m/a;"=1+1', "/m/a; -1", "/m/a;b=1 - 2.mkv")] == \
        ["/m/Film (2001);'=1+1;.mkv", "/m/a;\"'=1+1", "/m/a; '-1", "/m/a;b=1 - 2.mkv"]


def test_csv_export(scanned, tmp_path):
    result, _, _ = scanned
    out = tmp_path / "out.csv"
    rows = export.write_csv(str(out), result.groups)
    with open(out, encoding="utf-8-sig") as f:
        data = list(csv.DictReader(f))
    assert rows == len(data) == sum(len(g.copies) for g in result.groups)
    assert {"group_title", "path", "suggestion", "reason", "resolution"} <= set(data[0])
