import time

import pytest
from helpers import native

from dupdetect.engine import parsing
from dupdetect.engine.parsing import extra_video_reason, parse_nfo_text, parse_video_path

KW = ["sample", "trailer", "featurette"]
FOLDERS = ["sample", "samples", "trailers", "featurettes", "extras"]


@pytest.mark.parametrize("piece", ["thetvdb.com/", "imdb.", "<uniqueid", "<uniqueid >", "<id> ", "{edition ", "[imdb ", "<tmdb>1", "<", "tt1234567", "< "])
def test_made_up_nfo_files_and_names_dont_take_long(piece):
    text = (piece * (512 * 1024 // len(piece)))
    start = time.monotonic()
    parse_nfo_text(text)
    parse_nfo_text(piece + " " * (512 * 1024))
    parse_nfo_text(piece + "1" * (512 * 1024))
    for rx in (parsing._ID_TAG_RE, parsing._PLEX_EDITION_RE):
        rx.sub(" ", text)
        rx.sub(" ", piece + " " * (512 * 1024))
    assert time.monotonic() - start < 5


def test_season_with_too_many_digits():
    assert parse_nfo_text("<episodedetails><season>" + "1" * 6000 + "</season></episodedetails>")["season"] is None


def p(path):
    return parse_video_path(native("\\\\nas\\media\\" + path.replace("/", "\\")))


def test_movie_naming_styles_agree():
    a = p("Movies/The.Matrix.1999.1080p.BluRay.x264-GRP.mkv")
    b = p("Movies/Matrix (1999)/movie.mkv")
    c = p("Downloads/the matrix (1999) [2160p HDR].mkv")
    d = p("Old/Matrix, The (1999).avi")
    for x in (a, b, c, d):
        assert x.kind == "movie"
        assert x.year == 1999
        assert x.norm_title == "matrix"


def test_episode_formats_agree():
    a = p("TV/Breaking Bad/Season 01/Breaking.Bad.S01E02.720p.HDTV.x264.mkv")
    b = p("TV/Breaking Bad (2008)/Season 1/Breaking Bad - 1x02 - Cat's in the Bag.mkv")
    for x in (a, b):
        assert x.kind == "episode"
        assert x.norm_title == "breakingbad"
        assert x.season == 1 and x.episodes == (2,)
    assert b.year == 2008


@pytest.mark.parametrize("name", [
    "Breaking.Bad.S01E03-E04.mkv", "Breaking.Bad.S01E03E04.mkv", "Breaking Bad - 1x03-1x04.mkv",
])
def test_multi_episode(name):
    x = p("TV/Breaking Bad/Season 01/" + name)
    assert x.season == 1 and x.episodes == (3, 4)


def test_season_pack_folder():
    x = p("TV/Breaking.Bad.S01.1080p.BluRay.x264-GRP/Breaking.Bad.S01E05.1080p.BluRay.x264-GRP.mkv")
    assert (x.norm_title, x.season, x.episodes) == ("breakingbad", 1, (5,))


@pytest.mark.parametrize("name, want", [
    ("TV/Show.S01E01-E10.Complete/Show.S01E05.mkv", (1, (5,))),
    ("TV/Show S01E01-E10 1080p/Show - S01E05-E06.mkv", (1, (5, 6))),
    ("TV/Show.S01E01-E10.1080p/Show.1x07.mkv", (1, (7,))),
    ("TV/Show.S01E07.720p-GRP/Show.S01E08.mkv", (1, (8,))),
    ("TV/Show.S01E01-E10.1080p/abcdef.mkv", (1, ())),
])
def test_file_name_goes_before_its_folder(name, want):
    """Read as the whole range, ten different episodes would be ten copies of each other."""
    r = p(name)
    assert (r.season, r.episodes) == want


def test_halves_of_a_file():
    assert [p(f"Movies/Film (2001)/Film (2001)-disc{n}.mkv").part for n in (1, 2)] == [1, 2]
    a, b = p("TV/Show/Season 01/Show - S01E05a.mkv"), p("TV/Show/Season 01/Show - S01E05b.mkv")
    assert (a.part, b.part) == (1, 2) and a.episodes == b.episodes == (5,)
    assert p("Movies/Film (2001)/Film (2001).mkv").part is None


def test_episode_number_only_file_in_season_folder():
    x = p("TV/Breaking Bad/Season 1/05 - Gray Matter.mkv")
    assert (x.norm_title, x.season, x.episodes) == ("breakingbad", 1, (5,))


def test_junk_tags_removed():
    x = p("[GRP] The.Matrix.1999.REMASTERED.1080p.BluRay.x265.10bit-GRP.mkv")
    assert x.norm_title == "matrix" and x.year == 1999


def test_editions():
    assert p("Blade.Runner.1982.Directors.Cut.1080p.mkv").edition == "Director's Cut"
    assert p("Blade Runner (1982) {edition-Final Cut}.mkv").edition == "Final Cut"
    assert p("Blade Runner (1982) {edition-Final Cut}.mkv").kind == "movie"
    assert p("Aliens (1986) Extended Edition.mkv").edition == "Extended"
    assert p("Blade Runner (1982).mkv").edition is None


def test_id_tags_in_names():
    x = p("Movies/The Matrix (1999) {imdb-tt0133093}/The Matrix (1999) {imdb-tt0133093}.mkv")
    assert x.ids == {"imdb": "tt0133093"}
    assert x.norm_title == "matrix" and x.year == 1999
    y = p("Movies/The Matrix (1999) [tmdbid-603]/The Matrix.mkv")
    assert y.ids == {"tmdb": "603"}


def test_cd_parts_are_distinguished():
    a = p("Movies/Some Movie (1999)/Some Movie (1999) CD1.avi")
    b = p("Movies/Some Movie (1999)/Some Movie (1999) CD2.avi")
    assert a.part == 1 and b.part == 2


def test_daily_show_dates():
    x = p("TV/The Daily Show/The.Daily.Show.2024.03.15.mkv")
    assert x.kind == "episode" and x.date == "2024-03-15"


def test_trailer_in_show_name_is_not_a_trailer():
    root = native("\\\\nas\\media\\TV")
    for rel in ("Trailer Park Boys\\Season 1\\Trailer.Park.Boys.S01E01.DVDRip.XviD.avi",
                "Trailer Park Boys\\Trailer Park Boys - 1x01.mkv"):
        path = native(root + "\\" + rel)
        parsed = parse_video_path(path)
        assert parsed.norm_title == "trailerparkboys"
        assert extra_video_reason(path, root, parsed, KW, FOLDERS) is None


@pytest.mark.parametrize("rel", [
    "The.Matrix.1999.720p\\Sample\\sample.mkv",
    "The.Matrix.1999.720p\\sample-the.matrix.1999.720p.mkv",
    "Matrix (1999)\\The Matrix (1999)-trailer.mkv",
    "The.Matrix.1999.Trailer.mkv",
    "Matrix (1999)\\Featurettes\\Making Of.mkv",
    "Matrix (1999)\\Matrix.1999.Featurette.Bullet.Time.mkv",
    "Matrix (1999)\\The Matrix (1999)-behindthescenes.mkv",
])
def test_extras_are_ignored(rel):
    root = native("\\\\nas\\media\\Movies")
    path = native(root + "\\" + rel)
    assert extra_video_reason(path, root, parse_video_path(path), KW, FOLDERS)


def test_kodi_movie_nfo():
    info = parse_nfo_text('<?xml version="1.0"?><movie><title>The Matrix</title>'
                          '<uniqueid type="imdb" default="true">tt0133093</uniqueid>'
                          '<uniqueid type="tmdb">603</uniqueid></movie>')
    assert info["root"] == "movie"
    assert info["ids"] == {"imdb": "tt0133093", "tmdb": "603"}


def test_old_style_nfo_tags_and_scene_nfo_urls():
    assert parse_nfo_text("<movie><id>tt0133093</id></movie>")["ids"] == {"imdb": "tt0133093"}
    assert parse_nfo_text("<movie><imdbid>tt0133093</imdbid><tmdbid>603</tmdbid></movie>")["ids"] == \
        {"imdb": "tt0133093", "tmdb": "603"}
    scene = "  .: GRP :.\n  IMDB: https://www.imdb.com/title/tt0133093/\n  https://www.themoviedb.org/movie/603\n"
    assert parse_nfo_text(scene)["ids"] == {"imdb": "tt0133093", "tmdb": "603"}


def test_episode_nfo():
    info = parse_nfo_text("<episodedetails><season>1</season><episode>2</episode>"
                          '<uniqueid type="tvdb">349233</uniqueid></episodedetails>'
                          "<episodedetails><season>1</season><episode>3</episode>"
                          '<uniqueid type="tvdb">349234</uniqueid></episodedetails>')
    assert info["root"] == "episodedetails"
    assert info["ids"] == {"tvdb": "349233"}
    assert (info["season"], info["episode"]) == (1, 2)


def test_garbage_nfo():
    assert parse_nfo_text("just some text")["ids"] == {}
