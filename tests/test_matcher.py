"""Matching logic against recorded-style TMDB/OMDb responses (no network)."""
import time

import pytest

from app import apis, autodl, db, matcher, settings

NOW = int(time.time())

TMDB = {
    "/search/movie|Arctic": {"results": [
        {"id": 1, "title": "Arctic", "original_title": "Arctic", "release_date": "2018-05-10", "popularity": 20,
         "vote_count": 1500},
        {"id": 2, "title": "Arctic Blast", "original_title": "Arctic Blast", "release_date": "2010-01-01",
         "popularity": 3, "vote_count": 40}]},
    "/movie/1": {"id": 1, "title": "Arctic", "original_title": "Arctic", "release_date": "2018-05-10", "runtime": 98,
                 "imdb_id": "tt6820256", "overview": "Ein Mann ...", "genres": [{"name": "Drama"}, {"name": "Abenteuer"}],
                 "poster_path": "/p.jpg", "backdrop_path": "/b.jpg", "vote_average": 6.9},
    "/movie/2": {"id": 2, "title": "Arctic Blast", "runtime": 90, "release_date": "2010-01-01"},
    "/search/tv|Tatort": {"results": [
        {"id": 50, "name": "Tatort", "original_name": "Tatort", "first_air_date": "1970-11-29", "popularity": 30,
         "vote_count": 200}]},
    "/tv/50": {"id": 50, "name": "Tatort", "original_name": "Tatort", "first_air_date": "1970-11-29",
               "external_ids": {"imdb_id": "tt0806910"}, "genres": [{"name": "Krimi"}], "overview": "Krimireihe",
               "seasons": [{"season_number": 2017, "episode_count": 2}]},
    "/tv/50/season/2017": {"episodes": [{"episode_number": 1, "name": "Am Ende geht man nackt"},
                                        {"episode_number": 7, "name": "Schock"}]},
    "/search/movie|Unbekannter Kleinkram": {"results": []},
    "/search/tv|Unbekannter Kleinkram": {"results": []},
}


def fake_tmdb_get(path, params=None, max_age=0):
    q = (params or {}).get("query")
    key = f"{path}|{q}" if q else path
    return TMDB.get(key, {"results": []} if path.startswith("/search") else {"_not_found": True})


OMDB = {"tt6820256": {"Response": "True", "imdbRating": "6.8", "imdbVotes": "78,901", "Metascore": "71",
                      "Ratings": [{"Source": "Internet Movie Database", "Value": "6.8/10"},
                                  {"Source": "Rotten Tomatoes", "Value": "88%"}]},
        "tt0806910": {"Response": "True", "imdbRating": "7.1", "imdbVotes": "12,000", "Ratings": []}}


@pytest.fixture
def fake_apis(monkeypatch, clean_db):
    monkeypatch.setattr(apis, "tmdb_get", fake_tmdb_get)
    monkeypatch.setattr(apis, "omdb_by_imdb", lambda i, max_age=None: OMDB[i])
    settings.update({"tmdb_api_key": "x", "omdb_api_key": "y"})


def add_media(key, kind, title, year=None, items=(("x", None, None),), duration=5800):
    cur = db.execute("INSERT INTO media(key, kind, title, search_text, year, first_seen, last_seen) "
                     "VALUES(?,?,?,?,?,?,?)", (key, kind, title, title.lower(), year, NOW, NOW))
    mid = cur.lastrowid
    for i, (ep, s, e) in enumerate(items):
        db.execute("INSERT INTO items(media_id, key, title, ep_title, season, episode, duration, first_seen, last_seen)"
                   " VALUES(?,?,?,?,?,?,?,?,?)", (mid, f"{key}|{i}", ep, ep, s, e, duration, NOW, NOW))
    return mid


def test_film_match_and_ratings(fake_apis):
    mid = add_media("m:arctic", "film", "Arctic", 2018)
    stats = matcher.run_batch()
    assert stats["matched"] == 1 and stats["ratings"] == 1
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["tmdb_id"] == 1 and m["imdb_id"] == "tt6820256" and m["genres"] == "|Drama|Abenteuer|"
    assert m["imdb_rating"] == 6.8 and m["imdb_votes"] == 78901 and m["rt_score"] == 88
    assert m["score"] == pytest.approx((68 + 88) / 2)


def test_score_weights(fake_apis):
    mid = add_media("m:arctic", "film", "Arctic", 2018)
    matcher.run_batch()
    settings.update({"weight_imdb": 100, "weight_rt": 0})
    matcher.update_scores()
    assert db.query_one("SELECT score FROM media WHERE id=?", (mid,))["score"] == pytest.approx(68)


def test_series_match_maps_episodes(fake_apis):
    mid = add_media("s:tatort", "serie", "Tatort", items=(("Schock", None, None), ("Unbekannt", None, None)))
    matcher.run_batch()
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["tmdb_id"] == 50 and m["imdb_id"] == "tt0806910" and m["rt_score"] is None
    assert m["score"] == pytest.approx(71)
    it = db.query_one("SELECT * FROM items WHERE ep_title='Schock'")
    assert (it["tmdb_season"], it["tmdb_episode"]) == (2017, 7)


def test_unmatched_stays_visible(fake_apis):
    mid = add_media("m:x", "doku", "Unbekannter Kleinkram")
    matcher.run_batch()
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["match_status"] == "unmatched" and m["score"] is None and m["available"] == 1


def test_manual_match_and_clear(fake_apis):
    mid = add_media("m:x", "film", "Irgendwas")
    matcher.manual_match(mid, "movie", 1)
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["match_status"] == "manual" and m["tmdb_id"] == 1 and m["rt_score"] == 88
    matcher.clear_match(mid)
    m = db.query_one("SELECT * FROM media WHERE id=?", (mid,))
    assert m["tmdb_id"] is None and m["score"] is None and m["match_status"] == "manual"
    # manual decisions are not overwritten by the background matcher
    assert matcher.run_batch()["matched"] == 0


def test_autodl_rules(fake_apis):
    add_media("m:arctic", "film", "Arctic", 2018)
    add_media("s:tatort", "serie", "Tatort", items=(("Schock", None, None),))
    matcher.run_batch()
    cfg = dict(settings.get("auto_download"), enabled=True, kinds=["film"], min_imdb=6.5, min_rt=0, min_votes=1000)
    assert [m["title"] for m in autodl.candidates(cfg)] == ["Arctic"]
    cfg.update(kinds=["film", "serie"], min_imdb=7.0, min_rt=85, mode="any")
    assert {m["title"] for m in autodl.candidates(cfg)} == {"Arctic", "Tatort"}
    # minimum release year applies on top of "any": Tatort (1970) drops out, Arctic (2018) stays
    assert {m["title"] for m in autodl.candidates(dict(cfg, min_year=1971))} == {"Arctic"}
    assert autodl.candidates(dict(cfg, min_year=2019)) == []
    cfg.update(mode="all")
    assert autodl.candidates(cfg) == []
    # disabled by default
    assert settings.DEFAULTS["auto_download"]["enabled"] is False
    settings.update({"auto_download": dict(cfg, enabled=True, mode="any", kinds=["film"], min_imdb=6.5)})
    assert autodl.run() == 1
    assert autodl.run() == 0  # never queued twice


# --------------------------------------------------------------------- safety net for untyped titles
PROBE_TMDB = {
    "/search/movie|James Bond 007 - Goldfinger": {"results": [
        {"id": 658, "title": "James Bond 007 - Goldfinger", "original_title": "Goldfinger",
         "release_date": "1964-09-17", "popularity": 25, "vote_count": 4200}]},
    "/movie/658": {"id": 658, "title": "James Bond 007 - Goldfinger", "runtime": 110, "release_date": "1964-09-17"},
    # a talk show episode that happens to share its title with an obscure film
    "/search/movie|Alltagshelden": {"results": [
        {"id": 9001, "title": "Alltagshelden", "release_date": "2019-01-01", "popularity": 0.5, "vote_count": 3}]},
    "/movie/9001": {"id": 9001, "title": "Alltagshelden", "runtime": 85},
    # popular film with the same title but a very different runtime
    "/search/movie|Eine bessere Welt": {"results": [
        {"id": 7000, "title": "Eine bessere Welt", "release_date": "2010-08-26", "popularity": 12,
         "vote_count": 900}]},
    "/movie/7000": {"id": 7000, "title": "Eine bessere Welt", "runtime": 119},
}


def add_probe(key, title, minutes, year=None):
    db.execute("INSERT INTO probes(key, title, year, minutes, channels, last_seen) VALUES(?,?,?,?,?,?)",
               (key, title, year, minutes, "3Sat", NOW))


def test_probes_confirm_known_films_only(monkeypatch, fake_apis):
    monkeypatch.setattr(apis, "tmdb_get", lambda path, params=None, max_age=0: PROBE_TMDB.get(
        f"{path}|{(params or {}).get('query')}" if (params or {}).get("query") else path,
        {"results": []} if path.startswith("/search") else {"_not_found": True}))
    add_probe("m:james bond 007 goldfinger", "James Bond 007 - Goldfinger", 105)
    add_probe("m:alltagshelden", "Alltagshelden", 88)
    add_probe("m:tatort eine bessere welt", "Tatort: Eine bessere Welt", 88)
    stats = matcher.run_batch()
    assert stats["probes_checked"] == 3 and stats["probes_found"] == 1
    status = {r["key"]: r["status"] for r in db.query("SELECT key, status FROM probes")}
    assert status == {"m:james bond 007 goldfinger": "film", "m:alltagshelden": "no",
                      "m:tatort eine bessere welt": "no"}
    assert db.kv_get("probes_new") == "1" and matcher.probes_pending() == 0


def test_imdb_dataset_rates_without_omdb(tmp_path, monkeypatch, fake_apis):
    import gzip
    from app import imdb
    data = "tconst\taverageRating\tnumVotes\ntt6820256\t7.2\t90000\ntt0000001\t5.7\t2100\n"
    f = tmp_path / "title.ratings.tsv.gz"
    with gzip.open(f, "wt", encoding="utf-8") as g:
        g.write(data)
    monkeypatch.setattr(imdb.config, "data_dir", tmp_path)
    monkeypatch.setattr(imdb, "_download", lambda force: True)
    mid = add_media("m:arctic", "film", "Arctic", 2018)
    settings.update({"omdb_api_key": ""})  # no OMDb at all
    matcher.run_batch()
    assert db.query_one("SELECT imdb_rating FROM media WHERE id=?", (mid,))["imdb_rating"] is None
    assert imdb.refresh()["Wertungen"] == 2
    m = db.query_one("SELECT imdb_rating, imdb_votes, score FROM media WHERE id=?", (mid,))
    assert (m["imdb_rating"], m["imdb_votes"], m["score"]) == (7.2, 90000, 72)
    # a later match takes the rating straight from the table
    db.execute("UPDATE media SET imdb_rating=NULL, imdb_votes=NULL, match_status='pending', tmdb_id=NULL")
    matcher.run_batch()
    assert db.query_one("SELECT imdb_rating FROM media WHERE id=?", (mid,))["imdb_rating"] == 7.2


def test_probe_reasons_and_review(monkeypatch, fake_apis):
    from fastapi.testclient import TestClient
    from app import catalog
    from app.main import app
    monkeypatch.setattr(apis, "tmdb_get", lambda path, params=None, max_age=0: PROBE_TMDB.get(
        f"{path}|{(params or {}).get('query')}" if (params or {}).get("query") else path,
        {"results": []} if path.startswith("/search") else {"_not_found": True}))
    add_probe("m:tatort eine bessere welt", "Tatort: Eine bessere Welt", 88)
    add_probe("m:alltagshelden", "Alltagshelden", 88)
    matcher.run_probes()
    rows = {r["key"]: r for r in db.query("SELECT * FROM probes")}
    assert rows["m:tatort eine bessere welt"]["reason"] == "Laufzeit 88 statt 119 Min."
    assert rows["m:tatort eine bessere welt"]["cand_votes"] == 900
    assert rows["m:alltagshelden"]["reason"] == "kaum bekannt (3 Stimmen)"
    review = catalog.probe_review()
    assert [r["title"] for r in review] == ["Tatort: Eine bessere Welt"]  # well-known candidate only
    c = TestClient(app)
    html = c.get("/jobs").text
    assert "Als Film übernehmen" in html and "Laufzeit passt nicht" in html
    c.post(f"/probes/{review[0]['id']}/accept")
    assert db.query_one("SELECT status FROM probes WHERE key='m:tatort eine bessere welt'")["status"] == "film"
    assert db.kv_get("import_local") == "1"


def test_autodl_preview(fake_apis):
    add_media("m:arctic", "film", "Arctic", 2018)
    add_media("s:tatort", "serie", "Tatort", items=(("Schock", None, None), ("Zweite", None, None)))
    matcher.run_batch()
    cfg = dict(settings.get("auto_download"), kinds=["film", "serie"], min_imdb=7.0, min_rt=85, mode="any",
               min_votes=0, max_per_run=1, min_year=0)
    pv = autodl.preview(cfg)
    assert pv["valid"] and pv["total"] == 2 and pv["new"] == 2
    assert pv["by_kind"] == {"film": 1, "serie": 1} and pv["episodes"] == 2 and pv["days"] == 2
    assert pv["examples"][0]["title"] in ("Arctic", "Tatort")
    # queued titles still match but are no longer new
    settings.update({"auto_download": dict(cfg, enabled=True)})
    autodl.run()
    pv = autodl.preview(cfg)
    assert pv["total"] == 2 and pv["new"] == 1
    # no rating set or no kind selected: nothing would ever match
    assert autodl.preview(dict(cfg, min_imdb=0, min_rt=0))["valid"] is False
    assert autodl.preview(dict(cfg, kinds=[]))["valid"] is False


def test_autodl_preview_endpoint(fake_apis):
    from fastapi.testclient import TestClient
    from app.main import app
    add_media("m:arctic", "film", "Arctic", 2018)
    matcher.run_batch()
    c = TestClient(app)
    form = {"ad_mode": "any", "ad_kinds": "film", "ad_min_imdb": "6,5", "ad_min_rt": "0", "ad_min_votes": "0",
            "ad_min_year": "0", "ad_max_per_run": "5"}
    r = c.post("/settings/autodl-preview", data=form)
    assert r.status_code == 200 and "Arctic" in r.text and "1 neu" in r.text and "Vorschau" in r.text
    assert "0 neu" in c.post("/settings/autodl-preview", data=dict(form, ad_min_year="2019")).text
    assert "Keine Regel" in c.post("/settings/autodl-preview", data=dict(form, ad_min_imdb="0")).text
    # preview never saves
    assert settings.get("auto_download")["min_imdb"] == 7.5
    assert "gespeicherten Regeln" in c.get("/settings").text
