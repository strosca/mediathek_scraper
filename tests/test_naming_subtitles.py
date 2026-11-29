from pathlib import Path

from app import naming, subtitles


def test_movie_path():
    p = naming.movie_path("/srv/Filme", "Der Name: Die Rose", 1986)
    assert p == Path("/srv/Filme/Der Name - Die Rose (1986)/Der Name - Die Rose (1986).mp4")
    assert naming.movie_path("/srv/Filme", "Ohne Jahr", None).name == "Ohne Jahr.mp4"


def test_episode_paths():
    p = naming.episode_path("/srv/Serien", "Tatort", 2026, 3, "Schock", None)
    assert p == Path("/srv/Serien/Tatort/Season 2026/Tatort - s2026e03 - Schock.mp4")
    p = naming.episode_path("/srv/Serien", "Morden im Norden", 2, 15, "Die alte Wippe", None)
    assert p.as_posix().endswith("Morden im Norden/Season 02/Morden im Norden - s02e15 - Die alte Wippe.mp4")
    import datetime as dt
    ts = int(dt.datetime(2026, 11, 29, 20, 15).timestamp())
    p = naming.episode_path("/srv/Serien", "Tatort", None, None, "Schock?", ts)
    assert p.as_posix().endswith("Tatort/Season 2026/Tatort - 2026-11-29 - Schock.mp4")
    assert naming.subtitle_path(p).name == "Tatort - 2026-11-29 - Schock.de.srt"


def test_safe_names():
    assert naming.safe('A/B\\C*D?"E<F>G|') == "A-BCDEFG"
    assert naming.safe("Titel. ") == "Titel"


TTML = """<?xml version="1.0" encoding="UTF-8"?>
<tt:tt xmlns:tt="http://www.w3.org/ns/ttml" xmlns:ttp="http://www.w3.org/ns/ttml#parameter" ttp:timeBase="media">
<tt:body><tt:div>
<tt:p begin="10:00:01.000" end="10:00:03.500"><tt:span>Hallo</tt:span><tt:br/><tt:span>Welt</tt:span></tt:p>
<tt:p begin="10:00:05.000" end="10:00:06.000">Zweite Zeile</tt:p>
</tt:div></tt:body></tt:tt>"""


def test_ttml_with_broadcast_offset():
    srt = subtitles.to_srt(TTML)
    assert srt.startswith("1\n00:00:01,000 --> 00:00:03,500\nHallo\nWelt\n\n2\n00:00:05,000")


def test_vtt():
    vtt = "WEBVTT\n\n00:01.000 --> 00:02.500 line:90%\n<c.white>Text</c>\n\n01:00:00.000 --> 01:00:01.000\nB\n"
    srt = subtitles.to_srt(vtt)
    assert "00:00:01,000 --> 00:00:02,500\nText" in srt
    assert "01:00:00,000 --> 01:00:01,000\nB" in srt
