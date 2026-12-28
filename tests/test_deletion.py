import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import autodl, db, deletion, downloader, settings
from app.main import app

NOW = int(time.time())
HX = {"HX-Request": "true"}


@pytest.fixture
def lib(clean_db, tmp_path):
    movies, series = tmp_path / "Filme", tmp_path / "Serien"
    settings.update({"movies_dir": str(movies), "series_dir": str(series), "temp_dir": str(tmp_path / "tmp"),
                     "auto_download": {"enabled": True, "kinds": ["film", "serie"], "min_imdb": 6, "min_rt": 0,
                                       "min_votes": 0, "mode": "any", "max_per_run": 5}})
    # another film, so that the library folder never looks unmounted
    other = movies / "Anderer (2000)" / "Anderer (2000).mp4"
    other.parent.mkdir(parents=True)
    other.write_text("v")
    return movies, series


def add_media(key, kind, title):
    return db.execute("INSERT INTO media(key, kind, title, search_text, year, imdb_rating, first_seen, last_seen) "
                      "VALUES(?,?,?,?,2018,8,?,?)", (key, kind, title, title.lower(), NOW, NOW)).lastrowid


def add_item(mid, title, path=None, season=None, episode=None):
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("video")
        path.with_suffix(".de.srt").write_text("sub")
    iid = db.execute("INSERT INTO items(media_id, key, title, ep_title, season, episode, first_seen, last_seen, "
                     "downloaded_path) VALUES(?,?,?,?,?,?,?,?,?)",
                     (mid, f"{mid}|{title}", title, title, season, episode, NOW, NOW, path and str(path))).lastrowid
    if path:
        db.execute("INSERT INTO downloads(item_id, status, target_path, created_at, finished_at) "
                   "VALUES(?, 'done', ?, ?, ?)", (iid, str(path), NOW, NOW))
    return iid


def film(movies, title="Arctic"):
    mid = add_media(f"m:{title}", "film", title)
    path = movies / f"{title} (2018)" / f"{title} (2018).mp4"
    return mid, add_item(mid, title, path), path


def show(series, n=3):
    mid = add_media("s:show", "serie", "Show")
    paths = [series / "Show" / f"Season 0{1 + i // 2}" / f"Show - S0{1 + i // 2}E0{i + 1} - T{i}.mp4" for i in range(n)]
    return mid, [add_item(mid, f"T{i}", p, 1 + i // 2, i + 1) for i, p in enumerate(paths)], paths


def path_of(iid):
    return db.query_one("SELECT downloaded_path FROM items WHERE id=?", (iid,))["downloaded_path"]


def test_film_needs_confirmation_then_is_gone(lib):
    movies, _ = lib
    mid, iid, path = film(movies)
    c = TestClient(app)
    assert f'hx-get="/title/{mid}/delete"' in c.get(f"/title/{mid}").text
    dialog = c.get(f"/title/{mid}/delete", headers=HX).text
    assert "Film löschen?" in dialog and "Arctic" in dialog and f'hx-post="/title/{mid}/delete"' in dialog
    assert path.exists()                                   # the dialog alone deletes nothing
    assert c.post(f"/title/{mid}/delete").status_code == 403 and path.exists()  # form of a foreign website

    r = c.post(f"/title/{mid}/delete", headers=HX)
    assert r.headers["HX-Refresh"] == "true"
    assert not path.parent.exists() and movies.exists()    # video, subtitles and folder
    assert (movies / "Anderer (2000)" / "Anderer (2000).mp4").exists()
    page = c.get(f"/title/{mid}").text
    assert "„Arctic“ gelöscht" in page and "Herunterladen" in page and "/delete" not in page
    assert "Nichts zu löschen" in c.get(f"/title/{mid}/delete", headers=HX).text


def test_single_episode_keeps_the_rest(lib):
    _, series = lib
    mid, ids, paths = show(series)
    c = TestClient(app)
    assert "S01E01 T0" in c.get(f"/item/{ids[0]}/delete", headers=HX).text
    html = c.post(f"/item/{ids[0]}/delete", headers=HX).text
    assert f'hx-post="/item/{ids[0]}/download"' in html and 'id="dactions" hx-swap-oob="true"' in html
    assert not paths[0].exists() and not paths[0].with_suffix(".de.srt").exists()
    assert paths[1].exists() and paths[1].with_suffix(".de.srt").exists() and paths[2].exists()
    assert path_of(ids[0]) is None and path_of(ids[1])

    # last episode of season 2, from the download history
    assert f"/item/{ids[2]}/delete?view=downloads" in c.get("/downloads").text
    html = c.post(f"/item/{ids[2]}/delete?view=downloads", headers=HX).text
    assert "lib-stats" in html and f"/item/{ids[2]}/delete" not in html and f"/item/{ids[1]}/delete" in html
    assert not paths[2].parent.exists() and paths[1].exists()


def test_series_with_active_downloads(lib):
    _, series = lib
    mid, ids, paths = show(series)
    did = downloader.enqueue(add_item(mid, "T9", season=2, episode=9))
    c = TestClient(app)
    dialog = c.get(f"/title/{mid}/delete", headers=HX).text
    assert "Serie löschen?" in dialog and "3 Dateien" in dialog and "abgebrochen" in dialog
    c.post(f"/title/{mid}/delete", headers=HX)
    assert not (series / "Show").exists() and all(path_of(i) is None for i in ids)
    assert db.query_one("SELECT status FROM downloads WHERE id=?", (did,))["status"] == "cancelled"


def test_auto_download_does_not_bring_it_back(lib):
    movies, series = lib
    fid, iid, _ = film(movies)
    sid, ids, _ = show(series)
    deletion.delete_title([fid])
    deletion.delete_title([sid])
    add_item(sid, "Neue Folge", season=3, episode=1)
    db.execute("DELETE FROM downloads")                    # "Verlauf leeren"
    assert autodl.candidates() == [] and autodl.run() == 0
    # by hand it still works, and the series counts as wanted again
    assert downloader.enqueue_media(sid) == 4
    add_item(sid, "Noch eine", season=3, episode=2)
    assert [m["id"] for m in autodl.candidates()] == [sid]


def test_two_entries_with_the_same_file(lib):
    movies, _ = lib
    _, a, path = film(movies)
    b = add_item(add_media("m:b", "film", "Arctic (OV)"), "Arctic (OV)")
    db.execute("UPDATE items SET downloaded_path=? WHERE id=?", (str(path), b))
    assert deletion.delete_items([a])["files"] == 1
    assert path_of(a) is None and path_of(b) is None


def test_failure_keeps_the_title_in_plex(lib, monkeypatch):
    movies, _ = lib
    mid, iid, path = film(movies)

    def denied(self, missing_ok=False):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(Path, "unlink", denied)
    html = TestClient(app).post(f"/item/{iid}/delete", headers=HX).text
    assert "toast-error" in html and "Permission denied" in html
    assert path.exists() and path_of(iid) == str(path)
    deletion.delete_title([mid])
    assert db.query_one("SELECT deleted_at FROM media WHERE id=?", (mid,))["deleted_at"] is None


def test_unmounted_drive_is_not_taken_for_deleted(lib):
    movies, series = lib
    _, ids, paths = show(series, 1)
    series.rename(series.with_name("weg"))
    res = deletion.delete_items(ids)
    assert res["files"] == 0 and "nicht erreichbar" in res["errors"][0] and path_of(ids[0]) == str(paths[0])
    # library online, file already removed by hand: just forget it
    _, iid, path = film(movies)
    path.unlink()
    assert deletion.delete_items([iid])["files"] == 1 and path_of(iid) is None and not path.parent.exists()


def test_file_outside_the_library_folders_leaves_folders_alone(lib, tmp_path):
    _, iid, path = film(tmp_path / "alt")
    assert deletion.delete_items([iid])["files"] == 1
    assert not path.exists() and path.parent.exists()


def test_expired_titles_can_still_be_found(lib):
    movies, _ = lib
    mid, iid, _ = film(movies)
    db.execute("UPDATE media SET available=0")
    db.execute("UPDATE items SET available=0")
    c = TestClient(app)
    assert f'href="/title/{mid}"' in c.get("/browse?plex=yes").text
    assert f'href="/title/{mid}"' not in c.get("/browse").text
    assert "kann nicht erneut geladen werden" in c.get(f"/title/{mid}/delete", headers=HX).text
