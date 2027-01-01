"""Import the film list: classify, merge duplicates, upsert into SQLite."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import Counter, defaultdict
from pathlib import Path

from . import db, settings
from .classify import Candidate, Classifier, norm, ov_language
from .config import config
from .filmlist import FILMLIST_URL, download_filmlist, iter_entries

log = logging.getLogger(__name__)

VARIANT_PRIO = {"": 0, "ut": 1, "ov": 2}
PRUNE_AFTER_DAYS = 60
PROBE_MIN_MINUTES = 70  # untyped entries at least this long are checked on TMDB
# Bump when classify/collect changes, so the next start re-imports even if list and filter are unchanged.
CLASSIFIER_VERSION = 4


def quality_rank(c: Candidate) -> int:
    e = c.entry
    rank = 30 if e.url_hd else 20 if e.url else 10
    if ".m3u8" in (e.url_hd or e.url):
        rank -= 5  # progressive mp4 is simpler and more reliable than HLS
    return rank


def _filter_hash() -> str:
    keys = ["min_film_minutes", "min_episode_minutes", "min_doku_minutes", "disabled_channels", "exclude_topics"]
    raw = json.dumps({"_v": CLASSIFIER_VERSION, **{k: settings.get(k) for k in keys}}, sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()


def filter_changed() -> bool:
    """Filter settings or classifier code changed since the last import (-> re-import now)."""
    return bool(db.kv_get("last_import")) and db.kv_get("filter_hash") != _filter_hash()


def collect(path: Path, clf: Classifier) -> dict[str, dict]:
    """Classify all entries and group them into media -> items -> candidates."""
    media: dict[str, dict] = {}
    weak: list[Candidate] = []
    n = 0
    for entry in iter_entries(path):
        n += 1
        c = clf.classify(entry)
        if c is None:
            continue
        if c.weak:
            weak.append(c)
            continue
        m = media.setdefault(c.media_key, {"cands": [], "items": defaultdict(list)})
        m["cands"].append(c)
        m["items"][c.item_key()].append(c)
    # Entries without any type hint: they join a film of the same title found elsewhere
    # (3sat "James Bond 007 - Goldfinger" next to ZDF "Spielfilm-Highlights"); long ones are
    # looked up on TMDB (table probes, matcher.run_probes) and imported once TMDB knows them as a film.
    confirmed = {r["key"] for r in db.query("SELECT key FROM probes WHERE status='film'")}
    added = promoted = 0
    leftovers: dict[str, list[Candidate]] = defaultdict(list)
    for c in weak:
        m = media.get(c.media_key)
        if m and any(x.kind == "film" for x in m["cands"]):
            added += 1
        elif c.media_key in confirmed:
            m = media.setdefault(c.media_key, {"cands": [], "items": defaultdict(list)})
            promoted += 1
        else:
            if c.entry.duration >= PROBE_MIN_MINUTES * 60:
                leftovers[c.media_key].append(c)
            continue
        c.weak = False
        m["cands"].append(c)
        m["items"][c.item_key()].append(c)
    _store_probes(leftovers)
    log.info("Filmliste: %d Einträge gelesen, %d Titel nach Filter (+%d Quellen ohne Typ-Hinweis, "
             "%d per TMDB bestätigte Filme, %d Titel zur TMDB-Prüfung)",
             n, len(media), added, promoted, len(leftovers))

    for m in media.values():
        cands = m["cands"]
        kinds = Counter(c.kind for c in cands)
        m["kind"] = "film" if kinds["film"] else max(kinds, key=kinds.get)
        if m["kind"] == "serie":
            _merge_unnumbered(m)
        best = min(cands, key=lambda c: (VARIANT_PRIO[c.variant], -quality_rank(c)))
        m["name"] = best.name
        years = Counter(c.year for c in cands if c.year)
        m["year"] = years.most_common(1)[0][0] if years else None
        m["orig_title"] = next((c.orig_title for c in cands if c.orig_title), None)
        m["is_doku"] = m["kind"] == "doku" or (sum(c.is_doku for c in cands) > len(cands) / 2)
        m["channels"] = ",".join(sorted({c.entry.channel for c in cands}))
        m["description"] = max((c.entry.description for c in cands if c.variant == ""), key=len, default="") \
            or max((c.entry.description for c in cands), key=len, default="")
    return media


def _store_probes(groups: dict[str, list[Candidate]]) -> None:
    now = int(time.time())
    with db.tx() as conn:
        for key, cands in groups.items():
            best = min(cands, key=lambda c: (VARIANT_PRIO[c.variant], -quality_rank(c)))
            years = Counter(c.year for c in cands if c.year)
            conn.execute(
                "INSERT INTO probes(key, title, year, minutes, channels, last_seen) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET title=excluded.title, year=excluded.year, minutes=excluded.minutes, "
                "channels=excluded.channels, last_seen=excluded.last_seen",
                (key, best.name, years.most_common(1)[0][0] if years else None, round(best.entry.duration / 60),
                 ",".join(sorted({c.entry.channel for c in cands})), now))
        conn.execute("DELETE FROM probes WHERE last_seen < ?", (now - PRUNE_AFTER_DAYS * 86400,))


def _merge_unnumbered(m: dict) -> None:
    """Merge episodes without season/episode into numbered ones with the same episode title."""
    by_title: dict[str, str] = {}
    for key, cands in m["items"].items():
        c = cands[0]
        if c.season is not None and c.episode is not None and c.ep_title:
            by_title.setdefault(norm(c.ep_title), key)
    for key in list(m["items"]):
        cands = m["items"][key]
        c = cands[0]
        if c.season is None and c.ep_title:
            target = by_title.get(norm(c.ep_title))
            if target and target != key:
                m["items"][target].extend(cands)
                del m["items"][key]


def _item_row(cands: list[Candidate]) -> dict:
    best = min(cands, key=lambda c: (VARIANT_PRIO[c.variant], -quality_rank(c)))
    e = best.entry
    season = next((c.season for c in cands if c.season is not None), None)
    episode = next((c.episode for c in cands if c.episode is not None), None)
    return {
        "title": e.title,
        "ep_title": best.ep_title,
        "season": season,
        "episode": episode,
        "air_ts": min((c.entry.ts for c in cands if c.entry.ts), default=None),
        "duration": e.duration,
        "description": max((c.entry.description for c in cands), key=len, default=""),
        "website": e.website,
    }


def store(media: dict[str, dict]) -> dict:
    # strictly increasing per run, so "not seen in this run" works even for back-to-back imports
    now = max(int(time.time()), int(db.kv_get("last_store_ts", "0")) + 1)
    db.kv_set("last_store_ts", now)
    stats = Counter()
    with db.tx() as conn:
        for mkey, m in media.items():
            items = m["items"]
            latest = max((c.entry.ts or 0 for c in m["cands"]), default=0) or None
            row = conn.execute("SELECT id, match_status, tmdb_type FROM media WHERE key=?", (mkey,)).fetchone()
            if row:
                media_id = row["id"]
                kind = m["kind"]
                if kind == "serie" and row["match_status"] == "matched" and row["tmdb_type"] == "movie":
                    if len(items) == 1:
                        kind = "film"  # single entry of a programme that turned out to be a film (matcher.match_media)
                    else:  # more episodes by now, so it is a series after all: check the match again
                        conn.execute("UPDATE media SET match_version=0 WHERE id=?", (media_id,))
                conn.execute(
                    "UPDATE media SET title=?, kind=CASE WHEN match_status='manual' THEN kind ELSE ? END, "
                    "is_doku=?, year=COALESCE(?, year), mv_description=?, channels=?, last_seen=?, available=1, "
                    "latest_ts=?, search_text=? || ' ' || COALESCE(tmdb_title,'') || ' ' || COALESCE(original_title,'') "
                    "WHERE id=?",
                    (m["name"], kind, int(m["is_doku"]), m["year"], m["description"], m["channels"], now,
                     latest, norm(m["name"]), media_id))
                stats["media_updated"] += 1
            else:
                cur = conn.execute(
                    "INSERT INTO media(key, kind, is_doku, title, search_text, year, original_title, mv_description, "
                    "channels, first_seen, last_seen, latest_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (mkey, m["kind"], int(m["is_doku"]), m["name"], norm(m["name"]), m["year"], m["orig_title"],
                     m["description"], m["channels"], now, now, latest))
                media_id = cur.lastrowid
                stats["media_new"] += 1

            for ikey, cands in items.items():
                r = _item_row(cands)
                row = conn.execute("SELECT id, media_id FROM items WHERE key=?", (ikey,)).fetchone()
                if row:
                    item_id = row["id"]
                    conn.execute(
                        "UPDATE items SET media_id=?, title=?, ep_title=?, season=?, episode=?, "
                        "air_ts=COALESCE(air_ts, ?), duration=?, description=?, website=?, last_seen=?, available=1 "
                        "WHERE id=?",
                        (media_id, r["title"], r["ep_title"], r["season"], r["episode"], r["air_ts"], r["duration"],
                         r["description"], r["website"], now, item_id))
                else:
                    cur = conn.execute(
                        "INSERT INTO items(media_id, key, title, ep_title, season, episode, air_ts, duration, "
                        "description, website, first_seen, last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (media_id, ikey, r["title"], r["ep_title"], r["season"], r["episode"], r["air_ts"],
                         r["duration"], r["description"], r["website"], now, now))
                    item_id = cur.lastrowid
                    stats["items_new"] += 1
                conn.execute("DELETE FROM sources WHERE item_id=?", (item_id,))
                seen_urls = set()
                for c in cands:
                    e = c.entry
                    if e.url in seen_urls:
                        continue
                    seen_urls.add(e.url)
                    conn.execute(
                        "INSERT INTO sources(item_id, channel, url, url_low, url_hd, url_sub, website, geo, size_mb, "
                        "duration, ts, variant, quality_rank, lang) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (item_id, e.channel, e.url, e.url_low, e.url_hd, e.url_sub, e.website, e.geo, e.size_mb,
                         e.duration, e.ts, c.variant, quality_rank(c),
                         ov_language(e.title) if c.variant == "ov" else ""))
                stats["items"] += 1

        # whatever was not seen in this run is no longer available
        conn.execute("UPDATE items SET available=0 WHERE last_seen < ?", (now,))
        conn.execute("UPDATE media SET available=0 WHERE last_seen < ?", (now,))
        # prune long-gone entries that were never downloaded (deleted ones stay known, so a rerun is not auto-downloaded)
        cutoff = now - PRUNE_AFTER_DAYS * 86400
        conn.execute("DELETE FROM items WHERE available=0 AND last_seen < ? AND downloaded_path IS NULL "
                     "AND deleted_at IS NULL AND id NOT IN (SELECT item_id FROM downloads)", (cutoff,))
        conn.execute("DELETE FROM media WHERE id NOT IN (SELECT DISTINCT media_id FROM items)")
    refresh_expiry_aggregate()
    return dict(stats)


def refresh_expiry_aggregate() -> None:
    # (a correlated subquery made the planner pick the wrong index: 90 s instead of 50 ms)
    with db.tx() as conn:
        conn.execute("UPDATE media SET expires_at=NULL WHERE expires_at IS NOT NULL")
        conn.execute("""UPDATE media SET expires_at = agg.e
                        FROM (SELECT media_id, MIN(expires_at) AS e FROM items
                              WHERE available=1 AND expires_at IS NOT NULL AND downloaded_path IS NULL
                              GROUP BY media_id) AS agg
                        WHERE agg.media_id = media.id""")


def run_import(force: bool = False, local: bool = False) -> dict:
    """local: use the film list already on disk (no download, does not count as the scheduled update)."""
    t0 = time.time()
    url = settings.get("filmlist_url") or FILMLIST_URL
    local_file = config.data_dir / "Filmliste-akt.xz"
    if local and local_file.exists():
        path, changed, force = local_file, False, True
    else:
        local = False
        path, changed = download_filmlist(url, force=force)
    fh = _filter_hash()
    if not changed and not force and db.kv_get("filter_hash") == fh and db.kv_get("last_import"):
        log.info("Import übersprungen: Filmliste und Filter unverändert")
        return {"skipped": True}
    media = collect(path, Classifier.from_settings())
    stats = store(media)
    db.analyze()  # keep query planner statistics in line with the new data
    db.kv_set("filter_hash", fh)
    if not local:
        db.kv_set("last_import", int(time.time()))
    stats["seconds"] = round(time.time() - t0, 1)
    db.kv_set("last_import_stats", json.dumps(stats))
    log.info("Import fertig: %s", stats)
    return stats
