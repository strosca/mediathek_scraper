"""User settings stored as JSON values in the settings table (editable in the web UI)."""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
from pathlib import Path
from typing import Any

from . import db
from .config import config

DEFAULT_EXCLUDE_TOPICS = [
    # news, magazines, talk, politics, sports, service – long but not what we want
    r"tagesschau", r"tagesthemen", r"\bheute\b", r"heute journal", r"journal", r"nachrichten",
    r"aktuell", r"magazin", r"\blive\b", r"talk", r"\brunde\b", r"parlament", r"bundestag",
    r"vor ort", r"der tag", r"presseclub", r"gottesdienst", r"sport", r"fußball", r"bundesliga",
    r"wintersport", r"olympi", r"börse", r"wetter", r"quiz", r"buffet", r"kaffee oder tee",
    r"hallo \w+", r"servicezeit", r"ratgeber", r"markt", r"maintower", r"landesschau",
    r"hessenschau", r"10 vor 10", r"schweiz aktuell", r"lanz", r"illner", r"maischberger",
    r"hart aber fair", r"anne will", r"caren miosga", r"phoenix", r"tagesgespräch",
    r"zibb", r"bares für rares", r"flohmarkt", r"rockpalast", r"concert", r"konzert",
    r"podcast", r"trailer", r"kurzfilm", r"rund um den film", r"filmgrößen", r"kulturzeit",
    r"kulturplatz", r"nano", r"wir im saarland", r"aktenzeichen", r"sportschau", r"arena",
    r"jass", r"gesamte sendung", r"pressekonferenz", r"\bnews\b", r"mittagsmagazin",
    r"morgenmagazin", r"brisant", r"leute", r"zapp", r"extra 3", r"satire",
]

DEFAULTS: dict[str, Any] = {
    # paths
    "movies_dir": str(config.data_dir / "library" / "Filme"),
    "series_dir": str(config.data_dir / "library" / "Serien"),
    "temp_dir": str(config.data_dir / "tmp"),
    # APIs
    "tmdb_api_key": "",
    "omdb_api_key": "",
    "omdb_daily_limit": 950,
    "ratings_refresh_days": 30,
    # Plex
    "plex_url": "",
    "plex_token": "",
    # source
    "filmlist_url": "https://liste.mediathekview.de/Filmliste-akt.xz",
    # filter
    "min_film_minutes": 60,
    "min_episode_minutes": 20,
    "min_doku_minutes": 40,
    "disabled_channels": ["ARTE.FR", "ARTE.ES", "ARTE.PL", "ARTE.EN", "ARTE.IT"],
    "exclude_topics": DEFAULT_EXCLUDE_TOPICS,
    "update_interval_hours": 24,
    # download
    "quality": "hd",            # hd = 1080p/best (default) | sd | low; falls back to the next best
    "max_concurrent_downloads": 2,
    "download_subtitles": True,
    "extra_tracks": True,       # English audio track (muxed into the file) + English subtitles, where available
    # ranking
    "weight_imdb": 50,
    "weight_rt": 50,
    "min_votes_top": 300,
    # auto download (off by default)
    "auto_download": {
        "enabled": False,
        "kinds": ["film"],       # film | doku | serie
        "min_imdb": 7.5,         # 0 = ignore
        "min_rt": 0,             # 0 = ignore
        "mode": "any",           # any: one criterion enough, all: every set criterion
        "min_votes": 1000,
        "max_per_run": 5,        # titles per daily run (= per day)
        "min_year": 0,           # release year from (0 = ignore); applies on top of the rating rule
        "time": "06:00",         # daily run time (server local time)
    },
    # auth (empty hash = no login)
    "auth_password_hash": "",
}

_cache: dict[str, Any] | None = None
_lock = threading.Lock()


def _load() -> dict[str, Any]:
    global _cache
    with _lock:
        if _cache is None:
            values = dict(DEFAULTS)
            for row in db.query("SELECT key, value FROM settings"):
                try:
                    values[row["key"]] = json.loads(row["value"])
                except json.JSONDecodeError:
                    pass
            if "session_secret" not in values:
                values["session_secret"] = secrets.token_hex(32)
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('session_secret',?)",
                           (json.dumps(values["session_secret"]),))
            # merge nested defaults
            ad = dict(DEFAULTS["auto_download"])
            ad.update(values.get("auto_download") or {})
            values["auto_download"] = ad
            _cache = values
        return _cache


def get(key: str) -> Any:
    return _load().get(key, DEFAULTS.get(key))


def all_settings() -> dict[str, Any]:
    return dict(_load())


def update(values: dict[str, Any]) -> None:
    global _cache
    with db.tx() as conn:
        for k, v in values.items():
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, json.dumps(v)))
    with _lock:
        _cache = None


def check_dir(path: str) -> tuple[bool, str]:
    """Check that a directory exists (creating it is NOT done here) and is writable."""
    if not path:
        return False, "Kein Pfad angegeben"
    p = Path(path)
    if not p.is_absolute():
        return False, "Pfad muss absolut sein"
    if not p.exists():
        return False, "Ordner existiert nicht"
    if not p.is_dir():
        return False, "Ist kein Ordner"
    try:
        fd, tmp = tempfile.mkstemp(prefix=".mvtest-", dir=p)
        os.close(fd)
        os.unlink(tmp)
    except OSError as e:
        return False, f"Nicht beschreibbar ({e.strerror or e})"
    return True, "OK – existiert und ist beschreibbar"
