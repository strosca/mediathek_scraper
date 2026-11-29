"""Find out until when an item is available ("Verfügbar bis"). Not part of the film list, so it is
scraped from the broadcaster's API/website, slowly and only once per item."""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone

import httpx

from . import db
from .importer import refresh_expiry_aggregate

log = logging.getLogger(__name__)

RECHECK_UNKNOWN_DAYS = 14
_client = httpx.Client(timeout=15, follow_redirects=True,
                       headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) mediathek-plex/1.0"})

LD_JSON_RE = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)
BIS_RE = re.compile(r"(?:verfügbar|online)\s*bis[:\s]*(?:<[^>]+>\s*)*(?:bis\s*)?(\d{1,2})\.(\d{1,2})\.(\d{4})", re.I)
BIS_SIMPLE_RE = re.compile(r">\s*bis\s+(\d{1,2})\.(\d{1,2})\.(\d{4})\s*<")


def _iso(s: str | None) -> int | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _dmy(d: str, m: str, y: str) -> int | None:
    try:
        return int(datetime(int(y), int(m), int(d), 23, 59).timestamp())
    except ValueError:
        return None


def from_ard(url: str) -> int | None:
    m = re.search(r"ardmediathek\.de/video/(?:[^/]+/)*([A-Za-z0-9_-]{20,})", url)
    if not m:
        return None
    r = _client.get(f"https://api.ardmediathek.de/page-gateway/pages/ard/item/{m.group(1)}?embedded=false")
    if r.status_code != 200:
        return None
    try:
        data = r.json()
        for w in data.get("widgets") or []:
            if w.get("availableTo"):
                return _iso(w["availableTo"])
    except ValueError:
        pass
    hit = re.search(r'"availableTo":"([^"]+)"', r.text)
    return _iso(hit.group(1)) if hit else None


def from_arte(url: str) -> int | None:
    m = re.search(r"/(\d{6}-\d{3}-[A-Z])", url)
    if not m:
        return None
    r = _client.get(f"https://api.arte.tv/api/player/v2/config/de/{m.group(1)}")
    if r.status_code != 200:
        return None
    rights = ((r.json().get("data") or {}).get("attributes") or {}).get("rights") or {}
    return _iso(rights.get("end"))


def from_html(url: str) -> int | None:
    r = _client.get(url)
    if r.status_code != 200:
        return None
    html = r.text
    for block in LD_JSON_RE.findall(html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for obj in data if isinstance(data, list) else [data]:
            if isinstance(obj, dict):
                exp = obj.get("expires")
                if not exp and isinstance(obj.get("video"), dict):
                    exp = obj["video"].get("expires")
                if exp and _iso(exp):
                    return _iso(exp)
    m = BIS_RE.search(html) or BIS_SIMPLE_RE.search(html)
    if m:
        return _dmy(*m.groups())
    return None


def lookup(website: str) -> int | None:
    if not website:
        return None
    if "ardmediathek.de/video/" in website:
        return from_ard(website)
    if "arte.tv" in website:
        return from_arte(website)
    if website.startswith("http"):
        return from_html(website)
    return None


def run_batch(limit: int = 60, deadline: float = 90, delay: float = 0.7) -> int:
    now = int(time.time())
    rows = db.query(
        "SELECT i.id, i.website, m.title FROM items i JOIN media m ON m.id=i.media_id "
        "WHERE i.available=1 AND i.website IS NOT NULL AND i.website != '' AND i.downloaded_path IS NULL "
        "AND (i.expiry_checked_at IS NULL OR (i.expires_at IS NULL AND i.expiry_checked_at < ?)) "
        "ORDER BY i.expiry_checked_at IS NOT NULL, m.score IS NULL, m.score DESC, "
        "CASE m.kind WHEN 'film' THEN 0 WHEN 'doku' THEN 1 ELSE 2 END, i.first_seen DESC LIMIT ?",
        (now - RECHECK_UNKNOWN_DAYS * 86400, limit))
    t0 = time.time()
    done = 0
    for r in rows:
        if time.time() - t0 > deadline:
            break
        try:
            exp = lookup(r["website"])
        except (httpx.HTTPError, ValueError) as e:
            log.debug("Ablaufdatum %s: %s", r["website"], e)
            exp = None
        db.execute("UPDATE items SET expires_at=COALESCE(?, expires_at), expiry_checked_at=? WHERE id=?",
                   (exp, int(time.time()), r["id"]))
        done += 1
        time.sleep(delay)
    if done:
        refresh_expiry_aggregate()
        log.info("Ablaufdaten geprüft: %d", done)
    return done
