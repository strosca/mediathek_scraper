"""Automatic downloads for titles above a rating threshold (disabled by default)."""
from __future__ import annotations

import logging
from datetime import datetime

from . import db, settings
from .downloader import enqueue

log = logging.getLogger(__name__)


def rule_sql(cfg: dict) -> tuple[str, list]:
    conds, params = [], []
    min_imdb = float(cfg.get("min_imdb") or 0)
    min_rt = float(cfg.get("min_rt") or 0)
    if min_imdb > 0:
        conds.append("(m.imdb_rating >= ? AND COALESCE(m.imdb_votes,0) >= ?)")
        params += [min_imdb, int(cfg.get("min_votes") or 0)]
    if min_rt > 0:
        conds.append("m.rt_score >= ?")
        params.append(min_rt)
    if not conds:
        return "", []
    joiner = " AND " if cfg.get("mode") == "all" else " OR "
    sql = "(" + joiner.join(conds) + ")"
    min_year = int(cfg.get("min_year") or 0)
    if min_year > 0:
        # hard limit, independent of "any"/"all": highly rated classics are not wanted by everyone
        sql += " AND COALESCE(m.tmdb_year, m.year, 0) >= ?"
        params.append(min_year)
    return sql, params


# an item that was never queued and is not on disk yet
# (items that failed repeatedly are left out for good, see downloader._failed; so is what the user deleted)
PENDING_ITEM = ("i.available=1 AND i.downloaded_path IS NULL AND i.autodl_skip=0 "
                "AND i.deleted_at IS NULL AND NOT EXISTS (SELECT 1 FROM media x WHERE x.id=i.media_id AND x.deleted_at > 0) "
                "AND NOT EXISTS (SELECT 1 FROM downloads d WHERE d.item_id=i.id)")
PENDING_MEDIA = f"EXISTS (SELECT 1 FROM items i WHERE i.media_id=m.id AND {PENDING_ITEM})"


def _base(cfg: dict) -> tuple[str, list] | None:
    """FROM/WHERE clause for all available media matching the rule (None if the rule matches nothing)."""
    where, params = rule_sql(cfg)
    kinds = [k for k in cfg.get("kinds") or [] if k in ("film", "doku", "serie")]
    if not where or not kinds:
        return None
    return (f"FROM media m WHERE m.available=1 AND m.kind IN ({','.join('?' * len(kinds))}) AND {where}",
            [*kinds, *params])


def candidates(cfg: dict | None = None, limit: int = 50) -> list:
    """Media matching the rule that still have episodes/films never queued or downloaded."""
    cfg = cfg or settings.get("auto_download")
    base = _base(cfg)
    if not base:
        return []
    return db.query(f"SELECT m.* {base[0]} AND {PENDING_MEDIA} ORDER BY m.score DESC LIMIT ?", [*base[1], limit])


def preview(cfg: dict, examples: int = 5) -> dict:
    """What a rule would pull in: matching titles, how many are new, split by kind, and the top examples."""
    out = {"total": 0, "new": 0, "by_kind": {}, "episodes": 0, "examples": [], "days": 0,
           "per_run": max(1, int(cfg.get("max_per_run") or 1)), "valid": False}
    base = _base(cfg)
    if not base:
        return out
    sql, params = base
    out["valid"] = True
    out["total"] = db.query_one(f"SELECT COUNT(*) c {sql}", params)["c"]
    rows = db.query(f"SELECT m.kind, COUNT(*) c {sql} AND {PENDING_MEDIA} GROUP BY m.kind", params)
    out["by_kind"] = {r["kind"]: r["c"] for r in rows}
    out["new"] = sum(out["by_kind"].values())
    if out["by_kind"].get("serie"):
        out["episodes"] = db.query_one(
            f"SELECT COUNT(*) c FROM items i WHERE {PENDING_ITEM} AND i.media_id IN "
            f"(SELECT m.id {sql} AND m.kind='serie')", params)["c"]
    out["examples"] = db.query(
        f"SELECT m.title, m.tmdb_title, m.year, m.tmdb_year, m.kind, m.imdb_rating, m.imdb_votes, m.rt_score "
        f"{sql} AND {PENDING_MEDIA} ORDER BY m.score DESC LIMIT ?", [*params, examples])
    out["days"] = -(-out["new"] // out["per_run"])
    return out


def skipped() -> int:
    """Items left out of the auto download because they failed repeatedly."""
    return db.query_one("SELECT COUNT(*) c FROM items WHERE autodl_skip=1 AND downloaded_path IS NULL")["c"]


def reset_skipped() -> int:
    return db.execute("UPDATE items SET autodl_skip=0 WHERE autodl_skip=1").rowcount


def parse_time(value: str | None) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(value or "06:00").split(":")[:2])
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return 6, 0


def time_reached(now: datetime, cfg: dict, last_run_date: str | None) -> bool:
    """Today's run time reached and not yet run today (catches up after downtime). Ignores "enabled":
    the daily maintenance uses the same time, so the library disk wakes up only once a day."""
    h, m = parse_time(cfg.get("time"))
    return (now.hour, now.minute) >= (h, m) and last_run_date != now.date().isoformat()


def due(now: datetime, cfg: dict, last_run_date: str | None) -> bool:
    """Daily run: enabled, today's run time reached and not yet run today (catches up after downtime)."""
    return bool(cfg.get("enabled")) and time_reached(now, cfg, last_run_date)


def run_daily() -> str:
    """Scheduled entry point: run once and remember the date."""
    db.kv_set("autodl_last_run", datetime.now().date().isoformat())
    n = run()
    return f"{n} {'Download' if n == 1 else 'Downloads'} eingereiht"


def run() -> int:
    cfg = settings.get("auto_download")
    if not cfg.get("enabled"):
        return 0
    queued = 0
    for m in candidates(cfg, limit=int(cfg.get("max_per_run") or 5)):
        for it in db.query(f"SELECT id FROM items i WHERE media_id=? AND {PENDING_ITEM} "
                           "ORDER BY season, episode, air_ts", (m["id"],)):
            if enqueue(it["id"], origin="auto"):
                queued += 1
        log.info("Auto-Download: %s (IMDb %s, RT %s)", m["tmdb_title"] or m["title"], m["imdb_rating"], m["rt_score"])
    return queued
