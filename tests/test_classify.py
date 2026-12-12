import pytest

from app.classify import Classifier, parse_episode
from app.filmlist import Entry
from app.settings import DEFAULT_EXCLUDE_TOPICS


def entry(topic, title, minutes=90, desc="", channel="ARD"):
    return Entry(channel=channel, topic=topic, title=title, ts=1_700_000_000, duration=minutes * 60, size_mb=900,
                 description=desc, url="https://example.org/v.mp4", website="", url_sub="", url_low="", url_hd="",
                 geo="")


@pytest.fixture(scope="module")
def clf():
    return Classifier(min_film=60, min_episode=20, min_doku=40, disabled_channels=["ARTE.FR"],
                      exclude_topics=DEFAULT_EXCLUDE_TOPICS)


def test_film_from_description(clf):
    c = clf.classify(entry("Filme im Ersten", "Mein Herz in Malaysia", desc="Spielfilm Deutschland/Malaysia 2012 Die ..."))
    assert (c.kind, c.name, c.year) == ("film", "Mein Herz in Malaysia", 2012)


def test_3sat_title_suffix_gives_year(clf):
    c = clf.classify(entry("Spielfilm", "Arctic - Spielfilm, Island 2018", channel="3Sat"))
    assert (c.kind, c.name, c.year) == ("film", "Arctic", 2018)


def test_film_collection_topic_with_highlights(clf):
    c = clf.classify(entry("Spielfilm-Highlights", "James Bond 007 - Goldfinger", minutes=105, channel="ZDF",
                           desc="James Bond erhält den Auftrag, den Geschäftsmann Auric Goldfinger zu überwachen."))
    assert (c.kind, c.name, c.weak) == ("film", "James Bond 007 - Goldfinger", False)
    assert clf.classify(entry("Super League - Highlights", "FC Basel - FC Zürich", minutes=95, channel="SRF")) is None


def test_film_series_topic_with_3sat_suffix(clf):
    c = clf.classify(entry("James Bond 007", "James Bond 007 - In tödlicher Mission - Spielfilm, Großbritannien 1981",
                           minutes=122, channel="3Sat"))
    assert (c.kind, c.name, c.year, c.weak) == ("film", "James Bond 007 - In tödlicher Mission", 1981, False)


def test_3sat_doku_film_von_suffix_stays_doku(clf):
    c = clf.classify(entry("Terra X", "Faszination Wasser: Seen - Film von Claudia Ruby (S01/E10)", minutes=43,
                           channel="3Sat"))
    assert c.kind == "doku" and c.is_doku


def test_untyped_entry_is_weak_film(clf):
    c = clf.classify(entry("James Bond 007", "James Bond 007 - Skyfall", minutes=137, channel="3Sat",
                           desc="James Bond verfolgt den Auftragsmörder Patrice durch Istanbul."))
    assert (c.kind, c.weak) == ("film", True)


def test_crime_series_named_topic(clf):
    c = clf.classify(entry("Tatort", "Schock", desc="Fernsehfilm Österreich 2017 Einen angekündigten Doppelmord"))
    assert (c.kind, c.name, c.ep_title, c.year) == ("serie", "Tatort", "Schock", 2017)
    c = clf.classify(entry("Tatort", "Tatort: Der Mörder in mir", desc="Fernsehfilm Deutschland 2023."))
    assert (c.kind, c.name, c.ep_title) == ("serie", "Tatort", "Der Mörder in mir")


def test_numbered_reihe(clf):
    c = clf.classify(entry("Donna Leon", "Donna Leon (11) – Endstation Venedig", desc="Spielfilm Deutschland 2006"))
    assert (c.kind, c.name, c.episode, c.ep_title) == ("serie", "Donna Leon", 11, "Endstation Venedig")


@pytest.mark.parametrize("title", [
    "Schock (Audiodeskription)", "heute journal vom 6. Dezember 2022 (Gebärdensprache)", "Der Film - Trailer",
])
def test_dropped_variants(clf, title):
    assert clf.classify(entry("Tatort", title)) is None


def test_ov_kept_as_variant(clf):
    c = clf.classify(entry("Kino - Filme", "Some Movie (Originalversion mit Untertitel)", channel="ARTE.DE",
                           desc="Drama, Frankreich 2020"))
    assert c.variant == "ov" and c.name == "Some Movie"


def test_excluded_topic_and_channel(clf):
    assert clf.classify(entry("Tagesschau", "Tagesschau 20:00 Uhr", minutes=30)) is None
    assert clf.classify(entry("Filme", "Un film", channel="ARTE.FR", desc="Spielfilm Frankreich 2020")) is None


def test_min_durations(clf):
    assert clf.classify(entry("Filme", "Kurz", minutes=50, desc="Spielfilm Deutschland 2020")) is None
    assert clf.classify(entry("Morden im Norden", "Folge 31: Die alte Wippe (S02/E15)", minutes=19)) is None
    assert clf.classify(entry("Morden im Norden", "Folge 31: Die alte Wippe (S02/E15)", minutes=45)) is not None


def test_series_episode_markers(clf):
    c = clf.classify(entry("Morden im Norden", "Folge 31: Die alte Wippe (S02/E15)", minutes=45))
    assert (c.name, c.season, c.episode, c.ep_title) == ("Morden im Norden", 2, 15, "Die alte Wippe")
    c = clf.classify(entry("Fernsehfilme und Serien - Serien",
                           "Mord im Mittsommer - Staffel 11 (3/3) - Fall 25: Amanda", channel="ARTE.DE"))
    assert (c.name, c.season, c.episode, c.ep_title) == ("Mord im Mittsommer", 11, 3, "Fall 25: Amanda")


def test_year_numbered_einzeldoku_is_not_series(clf):
    c = clf.classify(entry("ZDFinfo Doku", "Madame Mao – Aufstieg und Fall der Jiang Qing (S2018/E74)", minutes=45,
                           channel="ZDFinfo"))
    assert c.kind == "doku" and c.season is None


def test_parse_episode_variants():
    assert parse_episode("Fertig lustig: Ein sauberer Abgang (Staffel 1, Folge 3)")["episode"] == 3
    p = parse_episode("Faszinierende Erde (3/6): Wüsten")
    assert (p["series_hint"], p["episode"], p["rest"]) == ("Faszinierende Erde", 3, "Wüsten")
    p = parse_episode("Deppert oder dement? · 11.09.23 | Folge 3223")
    assert p["episode"] == 3223 and p["clean"] == "Deppert oder dement?"
