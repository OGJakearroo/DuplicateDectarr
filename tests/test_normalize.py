import pytest

from dupdetect.engine.normalize import canonical_edition, normalize_title, roman_to_int


@pytest.mark.parametrize("a,b", [
    ("The Matrix", "the matrix"),                 # case
    ("The Matrix", "Matrix"),                     # leading The
    ("Matrix, The", "The Matrix"),                # trailing ", The"
    ("Fast & Furious", "Fast and Furious"),       # & / and
    ("Rocky II", "Rocky 2"),                      # roman numerals
    ("Star Wars Episode IV", "Star Wars Episode 4"),
    ("Amélie", "Amelie"),                         # accents
    ("Léon: The Professional", "Leon The Professional"),
    ("Spider-Man", "Spiderman"),                  # punctuation / spacing
    ("Ocean's Eleven", "Oceans Eleven"),          # apostrophes
    ("Mission: Impossible", "Mission Impossible"),
    ("WALL·E", "WALL E"),
])
def test_titles_that_match(a, b):
    assert normalize_title(a) == normalize_title(b)


@pytest.mark.parametrize("a,b", [
    ("Rocky II", "Rocky III"),
    ("Alien", "Aliens"),
    ("The Thing", "Thing 2"),
    ("Toy Story 2", "Toy Story 3"),
])
def test_titles_that_differ(a, b):
    assert normalize_title(a) != normalize_title(b)


def test_roman_numerals():
    assert roman_to_int("iv") == 4
    assert roman_to_int("ix") == 9
    assert roman_to_int("xiv") == 14
    assert roman_to_int("xxxix") == 39
    assert roman_to_int("mix") is None
    assert roman_to_int("iiii") is None
    assert roman_to_int("") is None


def test_canonical_edition():
    assert canonical_edition("Director's Cut") == "Director's Cut"
    assert canonical_edition("Directors Cut") == "Director's Cut"
    assert canonical_edition("Extended") == "Extended"
    assert canonical_edition("Final Cut") == "Final Cut"
    assert canonical_edition(None) is None
    assert canonical_edition(["Remastered", "Extended"]) == "Extended + Remastered"
