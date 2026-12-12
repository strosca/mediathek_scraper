import time

from fastapi.testclient import TestClient

from app import db, settings
from app.auth import client_allowed, hash_password
from app.main import app

NOW = int(time.time())


def seed():
    cur = db.execute("INSERT INTO media(key, kind, title, search_text, year, first_seen, last_seen, imdb_rating, "
                     "rt_score, score, genres, channels) VALUES('m:a','film','Arctic','arctic',2018,?,?,6.8,88,78,"
                     "'|Drama|','3Sat')", (NOW, NOW))
    mid = cur.lastrowid
    cur = db.execute("INSERT INTO items(media_id, key, title, duration, first_seen, last_seen) "
                     "VALUES(?, 'm:a', 'Arctic', 5800, ?, ?)", (mid, NOW, NOW))
    db.execute("INSERT INTO sources(item_id, channel, url, url_hd, variant) VALUES(?, '3Sat', 'https://x/sd.mp4', "
               "'https://x/hd.mp4', '')", (cur.lastrowid,))
    return mid, cur.lastrowid


def test_pages_render(clean_db):
    mid, iid = seed()
    c = TestClient(app)
    for url in ["/", "/browse", "/browse?q=arc&kind=film&min_score=50&genre=Drama", f"/title/{mid}", "/downloads",
                "/settings", "/jobs"]:
        r = c.get(url)
        assert r.status_code == 200, url
    assert "Arctic" in c.get("/browse?q=arc").text
    assert "Arctic" not in c.get("/browse?q=zzz").text
    # quick download button on the card, back button on the detail page
    assert f'hx-post="/title/{mid}/download"' in c.get("/browse?q=arc").text
    assert "data-back" in c.get(f"/title/{mid}").text
    # the filter form always submits the sliders; 0 must not hide unrated titles
    db.execute("UPDATE media SET score=NULL, imdb_rating=NULL, rt_score=NULL")
    r = c.get("/browse?kind=film&min_score=0&min_imdb=0&min_rt=0&rated=&year_from=",
              headers={"HX-Request": "true", "HX-Target": "results"})
    assert "Arctic" in r.text
    assert c.get("/title/99999").status_code == 404


def test_download_enqueue_and_actions(clean_db):
    mid, iid = seed()
    c = TestClient(app)
    r = c.post(f"/title/{mid}/download", headers={"HX-Request": "true"})
    assert "eingereiht" in r.text
    d = db.query_one("SELECT * FROM downloads")
    assert d["status"] == "queued" and d["item_id"] == iid
    c.post(f"/title/{mid}/download", headers={"HX-Request": "true"})
    assert db.query_one("SELECT COUNT(*) c FROM downloads")["c"] == 1  # not queued twice
    c.post(f"/downloads/{d['id']}/cancel")
    assert db.query_one("SELECT status FROM downloads")["status"] == "cancelled"
    c.post(f"/downloads/{d['id']}/retry")
    assert db.query_one("SELECT status FROM downloads")["status"] == "queued"


def test_source_selection_prefers_quality_and_german(clean_db):
    from app.downloader import select_source
    mid, iid = seed()
    db.execute("INSERT INTO sources(item_id, channel, url, url_hd, variant) VALUES(?, 'ARTE.DE', 'https://o/sd.mp4', "
               "'https://o/hd.mp4', 'ov')", (iid,))
    s = select_source(iid, "hd")
    assert s["url"] == "https://x/hd.mp4" and s["quality"] == "HD"
    assert select_source(iid, "sd")["url"] == "https://x/sd.mp4"


def test_settings_save_and_path_check(clean_db, tmp_path):
    c = TestClient(app)
    r = c.post("/settings", data={"movies_dir": str(tmp_path), "weight_imdb": "70", "weight_rt": "30",
                                  "update_interval_hours": "12", "quality": "sd", "ad_kinds": ["film"], "ad_mode": "any",
                                  "ad_min_imdb": "8", "ad_min_year": "1970"}, follow_redirects=False)
    assert r.status_code == 303
    assert settings.get("movies_dir") == str(tmp_path)
    assert settings.get("weight_imdb") == 70 and settings.get("quality") == "sd"
    assert settings.get("auto_download")["enabled"] is False
    assert settings.get("auto_download")["min_year"] == 1970
    assert "beschreibbar" in c.post("/settings/check-path", data={"path": str(tmp_path)}).text
    assert "existiert nicht" in c.post("/settings/check-path", data={"path": str(tmp_path / "nope")}).text
    assert "absolut" in c.post("/settings/check-path", data={"path": "relativ/pfad"}).text


def test_login_flow(clean_db):
    settings.update({"auth_password_hash": hash_password("geheim123")})
    c = TestClient(app)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert c.post("/login", data={"password": "falsch"}).status_code == 401
    r = c.post("/login", data={"password": "geheim123", "next": "/settings"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings"
    assert c.get("/").status_code == 200
    settings.update({"auth_password_hash": ""})


def test_lan_only():
    assert client_allowed("192.168.1.20") and client_allowed("10.0.0.5") and client_allowed("127.0.0.1")
    assert client_allowed("::ffff:192.168.1.2")
    assert not client_allowed("8.8.8.8") and not client_allowed("2001:4860:4860::8888")


def test_status_bar_and_download_facts(clean_db):
    mid, iid = seed()
    c = TestClient(app)
    assert "1</b> offen" in c.get("/status").text  # seeded title is still pending for TMDB
    db.execute("UPDATE media SET match_status='matched'")
    assert "is-empty" in c.get("/status").text
    c.post(f"/title/{mid}/download", headers={"HX-Request": "true"})
    db.execute("INSERT INTO probes(key, title, minutes, status, last_seen) VALUES('m:x', 'X', 100, 'pending', ?), "
               "('m:y', 'Y', 100, 'film', ?)", (NOW, NOW))
    r = c.get("/status").text
    assert "<b>0</b>/1" in r and "<b>50</b>%" in r
    # in the top bar of every page
    for url in ("/", "/browse", "/downloads", "/settings"):
        assert 'id="topstatus"' in c.get(url).text, url
    # queued download shows the source it will use
    page = c.get("/downloads").text
    assert "dl-facts" in page and ">HD<" in page and "3Sat" in page and "1 Std. 37 Min." in page


def test_settings_overview_shows_progress_and_api_usage(clean_db):
    from app import apis
    seed()
    db.execute("INSERT INTO probes(key, title, minutes, status, last_seen) VALUES('m:gf', 'Goldfinger', 106, 'film', ?)",
               (NOW,))
    apis.count("tmdb", 7)
    apis.count("tmdb_cache", 3)
    c = TestClient(app)
    for html in (c.get("/settings").text, c.get("/jobs").text):
        assert "Filmsuche" in html and "Goldfinger" in html and "IMDb-Datensatz" in html
        assert "<b>7</b> Anfragen" in html and "3 aus dem Cache" in html


def test_failed_download_retries_with_other_source(clean_db):
    from app import downloader
    mid, iid = seed()
    db.execute("INSERT INTO sources(item_id, channel, url, url_hd, variant) VALUES(?, 'SRF', 'https://srf/sd.m3u8', "
               "'https://srf/hd.m3u8', '')", (iid,))
    did = downloader.enqueue(iid)
    m = downloader.manager
    first = downloader.select_source(iid)
    for attempt in (1, 2, 3):
        assert m._claim() == did
        src = downloader.select_source(iid, exclude=set(
            (db.query_one("SELECT failed_urls FROM downloads WHERE id=?", (did,))["failed_urls"] or "").split("\n")))
        db.execute("UPDATE downloads SET url=? WHERE id=?", (src["url"], did))
        if attempt == 2:
            assert src["url"] != first["url"]  # the retry uses another source
        m._failed(did, "Stream hängt")
        status = db.query_one("SELECT status, error FROM downloads WHERE id=?", (did,))
        assert status["status"] == ("failed" if attempt == 3 else "queued")
    # manual retry starts a fresh round
    downloader.retry(did)
    assert db.query_one("SELECT status, attempts FROM downloads WHERE id=?", (did,))["attempts"] == 0


def test_stalled_ffmpeg_is_killed(clean_db, tmp_path, monkeypatch):
    """ffmpeg that stops delivering data must not block a download slot forever."""
    import subprocess
    import sys
    import pytest
    from app import downloader
    fake = tmp_path / "fake_ffmpeg.py"
    fake.write_text("import sys, time\n"
                    "for i in range(3):\n"
                    "    print(f'out_time_us={(i + 1) * 1000000}', flush=True)\n"
                    "    print(f'total_size={(i + 1) * 100000}', flush=True)\n"
                    "    print('progress=continue', flush=True)\n"
                    "    time.sleep(0.2)\n"
                    "time.sleep(60)\n", encoding="utf-8")
    real_popen = subprocess.Popen
    monkeypatch.setattr(downloader.subprocess, "Popen", lambda cmd, **kw: real_popen([sys.executable, str(fake)], **kw))
    monkeypatch.setattr(downloader, "ffmpeg_bin", lambda: "ffmpeg")
    monkeypatch.setattr(downloader, "STALL_SECONDS", 1)
    monkeypatch.setattr(downloader.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(downloader.httpx.HTTPError("x")))
    mid, iid = seed()
    did = downloader.enqueue(iid)
    t0 = time.time()
    with pytest.raises(RuntimeError, match="Stream hängt"):
        downloader.manager._ffmpeg(did, "https://x/master.m3u8", tmp_path / "out.mp4", 5800)
    assert time.time() - t0 < 20
