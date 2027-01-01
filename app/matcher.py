"""Match MediathekView titles against TMDB, take IMDb ratings from the IMDb dataset (app.imdb),
fetch Rotten Tomatoes via OMDb, compute scores."""
from __future__ import annotations

import logging
import re
import time
from difflib import SequenceMatcher

from . import apis, db, imdb, settings
from .apis import ApiError, QuotaExceeded
from .classify import ORIG_TITLE_RE, norm
from .plausible import SAME, Wanted, cand_year, objection, runtime_gap, same_title, split_title, telling, title_match

log = logging.getLogger(__name__)

ACCEPT = {"film": 0.80, "doku": 0.88, "serie": 0.86}
ACCEPT_DOKU_MOVIE = 0.84  # a part of the title and the running time agree, the year is unknown
# 3sat: "Safari - Dokumentarfilm von Ulrich Seidl, Österreich 2016", WDR: "Zero | Thriller"
CREDIT_RE = re.compile(r"\s[-–]\s(?:Dokumentarfilm|Film|Spielfilm|Dokumentation|Doku)\s+von\s.*$|"
                       # "Zweibettzimmer - Komödie frei nach dem Roman ...", "Das kleine Gespenst - Nach dem gleichnamigen Kinderbuch"
                       r"\s[-–]\s(?:\w+\s)?(?:frei\s)?nach\s.*(?:roman|buch|märchen|vorlage|figuren|motiv|idee).*$|"
                       r"\s\|\s(?:\w*film|\w*komödie|\w*drama|\w*thriller|\w*krimi|doku\w*)\b.*$", re.I)
RETRY_UNMATCHED_DAYS = 30
# Bump when the rules above or in app.plausible change: automatic matches made with older rules are checked again.
MATCHER_VERSION = 1


# ------------------------------------------------------------------------------- candidates
def title_variants(title: str, orig: str | None) -> list[str]:
    """Search terms: the title, its parts ("Seraphim Falls - Gnadenlose Jagd", "Tatort: X") and the original title."""
    seen, res = set(), []
    for t in [title, *(split_title(title) or ()), orig]:
        if t and norm(t) not in seen and len(norm(t)) >= 2 and (t == title or telling(norm(t).split())):
            seen.add(norm(t))
            res.append(t)
    return res


def score_candidate(cand: dict, kind: str, w: Wanted) -> float:
    sim, how, common = title_match(w, cand, kind == "tv")
    year, cyear = w.year, cand_year(cand)
    if kind == "tv":
        year_score = 0.6 if not year or not cyear else (1.0 if cyear <= year else 0.3)
    elif year and cyear:
        diff = abs(year - cyear)
        year_score = 1.0 if diff == 0 else 0.75 if diff == 1 else 0.3 if diff == 2 else -0.5
    else:
        year_score = 0.55
    pop = min(float(cand.get("popularity") or 0), 30) / 30
    votes = min(int(cand.get("vote_count") or 0), 200) / 200
    s = sim * 0.72 + year_score * 0.2 + pop * 0.04 + votes * 0.04
    if kind == "tv" and how == "full" and common >= 2:
        s += 0.04  # "Die Toten vom Bodensee": hardly known to TMDB, but nothing else has that name
    if w.minutes and cand.get("_runtime"):
        gap = runtime_gap(cand["_runtime"], w.minutes)
        s += 0.05 if gap <= 8 else -0.05 if gap > 25 else 0
    return s


def best_match(kind: str, w: Wanted, check: bool = True) -> tuple[dict | None, float]:
    """kind: movie | tv. Searches all title variants, with and without year.
    check: only plausible candidates (app.plausible); False = the closest one, whatever it is."""
    tv = kind == "tv"
    names = title_variants(w.title, w.original)
    seen: dict[int, dict] = {}
    for q in names[:2] if tv else names[:4]:
        found = False
        for year in ([w.year, None] if w.year and not tv else [None]):
            results = apis.tmdb_search(kind, q, year)
            for r in results[:8]:
                seen.setdefault(r["id"], r)
            found = any(same_title(c, q) >= SAME for r in results[:3]
                        for c in (r.get("title") or r.get("name"), r.get("original_title") or r.get("original_name")) if c)
            if found:
                break
        if found and (not check or any(objection(w, c, tv, final=False) is None for c in seen.values())):
            break  # exact hit, no need for more variants
    cands = [c for c in seen.values() if not check or objection(w, c, tv, final=False) is None]
    ranked = sorted(cands, key=lambda c: score_candidate(c, kind, w), reverse=True)[:5 if check else 3]
    if not tv and w.minutes:
        for c in ranked:
            c["_runtime"] = apis.tmdb_details("movie", c["id"]).get("runtime")
    if check:
        ranked = [c for c in ranked if objection(w, c, tv) is None]
    if not ranked:
        return None, 0.0
    # the same title beats a more popular film that only contains it ("Alle Zeit der Welt" / "Spy Kids - Alle Zeit …")
    best = max(ranked, key=lambda c: score_candidate(c, kind, w) + 0.06 * (title_match(w, c, tv)[1] == "full"))
    return best, score_candidate(best, kind, w)


# ------------------------------------------------------------------------------- apply
def _forget_ratings(media_id: int) -> None:
    db.execute("UPDATE media SET imdb_rating=NULL, imdb_votes=NULL, rt_score=NULL, metascore=NULL, score=NULL "
               "WHERE id=?", (media_id,))
    db.execute("UPDATE items SET tmdb_season=NULL, tmdb_episode=NULL WHERE media_id=?", (media_id,))


def apply_tmdb(media_id: int, tmdb_type: str, tmdb_id: int, status: str, score: float | None) -> None:
    d = apis.tmdb_details(tmdb_type, tmdb_id)
    if d.get("_not_found"):
        raise ApiError("TMDB-Eintrag nicht gefunden")
    imdb_id = d.get("imdb_id") or (d.get("external_ids") or {}).get("imdb_id")
    title = d.get("title") or d.get("name")
    orig = d.get("original_title") or d.get("original_name")
    date = d.get("release_date") or d.get("first_air_date") or ""
    runtime = d.get("runtime") or (d.get("episode_run_time") or [None])[0]
    genres = "|" + "|".join(g["name"] for g in d.get("genres", [])) + "|" if d.get("genres") else ""
    row = db.query_one("SELECT title, tmdb_type, tmdb_id FROM media WHERE id=?", (media_id,))
    if (row["tmdb_type"], row["tmdb_id"]) != (tmdb_type, tmdb_id):
        _forget_ratings(media_id)  # they belong to the previous match
    search = " ".join(filter(None, [norm(row["title"]), norm(title or ""), norm(orig or "")]))
    db.execute(
        "UPDATE media SET match_status=?, match_score=?, matched_at=?, tmdb_id=?, tmdb_type=?, imdb_id=?, "
        "tmdb_title=?, original_title=?, overview=?, genres=?, tmdb_year=?, runtime=?, poster_path=?, "
        "backdrop_path=?, tmdb_rating=?, search_text=?, original_language=?, ratings_at=NULL, "
        "match_version=?, match_flag=NULL, match_note=NULL WHERE id=?",
        (status, score, int(time.time()), tmdb_id, tmdb_type, imdb_id, title, orig, d.get("overview") or None,
         genres, int(date[:4]) if date[:4].isdigit() else None, runtime, d.get("poster_path"),
         d.get("backdrop_path"), d.get("vote_average"), search, d.get("original_language") or None,
         MATCHER_VERSION, media_id))
    if tmdb_type == "tv":
        map_episodes(media_id, tmdb_id, d)
    if imdb.apply_one(media_id, imdb_id):
        update_scores(media_id)


def map_episodes(media_id: int, tv_id: int, details: dict | None = None) -> int:
    """Find TMDB season/episode numbers for our episodes by episode title."""
    details = details or apis.tmdb_details("tv", tv_id)
    items = db.query("SELECT id, ep_title, season, episode FROM items WHERE media_id=?", (media_id,))
    wanted = [i for i in items if i["ep_title"]]
    if not wanted:
        return 0
    index: dict[str, tuple[int, int]] = {}
    by_num: set[tuple[int, int]] = set()
    for s in details.get("seasons") or []:
        sn = s.get("season_number")
        if sn is None or not s.get("episode_count"):
            continue
        try:
            season = apis.tmdb_season(tv_id, sn)
        except ApiError:
            continue
        for ep in season.get("episodes") or []:
            by_num.add((sn, ep.get("episode_number")))
            if ep.get("name"):
                index.setdefault(norm(ep["name"]), (sn, ep["episode_number"]))
    mapped = 0
    with db.tx() as conn:
        for it in wanted:
            key = norm(re.sub(r"\(\d+\)$", "", it["ep_title"]))
            hit = index.get(key)
            if not hit and len(key) >= 6:
                best = max(index, key=lambda k: SequenceMatcher(None, key, k).ratio(), default=None)
                if best and SequenceMatcher(None, key, best).ratio() >= 0.9:
                    hit = index[best]
            if hit:
                conn.execute("UPDATE items SET tmdb_season=?, tmdb_episode=? WHERE id=?", (hit[0], hit[1], it["id"]))
                mapped += 1
    log.info("TMDB-Folgen zugeordnet: %d/%d (media %d)", mapped, len(wanted), media_id)
    return mapped


def _list_kind(m) -> str:
    """Kind according to the film list (a single entry matched to a film is stored as 'film')."""
    return "serie" if m["key"].startswith("s:") else m["kind"]


def _wanted(m) -> list[tuple[str, Wanted]]:
    """What to look for, in this order: (movie | tv, known facts)."""
    kind = _list_kind(m)
    items = db.query("SELECT duration, title, ep_title FROM items WHERE media_id=? ORDER BY available DESC",
                     (m["id"],))
    item = items[0] if items else None
    minutes = round(item["duration"] / 60) if item and item["duration"] else None
    # the latest broadcast: the film list also files older programmes with the same title under one entry
    aired = m["latest_ts"]
    # not media.original_title: after a match it holds TMDB's title and would confirm a wrong match forever
    orig = ORIG_TITLE_RE.search(m["mv_description"] or "")
    orig = orig.group(1).strip() if orig else (m["original_title"] if not m["tmdb_id"] else None)
    title, year = m["title"], m["year"]
    credit = CREDIT_RE.search(title)
    if credit:
        title = title[:credit.start()]
        made = re.search(r"\b((?:19|20)\d{2})\s*$", credit.group(0))
        year = year or (int(made.group(1)) if made else None)
    facts = {"year": year, "aired": aired, "doku": kind == "doku" or bool(m["is_doku"])}
    movie = Wanted(title, orig, minutes=minutes, **facts)
    show = Wanted(title, orig, episodes=kind == "serie", **facts)
    if kind == "film":
        return [("movie", movie)]
    if kind == "doku":
        return [("movie", movie), ("tv", show)]
    out = [("tv", show)]
    if len(items) == 1:
        # single entry of a "named topic" - maybe actually a film ("Servus Eddie" / "Spätes Glück")
        ep = item["ep_title"] or item["title"]
        for title in dict.fromkeys((ep, f"{m['title']} - {ep}", m["title"])):
            out.append(("movie", Wanted(title, orig, minutes=minutes, strict=True, **facts)))
    return out


def find_match(m) -> tuple[str | None, dict | None, float]:
    """Best plausible TMDB entry for a title: (type, candidate, score)."""
    best, best_score, best_type = None, 0.0, None
    for tmdb_type, w in _wanted(m):
        cand, score = best_match(tmdb_type, w)
        if cand and score > best_score:
            best, best_score, best_type = cand, score, tmdb_type
        if best_score >= 0.95:
            break
    return best_type, best, best_score


def _accepted(m, tmdb_type: str | None, score: float) -> bool:
    kind = _list_kind(m)
    return score >= (ACCEPT_DOKU_MOVIE if kind == "doku" and tmdb_type == "movie" else ACCEPT[kind])


def match_media(m) -> str:
    kind = _list_kind(m)
    best_type, best, best_score = find_match(m)
    if best and _accepted(m, best_type, best_score):
        apply_tmdb(m["id"], best_type, best["id"], "matched", round(best_score, 3))
        if kind == "serie":
            db.execute("UPDATE media SET kind=? WHERE id=?", ("film" if best_type == "movie" else "serie", m["id"]))
        return "matched"
    if m["tmdb_id"]:  # a previous match that no longer holds
        _reset(m["id"], "unmatched")
        if kind == "serie":
            db.execute("UPDATE media SET kind='serie' WHERE id=?", (m["id"],))
    db.execute("UPDATE media SET match_status='unmatched', match_score=?, matched_at=?, match_attempts=match_attempts+1 "
               "WHERE id=?", (round(best_score, 3) if best else None, int(time.time()), m["id"]))
    return "unmatched"


def _why_wrong(m) -> str:
    """Objection against the current match of a title, for the review list."""
    d = apis.tmdb_details(m["tmdb_type"], m["tmdb_id"])
    reasons = [objection(w, d, t == "tv") for t, w in _wanted(m) if t == m["tmdb_type"]]
    if not reasons or None in reasons:
        return "ein anderer Treffer passt besser" if reasons else "Art passt nicht (Film/Serie)"
    return next((r for r in reasons if r != "Titel weicht ab"), reasons[0])


def recheck_media(m) -> str:
    """Check an automatic match made with older rules again: same | changed | flagged.
    Downloaded titles are only flagged, because a new match would rename files in the library."""
    best_type, best, score = find_match(m)
    found = best is not None and _accepted(m, best_type, score)
    if found and (best_type, best["id"]) == (m["tmdb_type"], m["tmdb_id"]):
        db.execute("UPDATE media SET match_version=?, match_score=? WHERE id=?",
                   (MATCHER_VERSION, round(score, 3), m["id"]))
        return "same"
    why = _why_wrong(m)
    if db.query_one("SELECT 1 FROM items i WHERE i.media_id=? AND (i.downloaded_path IS NOT NULL OR EXISTS "
                    "(SELECT 1 FROM downloads d WHERE d.item_id=i.id AND d.status IN ('queued','running')))",
                    (m["id"],)):
        flag, note = "check", why
    else:
        old = f"{m['tmdb_title']} ({m['tmdb_year'] or '–'})"
        match_media(m)
        flag, note = "changed", f"vorher {old}: {why}"
    log.info("Zuordnung geprüft: '%s' %s – %s", m["title"], flag, note)
    db.execute("UPDATE media SET match_version=?, match_flag=?, match_note=? WHERE id=?",
               (MATCHER_VERSION, flag, note, m["id"]))
    return "flagged" if flag == "check" else "changed"


def run_rechecks(limit: int, deadline: float) -> dict:
    stats = {"rechecked": 0, "corrected": 0, "flagged": 0}
    t0 = time.time()
    for m in db.query("SELECT * FROM media WHERE match_status='matched' AND tmdb_id IS NOT NULL AND match_version < ? "
                      "AND available=1 ORDER BY score IS NULL, score DESC LIMIT ?", (MATCHER_VERSION, limit)):
        if time.time() - t0 > deadline:
            break
        try:
            res = recheck_media(m)
        except ApiError as e:  # keep the match and try again in the next round
            log.warning("Prüfung '%s' fehlgeschlagen: %s", m["title"], e)
            break
        except Exception:
            log.exception("Prüfung '%s' fehlgeschlagen", m["title"])
            db.execute("UPDATE media SET match_version=? WHERE id=?", (MATCHER_VERSION, m["id"]))
            continue
        stats["rechecked"] += 1
        stats["corrected"] += res == "changed"
        stats["flagged"] += res == "flagged"
    return stats


def confirm_match(media_id: int) -> None:
    """The user says the flagged match is right."""
    db.execute("UPDATE media SET match_status='manual', match_flag=NULL, match_note=NULL WHERE id=?", (media_id,))


def fetch_ratings(media_id: int, imdb_id: str, max_age: int | None = None) -> None:
    data = apis.omdb_by_imdb(imdb_id, max_age=max_age)
    r = apis.parse_omdb(data) if data.get("Response") != "False" else {}
    # the IMDb dataset is newer and complete; OMDb's IMDb values only fill gaps
    db.execute("UPDATE media SET imdb_rating=COALESCE(imdb_rating, ?), imdb_votes=COALESCE(imdb_votes, ?), "
               "rt_score=?, metascore=?, ratings_at=? WHERE id=?",
               (r.get("imdb_rating"), r.get("imdb_votes"), r.get("rt_score"), r.get("metascore"), int(time.time()),
                media_id))
    imdb.apply_one(media_id, imdb_id)
    update_scores(media_id)


# ------------------------------------------------------------------------------- scores
def score_sql() -> tuple[str, dict]:
    wi = max(float(settings.get("weight_imdb")), 0)
    wr = max(float(settings.get("weight_rt")), 0)
    if wi + wr == 0:
        wi = wr = 1
    expr = ("CASE WHEN imdb_rating IS NULL AND rt_score IS NULL THEN NULL "
            "WHEN rt_score IS NULL THEN imdb_rating*10 "
            "WHEN imdb_rating IS NULL THEN rt_score "
            "ELSE (imdb_rating*10*:wi + rt_score*:wr)/(:wi+:wr) END")
    if wi == 0:
        expr = "CASE WHEN rt_score IS NULL THEN imdb_rating*10 ELSE rt_score END"
    if wr == 0:
        expr = "CASE WHEN imdb_rating IS NULL THEN rt_score ELSE imdb_rating*10 END"
    return expr, {"wi": wi, "wr": wr}


def update_scores(media_id: int | None = None) -> None:
    expr, params = score_sql()
    if media_id is None:
        db.execute(f"UPDATE media SET score = {expr}", params)
    else:
        db.execute(f"UPDATE media SET score = {expr} WHERE id=:id", {**params, "id": media_id})


# ------------------------------------------------------------------------------- probes
PROBE_MIN_VOTES = 100       # TMDB votes: known films only, not every TV film that happens to be listed
PROBE_MAX_RUNTIME_DIFF = 15  # minutes; TV runs ~4 % faster than cinema (PAL speed-up)
PROBE_RECHECK_DAYS = 90


def probe_check(probe, cand: dict | None) -> tuple[bool, str]:
    """Strict check for untyped titles: same title, known film, matching runtime and year.
    Returns (accepted, reason) – the reason is shown in the settings so rejections can be reviewed."""
    if not cand:
        return False, "kein Film mit diesem Titel bei TMDB"
    if not title_match(Wanted(probe["title"]), cand)[0]:
        return False, "Titel weicht ab"
    votes = int(cand.get("vote_count") or 0)
    if votes < PROBE_MIN_VOTES:
        return False, f"kaum bekannt ({votes} Stimmen)"
    runtime = cand.get("_runtime")
    if not runtime or not probe["minutes"]:
        return False, "Laufzeit unbekannt"
    if abs(runtime - probe["minutes"]) > PROBE_MAX_RUNTIME_DIFF:
        return False, f"Laufzeit {probe['minutes']} statt {runtime} Min."
    date = cand.get("release_date") or ""
    if probe["year"] and date[:4].isdigit() and abs(int(date[:4]) - probe["year"]) > 1:
        return False, f"Jahr {probe['year']} statt {date[:4]}"
    return True, ""


def probe_accepts(probe, cand: dict | None) -> bool:
    return probe_check(probe, cand)[0]


def run_probes(limit: int = 60, deadline: float = 120) -> dict:
    """Look up untyped long titles on TMDB. Confirmed films are imported by the next import run."""
    stats = {"probes_checked": 0, "probes_found": 0}
    t0 = time.time()
    recheck = int(time.time()) - PROBE_RECHECK_DAYS * 86400
    # rejections from before reasons were stored are checked again (answers come from the TMDB cache)
    rows = db.query("SELECT * FROM probes WHERE status='pending' OR (status='no' AND (checked_at < ? OR reason IS NULL)) "
                    "ORDER BY status='no', last_seen DESC LIMIT ?", (recheck, limit))
    for p in rows:
        if time.time() - t0 > deadline:
            break
        cand, score = best_match("movie", Wanted(p["title"], year=p["year"], minutes=p["minutes"]), check=False)
        ok, reason = probe_check(p, cand)
        date = (cand or {}).get("release_date") or ""
        db.execute("UPDATE probes SET status=?, tmdb_id=?, score=?, checked_at=?, reason=?, cand_title=?, "
                   "cand_year=?, cand_votes=?, cand_runtime=? WHERE key=?",
                   ("film" if ok else "no", cand["id"] if cand else None, round(score, 3), int(time.time()),
                    reason or None, (cand or {}).get("title"), int(date[:4]) if date[:4].isdigit() else None,
                    (cand or {}).get("vote_count"), (cand or {}).get("_runtime"), p["key"]))
        stats["probes_checked"] += 1
        if ok:
            stats["probes_found"] += 1
            db.kv_set("probes_new", int(db.kv_get("probes_new", "0")) + 1)
            log.info("Film ohne Typ-Hinweis per TMDB erkannt: %s (%s) -> %s", p["title"], p["channels"],
                     cand.get("title"))
    return stats


def probes_pending() -> int:
    return db.query_one("SELECT COUNT(*) c FROM probes WHERE status='pending'")["c"]


# ------------------------------------------------------------------------------- job
def run_batch(limit: int = 40, deadline: float = 120) -> dict:
    """Match pending titles and fetch missing ratings. Returns counts; safe to call repeatedly.
    Time budget per round: ~60 % regular matching, the rest for the TMDB film search (probes), so a
    long matching backlog cannot starve the film search (it did: 6 000 probes stayed pending)."""
    stats = {"matched": 0, "unmatched": 0, "errors": 0, "ratings": 0}
    t0 = time.time()
    match_deadline = deadline * 0.6
    if apis.tmdb_configured():
        retry_before = int(time.time()) - RETRY_UNMATCHED_DAYS * 86400
        rows = db.query(
            "SELECT * FROM media WHERE available=1 AND (match_status='pending' "
            " OR (match_status='error' AND matched_at < :now - 3600*match_attempts AND match_attempts < 8) "
            " OR (match_status='unmatched' AND matched_at < :retry AND match_attempts < 4)) "
            "ORDER BY CASE kind WHEN 'film' THEN 0 WHEN 'serie' THEN 1 ELSE 2 END, first_seen DESC LIMIT :lim",
            {"now": int(time.time()), "retry": retry_before, "lim": limit})
        for m in rows:
            if time.time() - t0 > match_deadline:
                break
            try:
                stats[match_media(m)] += 1
            except ApiError as e:
                if "ungültig" in str(e):
                    log.error("%s – Abgleich pausiert", e)
                    break
                log.warning("Abgleich '%s' fehlgeschlagen: %s", m["title"], e)
                db.execute("UPDATE media SET match_status='error', matched_at=?, match_attempts=match_attempts+1 "
                           "WHERE id=?", (int(time.time()), m["id"]))
                stats["errors"] += 1
            except Exception:
                log.exception("Abgleich '%s' fehlgeschlagen", m["title"])
                db.execute("UPDATE media SET match_status='error', matched_at=?, match_attempts=match_attempts+1 "
                           "WHERE id=?", (int(time.time()), m["id"]))
                stats["errors"] += 1
        left = match_deadline - (time.time() - t0)
        if left > 0 and len(rows) < limit:
            stats.update(run_rechecks(limit - len(rows), left))
        # safety net for films without type hint: always gets its share of the round
        try:
            stats.update(run_probes(limit=30, deadline=max(deadline * 0.9 - (time.time() - t0), deadline * 0.3)))
        except ApiError as e:
            log.warning("TMDB-Filmsuche (Titel ohne Typ-Hinweis): %s", e)

    if apis.omdb_configured():
        refresh = int(time.time()) - int(settings.get("ratings_refresh_days")) * 86400
        rows = db.query(
            "SELECT id, imdb_id FROM media WHERE imdb_id IS NOT NULL AND available=1 "
            "AND (ratings_at IS NULL OR ratings_at < ?) "
            "ORDER BY ratings_at IS NOT NULL, COALESCE(imdb_votes, 0) DESC, "
            "CASE kind WHEN 'film' THEN 0 WHEN 'serie' THEN 1 ELSE 2 END, "
            "first_seen DESC LIMIT ?", (refresh, limit))
        for r in rows:
            if time.time() - t0 > deadline + 15:  # OMDb is quick; keep a slot after the probes
                break
            try:
                fetch_ratings(r["id"], r["imdb_id"])
                stats["ratings"] += 1
            except QuotaExceeded as e:
                log.info("%s – weiter morgen", e)
                break
            except ApiError as e:
                log.warning("OMDb %s: %s", r["imdb_id"], e)
                if "ungültig" in str(e).lower() or "invalid" in str(e).lower():
                    break
    if any(stats.values()):
        log.info("Abgleich: %s", stats)
    return stats


def manual_match(media_id: int, tmdb_type: str, tmdb_id: int) -> None:
    apply_tmdb(media_id, tmdb_type, tmdb_id, "manual", None)
    m = db.query_one("SELECT kind, imdb_id FROM media WHERE id=?", (media_id,))
    if m["imdb_id"] and apis.omdb_configured():
        try:
            fetch_ratings(media_id, m["imdb_id"], max_age=0)
        except ApiError as e:
            log.warning("OMDb nach manuellem Abgleich: %s", e)
    update_scores(media_id)


def _reset(media_id: int, status: str) -> None:
    db.execute("UPDATE media SET match_status=?, tmdb_id=NULL, tmdb_type=NULL, imdb_id=NULL, tmdb_title=NULL, "
               "original_title=NULL, original_language=NULL, overview=NULL, genres='', tmdb_year=NULL, runtime=NULL, "
               "poster_path=NULL, backdrop_path=NULL, tmdb_rating=NULL, match_flag=NULL, match_note=NULL, "
               "search_text=norm(title) WHERE id=?", (status, media_id))
    _forget_ratings(media_id)


def clear_match(media_id: int) -> None:
    _reset(media_id, "manual")
