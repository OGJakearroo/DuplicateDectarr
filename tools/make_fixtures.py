"""Build a fake media library for testing DuplicateDectarr.

    python tools/make_fixtures.py <destination folder>

Videos are valid Matroska headers (MediaInfo reads real resolution, codec, HDR,
runtime and track counts) padded to realistic sizes as sparse files, so a
"20 GB" 2160p file takes almost no disk space.

The library contains:
- the same movie at 720p / 1080p / 2160p under different naming styles
- one byte-identical copy of the 1080p file under a garbled name
- the same episode as S01E02 and 1x02
- a multi-episode file (S01E03-E04) in two naming styles, and an overlap case
- a season-pack folder
- a remake with a different year (must NOT match), for a movie and a show
- a Director's Cut (grouped and flagged)
- a sample, a trailer and videos under the 100 MB limit (ignored)
- folders with mixed extra files (.nfo, .srt, posters, fanart, .txt)
- a path longer than 260 characters
- unicode names matched through .nfo IMDb IDs, and same-name films with different IDs
- a show downloaded twice into the same series folder ("The Expanse"): a 720p season pack next to
  "Season 1", "Season 2 (1)" as a byte-identical copy of "Season 2", a doubled episode inside
  "Season 3", and a partial "Redownload" folder that "Season 4" already covers
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fakemkv import FakeVideo, write_fake_mkv  # noqa: E402

MB = 1024 * 1024


def _long(p: str) -> str:
    p = os.path.abspath(p)
    if sys.platform != "win32" or p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


class Builder:
    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(root)
        self.paths: dict[str, str] = {}
        self._seed = 1000

    def path(self, rel: str) -> str:
        return os.path.join(self.root, *rel.split("/"))

    def video(self, name: str, rel: str, size_mb: float, v: FakeVideo, seed: int | None = None) -> str:
        p = self.path(rel)
        os.makedirs(_long(os.path.dirname(p)), exist_ok=True)
        self._seed += 1
        write_fake_mkv(_long(p), int(size_mb * MB), v, seed if seed is not None else self._seed)
        self.paths[name] = p
        return p

    def text(self, rel: str, content: str, name: str | None = None) -> str:
        p = self.path(rel)
        os.makedirs(_long(os.path.dirname(p)), exist_ok=True)
        with open(_long(p), "w", encoding="utf-8") as f:
            f.write(content)
        if name:
            self.paths[name] = p
        return p

    def blob(self, rel: str, size: int = 20_000) -> str:
        p = self.path(rel)
        os.makedirs(_long(os.path.dirname(p)), exist_ok=True)
        with open(_long(p), "wb") as f:
            f.write(os.urandom(size))
        return p


def kodi_movie_nfo(title: str, year: int, imdb: str | None = None, tmdb: str | None = None, tag="imdb") -> str:
    ids = ""
    if imdb and tag == "uniqueid":
        ids += f'  <uniqueid type="imdb" default="true">{imdb}</uniqueid>\n'
    elif imdb:
        ids += f"  <imdbid>{imdb}</imdbid>\n"
    if tmdb:
        ids += f'  <uniqueid type="tmdb">{tmdb}</uniqueid>\n'
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n<movie>\n  <title>{title}</title>\n'
            f"  <year>{year}</year>\n{ids}</movie>\n")


def build(dest: str) -> dict[str, str]:
    """Create the library under ``dest``; returns a name -> path map of interesting files."""
    b = Builder(dest)
    M, T = "Movies", "TV"

    # --- The Matrix: 720p / 1080p / 2160p, garbled exact copy, sample, trailer ---------------
    b.video("matrix_720", f"{M}/The.Matrix.1999.720p.BluRay.x264-GRP/The.Matrix.1999.720p.BluRay.x264-GRP.mkv",
            4400, FakeVideo(1280, 720, "h264", 136.3, audio=["ac3"]))
    b.text(f"{M}/The.Matrix.1999.720p.BluRay.x264-GRP/The.Matrix.1999.720p.BluRay.x264-GRP.nfo",
           "  .: GRP PRESENTS :.\n  The Matrix (1999)\n  https://www.imdb.com/title/tt0133093/\n")
    b.text(f"{M}/The.Matrix.1999.720p.BluRay.x264-GRP/RARBG.txt", "Downloaded from somewhere\n")
    b.video("matrix_sample", f"{M}/The.Matrix.1999.720p.BluRay.x264-GRP/Sample/sample-the.matrix.1999.720p.mkv",
            150, FakeVideo(1280, 720, "h264", 1.0))

    matrix_1080 = FakeVideo(1920, 800, "hevc", 136.3, audio=["dts", "ac3"], subs=1, video_bps=9_000_000)
    b.video("matrix_1080", f"{M}/Matrix (1999)/movie.mkv", 9600, matrix_1080, seed=4242)
    b.text(f"{M}/Matrix (1999)/movie.nfo", kodi_movie_nfo("The Matrix", 1999, "tt0133093", "603", tag="uniqueid"))
    b.blob(f"{M}/Matrix (1999)/poster.jpg")
    b.blob(f"{M}/Matrix (1999)/fanart.jpg")
    b.text(f"{M}/Matrix (1999)/movie.en.srt", "1\n00:00:01,000 --> 00:00:02,000\nWake up, Neo.\n")
    b.video("matrix_trailer", f"{M}/Matrix (1999)/The Matrix (1999)-trailer.mkv", 120,
            FakeVideo(1920, 1080, "h264", 2.4))

    b.video("matrix_2160", f"{M}/Downloads/the matrix (1999) [2160p HDR].mkv", 21000,
            FakeVideo(3840, 2160, "hevc", 136.3, hdr=True, audio=["truehd", "ac3"], subs=2,
                      video_bps=19_000_000))
    b.video("matrix_garbled", f"{M}/Unsorted/x7f9q2k.mkv", 9600, matrix_1080, seed=4242)

    # --- Remake with a different year (must not match) -------------------------------------
    b.video("recall_1990", f"{M}/Total Recall (1990)/Total Recall (1990).mkv", 9100,
            FakeVideo(1920, 1080, "h264", 113.0))
    b.video("recall_2012", f"{M}/Total.Recall.2012.1080p.BluRay.x264/Total.Recall.2012.1080p.BluRay.x264.mkv",
            9300, FakeVideo(1920, 1080, "h264", 118.0))
    b.video("recall_2012_720", f"{M}/Total Recall (2012) 720p.mkv", 3900, FakeVideo(1280, 720, "h264", 118.2))

    # --- Director's Cut: grouped and flagged --------------------------------------------------
    b.video("blade_std", f"{M}/Blade Runner (1982)/Blade Runner (1982).mkv", 8700,
            FakeVideo(1920, 1080, "h264", 117.0))
    b.text(f"{M}/Blade Runner (1982)/Blade Runner (1982).nfo", kodi_movie_nfo("Blade Runner", 1982, "tt0083658"))
    b.video("blade_dc", f"{M}/Blade.Runner.1982.Directors.Cut.1080p.BluRay.x264/"
                        "Blade.Runner.1982.Directors.Cut.1080p.BluRay.x264.mkv",
            8800, FakeVideo(1920, 1080, "h264", 116.6))

    # --- Title normalisation --------------------------------------------------------------------
    b.video("amelie_1080", f"{M}/Amélie (2001)/Amélie (2001).mkv", 7000, FakeVideo(1920, 1040, "h264", 122.0))
    b.blob(f"{M}/Amélie (2001)/poster.jpg")
    b.video("amelie_720", f"{M}/Amelie.2001.720p.WEB-DL.mkv", 2600, FakeVideo(1280, 694, "h264", 122.1))
    b.video("fast_amp", f"{M}/Fast & Furious (2009)/Fast & Furious (2009).mkv", 6000,
            FakeVideo(1920, 800, "hevc", 107.0))
    b.video("fast_and", f"{M}/Fast.and.Furious.2009.1080p.BluRay.x264.mkv", 8000,
            FakeVideo(1920, 800, "h264", 107.0))
    b.video("rocky_roman", f"{M}/Rocky II (1979)/Rocky II (1979).mkv", 5000, FakeVideo(1920, 1080, "h264", 119.0))
    b.video("rocky_digit", f"{M}/Rocky.2.1979.720p.mkv", 2500, FakeVideo(1280, 720, "h264", 119.0))
    b.video("matrix_comma", f"{M}/Old Rips/Matrix, The (1999).avi", 1400, FakeVideo(720, 304, "xvid", 136.0))

    # --- IDs: unicode name matched by IMDb ID; same name with different IDs not matched ------
    b.video("spirited_en", f"{M}/Spirited Away (2001)/Spirited Away (2001).mkv", 6100,
            FakeVideo(1920, 1038, "h264", 125.0))
    b.text(f"{M}/Spirited Away (2001)/Spirited Away (2001).nfo",
           kodi_movie_nfo("Spirited Away", 2001, "tt0245429", tag="uniqueid"))
    b.video("spirited_jp", f"{M}/千と千尋の神隠し (2001)/千と千尋の神隠し.mkv", 5200,
            FakeVideo(1920, 1038, "hevc", 125.0))
    b.text(f"{M}/千と千尋の神隠し (2001)/千と千尋の神隠し.nfo", kodi_movie_nfo("千と千尋の神隠し", 2001, "tt0245429"))
    b.video("crash_2004", f"{M}/Drama/Crash.mkv", 4300, FakeVideo(1920, 1080, "h264", 112.0))
    b.text(f"{M}/Drama/Crash.nfo", kodi_movie_nfo("Crash", 2004, "tt0375679"))
    b.video("crash_1996", f"{M}/Cronenberg/Crash.mkv", 4100, FakeVideo(1920, 1080, "h264", 100.0))
    b.text(f"{M}/Cronenberg/Crash.nfo", kodi_movie_nfo("Crash", 1996, "tt0115964"))

    # --- Under the size limit (ignored) -----------------------------------------------------------
    b.video("short_a", f"{M}/Short Film (2015)/Short Film (2015).mkv", 50, FakeVideo(1920, 1080, "h264", 9.0))
    b.video("short_b", f"{M}/Short.Film.2015.720p.mkv", 60, FakeVideo(1280, 720, "h264", 9.0))

    # --- Path longer than 260 characters ----------------------------------------------------------
    deep = "/".join(f"A Very Long Collection Folder Name Number {i} For Testing Long Paths" for i in range(1, 5))
    b.video("inception_long", f"{M}/Collections/{deep}/Inception (2010)/Inception (2010).mkv", 9900,
            FakeVideo(1920, 1080, "hevc", 148.0, audio=["eac3"], subs=3))
    b.text(f"{M}/Collections/{deep}/Inception (2010)/Inception (2010).nfo",
           kodi_movie_nfo("Inception", 2010, "tt1375666"))
    b.video("inception_720", f"{M}/Inception.2010.720p.BluRay.x264.mkv", 4800, FakeVideo(1280, 720, "h264", 148.0))

    # --- TV: same episode as S01E02 and 1x02 ------------------------------------------------------
    b.text(f"{T}/Breaking Bad (2008)/tvshow.nfo",
           '<tvshow>\n  <title>Breaking Bad</title>\n  <uniqueid type="tvdb" default="true">81189</uniqueid>\n</tvshow>\n')
    b.video("bb_s01e02_sxe", f"{T}/Breaking Bad/Season 01/Breaking.Bad.S01E02.720p.HDTV.x264-GRP.mkv", 1150,
            FakeVideo(1280, 720, "h264", 48.0))
    b.video("bb_s01e02_x", f"{T}/Breaking Bad (2008)/Season 1/Breaking Bad - 1x02 - Cat's in the Bag.mkv", 2300,
            FakeVideo(1920, 1080, "hevc", 48.1))
    b.text(f"{T}/Breaking Bad (2008)/Season 1/Breaking Bad - 1x02 - Cat's in the Bag.en.srt", "1\n")
    b.text(f"{T}/Breaking Bad (2008)/Season 1/Breaking Bad - 1x02 - Cat's in the Bag.nfo",
           "<episodedetails>\n  <title>Cat's in the Bag...</title>\n  <season>1</season>\n  <episode>2</episode>\n"
           '  <uniqueid type="tvdb">349233</uniqueid>\n</episodedetails>\n')
    b.blob(f"{T}/Breaking Bad (2008)/Season 1/Breaking Bad - 1x02 - Cat's in the Bag-thumb.jpg")

    # --- Multi-episode file in two styles, and an overlap case ---------------------------------
    b.video("bb_multi_sxe", f"{T}/Breaking Bad/Season 01/Breaking.Bad.S01E03-E04.720p.HDTV.x264.mkv", 2250,
            FakeVideo(1280, 720, "h264", 95.0))
    b.video("bb_multi_x", f"{T}/Breaking Bad (2008)/Season 1/Breaking Bad - 1x03-1x04.mkv", 4500,
            FakeVideo(1920, 1080, "hevc", 95.2))
    b.video("bb_s02_multi", f"{T}/Breaking Bad/Season 02/Breaking.Bad.S02E01E02.720p.mkv", 2210,
            FakeVideo(1280, 720, "h264", 94.0))
    b.video("bb_s02e01", f"{T}/Breaking Bad (2008)/Season 2/Breaking Bad - 2x01 - Seven Thirty-Seven.mkv", 2350,
            FakeVideo(1920, 1080, "h264", 47.0))

    # --- Season-pack folder -----------------------------------------------------------------------
    b.video("bb_pack_e05", f"{T}/Breaking.Bad.S01.1080p.BluRay.x264-GRP/Breaking.Bad.S01E05.1080p.BluRay.x264-GRP.mkv",
            2400, FakeVideo(1920, 1080, "h264", 47.5))
    b.text(f"{T}/Breaking.Bad.S01.1080p.BluRay.x264-GRP/breaking.bad.s01.1080p.bluray.x264-grp.nfo", "scene nfo\n")
    b.video("bb_lib_e05", f"{T}/Breaking Bad/Season 01/Breaking Bad - S01E05 - Gray Matter.mkv", 1200,
            FakeVideo(1280, 720, "h264", 47.4))

    # --- Show remake with a different year (must not match) -------------------------------------
    b.video("bsg_1978", f"{T}/Battlestar Galactica (1978)/Season 1/Battlestar Galactica (1978) - S01E01.mkv",
            1300, FakeVideo(720, 480, "mpeg2", 48.0))
    b.video("bsg_2004", f"{T}/Battlestar Galactica (2004)/Season 1/Battlestar Galactica (2004) - S01E01.mkv",
            2100, FakeVideo(1920, 1080, "h264", 44.0))

    # --- "Trailer" in a show name is not a trailer --------------------------------------------
    b.video("tpb_a", f"{T}/Trailer Park Boys/Season 1/Trailer.Park.Boys.S01E01.DVDRip.XviD.avi", 350,
            FakeVideo(640, 480, "xvid", 23.0))
    b.video("tpb_b", f"{T}/Trailer Park Boys/Trailer Park Boys - 1x01.mkv", 700, FakeVideo(1280, 720, "h264", 23.1))

    # --- A show downloaded twice into the same series folder ------------------------------------
    ex = f"{T}/The Expanse"
    hd = FakeVideo(1920, 1080, "hevc", 47.0, audio=["eac3"], subs=1)
    sd = FakeVideo(1280, 720, "h264", 47.1)
    # Season 1 in library style, plus a 720p season pack dumped next to it.
    for e, (big, small) in enumerate([(2010, 1105), (2020, 1115), (2030, 1125)], start=1):
        b.video(f"ex_s1e{e}", f"{ex}/Season 1/The Expanse - S01E0{e}.mkv", big, hd)
        b.video(f"ex_pack_e{e}", f"{ex}/The.Expanse.S01.720p.WEB-DL-GRP/The.Expanse.S01E0{e}.720p.WEB-DL-GRP.mkv",
                small, sd)
    b.text(f"{ex}/The.Expanse.S01.720p.WEB-DL-GRP/the.expanse.s01.720p.web-dl-grp.nfo", "scene nfo\n")
    # Season 2 copied twice: "Season 2" and "Season 2 (1)" are byte-identical.
    for e, size in enumerate([2111, 2121], start=1):
        b.video(f"ex_s2e{e}", f"{ex}/Season 2/The Expanse - S02E0{e}.mkv", size, hd, seed=7000 + e)
        b.video(f"ex_s2copy_e{e}", f"{ex}/Season 2 (1)/The Expanse - S02E0{e}.mkv", size, hd, seed=7000 + e)
        for d in ("Season 2", "Season 2 (1)"):
            b.text(f"{ex}/{d}/The Expanse - S02E0{e}.en.srt", "1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    # Season 3: one episode doubled inside the same folder.
    b.video("ex_s3e1", f"{ex}/Season 3/The Expanse - S03E01.mkv", 2131, hd)
    b.video("ex_s3e1_dup", f"{ex}/Season 3/The.Expanse.S03E01.720p.WEB-DL.mkv", 1131, sd)
    b.video("ex_s3e2", f"{ex}/Season 3/The Expanse - S03E02.mkv", 2141, hd)
    # Season 4 complete; a partial "Redownload" folder holds two of its episodes again at 720p.
    for e, size in enumerate([2151, 2161, 2171], start=1):
        b.video(f"ex_s4e{e}", f"{ex}/Season 4/The Expanse - S04E0{e}.mkv", size, hd)
    for e, size in enumerate([1151, 1161], start=1):
        b.video(f"ex_redl_e{e}", f"{ex}/Redownload/The.Expanse.S04E0{e}.720p.mkv", size, sd)
    return b.paths


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    out = build(sys.argv[1])
    print(f"Built {len(out)} named files under {os.path.abspath(sys.argv[1])}")
    for k, v in out.items():
        print(f"  {k:18} {v}")
