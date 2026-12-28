"""Duplicate folders: a show downloaded twice into the same series folder, and friends."""
import os

import pytest
from helpers import native

import make_fixtures
from dupdetect.engine import paths
from dupdetect.engine.cache import Cache
from dupdetect.engine.config import Settings
from dupdetect.engine.folders import (REL_CONTAINED, REL_DOUBLED, REL_SAME, V_EXACT, V_THERE, find_folder_pairs,
                                      folder_score)
from dupdetect.engine.grouping import FLAG_SAME_FOLDER
from dupdetect.engine.quarantine import ActionLog, QuarantineManager, build_folder_plan
from dupdetect.engine.scanner import Scanner


def scan(root, tmp, **kw):
    s = Settings(**kw)
    cache = Cache(os.path.join(str(tmp), "cache.sqlite"))
    try:
        return Scanner(s, cache).run([os.path.join(root, "Movies"), os.path.join(root, "TV")]), s
    finally:
        cache.close()


@pytest.fixture(scope="module")
def scanned(library, tmp_path_factory):
    root, named = library
    result, s = scan(root, tmp_path_factory.mktemp("fcache"))
    return result, named, root


def pair_for(result, folder):
    k = paths.key(folder)
    return next((p for p in result.folder_pairs if paths.key(p.folder) == k), None)


def ex(root, rel):
    return os.path.join(root, "TV", "The Expanse", rel)


def test_byte_identical_season_copy(scanned):
    result, n, root = scanned
    p = pair_for(result, ex(root, "Season 2 (1)"))
    assert p is not None and p.relation == REL_SAME and p.suggest
    assert paths.key(p.other) == paths.key(ex(root, "Season 2"))
    assert p.shared == 2 and p.exact == 2
    assert all(r.verdict == V_EXACT for r in p.rows)
    assert "tidier" in p.reason
    assert pair_for(result, ex(root, "Season 2")) is None      # only one row per pair, removal side first


def test_lower_quality_season_pack_next_to_season_folder(scanned):
    result, n, root = scanned
    p = pair_for(result, ex(root, "The.Expanse.S01.720p.WEB-DL-GRP"))
    assert p is not None and p.relation == REL_SAME and p.suggest
    assert paths.key(p.other) == paths.key(ex(root, "Season 1"))
    assert p.there_better == 3 and all(r.verdict == V_THERE for r in p.rows)
    assert [r.title for r in p.rows] == sorted(r.title for r in p.rows)


def test_partial_redownload_contained_in_season(scanned):
    result, n, root = scanned
    p = pair_for(result, ex(root, "Redownload"))
    assert p is not None and p.relation == REL_CONTAINED and p.suggest
    assert paths.key(p.other) == paths.key(ex(root, "Season 4"))
    assert (p.only_here, p.only_there) == (0, 1)       # Season 4 E03 exists only in Season 4


def test_doubled_episode_inside_one_folder(scanned):
    result, n, root = scanned
    p = pair_for(result, ex(root, "Season 3"))
    assert p is not None and p.relation == REL_DOUBLED and p.other is None and not p.suggest
    assert p.shared == 1
    g = next(g for g in result.groups if any(paths.key(c.video.path) == paths.key(n["ex_s3e1_dup"])
                                            for c in g.copies))
    assert FLAG_SAME_FOLDER in g.flags and "Same folder" in g.badges


def test_show_folders_with_flagged_episodes_need_checking(scanned):
    result, n, root = scanned
    bb8 = os.path.join(root, "TV", "Breaking Bad (2008)")
    p = pair_for(result, bb8)
    assert p is not None and not p.suggest and p.needs_check == 1
    assert paths.key(p.other) == paths.key(os.path.join(root, "TV", "Breaking Bad"))
    # The Season-level pair is covered by the show-level pair and not listed again.
    assert pair_for(result, os.path.join(bb8, "Season 1")) is None
    assert pair_for(result, os.path.join(root, "TV", "Breaking Bad", "Season 01")) is None


def test_no_folder_pairs_for_single_movie_folders_or_roots(scanned):
    result, n, root = scanned
    for p in result.folder_pairs:
        assert "Movies" not in paths.to_display(p.folder)[len(root):] or p.relation == REL_DOUBLED
        assert paths.key(p.folder) not in {paths.key(r) for r in result.roots}


def test_folder_score():
    r = native("\\\\nas\\tv")

    def score(name):
        return folder_score(paths.join(r, "Show", name), r)
    assert score("Season 2") > score("Season 2 (1)")
    assert score("Season 2") > score("Season 2 - Copy")
    assert score("Season 1") > score("Show.S01.720p.WEB-DL-GRP")


def test_folder_plan_safety(scanned):
    result, n, root = scanned
    s2, s2c = ex(root, "Season 2"), ex(root, "Season 2 (1)")
    ok = build_folder_plan([(s2c, "x")], result.groups, result.folders)
    assert not ok.problems and len(ok.items) == 1 and ok.items[0].entries[0].kind == "folder"
    both = build_folder_plan([(s2, "x"), (s2c, "y")], result.groups, result.folders)
    assert both.problems and "only copy" in both.problems[0]
    s4 = build_folder_plan([(ex(root, "Season 4"), "x")], result.groups, result.folders)
    assert s4.problems  # S04E03 has no other copy
    assert not build_folder_plan([(ex(root, "Season 4"), "x")], result.groups, result.folders,
                                 allow_unique=True).problems
    rootp = build_folder_plan([(os.path.join(root, "TV"), "x")], result.groups, result.folders)
    assert rootp.problems and "scan root" in rootp.problems[0]


def test_quarantine_duplicate_folder_and_restore(tmp_path):
    root = str(tmp_path / "lib")
    n = make_fixtures.build(root)
    result, s = scan(root, tmp_path, quarantine_override=str(tmp_path / "Q"))
    pack = ex(root, "The.Expanse.S01.720p.WEB-DL-GRP")
    plan = build_folder_plan([(pack, "dup of Season 1")], result.groups, result.folders)
    assert not plan.problems
    log = ActionLog(str(tmp_path / "logs"))
    (r,) = QuarantineManager(s, log).quarantine(plan)
    assert r.ok and not os.path.exists(pack)
    assert os.path.exists(paths.to_long(os.path.join(r.dest, "the.expanse.s01.720p.web-dl-grp.nfo")))
    # Index updates: the folder is gone, its parent shrank, and pairs no longer list it.
    before = result.folders.size_under[paths.key(ex(root, ""))]
    result.folders.forget_folder(pack)
    assert paths.key(pack) not in result.folders.videos_under
    assert result.folders.size_under[paths.key(ex(root, ""))] == before - r.size
    (rr,) = QuarantineManager(s, log).restore(log.active())
    assert rr.ok and os.path.exists(n["ex_pack_e1"])


def test_pairs_recomputed_after_removing_copies(scanned):
    result, n, root = scanned
    from dupdetect.engine.grouping import build_group
    # Drop the pack copies from their groups, as the GUI does after a quarantine.
    pack = ex(root, "The.Expanse.S01.720p.WEB-DL-GRP")
    groups = []
    for g in result.groups:
        keep = [c.video for c in g.copies if not paths.is_within(c.video.path, pack)]
        if len(keep) == len(g.copies):
            groups.append(g)
        elif len(keep) >= 2:
            groups.append(build_group(g.gid, keep, g.matched_by, full_hash=False, runtime_tolerance_min=3,
                                      bitrate_tolerance_pct=10))
    pairs = find_folder_pairs(groups, result.folders)
    assert all(paths.key(p.folder) != paths.key(pack) for p in pairs)
