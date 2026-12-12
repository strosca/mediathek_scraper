"""IMDb ratings from IMDb's own daily dataset (title.ratings.tsv.gz) instead of one OMDb call per title.

The file lists every rated title (~1.6 million rows, ~8 MB) with rating and vote count. It is downloaded
at most once a day (only when it changed), stored in the table imdb_ratings and copied onto all matched
titles. OMDb is then only needed for Rotten Tomatoes.
Licence: free for personal, non-commercial use (https://developer.imdb.com/non-commercial-datasets/).
"""
from __future__ import annotations

import gzip
import logging
import time

import httpx

from . import apis, db
from .config import config

log = logging.getLogger(__name__)

RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
REFRESH_HOURS = 20
CHUNK = 50_000


def due() -> bool:
    return time.time() - float(db.kv_get("imdb_checked_at", "0")) >= REFRESH_HOURS * 3600


def info() -> dict:
    return {"checked_at": int(float(db.kv_get("imdb_checked_at", "0"))) or None,
            "loaded_at": int(float(db.kv_get("imdb_loaded_at", "0"))) or None,
            "rows": int(db.kv_get("imdb_rows", "0")),
            "applied": int(db.kv_get("imdb_applied", "0"))}


def _download(force: bool) -> bool:
    """Fetch the file if it changed. Returns True when a new file was downloaded."""
    target = config.data_dir / "title.ratings.tsv.gz"
    headers = {"User-Agent": "mediathek-plex/1.0"}
    etag = db.kv_get("imdb_etag")
    if etag and target.exists() and not force:
        headers["If-None-Match"] = etag
    tmp = target.with_suffix(".part")
    with httpx.stream("GET", RATINGS_URL, headers=headers, timeout=60, follow_redirects=True) as r:
        if r.status_code == 304:
            return False
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
        new_etag = r.headers.get("etag")
    tmp.replace(target)
    if new_etag:
        db.kv_set("imdb_etag", new_etag)
    return True


def _load() -> int:
    """Replace the table with the downloaded file."""
    path = config.data_dir / "title.ratings.tsv.gz"
    n = 0
    with gzip.open(path, "rt", encoding="utf-8") as f, db.tx() as conn:
        header = f.readline().rstrip("\n").split("\t")
        if header[:3] != ["tconst", "averageRating", "numVotes"]:
            raise RuntimeError(f"Unerwartetes Format der IMDb-Datei: {header}")
        conn.execute("DELETE FROM imdb_ratings")
        batch = []
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                batch.append((parts[0], float(parts[1]), int(parts[2])))
            except ValueError:
                continue
            if len(batch) >= CHUNK:
                conn.executemany("INSERT OR REPLACE INTO imdb_ratings(tconst, rating, votes) VALUES(?,?,?)", batch)
                n += len(batch)
                batch.clear()
        if batch:
            conn.executemany("INSERT OR REPLACE INTO imdb_ratings(tconst, rating, votes) VALUES(?,?,?)", batch)
            n += len(batch)
    return n


def apply_all() -> int:
    """Copy ratings onto every matched title and recompute the combined score."""
    from .matcher import update_scores
    with db.tx() as conn:
        cur = conn.execute("UPDATE media SET imdb_rating = r.rating, imdb_votes = r.votes "
                           "FROM imdb_ratings r WHERE r.tconst = media.imdb_id")
        n = cur.rowcount
    update_scores()
    db.kv_set("imdb_applied", n)
    return n


def apply_one(media_id: int, imdb_id: str | None) -> bool:
    """Right after a TMDB match: take the rating from the table (no API call)."""
    if not imdb_id:
        return False
    r = db.query_one("SELECT rating, votes FROM imdb_ratings WHERE tconst=?", (imdb_id,))
    if not r:
        return False
    db.execute("UPDATE media SET imdb_rating=?, imdb_votes=? WHERE id=?", (r["rating"], r["votes"], media_id))
    return True


def refresh(force: bool = False) -> dict:
    t0 = time.time()
    db.kv_set("imdb_checked_at", int(t0))
    try:
        changed = _download(force)
    except httpx.HTTPError as e:
        apis.set_last_error("imdb", f"Download fehlgeschlagen: {e}")
        raise
    empty = not db.query_one("SELECT 1 FROM imdb_ratings LIMIT 1")
    if not changed and not empty and not force:
        applied = apply_all()  # new matches since the last run
        return {"Datei": "unverändert", "Titel bewertet": applied}
    rows = _load()
    db.kv_set("imdb_rows", rows)
    db.kv_set("imdb_loaded_at", int(time.time()))
    applied = apply_all()
    log.info("IMDb-Datensatz geladen: %d Wertungen, %d Titel aktualisiert (%.0f s)", rows, applied, time.time() - t0)
    return {"Wertungen": rows, "Titel bewertet": applied}
