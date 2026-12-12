"""English audio track + subtitles: real ffmpeg runs on tiny generated files (HLS master like ZDF/ARTE)."""
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from app import classify, db, settings, tracks

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg fehlt")
NOW = int(time.time())


def ff(*args):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args], check=True)


def make_mp4(path: Path, seconds: int = 10, freq: int = 440, video: bool = True):
    inputs = ["-f", "lavfi", "-i", f"testsrc=size=160x90:rate=25:duration={seconds}"] if video else []
    ff(*inputs, "-f", "lavfi", "-i", f"sine=f={freq}:duration={seconds}",
       *(["-c:v", "libx264", "-preset", "ultrafast"] if video else []), "-c:a", "aac", str(path))
    return path


def make_hls(d: Path) -> Path:
    """Master with German, German audio description and English audio plus English WebVTT subtitles."""
    ff("-f", "lavfi", "-i", "testsrc=size=160x90:rate=25:duration=10", "-c:v", "libx264", "-preset", "ultrafast",
       "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod", "-hls_segment_filename", str(d / "v_%d.ts"),
       str(d / "video.m3u8"))
    for lang, f in (("de", 440), ("en", 880)):
        ff("-f", "lavfi", "-i", f"sine=f={f}:duration=10", "-c:a", "aac", "-f", "hls", "-hls_time", "4",
           "-hls_playlist_type", "vod", "-hls_segment_filename", str(d / f"{lang}_%d.ts"), str(d / f"audio_{lang}.m3u8"))
    # two segments, a cue repeated across the boundary, MPEG-TS clock like real broadcasters
    (d / "s0.vtt").write_text("WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:126000,LOCAL:00:00:00.000\n\n"
                              "00:00:01.000 --> 00:00:03.000\nHello <i>there</i>\n\n"
                              "00:00:04.500 --> 00:00:05.500\nAcross\n")
    (d / "s1.vtt").write_text("WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:126000,LOCAL:00:00:00.000\n\n"
                              "00:00:04.500 --> 00:00:05.500\nAcross\n\n00:00:06.000 --> 00:00:07.000\nBye\n")
    (d / "subs_en.m3u8").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\ns0.vtt\n#EXTINF:5,\ns1.vtt\n"
                                   "#EXT-X-ENDLIST\n")
    (d / "master.m3u8").write_text(
        '#EXTM3U\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",LANGUAGE="de",NAME="Deutsch",DEFAULT=YES,URI="audio_de.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",LANGUAGE="en",NAME="English (Audiodeskription)",URI="audio_de.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",LANGUAGE="en",NAME="English",URI="audio_en.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",LANGUAGE="en",NAME="English",URI="subs_en.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=160x90,AUDIO="aud",SUBTITLES="subs"\nvideo.m3u8\n')
    return d / "master.m3u8"


def add_item(sources, original_language=None, url_sub=""):
    mid = db.execute("INSERT INTO media(key, kind, title, search_text, first_seen, last_seen, original_language) "
                     "VALUES('m:t','film','Testfilm','testfilm',?,?,?)", (NOW, NOW, original_language)).lastrowid
    iid = db.execute("INSERT INTO items(media_id, key, title, duration, first_seen, last_seen) "
                     "VALUES(?, 'm:t', 'Testfilm', 10, ?, ?)", (mid, NOW, NOW)).lastrowid
    for url, variant, lang, dur in sources:
        db.execute("INSERT INTO sources(item_id, channel, url, url_sub, variant, lang, duration) VALUES(?,?,?,?,?,?,?)",
                   (iid, "ZDF", url, url_sub if variant == "" else "", variant, lang, dur))
    return iid


def audio_streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                         capture_output=True, text=True).stdout
    return [s for s in json.loads(out)["streams"] if s["codec_type"] == "audio"]


@pytest.fixture
def lib(clean_db, tmp_path):
    settings.update({"temp_dir": str(tmp_path / "tmp"), "extra_tracks": True, "download_subtitles": True})
    (tmp_path / "lib").mkdir()
    return tmp_path


def test_hls_english_audio_and_subtitles(lib):
    hls = lib / "hls"
    hls.mkdir()
    master = make_hls(hls)
    video = make_mp4(lib / "lib" / "Testfilm (2020).mp4")
    iid = add_item([(str(master), "", "", 10)])
    res = tracks.enrich(iid, video)
    assert res["audio"] == ["de", "en"] and "Ton EN" in res["added"] and "UT EN" in res["added"]
    a = audio_streams(video)
    assert [s["tags"].get("language") for s in a] == ["deu", "eng"]
    assert a[1]["tags"].get("handler_name") == "English" and a[0]["disposition"]["default"] == 1
    srt = (lib / "lib" / "Testfilm (2020).en.srt").read_text()
    # tags stripped, repeated cue once, MPEG-TS clock (1.4 s) cancels out against the stream start
    assert srt.count("Across") == 1 and "Hello there" in srt and srt.startswith("1\n")
    assert "1\n00:00:01,000 --> 00:00:03,000\nHello there" in srt
    row = db.query_one("SELECT audio_langs, sub_langs FROM items WHERE id=?", (iid,))
    assert row["audio_langs"] == "de,en" and row["sub_langs"] == "en"
    # a second run changes nothing
    assert tracks.enrich(iid, video)["added"] == []


def test_ov_source_with_matching_runtime(lib):
    video = make_mp4(lib / "lib" / "Film.mp4")
    ov = make_mp4(lib / "ov.mp4", freq=660)
    iid = add_item([(str(lib / "de.mp4"), "", "", 10), (str(ov), "ov", "", 10)], original_language="en")
    res = tracks.enrich(iid, video)
    assert res["audio"] == ["de", "en"]
    assert [s["tags"].get("language") for s in audio_streams(video)] == ["deu", "eng"]


def test_ov_source_skipped_when_runtime_differs_or_language_unknown(lib):
    video = make_mp4(lib / "lib" / "Film.mp4")
    ov = make_mp4(lib / "ov.mp4", seconds=25)
    iid = add_item([(str(ov), "ov", "en", 25)])
    assert tracks.enrich(iid, video)["audio"] == ["de"]
    assert len(audio_streams(video)) == 1
    db.execute("DELETE FROM media")
    ov2 = make_mp4(lib / "ov2.mp4")
    iid = add_item([(str(ov2), "ov", "", 10)], original_language="fr")  # French original: no English track
    assert tracks.enrich(iid, video)["audio"] == ["de"]


def test_disabled_setting_and_library_check(lib):
    video = make_mp4(lib / "lib" / "Film.mp4")
    ov = make_mp4(lib / "ov.mp4")
    iid = add_item([(str(ov), "ov", "en", 10)])
    db.execute("UPDATE items SET downloaded_path=?, downloaded_at=? WHERE id=?", (str(video), NOW, iid))
    settings.update({"extra_tracks": False, "download_subtitles": False})
    assert tracks.check_library() == {"geprüft": 0, "Ton EN": 0, "Untertitel": 0, "neu markiert": 0}
    settings.update({"extra_tracks": True})
    assert tracks.check_library()["Ton EN"] == 1
    assert db.query_one("SELECT audio_langs FROM items WHERE id=?", (iid,))["audio_langs"] == "de,en"


def test_ov_language_and_lang_names():
    assert classify.ov_language("Fargo (Englische Originalfassung)") == "en"
    assert classify.ov_language("Amélie (OmU, französisch)") == "fr"
    assert classify.ov_language("Film (OV)") == ""
    assert tracks.norm_lang("en-GB") == "en" and tracks.norm_lang("ger") == "de" and tracks.norm_lang("fr") is None
    assert tracks.stream_lang({"tags": {"comment": "Originalton"}}, "en") == "en"
    assert tracks.is_ad({"tags": {"comment": "Deutsch (Audiodeskription)"}})


def test_new_download_gets_english_track(lib, monkeypatch):
    """A finished download is enriched right away and only then marked done."""
    from app import downloader
    settings.update({"movies_dir": str(lib / "lib"), "download_subtitles": False})
    de = make_mp4(lib / "de.mp4")
    ov = make_mp4(lib / "ov.mp4", freq=660)
    iid = add_item([("https://zdf/de.mp4", "", "", 10), (str(ov), "ov", "en", 10)])
    monkeypatch.setattr(downloader.manager, "_http", lambda job, url, tmp: shutil.copy(de, tmp))
    monkeypatch.setattr(downloader.plex, "scan_path", lambda p: None)
    did = downloader.enqueue(iid)
    assert downloader.manager._claim() == did
    downloader.manager._run(did)
    d = db.query_one("SELECT status, quality FROM downloads WHERE id=?", (did,))
    assert d["status"] == "done" and "Tonspuren" not in d["quality"]
    final = Path(db.query_one("SELECT downloaded_path FROM items WHERE id=?", (iid,))["downloaded_path"])
    assert [s["tags"].get("language") for s in audio_streams(final)] == ["deu", "eng"]


def _master_response(master: Path):
    class R:
        is_success = True
        text = master.read_text()
    return lambda *a, **k: R()


@pytest.fixture
def http_dir(monkeypatch):
    """Serve a folder over local HTTP (the downloader passes HTTP-only options to ffmpeg)."""
    import functools
    import http.server
    import threading
    for var in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    servers = []

    def serve(folder: Path) -> str:
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
        handler.log_message = lambda *a: None
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_port}"
    yield serve
    for srv in servers:
        srv.shutdown()


def test_hls_download_maps_german_and_english_without_ad(lib, monkeypatch, http_dir):
    from app import downloader
    hls = lib / "hls"
    hls.mkdir()
    master = make_hls(hls)
    url = http_dir(hls) + "/master.m3u8"
    iid = add_item([(url, "", "", 10)])
    did = downloader.enqueue(iid)
    monkeypatch.setattr(downloader.httpx, "get", _master_response(master))
    out = lib / "out.mp4"
    downloader.manager._ffmpeg(did, url, out, 10)
    a = audio_streams(out)
    assert [(s["tags"].get("language"), s["tags"].get("handler_name")) for s in a] == [("deu", "Deutsch"), ("eng", "English")]
    settings.update({"extra_tracks": False})
    downloader.manager._ffmpeg(did, url, out, 10)
    assert [s["tags"].get("language") for s in audio_streams(out)] == ["deu"]


def test_old_hls_download_is_retagged(lib):
    hls = lib / "hls"
    hls.mkdir()
    master = make_hls(hls)
    video = lib / "lib" / "Alt.mp4"
    # how downloads were written before: every audio track of the variant, language lost
    ff("-i", str(master), "-map", "0:p:0:v:0", "-map", "0:p:0:a?", "-c", "copy", "-bsf:a", "aac_adtstoasc", str(video))
    assert len(audio_streams(video)) == 3
    iid = add_item([(str(master), "", "", 10)])
    res = tracks.enrich(iid, video)
    assert "Spuren markiert" in res["added"] and "Ton EN" not in res["added"]
    assert [s["tags"].get("language") for s in audio_streams(video)] == ["deu", "eng"]
