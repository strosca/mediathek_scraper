"""Wrong matches: similar titles that are something else (no network)."""
import pytest

from app import apis, db, importer, matcher, settings
from app.plausible import Wanted, objection, same_title
from test_classify import entry
from test_matcher import add_media

MAR_2025 = 1_742_115_000
F1 = {"id": 911430, "title": "F1 - Der Film", "original_title": "F1", "release_date": "2025-06-25", "popularity": 90,
      "vote_count": 3000, "genre_ids": [28, 18]}
DETAILS = {
    "/movie/911430": {**F1, "runtime": 156, "imdb_id": "tt16311594", "genres": [{"id": 28, "name": "Action"}]},
    "/movie/1": {"id": 1, "title": "Arctic", "original_title": "Arctic", "release_date": "2018-05-10", "runtime": 98,
                 "genres": [{"id": 18, "name": "Drama"}]},
}


@pytest.fixture
def tmdb(monkeypatch, clean_db):
    def get(path, params=None, max_age=0):
        q = (params or {}).get("query")
        if not q:
            return DETAILS.get(path, {"_not_found": True})
        if path == "/search/movie" and "film" in q.lower():
            return {"results": [dict(F1)]}
        if path == "/search/movie" and q == "Arctic":
            return {"results": [dict(DETAILS["/movie/1"])]}
        return {"results": []}
    monkeypatch.setattr(apis, "tmdb_get", get)
    settings.update({"tmdb_api_key": "x"})


def wrong_opera():
    """The state the old rules left behind."""
    mid = add_media("s:swr kultur musikmatinee", "serie", "SWR Kultur Musikmatinee", 2025,
                    items=(("SWR Junge Opernstars 2025 - Der Film", None, None),), duration=46 * 60)
    db.execute("UPDATE media SET latest_ts=? WHERE id=?", (MAR_2025, mid))
    db.execute("UPDATE media SET match_status='matched', tmdb_type='movie', tmdb_id=911430, tmdb_title='F1 - Der Film', "
               "original_title='F1', tmdb_year=2025, imdb_id='tt16311594', imdb_rating=7.6, imdb_votes=409701, "
               "rt_score=82, score=78 WHERE id=?", (mid,))
    return mid


@pytest.mark.parametrize("w,cand,ok", [
    # every single objection is enough
    (Wanted("SWR Junge Opernstars 2025 - Der Film", year=2025, minutes=46, aired=MAR_2025), F1 | {"_runtime": 156}, False),
    (Wanted("Napoleon", minutes=150, doku=True), {"title": "Napoleon", "release_date": "2023-11-22", "_runtime": 158,
                                                  "genre_ids": [36, 10752]}, False),
    (Wanted("Das Boot - Die Dokumentation", minutes=145, doku=True),
     {"title": "Das Boot", "release_date": "1981-09-17", "_runtime": 149, "genre_ids": [18]}, False),
    (Wanted("Mord in Wien", year=2020, minutes=89), {"title": "Mord in Bonn", "release_date": "2020-02-01",
                                                     "_runtime": 90}, False),
    (Wanted("Ostwind", year=2013, minutes=98), {"title": "Ostwind 2", "release_date": "2015-05-14", "_runtime": 103}, False),
    (Wanted("Verloren", minutes=89), {"title": "Verloren", "release_date": "2018-01-01", "_runtime": 101}, False),
    (Wanted("Arctic", year=2010, minutes=95), {"title": "Arctic", "release_date": "2018-05-10", "_runtime": 98}, False),
    # the right ones still pass
    (Wanted("Arctic", year=2018, minutes=94), {"title": "Arctic", "release_date": "2018-05-10", "_runtime": 98}, True),
    (Wanted("Seraphim Falls - Gnadenlose Jagd", year=2006, minutes=106),
     {"title": "Seraphim Falls", "release_date": "2007-01-26", "_runtime": 112}, True),
    (Wanted("Goldfinger", year=1964, minutes=105),
     {"title": "James Bond 007 - Goldfinger", "release_date": "1964-09-17", "_runtime": 110}, True),
    (Wanted("F1 - Der Film", year=2025, minutes=150), F1 | {"_runtime": 156}, True),
    (Wanted("Sabotage - Weiblicher Widerstand in Auschwitz", minutes=51, doku=True),
     {"title": "Sabotage", "release_date": "1936-12-02", "_runtime": 76, "genre_ids": [80]}, False),
    (Wanted("Che Guevara", minutes=49, doku=True), {"title": "Che Guevara - Der Körper und der Mythos",
                                                    "release_date": "2007-01-01", "_runtime": 52, "genre_ids": [99]}, False),
    # a feature film filed under a documentary topic
    (Wanted("Creation Stories - Der Mann, der Oasis entdeckte", minutes=105, doku=True),
     {"title": "Creation Stories - Der Mann, der Oasis entdeckte", "release_date": "2021-02-20", "_runtime": 105,
      "genre_ids": [18]}, True),
    # a documentary cut down for TV
    (Wanted("Die Stille der Wale", year=2021, minutes=52, doku=True),
     {"title": "Die Stille der Wale", "release_date": "2021-03-01", "_runtime": 95, "genre_ids": [99]}, True),
])
def test_objections(w, cand, ok):
    assert (objection(w, cand) is None) is ok, objection(w, cand)


@pytest.mark.parametrize("w,cand,ok", [
    (Wanted("Dracula - Die wahre Geschichte der Vampire", doku=True),
     {"name": "Dracula", "first_air_date": "2020-01-01", "genre_ids": [18]}, False),
    (Wanted("Der Anschlag"), {"name": "11.22.63 - Der Anschlag", "first_air_date": "2016-02-15"}, False),
    (Wanted("Ted Bundy"), {"name": "Ted Bundy: Selbstporträt eines Serienmörders", "first_air_date": "2019-01-24"}, False),
    (Wanted("Blackwater", year=2023), {"name": "Blackwater - Im Schatten der Vergangenheit",
                                       "first_air_date": "2023-10-01"}, True),
    (Wanted("Tatort", year=2017), {"name": "Tatort", "first_air_date": "1970-11-29"}, True),
])
def test_objections_to_shows(w, cand, ok):
    assert (objection(w, cand, tv=True) is None) is ok


def test_same_title():
    assert same_title("Der Medicus", "Medicus") == 0.98 and same_title("Keinohrhasen", "Kein Ohr Hasen") == 1.0
    assert same_title("Des Mörders Tochter", "Die Mörder Tochter") > 0.9
    for a, b in [("Tod in Bern", "Tod in Berlin"), ("Mord am See Teil 1", "Mord am See Teil 2"), ("Der Film", "Das Ende")]:
        assert same_title(a, b) == 0


def test_film_about_something_is_a_doku():
    from app.classify import Classifier
    clf = Classifier(min_film=60, min_episode=20, min_doku=40, disabled_channels=[], exclude_topics=[])
    c = clf.classify(entry("SWR Kultur Musikmatinee", "SWR Junge Opernstars 2025 - Der Film", minutes=46,
                           desc="Der Film über SWR Junge Opernstars 2025: Die Filmautorin Juliane Sauter stellt ..."))
    assert (c.kind, c.name) == ("doku", "SWR Junge Opernstars 2025 - Der Film")


def test_opera_stars_are_not_formula_one(tmdb):
    mid = add_media("s:swr kultur musikmatinee", "serie", "SWR Kultur Musikmatinee", 2025,
                    items=(("SWR Junge Opernstars 2025 - Der Film", None, None),), duration=46 * 60)
    assert matcher.run_batch()["unmatched"] == 1
    assert db.query_one("SELECT tmdb_id FROM media WHERE id=?", (mid,))["tmdb_id"] is None


def test_old_wrong_match_is_corrected(tmdb):
    mid = wrong_opera()
    good = add_media("m:arctic", "film", "Arctic", 2018)
    db.execute("UPDATE media SET match_status='matched', tmdb_type='movie', tmdb_id=1, tmdb_title='Arctic', rt_score=88 "
               "WHERE id=?", (good,))
    stats = matcher.run_batch()
    assert (stats["rechecked"], stats["corrected"], stats["flagged"]) == (2, 1, 0)
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["match_status"] == "unmatched" and m["kind"] == "serie"
    assert all(m[k] is None for k in ("tmdb_id", "tmdb_title", "original_title", "imdb_id", "imdb_rating", "rt_score",
                                      "score"))
    assert m["match_flag"] == "changed" and "F1 - Der Film (2025)" in m["match_note"]
    g = db.query_one("SELECT * FROM media WHERE id=?", (good,))
    assert g["tmdb_id"] == 1 and g["rt_score"] == 88 and g["match_flag"] is None
    assert matcher.run_batch()["rechecked"] == 0  # once per rule version


def test_downloaded_title_is_only_flagged(tmdb):
    from fastapi.testclient import TestClient
    from app.main import app
    mid = wrong_opera()
    db.execute("UPDATE items SET downloaded_path='/x/F1.mp4' WHERE media_id=?", (mid,))
    assert matcher.run_batch()["flagged"] == 1
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["tmdb_id"] == 911430 and m["imdb_rating"] == 7.6 and m["match_flag"] == "check"
    c = TestClient(app)
    html = c.get("/jobs").text
    assert "Zuordnung vermutlich falsch (1)" in html and "Passt so" in html
    assert "vermutlich falsch" not in c.post(f"/title/{mid}/match/confirm").text
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["match_status"] == "manual" and m["match_flag"] is None and m["tmdb_id"] == 911430


def test_manual_match_is_never_rechecked(tmdb):
    mid = wrong_opera()
    db.execute("UPDATE media SET match_status='manual' WHERE id=?", (mid,))
    assert matcher.run_batch()["rechecked"] == 0


def test_network_error_keeps_match(tmdb, monkeypatch):
    mid = wrong_opera()

    def down(*a, **k):
        raise apis.ApiError("TMDB nicht erreichbar")
    monkeypatch.setattr(apis, "tmdb_get", down)
    matcher.run_rechecks(10, 10)
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["tmdb_id"] == 911430 and m["match_status"] == "matched" and m["match_version"] == 0


def _import(clf_entries):
    from collections import defaultdict
    from app.classify import Classifier
    clf = Classifier(min_film=60, min_episode=20, min_doku=40, disabled_channels=[], exclude_topics=[])
    c0 = [clf.classify(e) for e in clf_entries]
    items = defaultdict(list)
    for c in c0:
        items[c.item_key()].append(c)
    importer.store({c0[0].media_key: {"cands": c0, "items": items, "kind": "serie", "name": c0[0].name, "year": None,
                                      "orig_title": None, "is_doku": False, "channels": "ARD", "description": ""}})


def test_import_keeps_film_kind_until_more_episodes_arrive(clean_db):
    one = entry("Servus Eddie", "Spätes Glück", desc="Spielfilm nein")
    one.description = "Fernsehfilm Deutschland 2020"
    two = entry("Servus Eddie", "Neues Glück", desc="Fernsehfilm Deutschland 2021")
    two.url += "2"
    _import([one])
    db.execute("UPDATE media SET match_status='matched', tmdb_type='movie', tmdb_id=5, kind='film', match_version=1")
    _import([one])
    m = db.query_one("SELECT kind, match_version FROM media")
    assert (m["kind"], m["match_version"]) == ("film", 1)
    _import([one, two])
    m = db.query_one("SELECT kind, match_version FROM media")
    assert (m["kind"], m["match_version"]) == ("serie", 0)


def test_3sat_credit_is_not_part_of_the_title(clean_db):
    mid = add_media("m:x", "doku", "Safari - Dokumentarfilm von Ulrich Seidl, Österreich 2016")
    kind, w = matcher._wanted(db.query_one("SELECT * FROM media WHERE id=?", (mid,)))[0]
    assert (kind, w.title, w.year) == ("movie", "Safari", 2016)


def test_same_title_beats_popular_film_that_contains_it(monkeypatch, clean_db):
    films = {1: {"id": 1, "title": "Spy Kids - Alle Zeit der Welt", "release_date": "2011-08-18", "runtime": 89,
                 "popularity": 40, "vote_count": 2000},
             2: {"id": 2, "title": "Alle Zeit der Welt", "release_date": "2011-11-24", "runtime": 96}}
    monkeypatch.setattr(apis, "tmdb_search", lambda *a: [dict(f) for f in films.values()])
    monkeypatch.setattr(apis, "tmdb_details", lambda kind, i: films[i])
    assert matcher.best_match("movie", Wanted("Alle Zeit der Welt", year=2011, minutes=88))[0]["id"] == 2
