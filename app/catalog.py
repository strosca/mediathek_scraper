"""Read queries for the web UI."""
from __future__ import annotations

import time
from collections import Counter

from . import db, matcher, settings
from .classify import norm

SORTS = {
    "score": ("Bewertung (kombiniert)", "m.score IS NULL, m.score DESC, m.imdb_votes DESC"),
    "imdb": ("IMDb", "m.imdb_rating IS NULL, m.imdb_rating DESC, m.imdb_votes DESC"),
    "rt": ("Rotten Tomatoes", "m.rt_score IS NULL, m.rt_score DESC, m.imdb_rating DESC"),
    "new": ("Neu in der Mediathek", "m.first_seen DESC, m.latest_ts DESC"),
    "aired": ("Ausstrahlung", "m.latest_ts IS NULL, m.latest_ts DESC"),
    "expiring": ("Läuft bald ab", "m.expires_at IS NULL, m.expires_at ASC"),
    "year": ("Erscheinungsjahr", "COALESCE(m.tmdb_year, m.year) IS NULL, COALESCE(m.tmdb_year, m.year) DESC"),
    "title": ("Titel A–Z", "COALESCE(m.tmdb_title, m.title) COLLATE NOCASE"),
}
KINDS = {"film": "Filme", "doku": "Dokus", "serie": "Serien"}

# Episodes of a series sometimes arrive as single documentaries/films (own title per episode, no episode
# number) and are matched to the same TMDB show. All media matched to one TMDB show form a group that is
# listed once: the series entry if there is one, otherwise the oldest entry. Its card and detail page
# cover the episodes of the whole group.
GROUP_IDS = ("(SELECT o.id FROM media o WHERE o.id=m.id OR (m.tmdb_type='tv' AND m.tmdb_id IS NOT NULL "
             "AND o.tmdb_type='tv' AND o.tmdb_id=m.tmdb_id))")
GROUP_LEAD = ("NOT (m.tmdb_type='tv' AND m.tmdb_id IS NOT NULL AND EXISTS (SELECT 1 FROM media o "
              "WHERE o.tmdb_type='tv' AND o.tmdb_id=m.tmdb_id AND o.available=1 AND o.id != m.id "
              "AND ((o.kind='serie') > (m.kind='serie') OR ((o.kind='serie') = (m.kind='serie') AND o.id < m.id))))")

CARD_COLS = f"""m.id, m.kind, m.is_doku, m.title, m.tmdb_title, m.year, m.tmdb_year, m.poster_path, m.backdrop_path,
    m.imdb_rating, m.imdb_votes, m.rt_score, m.score, m.expires_at, m.match_status, m.channels, m.genres,
    m.first_seen, m.latest_ts, m.overview, m.mv_description, m.runtime, m.tmdb_type,
    (SELECT COUNT(*) FROM items i WHERE i.media_id IN {GROUP_IDS} AND i.available=1) AS n_items,
    (SELECT COUNT(*) FROM items i WHERE i.media_id IN {GROUP_IDS} AND i.downloaded_path IS NOT NULL) AS n_downloaded,
    (SELECT COUNT(*) FROM downloads d JOIN items i ON i.id=d.item_id
       WHERE i.media_id IN {GROUP_IDS} AND d.status IN ('queued','running')) AS n_active"""


def group_ids(m) -> list[int]:
    """All media ids of the TMDB show group of m (just [m.id] for everything else)."""
    if m["tmdb_type"] != "tv" or not m["tmdb_id"]:
        return [m["id"]]
    return [r["id"] for r in db.query("SELECT id FROM media WHERE tmdb_type='tv' AND tmdb_id=? ORDER BY "
                                      "kind='serie' DESC, id", (m["tmdb_id"],))]


def is_series(m) -> bool:
    return m["kind"] == "serie" or m["tmdb_type"] == "tv"


def _where(f: dict) -> tuple[list[str], dict]:
    w = ["m.available=1", GROUP_LEAD]
    p: dict = {}
    q = (f.get("q") or "").strip()
    if q:
        for i, tok in enumerate(norm(q).split()[:6]):
            w.append(f"m.search_text LIKE :q{i}")
            p[f"q{i}"] = f"%{tok}%"
    kind = f.get("kind")
    if kind == "doku":
        w.append("(m.kind='doku' OR (m.kind='serie' AND m.is_doku=1))")
    elif kind == "serie":
        w.append("(m.kind='serie' OR m.tmdb_type='tv')")
    elif kind == "film":
        w.append("m.kind='film'")
    if f.get("channel"):
        w.append("(',' || m.channels || ',') LIKE :ch")
        p["ch"] = f"%,{f['channel']},%"
    if f.get("genre"):
        w.append("m.genres LIKE :genre")
        p["genre"] = f"%|{f['genre']}|%"
    if f.get("year_from"):
        w.append("COALESCE(m.tmdb_year, m.year) >= :yf")
        p["yf"] = int(f["year_from"])
    if f.get("year_to"):
        w.append("COALESCE(m.tmdb_year, m.year) <= :yt")
        p["yt"] = int(f["year_to"])
    if f.get("min_score"):
        w.append("m.score >= :ms")
        p["ms"] = float(f["min_score"])
    if f.get("min_imdb"):
        w.append("m.imdb_rating >= :mi")
        p["mi"] = float(f["min_imdb"])
    if f.get("min_rt"):
        w.append("m.rt_score >= :mr")
        p["mr"] = float(f["min_rt"])
    if f.get("min_votes"):
        w.append("COALESCE(m.imdb_votes,0) >= :mv")
        p["mv"] = int(f["min_votes"])
    rated = f.get("rated")
    if rated == "yes":
        w.append("m.score IS NOT NULL")
    elif rated == "no":
        w.append("m.score IS NULL")
    if f.get("expiring"):
        w.append("m.expires_at > :now")
        p["now"] = int(time.time())
    plex = f.get("plex")
    if plex == "yes":
        w.remove("m.available=1")  # what is on the disk stays listed after it left the Mediathek
        w.append("EXISTS (SELECT 1 FROM items i WHERE i.media_id=m.id AND i.downloaded_path IS NOT NULL)")
    elif plex == "no":
        w.append("NOT EXISTS (SELECT 1 FROM items i WHERE i.media_id=m.id AND i.downloaded_path IS NOT NULL)")
    return w, p


def browse(f: dict, offset: int = 0, limit: int = 48) -> tuple[list, int]:
    w, p = _where(f)
    sort = SORTS.get(f.get("sort") or "score", SORTS["score"])[1]
    q = norm(f.get("q") or "")
    if q:
        # relevance first: exact title, then title starting with the query, then the chosen sort
        p["q_exact"], p["q_prefix"] = q, f"{q}%"
        nt = "norm(COALESCE(m.tmdb_title, m.title))"
        sort = f"({nt} = :q_exact OR norm(m.title) = :q_exact) DESC, ({nt} LIKE :q_prefix) DESC, {sort}"
    where = " AND ".join(w)
    total = db.query_one(f"SELECT COUNT(*) c FROM media m WHERE {where}", p)["c"]
    # Two steps: sort/page on plain columns first, then compute the (subquery-heavy) card columns
    # only for that page. In one query SQLite evaluates them for every matching row (1.5 s vs 15 ms).
    ids = [r["id"] for r in db.query(f"SELECT m.id FROM media m WHERE {where} ORDER BY {sort} "
                                     "LIMIT :lim OFFSET :off", {**p, "lim": limit, "off": offset})]
    return cards(ids), total


def cards(ids: list[int]) -> list:
    if not ids:
        return []
    rows = db.query(f"SELECT {CARD_COLS} FROM media m WHERE m.id IN ({','.join('?' * len(ids))})", ids)
    pos = {i: n for n, i in enumerate(ids)}
    return sorted(rows, key=lambda r: pos[r["id"]])


def row(f: dict, limit: int = 24) -> list:
    return browse(f, 0, limit)[0]


_cache: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: float, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def forget(key: str) -> None:
    _cache.pop(key, None)


def genres() -> list[tuple[str, int]]:
    def load():
        c = Counter()
        for r in db.query("SELECT genres FROM media WHERE available=1 AND genres != ''"):
            for g in r["genres"].strip("|").split("|"):
                if g:
                    c[g] += 1
        return c.most_common()
    return _cached("genres", 600, load)


def channels() -> list[str]:
    def load():
        c = Counter()
        for r in db.query("SELECT channels FROM media WHERE available=1"):
            for ch in r["channels"].split(","):
                if ch:
                    c[ch] += 1
        return sorted(c)
    return _cached("channels", 600, load)


def home_rows() -> list[dict]:
    min_votes = int(settings.get("min_votes_top") or 0)
    rows = [
        {"title": "Top bewertet", "filters": {"sort": "score", "rated": "yes", "min_votes": min_votes}},
        {"title": "Neu in der Mediathek", "filters": {"sort": "new"}},
        {"title": "Läuft bald ab", "filters": {"sort": "expiring", "expiring": 1}},
        {"title": "Spielfilme", "filters": {"sort": "score", "kind": "film"}},
        {"title": "Dokumentationen", "filters": {"sort": "score", "kind": "doku"}},
        {"title": "Serien", "filters": {"sort": "score", "kind": "serie"}},
    ]
    for g, n in genres()[:8]:
        if n >= 6:
            rows.append({"title": g, "filters": {"sort": "score", "genre": g}})
    out = []
    for r in rows:
        items = row(r["filters"])
        if items:
            out.append({**r, "items": items})
    return out


def hero() -> list:
    min_votes = int(settings.get("min_votes_top") or 0)
    ids = [r["id"] for r in db.query(
        f"SELECT m.id FROM media m WHERE m.available=1 AND {GROUP_LEAD} AND m.backdrop_path IS NOT NULL "
        "AND m.score IS NOT NULL AND COALESCE(m.imdb_votes,0) >= ? "
        "ORDER BY m.first_seen DESC, m.score DESC LIMIT 40", (min_votes,))]
    return cards(ids)


def media(media_id: int):
    return db.query_one(f"SELECT {CARD_COLS}, m.* FROM media m WHERE m.id=?", (media_id,))


def items_for(media_ids: int | list[int]) -> list:
    ids = [media_ids] if isinstance(media_ids, int) else list(media_ids)
    return db.query(
        "SELECT i.*, (SELECT d.status FROM downloads d WHERE d.item_id=i.id ORDER BY d.id DESC LIMIT 1) AS dl_status, "
        "(SELECT d.progress FROM downloads d WHERE d.item_id=i.id ORDER BY d.id DESC LIMIT 1) AS dl_progress "
        f"FROM items i WHERE i.media_id IN ({','.join('?' * len(ids))}) "
        "ORDER BY i.available DESC, COALESCE(i.tmdb_season, i.season) IS NULL, COALESCE(i.tmdb_season, i.season), "
        "COALESCE(i.tmdb_episode, i.episode), i.air_ts", ids)


def stats() -> dict:
    r = db.query_one("SELECT COUNT(*) total, SUM(kind='film') films, SUM(kind='doku') dokus, SUM(kind='serie') serien, "
                     "SUM(match_status IN ('matched','manual') AND tmdb_id IS NOT NULL) matched, "
                     "SUM(match_status='pending') pending, SUM(match_status='unmatched') unmatched, "
                     "SUM(score IS NOT NULL) rated FROM media WHERE available=1")
    e = db.query_one("SELECT COUNT(*) total, SUM(expiry_checked_at IS NOT NULL) checked, "
                     "SUM(expires_at IS NOT NULL) known FROM items WHERE available=1")
    return {**dict(r), "items": e["total"], "expiry_checked": e["checked"], "expiry_known": e["known"]}


def activity() -> dict:
    """What is going on in the background, for the progress strip on the start page."""
    out: dict = {"downloads": None, "match_pending": 0, "probes": None}
    active = db.query_one("SELECT MIN(created_at) s FROM downloads WHERE status IN ('queued','running')")
    if active and active["s"]:
        # the current "batch": everything queued since the oldest download that is still open
        rows = db.query(
            "SELECT d.status, d.progress, COALESCE(m.tmdb_title, m.title) AS title FROM downloads d "
            "JOIN items i ON i.id=d.item_id JOIN media m ON m.id=i.media_id "
            "WHERE d.created_at >= ? AND d.status != 'cancelled' ORDER BY d.id", (active["s"],))
        done = sum(r["status"] == "done" for r in rows)
        failed = sum(r["status"] == "failed" for r in rows)
        running = [r for r in rows if r["status"] == "running"]
        total = len(rows) or 1
        frac = (done + failed + sum(r["progress"] or 0 for r in running)) / total
        out["downloads"] = {"done": done, "failed": failed, "total": len(rows), "pct": min(round(frac * 100), 100),
                            "current": [(r["title"], round((r["progress"] or 0) * 100)) for r in running]}
    out["match_pending"] = db.query_one(
        "SELECT COUNT(*) c FROM media WHERE available=1 AND match_status='pending'")["c"]
    p = db.query_one("SELECT COUNT(*) total, SUM(status != 'pending') checked, SUM(status='film') found FROM probes")
    if p["total"] and p["checked"] < p["total"]:
        out["probes"] = {"total": p["total"], "checked": p["checked"] or 0, "found": p["found"] or 0,
                         "pct": round((p["checked"] or 0) * 100 / p["total"])}
    return out


def probe_review(limit: int = 40) -> list:
    """Rejected titles whose best TMDB candidate is a well-known film: the ones worth a second look."""
    return db.query(
        "SELECT rowid AS id, title, channels, minutes, year, reason, cand_title, cand_year, cand_votes, cand_runtime, "
        "tmdb_id FROM probes WHERE status='no' AND COALESCE(cand_votes, 0) >= 500 "
        "ORDER BY cand_votes DESC LIMIT ?", (limit,))


def match_review(limit: int = 100) -> dict:
    """Matches the stricter rules object to: 'check' = downloaded, left alone; 'changed' = already corrected."""
    def rows(flag):
        return db.query("SELECT id, title, channels, tmdb_title, tmdb_year, match_note FROM media WHERE match_flag=? "
                        "ORDER BY matched_at DESC, id LIMIT ?", (flag, limit))
    counts = {r["match_flag"]: r["c"] for r in db.query(
        "SELECT match_flag, COUNT(*) c FROM media WHERE match_flag IS NOT NULL GROUP BY match_flag")}
    return {"check": rows("check"), "changed": rows("changed"), "n_check": counts.get("check", 0),
            "n_changed": counts.get("changed", 0)}


def overview() -> dict:
    """Everything the background jobs work on, for the status section in the settings."""
    m = db.query_one(
        "SELECT COUNT(*) total, SUM(match_status IN ('matched','manual') AND tmdb_id IS NOT NULL) matched, "
        "SUM(match_status='pending') pending, SUM(match_status='unmatched') unmatched, "
        "SUM(match_status='error') errors, SUM(imdb_id IS NOT NULL) with_imdb, "
        "SUM(match_status='matched' AND tmdb_id IS NOT NULL AND match_version < ?) recheck, "
        "SUM(imdb_rating IS NOT NULL) imdb_rated, SUM(rt_score IS NOT NULL) rt_known, "
        "SUM(imdb_id IS NOT NULL AND ratings_at IS NULL) omdb_queue FROM media WHERE available=1",
        (matcher.MATCHER_VERSION,))
    p = db.query_one("SELECT COUNT(*) total, SUM(status='pending') pending, SUM(status='film') found, "
                     "SUM(status='no') rejected FROM probes")
    d = db.query_one("SELECT SUM(status='running') running, SUM(status='queued') queued, "
                     "SUM(status='failed') failed FROM downloads")
    found = db.query("SELECT title, channels FROM probes WHERE status='film' ORDER BY checked_at DESC LIMIT 12")
    # rejection reasons, grouped ("Laufzeit 88 statt 119 Min." -> "Laufzeit")
    reasons = db.query(
        "SELECT CASE WHEN reason LIKE 'Titel weicht%' THEN 'Titel weicht ab' WHEN reason LIKE 'kaum bekannt%' "
        "THEN 'kaum bekannt (< 100 Stimmen)' WHEN reason LIKE 'Laufzeit %statt%' THEN 'Laufzeit passt nicht' "
        "WHEN reason LIKE 'Jahr%' THEN 'Jahr passt nicht' ELSE COALESCE(reason, 'noch ohne Begründung') END r, "
        "COUNT(*) n FROM probes WHERE status='no' GROUP BY r ORDER BY n DESC")
    return {"match": {k: m[k] or 0 for k in m.keys()},
            "probes": {k: p[k] or 0 for k in p.keys()}, "probes_found": found, "probe_reasons": reasons,
            "downloads": {k: d[k] or 0 for k in d.keys()}}


def library_stats() -> dict:
    """What has been downloaded so far, the space it takes and what is left on the disk(s). Cached for a minute
    (every file is stat'ed)."""
    def load():
        import os
        import shutil
        from pathlib import Path

        rows = db.query(
            "SELECT i.downloaded_path AS path, m.kind, m.tmdb_type, "
            "CASE WHEN m.tmdb_type='tv' AND m.tmdb_id IS NOT NULL THEN 'tv' || m.tmdb_id ELSE 'm' || m.id END AS grp "
            "FROM items i JOIN media m ON m.id=i.media_id WHERE i.downloaded_path IS NOT NULL")
        out = {"films": 0, "dokus": 0, "series": 0, "episodes": 0, "bytes": 0, "files": 0, "disks": []}
        series = set()
        for r in rows:
            try:
                out["bytes"] += Path(r["path"]).stat().st_size
                out["files"] += 1
            except OSError:
                continue
            if r["kind"] == "serie" or r["tmdb_type"] == "tv":
                series.add(r["grp"])
                out["episodes"] += 1
            elif r["kind"] == "doku":
                out["dokus"] += 1
            else:
                out["films"] += 1
        out["series"] = len(series)
        seen = set()
        for key in ("movies_dir", "series_dir"):
            p = settings.get(key)
            try:
                dev = os.stat(p).st_dev
                if dev in seen:
                    continue
                seen.add(dev)
                u = shutil.disk_usage(p)
                out["disks"].append({"path": p, "total": u.total, "used": u.used, "free": u.free})
            except (OSError, TypeError):
                pass
        return out
    return _cached("library_stats", 60, load)
