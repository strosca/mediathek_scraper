from pathlib import Path

from app import naming, subtitles


def test_movie_path():
    p = naming.movie_path("/srv/Filme", "Der Name: Die Rose", 1986)
    assert p == Path("/srv/Filme/Der Name - Die Rose (1986)/Der Name - Die Rose (1986).mp4")
    assert naming.movie_path("/srv/Filme", "Ohne Jahr", None).name == "Ohne Jahr.mp4"


def test_episode_paths():
    p = naming.episode_path("/srv/Serien", "Tatort", 2026, 3, "Schock", None)
    assert p == Path("/srv/Serien/Tatort/Season 2026/Tatort - S2026E03 - Schock.mp4")
    p = naming.episode_path("/srv/Serien", "Morden im Norden", 2, 15, "Die alte Wippe", None)
    assert p.as_posix().endswith("Morden im Norden/Season 02/Morden im Norden - S02E15 - Die alte Wippe.mp4")
    import datetime as dt
    ts = int(dt.datetime(2026, 11, 29, 20, 15).timestamp())
    p = naming.episode_path("/srv/Serien", "Tatort", None, None, "Schock?", ts)
    assert p.as_posix().endswith("Tatort/Season 2026/Tatort - 2026-11-29 - Schock.mp4")
    assert naming.subtitle_path(p).name == "Tatort - 2026-11-29 - Schock.de.srt"


def test_episode_without_season_is_season_1():
    media = {"kind": "serie", "tmdb_title": None, "title": "Der skrupellose Apotheker"}
    item = {"tmdb_season": None, "season": None, "tmdb_episode": None, "episode": 2,
            "ep_title": "Millionen mit gestreckten Chemos", "air_ts": 1800000000}
    p = naming.target_for(media, item, "/srv/Filme", "/srv/Serien")
    assert p == Path("/srv/Serien/Der skrupellose Apotheker/Season 01/"
                     "Der skrupellose Apotheker - S01E02 - Millionen mit gestreckten Chemos.mp4")
    item = dict(item, episode=None)
    p = naming.target_for(media, item, "/srv/Filme", "/srv/Serien", ep_index=3)
    assert p.name == "Der skrupellose Apotheker - S01E03 - Millionen mit gestreckten Chemos.mp4"
    assert p.parent.name == "Season 01"


def test_sidecars(tmp_path):
    v = tmp_path / "Serie - S01E01 - A.mp4"
    for n in (v.name, "Serie - S01E01 - A.de.srt", "Serie - S01E01 - A.en.srt", "Serie - S01E01 - AB.de.srt"):
        (tmp_path / n).write_text("x")
    assert sorted(f.name for f in naming.sidecars(v)) == ["Serie - S01E01 - A.de.srt", "Serie - S01E01 - A.en.srt"]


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
