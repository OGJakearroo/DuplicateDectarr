from helpers import video

from dupdetect.engine import paths
from dupdetect.engine.grouping import (FLAG_EDITION, FLAG_EXACT, FLAG_METADATA, FLAG_MULTI_EP, FLAG_NAMES_DIFFER, FLAG_RUNTIME,
                                       FLAG_SAME_FILE, build_groups)


def titles(groups):
    return sorted(g.title for g in groups)


def paths_in(groups):
    return [sorted(paths.name(c.video.path) for c in g.copies) for g in groups]


def test_same_movie_different_names_and_folders():
    vids = [video("Movies/The.Matrix.1999.720p.BluRay.x264-GRP/The.Matrix.1999.720p.BluRay.x264-GRP.mkv", w=1280, h=720),
            video("Movies/Matrix (1999)/movie.mkv"),
            video("Other/the matrix (1999) [2160p HDR].mkv", w=3840, h=2160, codec="HEVC", hdr="HDR10")]
    groups = build_groups(vids)
    assert len(groups) == 1 and len(groups[0].copies) == 3
    assert groups[0].title == "The Matrix (1999)"


def test_remake_with_different_year_does_not_match():
    vids = [video("Movies/Total Recall (1990)/Total Recall (1990).mkv"),
            video("Movies/Total.Recall.2012.1080p.mkv", size=5)]
    assert build_groups(vids) == []


def test_file_without_year_is_not_guessed_into_one_of_two_remakes():
    vids = [video("Movies/Total Recall (1990).mkv"), video("Movies/Total Recall (2012).mkv", size=5),
            video("Movies/Total Recall.mkv", size=6)]
    assert build_groups(vids) == []


def test_file_without_year_joins_the_only_candidate():
    vids = [video("Movies/Total Recall (1990).mkv"), video("Movies/Total Recall.mkv", size=6)]
    assert len(build_groups(vids)) == 1


def test_editions_grouped_and_flagged_without_suggestion():
    vids = [video("Movies/Blade Runner (1982)/Blade Runner (1982).mkv"),
            video("Movies/Blade.Runner.1982.Directors.Cut.1080p.mkv", size=5, w=3840, h=2160)]
    (g,) = build_groups(vids)
    assert FLAG_EDITION in g.flags and "Different edition" in g.badges
    assert all(c.suggestion is None for c in g.copies)
    assert g.keep_index is None


def test_an_id_alone_doesnt_get_another_movie_deleted():
    """Anyone can put the ID of Heat in the .nfo file of something else."""
    heat, fake = video("Movies/Heat (1995).mkv", size=2, w=1280, h=720, ids={"imdb": "tt0113277"}), \
        video("Movies/Some New Movie (2024).mkv", size=30, w=3840, h=2160, ids={"imdb": "tt0113277"})
    (g,) = build_groups([heat, fake])
    assert FLAG_NAMES_DIFFER in g.flags and all(c.suggestion is None for c in g.copies)
    fake = video("Movies/Hitze (1995).mkv", size=30, w=3840, h=2160, ids={"imdb": "tt0113277"})      # a translated title
    (g,) = build_groups([heat, fake])
    assert FLAG_NAMES_DIFFER not in g.flags and g.keep_index is not None


def test_a_normal_duplicate_doesnt_hide_a_wrong_id():
    ids = {"imdb": "tt0113277"}
    vids = [video("Movies/Heat (1995).mkv", size=9, ids=ids), video("Movies/Heat.1995.720p.mkv", size=2, w=1280, h=720),
            video("Movies/Some New Movie (2024).mkv", size=30, w=3840, h=2160, ids=ids)]
    (g,) = build_groups(vids)
    assert len(g.copies) == 3 and FLAG_NAMES_DIFFER in g.flags and all(c.suggestion is None for c in g.copies)
    (g,) = build_groups(vids[:2])
    assert g.keep_index is not None
    # A remake with the ID of the first one
    (g,) = build_groups([video("Movies/Total Recall (1990).mkv", ids=ids), video("Movies/Total Recall (2012).mkv", size=5, ids=ids)])
    assert FLAG_NAMES_DIFFER in g.flags and g.keep_index is None


def test_a_shared_id_doesnt_hide_a_wrong_import():
    """Two good copies with an ID, and the same file once more under another title."""
    ids = {"tvdb": "123"}
    good = [video(f"{d}/Free Bert/Season 1/Free Bert - S01E01.mkv", phash="p:x", minutes=30, ids=ids) for d in ("TV", "TV2")]
    wrong = video("TV/His & Hers/Season 1/His & Hers - S01E01.mkv", phash="p:x", minutes=30)
    (g,) = build_groups([*good, wrong])
    assert len(g.copies) == 3 and FLAG_NAMES_DIFFER in g.flags and all(c.suggestion is None for c in g.copies)
    (g,) = build_groups(good)
    assert FLAG_NAMES_DIFFER not in g.flags and g.keep_index is not None
    wrong.ids.update(ids)           # its own ID says that this is another title of the same show
    (g,) = build_groups([*good, wrong])
    assert FLAG_NAMES_DIFFER not in g.flags and g.keep_index is not None


def test_the_year_of_a_season_folder_isnt_that_of_the_show():
    ids = {"tvdb": "123"}
    (g,) = build_groups([video("TV/Show/Season 5 (2003)/Show - S05E01.mkv", size=9, minutes=44, ids=ids),
                         video("TV2/Show (1998)/Season 5/Show - S05E01.mkv", size=2, minutes=44, ids=ids)])
    assert FLAG_NAMES_DIFFER not in g.flags and g.keep_index is not None
    (g,) = build_groups([video("TV/Show (2010)/Season 5/Show - S05E01.mkv", size=9, minutes=44, ids=ids),
                         video("TV2/Show (1998)/Season 5/Show - S05E01.mkv", size=2, minutes=44, ids=ids)])
    assert FLAG_NAMES_DIFFER in g.flags and g.keep_index is None


def test_an_id_alone_doesnt_get_another_show_deleted():
    a, b = (video(f"TV/{n}/Season 1/{n} - S01E01.mkv", size=s, minutes=44, ids={"tvdb": "123"}) for n, s in (("Show A", 9), ("Other", 2)))
    (g,) = build_groups([a, b])
    assert FLAG_NAMES_DIFFER in g.flags and all(c.suggestion is None for c in g.copies)
    a.known_as = b.known_as = "episode:tvdb:123"        # Sonarr knows both names
    (g,) = build_groups([a, b])
    assert FLAG_NAMES_DIFFER not in g.flags and g.keep_index is not None


def test_nfo_id_wins_over_name():
    # Different names, same IMDb ID -> grouped.
    vids = [video("Movies/Spirited Away (2001).mkv", ids={"imdb": "tt0245429"}),
            video("Movies/千と千尋の神隠し (2001).mkv", size=5, ids={"imdb": "tt0245429"})]
    assert len(build_groups(vids)) == 1
    # Same name and no year, different IDs -> not grouped.
    vids = [video("Movies/A/Crash.mkv", ids={"imdb": "tt0375679"}),
            video("Movies/B/Crash.mkv", size=5, ids={"imdb": "tt0115964"})]
    assert build_groups(vids) == []


def test_id_from_one_side_only_still_matches_by_name():
    vids = [video("Movies/Inception (2010).mkv", ids={"imdb": "tt1375666"}),
            video("Movies/Inception.2010.720p.mkv", size=2, w=1280, h=720)]
    assert len(build_groups(vids)) == 1


def test_episode_formats_match_and_other_episodes_do_not():
    vids = [video("TV/Breaking Bad/Season 01/Breaking.Bad.S01E02.720p.mkv", minutes=48),
            video("TV/Breaking Bad (2008)/Season 1/Breaking Bad - 1x02 - Cat's in the Bag.mkv", size=2, minutes=48),
            video("TV/Breaking Bad/Season 01/Breaking.Bad.S01E03.720p.mkv", size=3, minutes=48),
            video("TV/Breaking Bad/Season 02/Breaking.Bad.S02E02.720p.mkv", size=3.5, minutes=48)]
    groups = build_groups(vids)
    assert len(groups) == 1 and len(groups[0].copies) == 2
    assert groups[0].kind == "episode"


def test_show_remake_with_different_year_does_not_match():
    vids = [video("TV/Battlestar Galactica (1978)/Season 1/Battlestar Galactica (1978) - S01E01.mkv", minutes=48),
            video("TV/Battlestar Galactica (2004)/Season 1/Battlestar Galactica (2004) - S01E01.mkv", size=5,
                  minutes=48)]
    assert build_groups(vids) == []


def test_same_episode_ids_from_nfo_join_differently_named_shows():
    vids = [video("TV/Show A/Season 1/Show A - S01E01.mkv", minutes=44, ids={"tvdb": "123"}),
            video("TV/Localised Name/Season 1/Localised Name - S01E01.mkv", size=5, minutes=44, ids={"tvdb": "123"}),
            video("TV/Localised Name/Season 1/Localised Name - S01E02.mkv", size=6, minutes=44, ids={"tvdb": "123"})]
    groups = build_groups(vids)
    assert len(groups) == 1 and len(groups[0].copies) == 2


def test_multi_episode_same_range_is_a_normal_group():
    vids = [video("TV/BB/Season 01/Breaking.Bad.S01E03-E04.mkv", minutes=95),
            video("TV/BB/Season 01/Breaking Bad - 1x03-1x04.mkv", size=5, minutes=95)]
    (g,) = build_groups(vids)
    assert not (g.flags & {FLAG_MULTI_EP})
    assert g.keep_index is not None


def test_multi_episode_overlap_is_flagged():
    vids = [video("TV/BB/Season 02/Breaking.Bad.S02E01E02.mkv", minutes=94),
            video("TV/BB/Season 02/Breaking Bad - 2x01.mkv", size=5, minutes=47)]
    (g,) = build_groups(vids)
    assert FLAG_MULTI_EP in g.flags
    assert g.keep_index is None


def test_runtime_mismatch_is_flagged():
    vids = [video("Movies/Some Film (2005).mkv", minutes=120),
            video("Movies/Some.Film.2005.720p.mkv", size=2, w=1280, h=720, minutes=95)]
    (g,) = build_groups(vids)
    assert FLAG_RUNTIME in g.flags and g.keep_index is None


def test_runtime_within_tolerance_is_fine():
    vids = [video("Movies/Some Film (2005).mkv", minutes=120),
            video("Movies/Some.Film.2005.720p.mkv", size=2, w=1280, h=720, minutes=117.5)]
    (g,) = build_groups(vids)
    assert FLAG_RUNTIME not in g.flags and g.keep_index is not None


def test_byte_identical_garbled_name_forms_a_group():
    vids = [video("Movies/Matrix (1999)/movie.mkv", phash="p:abc"),
            video("Unsorted/x7f9q2k.mkv", phash="p:abc")]
    (g,) = build_groups(vids)
    assert FLAG_EXACT in g.flags and "Exact copy" in g.badges
    assert all("Exact copy" in c.badges for c in g.copies)
    assert g.title == "Matrix (1999)"   # from the folder name; the garbled name says nothing


def test_two_garbled_identical_files_group():
    vids = [video("Unsorted/a8f3k2.mkv", phash="p:1"), video("Elsewhere/zz91q.mkv", phash="p:1"),
            video("Elsewhere/zz92q.mkv", phash="p:2")]
    (g,) = build_groups(vids)
    assert len(g.copies) == 2


def test_full_hash_mode_requires_full_hash_match():
    a = video("Unsorted/a8f3k2.mkv", phash="p:1")
    b = video("Elsewhere/zz91q.mkv", phash="p:1")
    a.fhash, b.fhash = "f:1", "f:2"
    assert build_groups([a, b], full_hash=True) == []
    b.fhash = "f:1"
    assert len(build_groups([a, b], full_hash=True)) == 1


def test_hard_links_are_not_suggested_and_free_nothing():
    a = video("Movies/Matrix (1999)/Matrix (1999).mkv", phash="p:x", file_id=(1, 7))
    b = video("Downloads/The.Matrix.1999.1080p.mkv", phash="p:x", file_id=(1, 7))
    (g,) = build_groups([a, b])
    assert FLAG_SAME_FILE in g.flags
    assert g.reclaimable == 0
    assert [c.suggestion for c in g.copies].count("DELETE") == 0


def test_missing_metadata_blocks_suggestion():
    vids = [video("Movies/Some Film (2005).mkv"), video("Movies/Some.Film.2005.720p.mkv", size=2, media=False)]
    (g,) = build_groups(vids)
    assert FLAG_METADATA in g.flags and g.keep_index is None


def test_cd1_cd2_are_not_duplicates():
    vids = [video("Movies/Some Movie (1999)/Some Movie (1999) CD1.avi", minutes=60),
            video("Movies/Some Movie (1999)/Some Movie (1999) CD2.avi", size=4.1, minutes=60)]
    assert build_groups(vids) == []


def test_reclaimable_counts_deleted_copies():
    vids = [video("Movies/Matrix (1999)/Matrix (1999).mkv", size=8, w=3840, h=2160),
            video("Movies/The.Matrix.1999.720p.mkv", size=3, w=1280, h=720),
            video("Movies/The.Matrix.1999.1080p.mkv", size=5)]
    (g,) = build_groups(vids)
    assert g.reclaimable == 8 * 1024 ** 3
