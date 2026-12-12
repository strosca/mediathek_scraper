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


def candidates(cfg: dict | None = None, limit: int = 50) -> list:
    """Media matching the rule that still have episodes/films never queued or downloaded."""
    cfg = cfg or settings.get("auto_download")
    where, params = rule_sql(cfg)
    kinds = [k for k in cfg.get("kinds") or [] if k in ("film", "doku", "serie")]
    if not where or not kinds:
        return []
    sql = (f"SELECT m.* FROM media m WHERE m.available=1 AND m.kind IN ({','.join('?' * len(kinds))}) AND {where} "
           "AND EXISTS (SELECT 1 FROM items i WHERE i.media_id=m.id AND i.available=1 AND i.downloaded_path IS NULL "
           "            AND NOT EXISTS (SELECT 1 FROM downloads d WHERE d.item_id=i.id)) "
           "ORDER BY m.score DESC LIMIT ?")
    return db.query(sql, [*kinds, *params, limit])


def parse_time(value: str | None) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(value or "06:00").split(":")[:2])
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return 6, 0


def due(now: datetime, cfg: dict, last_run_date: str | None) -> bool:
    """Daily run: enabled, today's run time reached and not yet run today (catches up after downtime)."""
    if not cfg.get("enabled"):
        return False
    h, m = parse_time(cfg.get("time"))
    return (now.hour, now.minute) >= (h, m) and last_run_date != now.date().isoformat()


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
        for it in db.query("SELECT id FROM items i WHERE media_id=? AND available=1 AND downloaded_path IS NULL "
                           "AND NOT EXISTS (SELECT 1 FROM downloads d WHERE d.item_id=i.id) "
                           "ORDER BY season, episode, air_ts", (m["id"],)):
            if enqueue(it["id"], origin="auto"):
                queued += 1
        log.info("Auto-Download: %s (IMDb %s, RT %s)", m["tmdb_title"] or m["title"], m["imdb_rating"], m["rt_score"])
    return queued
