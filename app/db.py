"""SQLite access. One connection per thread, WAL mode so the web UI can read while jobs write."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .config import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- A browsable entry: a film, a documentary or a series.
CREATE TABLE IF NOT EXISTS media (
    id            INTEGER PRIMARY KEY,
    key           TEXT NOT NULL UNIQUE,
    kind          TEXT NOT NULL,            -- film | doku | serie
    is_doku       INTEGER NOT NULL DEFAULT 0,  -- documentary series
    title         TEXT NOT NULL,            -- title as seen in MediathekView
    search_text   TEXT NOT NULL DEFAULT '', -- lowercased/normalised for search
    year          INTEGER,                  -- year parsed from MediathekView description
    mv_description TEXT,
    channels      TEXT NOT NULL DEFAULT '', -- comma separated
    first_seen    INTEGER NOT NULL,
    last_seen     INTEGER NOT NULL,
    available     INTEGER NOT NULL DEFAULT 1,
    latest_ts     INTEGER,                  -- newest broadcast timestamp of any item
    expires_at    INTEGER,                  -- earliest known expiry of an available item
    -- matching / metadata
    match_status  TEXT NOT NULL DEFAULT 'pending', -- pending|matched|unmatched|manual|error
    match_attempts INTEGER NOT NULL DEFAULT 0,
    match_score   REAL,
    matched_at    INTEGER,
    tmdb_id       INTEGER,
    tmdb_type     TEXT,                     -- movie | tv
    imdb_id       TEXT,
    tmdb_title    TEXT,
    original_title TEXT,
    overview      TEXT,
    genres        TEXT NOT NULL DEFAULT '', -- '|Drama|Krimi|' for LIKE matching
    tmdb_year     INTEGER,
    runtime       INTEGER,
    poster_path   TEXT,
    backdrop_path TEXT,
    tmdb_rating   REAL,
    imdb_rating   REAL,
    imdb_votes    INTEGER,
    rt_score      INTEGER,
    metascore     INTEGER,
    ratings_at    INTEGER,
    score         REAL                      -- combined score 0..100 (NULL = not rated)
);
CREATE INDEX IF NOT EXISTS ix_media_kind ON media(kind, available);
CREATE INDEX IF NOT EXISTS ix_media_score ON media(score);
CREATE INDEX IF NOT EXISTS ix_media_match ON media(match_status);
CREATE INDEX IF NOT EXISTS ix_media_imdb ON media(imdb_id);
CREATE INDEX IF NOT EXISTS ix_media_tmdb ON media(tmdb_type, tmdb_id);

-- A playable unit: the film itself or one episode of a series.
CREATE TABLE IF NOT EXISTS items (
    id            INTEGER PRIMARY KEY,
    media_id      INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
    key           TEXT NOT NULL UNIQUE,
    title         TEXT NOT NULL,            -- full MV title
    ep_title      TEXT,                     -- cleaned episode title
    season        INTEGER,
    episode       INTEGER,
    tmdb_season   INTEGER,                  -- season/episode found via TMDB episode list
    tmdb_episode  INTEGER,
    air_ts        INTEGER,                  -- broadcast timestamp (from MV)
    duration      INTEGER,                  -- seconds
    description   TEXT,
    website       TEXT,
    first_seen    INTEGER NOT NULL,
    last_seen     INTEGER NOT NULL,
    available     INTEGER NOT NULL DEFAULT 1,
    expires_at    INTEGER,
    expiry_checked_at INTEGER,
    downloaded_path TEXT,
    downloaded_at INTEGER
);
CREATE INDEX IF NOT EXISTS ix_items_media ON items(media_id);
CREATE INDEX IF NOT EXISTS ix_items_media_avail ON items(media_id, available);
CREATE INDEX IF NOT EXISTS ix_items_expiry ON items(available, expiry_checked_at);

-- Alternative sources (channels / variants) for one item.
CREATE TABLE IF NOT EXISTS sources (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    channel     TEXT NOT NULL,
    url         TEXT,
    url_low     TEXT,
    url_hd      TEXT,
    url_sub     TEXT,
    website     TEXT,
    geo         TEXT,
    size_mb     INTEGER,
    duration    INTEGER,
    ts          INTEGER,
    variant     TEXT NOT NULL DEFAULT '',   -- '' | ov | ut
    quality_rank INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_sources_item ON sources(item_id);

CREATE TABLE IF NOT EXISTS downloads (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT 'queued', -- queued|running|done|failed|cancelled
    origin      TEXT NOT NULL DEFAULT 'manual', -- manual|auto
    quality     TEXT,
    url         TEXT,
    target_path TEXT,
    progress    REAL NOT NULL DEFAULT 0,       -- 0..1
    bytes_done  INTEGER NOT NULL DEFAULT 0,
    bytes_total INTEGER,
    speed       REAL,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    started_at  INTEGER,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS ix_downloads_status ON downloads(status);
CREATE INDEX IF NOT EXISTS ix_downloads_item ON downloads(item_id);

-- HTTP response cache for TMDB / OMDb.
CREATE TABLE IF NOT EXISTS api_cache (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    fetched_at INTEGER NOT NULL
);

-- Safety net for films the classifier cannot recognise (no type hint in topic, title or description):
-- every long untyped title is looked up on TMDB; known films ('film') are imported like any other film.
CREATE TABLE IF NOT EXISTS probes (
    key        TEXT PRIMARY KEY,            -- media key ("m:james bond 007 goldfinger")
    title      TEXT NOT NULL,
    year       INTEGER,
    minutes    INTEGER,
    channels   TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'pending', -- pending | film | no
    tmdb_id    INTEGER,
    score      REAL,
    checked_at INTEGER,
    last_seen  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_probes_status ON probes(status, checked_at);

-- IMDb ratings from IMDb's daily dataset (app.imdb), ~1.6 million rows.
CREATE TABLE IF NOT EXISTS imdb_ratings (
    tconst TEXT PRIMARY KEY,
    rating REAL NOT NULL,
    votes  INTEGER NOT NULL
) WITHOUT ROWID;

-- Counters (e.g. OMDb requests per day) and job state.
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_local = threading.local()


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    # Big import transactions: keep dirty pages in memory instead of spilling into the WAL
    # (with the 2 MB default the import got ~100x slower).
    conn.execute("PRAGMA cache_size=-131072")
    conn.execute("PRAGMA temp_store=MEMORY")
    # same title normalisation as in Python (umlauts, punctuation) for search relevance
    from .classify import norm
    conn.create_function("norm", 1, lambda s: norm(s) if s else "", deterministic=True)
    return conn


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _connect(config.db_path)
        _local.conn = conn
    return conn


@contextmanager
def tx():
    """Transaction context: commits on success, rolls back on error."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def query(sql: str, params=()) -> list[sqlite3.Row]:
    return get_conn().execute(sql, params).fetchall()


def query_one(sql: str, params=()) -> sqlite3.Row | None:
    return get_conn().execute(sql, params).fetchone()


def execute(sql: str, params=()) -> sqlite3.Cursor:
    conn = get_conn()
    cur = conn.execute(sql, params)
    conn.commit()
    return cur


def kv_get(key: str, default: str | None = None) -> str | None:
    row = query_one("SELECT value FROM kv WHERE key=?", (key,))
    return row["value"] if row else default


def kv_set(key: str, value) -> None:
    execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)))


# columns added after the first release: (table, column, declaration)
MIGRATIONS = [
    ("downloads", "failed_urls", "TEXT"),
    ("probes", "reason", "TEXT"),
    ("probes", "cand_title", "TEXT"),
    ("probes", "cand_year", "INTEGER"),
    ("probes", "cand_votes", "INTEGER"),
    ("probes", "cand_runtime", "INTEGER"),
    ("sources", "lang", "TEXT NOT NULL DEFAULT ''"),     # language of an OV source ('en', 'fr' … or unknown)
    ("media", "original_language", "TEXT"),             # TMDB original language
    ("items", "audio_langs", "TEXT"),                   # audio languages in the downloaded file ("de,en")
    ("items", "sub_langs", "TEXT"),                     # subtitle files next to it ("de,en")
    ("items", "tracks_checked_at", "INTEGER"),
    ("items", "autodl_skip", "INTEGER NOT NULL DEFAULT 0"),  # failed repeatedly: never queued automatically again
    ("items", "deleted_at", "INTEGER"),                 # deleted by the user (app.deletion): not queued automatically
    ("media", "match_version", "INTEGER NOT NULL DEFAULT 0"),  # matcher.MATCHER_VERSION the match was made with
    ("media", "match_flag", "TEXT"),                    # recheck result: changed | check (downloaded, not touched)
    ("media", "match_note", "TEXT"),                    # why, and what the match was before
    ("media", "deleted_at", "INTEGER"),                 # whole title deleted: neither are its new episodes
]


def init_db() -> None:
    conn = get_conn()
    conn.executescript(SCHEMA)
    for table, col, decl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()
    # without statistics the planner picks low-selectivity indexes (e.g. items.available)
    # and scans all items per card – collect them once if missing
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone():
        analyze()


def analyze() -> None:
    conn = get_conn()
    conn.execute("ANALYZE")
    conn.commit()
