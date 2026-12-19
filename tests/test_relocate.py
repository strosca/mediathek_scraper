from pathlib import Path

from app import db, downloader, settings


def test_relocate_moves_year_season_to_season_01(clean_db, tmp_path):
    series = tmp_path / "Serien"
    settings.update({"series_dir": str(series), "movies_dir": str(tmp_path / "Filme")})
    cur = db.execute("INSERT INTO media(key, kind, title, search_text, first_seen, last_seen) "
                     "VALUES('s:apo', 'serie', 'Der skrupellose Apotheker', 'x', 0, 0)")
    mid = cur.lastrowid
    old_dir = series / "Der skrupellose Apotheker" / "Season 2027"
    old_dir.mkdir(parents=True)
    ids = []
    for n, (ts, ep) in enumerate([(1800000000, "Teil A"), (1800090000, "Teil B")]):
        old = old_dir / f"Der skrupellose Apotheker - 2027-01-1{n} - {ep}.mp4"
        old.write_text("video")
        old.with_suffix(".de.srt").write_text("sub")
        c = db.execute("INSERT INTO items(media_id, key, title, ep_title, air_ts, first_seen, last_seen, "
                       "downloaded_path) VALUES(?, ?, ?, ?, ?, 0, 0, ?)",
                       (mid, f"k{n}", ep, ep, ts, str(old)))
        ids.append(c.lastrowid)

    assert downloader.relocate_library() == 2
    s1 = series / "Der skrupellose Apotheker" / "Season 01"
    assert sorted(p.name for p in s1.iterdir()) == [
        "Der skrupellose Apotheker - S01E01 - Teil A.de.srt", "Der skrupellose Apotheker - S01E01 - Teil A.mp4",
        "Der skrupellose Apotheker - S01E02 - Teil B.de.srt", "Der skrupellose Apotheker - S01E02 - Teil B.mp4"]
    assert not old_dir.exists()
    row = db.query_one("SELECT downloaded_path FROM items WHERE id=?", (ids[1],))
    assert Path(row["downloaded_path"]).name == "Der skrupellose Apotheker - S01E02 - Teil B.mp4"
    assert downloader.relocate_library() == 0      # idempotent


def test_unmounted_library_is_not_forgotten_and_rescan_finds_files(clean_db, tmp_path):
    movies, series = tmp_path / "Filme", tmp_path / "Serien"
    settings.update({"series_dir": str(series), "movies_dir": str(movies)})
    cur = db.execute("INSERT INTO media(key, kind, title, search_text, year, first_seen, last_seen) "
                     "VALUES('m:arctic', 'film', 'Arctic', 'x', 2018, 0, 0)")
    film = movies / "Arctic (2018)" / "Arctic (2018).mp4"
    c = db.execute("INSERT INTO items(media_id, key, title, first_seen, last_seen, downloaded_path) "
                   "VALUES(?, 'm:arctic', 'Arctic', 0, 0, ?)", (cur.lastrowid, str(film)))
    iid = c.lastrowid
    # drive not mounted: folder missing -> nothing forgotten
    assert downloader.verify_library() == 0
    assert db.query_one("SELECT downloaded_path FROM items WHERE id=?", (iid,))["downloaded_path"]

    # simulate the old behaviour (forgotten), then the drive is back
    db.execute("UPDATE items SET downloaded_path=NULL WHERE id=?", (iid,))
    film.parent.mkdir(parents=True)
    film.write_text("v")
    # series with a file in the old date/year layout
    cur = db.execute("INSERT INTO media(key, kind, title, search_text, first_seen, last_seen) "
                     "VALUES('s:apo', 'serie', 'Apo', 'x', 0, 0)")
    old = series / "Apo" / "Season 2027" / "Apo - 2027-01-15 - Teil A.mp4"
    old.parent.mkdir(parents=True)
    old.write_text("v")
    import datetime as dt
    ts = int(dt.datetime(2027, 1, 15, 20, 15).timestamp())
    db.execute("INSERT INTO items(media_id, key, title, ep_title, air_ts, first_seen, last_seen) "
               "VALUES(?, 's:apo|a', 'Teil A', 'Teil A', ?, 0, 0)", (cur.lastrowid, ts))

    res = downloader.rescan_library()
    assert res["wiedergefunden"] == 2
    assert db.query_one("SELECT downloaded_path FROM items WHERE id=?", (iid,))["downloaded_path"] == str(film)
    assert downloader.relocate_library() == 1
    assert (series / "Apo" / "Season 01" / "Apo - S01E01 - Teil A.mp4").exists()
