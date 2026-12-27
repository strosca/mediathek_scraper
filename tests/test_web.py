import time

from fastapi.testclient import TestClient

from app import db, settings
from app.auth import LoginThrottle, client_allowed, hash_password, login_throttle
from app.config import config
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


def _client(ip, **headers):
    return TestClient(app, client=(ip, 50000), headers={k.replace("_", "-"): v for k, v in headers.items()})


def test_remote_access_needs_password(clean_db, monkeypatch):
    assert _client("192.168.1.20").get("/").status_code == 200
    r = _client("8.8.8.8").get("/login")
    assert r.status_code == 403 and "Passwort" in r.text
    # an outsider must not be able to set the first password
    assert _client("8.8.8.8").post("/settings/password", data={"password": "x" * 12, "password2": "x" * 12}
                                   ).status_code == 403
    assert not settings.get("auth_password_hash")

    settings.update({"auth_password_hash": hash_password("geheim12345")})
    c = _client("8.8.8.8")
    assert c.get("/", follow_redirects=False).headers["location"].startswith("/login")
    assert c.post("/login", data={"password": "geheim12345"}).status_code == 200
    assert c.get("/settings").status_code == 200

    monkeypatch.setattr(config, "remote_access", False)
    assert c.get("/").status_code == 403
    assert _client("192.168.1.20").get("/login").status_code == 200


def test_tailscale_needs_no_password(clean_db, monkeypatch):
    def status(ip, server="100.90.3.4", **headers):
        c = TestClient(app, base_url=f"http://{server}:8765", client=(ip, 50000), headers=headers)
        return c.get("/").status_code

    assert status("100.101.1.2") == 200
    assert status("100.101.1.2", "192.168.1.10") == 200  # LAN address through a subnet route
    assert status("127.0.0.1", **{"X-Forwarded-For": "100.101.1.2"}) == 200  # tailscale serve
    assert status("127.0.0.1", **{"X-Forwarded-For": "8.8.8.8"}) == 403  # tailscale funnel = public
    assert status("127.0.0.1", **{"X-Forwarded-For": "100.101.1.2, 8.8.8.8"}) == 403  # forged
    assert status("8.8.8.8") == 403
    assert status("100.101.1.2", **{"X-Forwarded-For": "8.8.8.8"}) == 403
    assert "8.8.8.8" in _client("8.8.8.8").get("/").text  # the message names the address
    monkeypatch.setattr(config, "allow_tailscale", False)
    assert status("100.101.1.2") == 403


def test_reverse_proxy_does_not_hide_outsiders(clean_db):
    ok = lambda ip, xff: _client(ip, x_forwarded_for=xff).get("/").status_code == 200  # noqa: E731
    assert ok("127.0.0.1", "192.168.1.20") and ok("127.0.0.1", "127.0.0.1")
    assert not ok("127.0.0.1", "8.8.8.8")
    assert not ok("127.0.0.1", "192.168.1.20, 8.8.8.8")  # forged by the client, proxy appended the real address
    assert not ok("127.0.0.1", "unknown") and not ok("127.0.0.1", "")
    assert not ok("192.168.1.5", "192.168.1.20")  # proxy is not in trusted_proxies


def test_session_cookie_is_secure_behind_https(clean_db):
    settings.update({"auth_password_hash": hash_password("geheim12345")})

    def cookie(ip, **headers):
        r = _client(ip, **headers).post("/login", data={"password": "geheim12345"}, follow_redirects=False)
        return r.headers["set-cookie"].lower()

    assert "secure" in cookie("127.0.0.1", x_forwarded_for="8.8.8.8", x_forwarded_proto="https")
    assert "secure" not in cookie("192.168.1.20")
    assert "secure" not in cookie("192.168.1.20", x_forwarded_proto="https")


def test_login_throttle(clean_db, monkeypatch):
    monkeypatch.setattr("app.web.time.sleep", lambda s: None)
    settings.update({"auth_password_hash": hash_password("geheim12345")})
    try:
        c = _client("8.8.4.4")
        for _ in range(5):
            assert c.post("/login", data={"password": "falsch"}).status_code == 401
        assert c.post("/login", data={"password": "geheim12345"}).status_code == 429
        assert _client("9.9.9.9").post("/login", data={"password": "geheim12345"}).status_code == 200
    finally:
        login_throttle.reset("8.8.4.4")
    t = LoginThrottle(limit=1)
    assert t.acquire("2001:db8::1") and not t.acquire("2001:db8::2")  # same /64
    assert LoginThrottle(limit=1, window=0).acquire("1.1.1.1")


def test_login_next_stays_on_site(clean_db):
    settings.update({"auth_password_hash": hash_password("geheim12345")})
    for bad in ("//evil.example", "/\\evil.example", "https://evil.example"):
        r = _client("192.168.1.20").post("/login", data={"password": "geheim12345", "next": bad}, follow_redirects=False)
        assert r.headers["location"] == "/"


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
    assert "fact-res" in page and ">HD<" in page and "3Sat" in page and "1 Std. 37 Min." in page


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
        assert "Heute 7 Anfragen" in html and "3 aus dem Cache" in html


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


def _tv_group():
    """A series plus two episodes that came in as single documentaries but match the same TMDB show."""
    ids = []
    for key, kind, title in (("s:vietnam", "serie", "Vietnam"), ("m:v1", "doku", "Vietnam - Déjà vu"),
                             ("m:v2", "doku", "Vietnam - Der Fluss")):
        cur = db.execute("INSERT INTO media(key, kind, title, search_text, first_seen, last_seen, tmdb_type, tmdb_id, "
                         "tmdb_title, tmdb_year, match_status) VALUES(?,?,?,?,?,?,'tv',777,'Vietnam',2017,'matched')",
                         (key, kind, title, title.lower(), NOW, NOW))
        mid = cur.lastrowid
        it = db.execute("INSERT INTO items(media_id, key, title, duration, first_seen, last_seen) VALUES(?,?,?,5400,?,?)",
                        (mid, "i" + key, title, NOW, NOW)).lastrowid
        db.execute("INSERT INTO sources(item_id, channel, url, variant) VALUES(?, 'ARD', 'https://x/a.mp4', '')", (it,))
        ids.append(mid)
    return ids


def test_episodes_imported_as_documentaries_are_listed_under_their_series(clean_db):
    from app import catalog, downloader
    sid, d1, d2 = _tv_group()
    c = TestClient(app)
    html = c.get("/browse", headers={"HX-Request": "true", "HX-Target": "results"}).text
    assert html.count('class="card"') == 1 and f'href="/title/{sid}"' in html and "3 Folgen" in html
    page = c.get(f"/title/{sid}").text
    assert "Déjà vu" in page and "Der Fluss" in page
    # without the series entry the oldest documentary leads the group
    db.execute("UPDATE media SET available=0 WHERE id=?", (sid,))
    assert [r["id"] for r in catalog.browse({})[0]] == [d1]
    db.execute("UPDATE media SET available=1 WHERE id=?", (sid,))
    assert downloader.enqueue_media(sid) == 3


def test_tv_matched_documentary_is_named_as_episode():
    from app import naming
    m = {"tmdb_title": "Vietnam", "title": "Vietnam - Déjà vu", "kind": "doku", "tmdb_type": "tv",
         "tmdb_year": 2017, "year": 2017}
    it = {"tmdb_season": None, "season": None, "tmdb_episode": None, "episode": None, "ep_title": None,
          "title": "Vietnam - Déjà vu", "air_ts": NOW}
    p = naming.target_for(m, it, "/F", "/S").as_posix()
    assert p.startswith("/S/Vietnam/Season ") and p.endswith(" - Déjà vu.mp4")
    assert naming.target_for({**m, "tmdb_type": "movie"}, it, "/F", "/S").as_posix() == "/F/Vietnam (2017)/Vietnam (2017).mp4"


def test_repeatedly_failing_download_leaves_the_auto_download(clean_db):
    from app import autodl, downloader
    mid, iid = seed()
    settings.update({"auto_download": {"enabled": True, "kinds": ["film"], "min_imdb": 6, "min_rt": 0,
                                       "min_votes": 0, "mode": "any", "max_per_run": 5}})
    assert [m["id"] for m in autodl.candidates()] == [mid]
    did = downloader.enqueue(iid, origin="auto")
    db.execute("UPDATE downloads SET attempts=? WHERE id=?", (downloader.MAX_ATTEMPTS, did))
    downloader.manager._failed(did, "HTTP 403")
    assert db.query_one("SELECT status FROM downloads WHERE id=?", (did,))["status"] == "failed"
    downloader.remove(did)  # even after the failed entry is gone, auto download leaves it alone
    assert autodl.candidates() == [] and autodl.run() == 0 and autodl.skipped() == 1
    c = TestClient(app)
    assert "nach wiederholten Fehlern ausgeschlossen" in c.get("/settings").text
    assert "wieder" in c.post("/settings/autodl-reset").text
    assert autodl.skipped() == 0 and [m["id"] for m in autodl.candidates()] == [mid]


def test_downloads_page_shows_origin_and_library_stats(clean_db, tmp_path):
    from app import catalog
    mid, iid = seed()
    f = tmp_path / "Arctic (2018).mp4"
    f.write_bytes(b"\0" * 2_000_000)
    settings.update({"movies_dir": str(tmp_path), "series_dir": str(tmp_path)})
    db.execute("UPDATE items SET downloaded_path=? WHERE id=?", (str(f), iid))
    db.execute("INSERT INTO downloads(item_id, status, origin, target_path, created_at, finished_at) "
               "VALUES(?, 'done', 'auto', ?, ?, ?)", (iid, str(f), NOW, NOW))
    catalog._cache.pop("library_stats", None)
    page = TestClient(app).get("/downloads").text
    assert 'data-origin="auto"' in page and ">Auto<" in page and "2 MB" in page and "frei von" in page
    assert catalog.library_stats()["films"] == 1


def test_job_summary_is_readable():
    from app.jobs import summary
    s = summary('{"media_updated": 21147, "items": 54991, "media_new": 2, "items_new": 2, "seconds": 57.8}')
    assert s == "21.147 Titel · 54.991 Einträge · 2 neue Titel · 2 neue Einträge · 57,8 s"
    assert summary({"matched": 0, "errors": 0}) == "nichts zu tun"
