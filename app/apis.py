"""TMDB and OMDb clients with a SQLite response cache."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date

import httpx

from . import db, settings

log = logging.getLogger(__name__)

TMDB_BASE = "https://api.themoviedb.org/3"
OMDB_BASE = "https://www.omdbapi.com/"
TMDB_IMG = "https://image.tmdb.org/t/p/"


class ApiError(Exception):
    pass


class QuotaExceeded(ApiError):
    pass


_client = httpx.Client(timeout=20, headers={"User-Agent": "mediathek-plex/1.0"})
_tmdb_lock = threading.Lock()
_last_tmdb = 0.0


def _cache_get(key: str, max_age: int) -> dict | None:
    row = db.query_one("SELECT value, fetched_at FROM api_cache WHERE key=?", (key,))
    if row and time.time() - row["fetched_at"] < max_age:
        return json.loads(row["value"])
    return None


def _cache_put(key: str, value: dict) -> None:
    db.execute("INSERT OR REPLACE INTO api_cache(key, value, fetched_at) VALUES(?,?,?)",
               (key, json.dumps(value), int(time.time())))


# ---------------------------------------------------------------------------------------- TMDB
def tmdb_configured() -> bool:
    return bool(settings.get("tmdb_api_key"))


def tmdb_get(path: str, params: dict | None = None, max_age: int = 7 * 86400) -> dict:
    key = settings.get("tmdb_api_key")
    if not key:
        raise ApiError("Kein TMDB-API-Key gesetzt")
    params = dict(params or {})
    cache_key = "tmdb:" + path + "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))
    cached = _cache_get(cache_key, max_age)
    if cached is not None:
        return cached
    headers = {}
    if key.startswith("eyJ"):  # v4 read access token
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    global _last_tmdb
    with _tmdb_lock:  # stay well below TMDB's ~40 req/s
        wait = 0.06 - (time.time() - _last_tmdb)
        if wait > 0:
            time.sleep(wait)
        _last_tmdb = time.time()
    for attempt in range(3):
        try:
            r = _client.get(TMDB_BASE + path, params=params, headers=headers)
        except httpx.HTTPError as e:
            if attempt == 2:
                raise ApiError(f"TMDB nicht erreichbar: {e}") from e
            time.sleep(2)
            continue
        if r.status_code == 429:
            time.sleep(int(r.headers.get("Retry-After", "2")))
            continue
        if r.status_code == 401:
            raise ApiError("TMDB: API-Key ungültig")
        if r.status_code == 404:
            data = {"_not_found": True}
            _cache_put(cache_key, data)
            return data
        r.raise_for_status()
        data = r.json()
        _cache_put(cache_key, data)
        return data
    raise ApiError("TMDB: zu viele Anfragen")


def tmdb_search(kind: str, query: str, year: int | None = None) -> list[dict]:
    """kind: movie | tv"""
    params = {"query": query, "language": "de-DE", "include_adult": "false"}
    if year:
        params["year" if kind == "movie" else "first_air_date_year"] = year
    return tmdb_get(f"/search/{kind}", params).get("results", [])


def tmdb_details(kind: str, tmdb_id: int) -> dict:
    return tmdb_get(f"/{kind}/{tmdb_id}", {"language": "de-DE", "append_to_response": "external_ids"})


def tmdb_season(tv_id: int, season: int) -> dict:
    return tmdb_get(f"/tv/{tv_id}/season/{season}", {"language": "de-DE"})


def poster_url(path: str | None, size: str = "w342") -> str | None:
    return f"{TMDB_IMG}{size}{path}" if path else None


# ---------------------------------------------------------------------------------------- OMDb
def omdb_configured() -> bool:
    return bool(settings.get("omdb_api_key"))


def omdb_used_today() -> int:
    return int(db.kv_get(f"omdb:{date.today().isoformat()}", "0"))


def omdb_by_imdb(imdb_id: str, max_age: int | None = None) -> dict:
    key = settings.get("omdb_api_key")
    if not key:
        raise ApiError("Kein OMDb-API-Key gesetzt")
    max_age = max_age if max_age is not None else int(settings.get("ratings_refresh_days")) * 86400
    cache_key = f"omdb:{imdb_id}"
    cached = _cache_get(cache_key, max_age)
    if cached is not None:
        return cached
    counter_key = f"omdb:{date.today().isoformat()}"
    used = int(db.kv_get(counter_key, "0"))
    if used >= int(settings.get("omdb_daily_limit")):
        raise QuotaExceeded("OMDb-Tageslimit erreicht")
    try:
        r = _client.get(OMDB_BASE, params={"i": imdb_id, "apikey": key, "tomatoes": "true"})
    except httpx.HTTPError as e:
        raise ApiError(f"OMDb nicht erreichbar: {e}") from e
    db.kv_set(counter_key, used + 1)
    if r.status_code == 401:
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        msg = data.get("Error", "OMDb: API-Key ungültig")
        if "limit" in msg.lower():
            db.kv_set(counter_key, 10**6)
            raise QuotaExceeded(msg)
        raise ApiError(msg)
    r.raise_for_status()
    data = r.json()
    if data.get("Response") == "False" and "limit" in data.get("Error", "").lower():
        db.kv_set(counter_key, 10**6)
        raise QuotaExceeded(data["Error"])
    _cache_put(cache_key, data)
    return data


def parse_omdb(data: dict) -> dict:
    def num(v, cast=float):
        try:
            return cast(str(v).replace(",", "").rstrip("%"))
        except (TypeError, ValueError):
            return None

    rt = None
    for r in data.get("Ratings") or []:
        if r.get("Source") == "Rotten Tomatoes":
            rt = num(r.get("Value"), int)
    return {
        "imdb_rating": num(data.get("imdbRating")),
        "imdb_votes": num(data.get("imdbVotes"), int),
        "rt_score": rt,
        "metascore": num(data.get("Metascore"), int),
    }
