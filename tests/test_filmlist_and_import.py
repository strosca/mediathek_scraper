import json
import lzma

from app import db, importer
from app.classify import Classifier

ROWS = [
    # Sender, Thema, Titel, Datum, Zeit, Dauer, Größe, Beschreibung, Url, Website, Url Untertitel, Url RTMP,
    # Url Klein, Url RTMP Klein, Url HD, Url RTMP HD, DatumL, Url History, Geo, neu
    ["ARD", "Tatort", "Schock", "28.10.2026", "21:15:00", "01:28:37", "1100", "Fernsehfilm Österreich 2017 Mord.",
     "https://cdn.example/tatort_3200.mp4", "https://www.ardmediathek.de/video/abc", "https://sub.example/a.xml", "",
     "20|1200.mp4", "", "20|5000.mp4", "", "1795806900", "", "", "false"],
    ["", "", "Schock (Audiodeskription)", "28.10.2026", "21:15:00", "01:28:37", "1100", "Fernsehfilm Österreich 2017",
     "https://cdn.example/tatort_ad.mp4", "", "", "", "", "", "", "", "1795806900", "", "", "false"],
    ["SWR", "Tatort", "Schock", "29.10.2026", "22:00:00", "01:28:37", "900", "Fernsehfilm Österreich 2017 Mord.",
     "https://cdn2.example/swr_tatort.mp4", "https://www.ardmediathek.de/video/def", "", "", "", "", "", "", "1795900000",
     "", "DE", "false"],
    ["3Sat", "Spielfilm", "Arctic - Spielfilm, Island 2018", "01.11.2026", "20:15:00", "01:37:00", "1500",
     "Nach einer Notlandung in der Arktis ...", "https://3sat.example/arctic.mp4", "https://www.3sat.de/x", "", "",
     "", "", "", "", "1796000000", "", "DE-AT-CH", "false"],
    ["ARD", "Tagesschau", "Tagesschau 20:00 Uhr", "01.11.2026", "20:00:00", "00:15:00", "200", "Nachrichten",
     "https://x.example/ts.mp4", "", "", "", "", "", "", "", "1796000000", "", "", "false"],
]


def write_list(path):
    parts = ['{"Filmliste":["29.11.2026, 21:11","29.11.2026, 20:11","3","MSearch","x"],"Filmliste":["Sender"]']
    for r in ROWS:
        parts.append('"X":' + json.dumps(r, ensure_ascii=False))
    data = ",".join(parts) + "}"
    with lzma.open(path, "wt", encoding="utf-8") as f:
        f.write(data)


def test_parse_and_import(tmp_path, clean_db):
    p = tmp_path / "Filmliste-akt.xz"
    write_list(p)
    from app.filmlist import iter_entries
    entries = list(iter_entries(p))
    assert len(entries) == 5
    assert entries[1].channel == "ARD" and entries[1].topic == "Tatort"  # carried over
    assert entries[0].url_hd == "https://cdn.example/5000.mp4"
    assert entries[0].url_low == "https://cdn.example/1200.mp4"
    assert entries[0].duration == 88 * 60 + 37

    clf = Classifier(min_film=60, min_episode=20, min_doku=40, disabled_channels=[], exclude_topics=["tagesschau"])
    media = importer.collect(p, clf)
    assert set(media) == {"s:tatort", "m:arctic"}
    stats = importer.store(media)
    assert stats["media_new"] == 2
    # the two Tatort entries (ARD + SWR) are merged into one item with two sources
    item = db.query_one("SELECT * FROM items WHERE key LIKE 's:tatort|%'")
    assert item["ep_title"] == "Schock"
    assert db.query_one("SELECT COUNT(*) c FROM sources WHERE item_id=?", (item["id"],))["c"] == 2
    film = db.query_one("SELECT * FROM media WHERE key='m:arctic'")
    assert film["year"] == 2018 and film["kind"] == "film"

    # second import without the film -> marked unavailable, not deleted
    ROWS_BACKUP = list(ROWS)
    try:
        del ROWS[3]
        write_list(p)
        importer.store(importer.collect(p, clf))
    finally:
        ROWS[:] = ROWS_BACKUP
    assert db.query_one("SELECT available FROM media WHERE key='m:arctic'")["available"] == 0


def test_untyped_film_via_probe(tmp_path, clean_db):
    """3sat entry without any type hint: only checked on TMDB first, imported once confirmed."""
    row = ["3Sat", "James Bond 007", "James Bond 007 - Goldfinger", "01.12.2026", "10:04:00", "01:45:35", "2176",
           "James Bond erhält den Auftrag, den Geschäftsmann Auric Goldfinger zu überwachen.",
           "https://3sat.example/gf.mp4", "", "", "", "", "", "", "", "1796000000", "", "", "false"]
    talk = ["ARD", "NACHTCAFÉ", "Alltagshelden", "01.12.2026", "22:00:00", "01:30:00", "900", "Gäste bei Michael.",
            "https://ard.example/nc.mp4", "", "", "", "", "", "", "", "1796000000", "", "", "false"]
    backup = list(ROWS)
    ROWS[:] = [row, talk]
    try:
        p = tmp_path / "Filmliste-akt.xz"
        write_list(p)
        clf = Classifier(min_film=60, min_episode=20, min_doku=40, disabled_channels=[], exclude_topics=[])
        assert importer.collect(p, clf) == {}
        probes = {r["key"]: r for r in db.query("SELECT * FROM probes")}
        assert set(probes) == {"m:james bond 007 goldfinger", "m:alltagshelden"}
        assert probes["m:james bond 007 goldfinger"]["minutes"] == 106
        db.execute("UPDATE probes SET status='film' WHERE key='m:james bond 007 goldfinger'")
        media = importer.collect(p, clf)
        assert set(media) == {"m:james bond 007 goldfinger"} and media["m:james bond 007 goldfinger"]["kind"] == "film"
    finally:
        ROWS[:] = backup


def test_local_reimport_does_not_download(clean_db, monkeypatch):
    from app.config import config
    config.data_dir.mkdir(parents=True, exist_ok=True)
    write_list(config.data_dir / "Filmliste-akt.xz")
    monkeypatch.setattr(importer, "download_filmlist", lambda *a, **k: (_ for _ in ()).throw(AssertionError("download")))
    stats = importer.run_import(force=True, local=True)
    assert stats["media_new"] == 2  # Tatort + Arctic from the file on disk
    assert db.kv_get("last_import") is None  # the scheduled update still runs on time
