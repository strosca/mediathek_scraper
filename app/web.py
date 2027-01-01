"""HTML routes (server-rendered Jinja templates + HTMX partials)."""
from __future__ import annotations

import logging
import random
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import apis, autodl, catalog, db, deletion, downloader, imdb, jobs, matcher, plex, settings, tracks
from .auth import client_host, hash_password, login_throttle, verify_password
from .config import BASE_DIR

log = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))


# ------------------------------------------------------------------------------- template helpers
def _poster(path, size="w342"):
    return apis.poster_url(path, size)


def _duration(sec):
    if not sec:
        return ""
    m = round(sec / 60)
    return f"{m // 60} Std. {m % 60:02d} Min." if m >= 60 else f"{m} Min."


def _date(ts, fmt="%d.%m.%Y"):
    return datetime.fromtimestamp(ts).strftime(fmt) if ts else ""


def _until(ts):
    if not ts:
        return ""
    days = (ts - time.time()) / 86400
    if days < 0:
        return "abgelaufen"
    if days < 1:
        return "läuft heute ab"
    if days < 2:
        return "noch 1 Tag"
    if days < 60:
        return f"noch {int(days)} Tage"
    return f"bis {_date(ts, '%m/%Y')}"


def _urgent(ts):
    return bool(ts) and (ts - time.time()) < 7 * 86400


def _genres(g):
    return [x for x in (g or "").strip("|").split("|") if x]


def _title(m):
    return m["tmdb_title"] or m["title"]


def _year(m):
    return m["tmdb_year"] or m["year"]


def _size(n):
    if not n:
        return ""
    if n >= 1e12:
        return f"{n / 1e12:.2f} TB".replace(".", ",")
    return f"{n / 1e9:.2f} GB".replace(".", ",") if n >= 1e9 else f"{round(n / 1e6)} MB"


def _hue(i):
    return (int(i) * 47) % 360


def _qs(params: dict, **override):
    p = {k: v for k, v in {**params, **override}.items() if v not in (None, "", 0, "0")}
    return urlencode(p)


templates.env.filters.update(poster=_poster, duration=_duration, date=_date, until=_until, urgent=_urgent,
                             genres=_genres, hue=_hue, size=_size)
templates.env.filters.update(summary=jobs.summary)
templates.env.globals.update(display_title=_title, display_year=_year, kinds=catalog.KINDS, sorts=catalog.SORTS,
                             qs=_qs, now=time.time, is_series=catalog.is_series)


def render(request: Request, name: str, ctx: dict | None = None, status: int = 200, headers=None):
    ctx = dict(ctx or {})
    ctx.setdefault("flash", request.session.pop("flash", None) if "session" in request.scope else None)
    ctx["auth_enabled"] = bool(settings.get("auth_password_hash"))
    ctx["active_downloads"] = db.query_one(
        "SELECT COUNT(*) c FROM downloads WHERE status IN ('queued','running')")["c"]
    if name.endswith(".html") and not name.startswith("partials/") or name == "partials/status_bar.html":
        ctx.setdefault("act", catalog.activity())
    return templates.TemplateResponse(request, name, ctx, status_code=status, headers=headers)


def flash(request: Request, msg: str, kind: str = "ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def back(request: Request, default: str = "/"):
    return RedirectResponse(request.headers.get("referer") or default, status_code=303)


# ------------------------------------------------------------------------------- pages
@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    stats = catalog.stats()
    heroes = list(catalog.hero())
    random.shuffle(heroes)
    return render(request, "home.html", {"rows": catalog.home_rows(), "heroes": heroes[:5], "stats": stats,
                                         "setup_needed": not apis.tmdb_configured() or not apis.omdb_configured()})


@router.get("/status", response_class=HTMLResponse)
def status_bar(request: Request):
    return render(request, "partials/status_bar.html", {"act": catalog.activity()})


FILTER_KEYS = ("q", "kind", "channel", "genre", "year_from", "year_to", "min_score", "min_imdb", "min_rt",
               "rated", "sort", "plex", "expiring", "min_votes")


@router.get("/browse", response_class=HTMLResponse)
def browse(request: Request, page: int = 1):
    f = {k: request.query_params.get(k) for k in FILTER_KEYS if request.query_params.get(k)}
    # numeric filters: invalid or 0 (slider at its minimum) means "no filter" – otherwise
    # "score >= 0" would hide every title that has no rating yet
    for k in ("year_from", "year_to", "min_score", "min_imdb", "min_rt", "min_votes"):
        if k in f:
            try:
                if float(f[k]) <= 0:
                    f.pop(k)
            except ValueError:
                f.pop(k)
    per_page = 48
    rows, total = catalog.browse(f, (page - 1) * per_page, per_page)
    ctx = {"items": rows, "total": total, "filters": f, "page": page,
           "has_more": page * per_page < total, "genres": catalog.genres(), "channels": catalog.channels()}
    if is_htmx(request) and request.headers.get("HX-Target") != "results":
        return render(request, "partials/grid_page.html", ctx)
    if is_htmx(request):
        return render(request, "partials/results.html", {**ctx, "oob": True})
    return render(request, "browse.html", ctx)


@router.get("/title/{media_id}", response_class=HTMLResponse)
def detail(request: Request, media_id: int):
    m = catalog.media(media_id)
    if not m:
        return render(request, "404.html", status=404)
    group = catalog.group_ids(m)
    items = catalog.items_for(group)
    seasons: dict = {}
    for it in items:
        s = it["tmdb_season"] if it["tmdb_season"] is not None else it["season"]
        seasons.setdefault(s, []).append(it)
    main_item = items[0] if items else None
    src = downloader.select_source(main_item["id"]) if main_item else None
    target = None
    if main_item:
        try:
            target = downloader.target_path(main_item["id"])
        except Exception:  # noqa: BLE001
            target = None
    sources = db.query("SELECT s.* FROM sources s WHERE s.item_id=? ORDER BY s.quality_rank DESC",
                       (main_item["id"],)) if main_item else []
    return render(request, "detail.html", {
        "m": m, "items": items, "seasons": seasons, "main_item": main_item, "src": src, "target": target,
        "sources": sources, "tmdb_ready": apis.tmdb_configured(), "group_size": len(group),
    })


# ------------------------------------------------------------------------------- download actions
@router.post("/title/{media_id}/download")
def download_title(request: Request, media_id: int):
    n = downloader.enqueue_media(media_id)
    msg = f"{n} {'Download' if n == 1 else 'Downloads'} eingereiht" if n else "Nichts Neues zum Herunterladen"
    if is_htmx(request):
        return render(request, "partials/toast.html", {"msg": msg},
                      headers={"HX-Trigger": "downloads-changed"})
    flash(request, msg)
    return back(request)


@router.post("/item/{item_id}/download", response_class=HTMLResponse)
def download_item(request: Request, item_id: int):
    downloader.enqueue(item_id)
    it = db.query_one("SELECT i.*, (SELECT d.status FROM downloads d WHERE d.item_id=i.id ORDER BY d.id DESC LIMIT 1) "
                      "AS dl_status, (SELECT d.progress FROM downloads d WHERE d.item_id=i.id ORDER BY d.id DESC "
                      "LIMIT 1) AS dl_progress FROM items i WHERE i.id=?", (item_id,))
    if is_htmx(request):
        return render(request, "partials/item_button.html", {"it": it})
    return back(request)


# ------------------------------------------------------------------------------- delete from disk
# GET returns the confirmation dialog, POST deletes. POST needs the HTMX header: browsers do not let other
# websites send it, so no foreign page can delete files through a device in the home network.
def _item_name(it, m) -> str:
    if not catalog.is_series(m):
        return _title(m)
    s, e = downloader._effective_ep(it)
    num = f"S{s:02d}E{e:02d} " if s is not None and e is not None else ""
    return f"{_title(m)} – {num}{it['ep_title'] or it['title']}"


def _delete_toast(res: dict, name: str) -> dict:
    if res["errors"]:
        n = len(res["errors"])
        return {"msg": f"{n} {'Datei' if n == 1 else 'Dateien'} von „{name}“ nicht gelöscht: {res['errors'][0]}",
                "kind": "error"}
    if not res["files"]:
        return {"msg": f"Von „{name}“ war nichts mehr zu löschen", "kind": "warn"}
    freed = f" · {_size(res['bytes'])} frei geworden" if res["bytes"] else ""
    return {"msg": f"„{name}“ gelöscht{freed}", "kind": "ok"}


def _item_and_media(item_id: int):
    it = db.query_one("SELECT * FROM items WHERE id=?", (item_id,))
    return it, catalog.media(it["media_id"]) if it else None


@router.get("/title/{media_id}/delete", response_class=HTMLResponse)
def delete_title_dialog(request: Request, media_id: int):
    m = catalog.media(media_id)
    if not m:
        return Response(status_code=404)
    ids = catalog.group_ids(m)
    return render(request, "partials/delete_dialog.html", {
        "heading": "Serie löschen?" if catalog.is_series(m) else "Doku löschen?" if m["kind"] == "doku" else "Film löschen?",
        "name": _title(m), "info": deletion.preview(deletion.title_items(ids), ids),
        "action": f"/title/{media_id}/delete", "target": "#dialog-body"})


@router.post("/title/{media_id}/delete")
def delete_title(request: Request, media_id: int):
    if not is_htmx(request):
        return Response(status_code=403)
    m = catalog.media(media_id)
    if not m:
        return Response(status_code=404)
    toast = _delete_toast(deletion.delete_title(catalog.group_ids(m)), _title(m))
    flash(request, toast["msg"], toast["kind"])
    return Response(headers={"HX-Refresh": "true"})


@router.get("/item/{item_id}/delete", response_class=HTMLResponse)
def delete_item_dialog(request: Request, item_id: int, view: str = "title"):
    it, m = _item_and_media(item_id)
    if not m:
        return Response(status_code=404)
    in_list = view == "downloads"
    return render(request, "partials/delete_dialog.html", {
        "heading": "Folge löschen?" if catalog.is_series(m) else "Doku löschen?" if m["kind"] == "doku" else "Film löschen?",
        "name": _item_name(it, m), "info": deletion.preview([item_id]),
        "action": f"/item/{item_id}/delete" + ("?view=downloads" if in_list else ""),
        "target": "#dl-list" if in_list else f"#item-{item_id}"})


@router.post("/item/{item_id}/delete", response_class=HTMLResponse)
def delete_item(request: Request, item_id: int, view: str = "title"):
    if not is_htmx(request):
        return Response(status_code=403)
    it, m = _item_and_media(item_id)
    if not m:
        return Response(status_code=404)
    toast = _delete_toast(deletion.delete_items([item_id]), _item_name(it, m))
    if view == "downloads":
        return render(request, "partials/item_deleted.html", {**_downloads_ctx(), "toast": toast, "in_list": True})
    items = catalog.items_for(catalog.group_ids(m))
    return render(request, "partials/item_deleted.html", {
        "toast": toast, "m": catalog.media(m["id"]), "main_item": items[0],
        "it": next(i for i in items if i["id"] == item_id)})


@router.get("/downloads", response_class=HTMLResponse)
def downloads_page(request: Request):
    return render(request, "downloads.html", _downloads_ctx())


@router.get("/downloads/list", response_class=HTMLResponse)
def downloads_list(request: Request):
    return render(request, "partials/download_list.html", _downloads_ctx())


def _download_info(r) -> dict:
    """Row plus display facts: resolution, channel, variant, file size, running time."""
    d = dict(r)
    res, _, channel = (d.get("quality") or "").partition(" · ")
    variant = ""
    if d["status"] in ("queued", "failed") or not res:
        src = downloader.select_source(d["item_id"])
        if src:
            res, channel, variant = res or src["quality"], channel or src["channel"], src["variant"]
    d.update(res=res, channel=channel, variant={"ov": "Originalfassung", "ut": "mit UT"}.get(variant, ""))
    size = d.get("bytes_total") or d.get("bytes_done")
    if d["status"] == "done" and d.get("target_path"):
        try:
            size = Path(d["target_path"]).stat().st_size
        except OSError:
            pass
    d["size"] = size if d["status"] != "queued" else None
    return d


def _downloads_ctx():
    rows = db.query(
        "SELECT d.*, i.title AS item_title, i.ep_title, i.season, i.episode, i.tmdb_season, i.tmdb_episode, "
        "i.duration AS item_duration, i.autodl_skip, i.downloaded_path, "
        "m.id AS media_id, m.kind, m.tmdb_type, COALESCE(m.tmdb_title, m.title) AS media_title, m.poster_path "
        "FROM downloads d JOIN items i ON i.id=d.item_id JOIN media m ON m.id=i.media_id "
        "ORDER BY CASE d.status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 WHEN 'failed' THEN 2 ELSE 3 END, "
        "CASE WHEN d.status IN ('done','cancelled','failed') THEN -COALESCE(d.finished_at,0) ELSE d.id END "
        "LIMIT 300")
    groups = {"running": [], "queued": [], "failed": [], "done": []}
    for r in rows:
        groups["done" if r["status"] in ("done", "cancelled") else r["status"]].append(_download_info(r))
    groups["skipped"] = autodl.skipped()
    return {"groups": groups, "ffmpeg": bool(downloader.ffmpeg_bin()), "lib": catalog.library_stats()}


@router.post("/downloads/{download_id}/{action}")
def download_action(request: Request, download_id: int, action: str):
    if action == "retry":
        downloader.retry(download_id)
    elif action == "cancel":
        downloader.manager.cancel(download_id)
    elif action == "remove":
        downloader.remove(download_id)
    if is_htmx(request):
        return downloads_list(request)
    return back(request, "/downloads")


@router.post("/downloads/clear")
def downloads_clear(request: Request):
    db.execute("DELETE FROM downloads WHERE status IN ('done','cancelled')")
    downloader.cleanup_temp()
    if is_htmx(request):
        return downloads_list(request)
    return back(request, "/downloads")


# ------------------------------------------------------------------------------- manual matching
@router.get("/title/{media_id}/match", response_class=HTMLResponse)
def match_search(request: Request, media_id: int, q: str = "", type: str = "movie", year: str = ""):
    results, error = [], None
    if q.strip():
        try:
            results = apis.tmdb_search(type if type in ("movie", "tv") else "movie", q.strip(),
                                       int(year) if year.isdigit() else None)[:12]
        except apis.ApiError as e:
            error = str(e)
    return render(request, "partials/match_results.html",
                  {"results": results, "error": error, "media_id": media_id, "type": type})


@router.post("/title/{media_id}/match")
def match_set(request: Request, media_id: int, tmdb_type: str = Form(...), tmdb_id: int = Form(...)):
    try:
        matcher.manual_match(media_id, tmdb_type, tmdb_id)
        flash(request, "Treffer übernommen")
    except apis.ApiError as e:
        flash(request, f"Fehler: {e}", "error")
    return RedirectResponse(f"/title/{media_id}", status_code=303)


@router.post("/title/{media_id}/match/confirm", response_class=HTMLResponse)
def match_confirm(request: Request, media_id: int):
    matcher.confirm_match(media_id)
    return render(request, "partials/jobs.html", _jobs_ctx())


@router.post("/title/{media_id}/match/clear")
def match_clear(request: Request, media_id: int):
    matcher.clear_match(media_id)
    flash(request, "Als 'nicht bewertet' markiert")
    return RedirectResponse(f"/title/{media_id}", status_code=303)


@router.post("/title/{media_id}/match/retry")
def match_retry(request: Request, media_id: int):
    db.execute("UPDATE media SET match_status='pending', match_attempts=0 WHERE id=?", (media_id,))
    if apis.tmdb_configured():
        try:
            m = db.query_one("SELECT * FROM media WHERE id=?", (media_id,))
            res = matcher.match_media(m)
            m = db.query_one("SELECT imdb_id FROM media WHERE id=?", (media_id,))
            if m["imdb_id"] and apis.omdb_configured():
                matcher.fetch_ratings(media_id, m["imdb_id"], max_age=0)
            flash(request, "Automatischer Abgleich: " + ("Treffer gefunden" if res == "matched" else "kein sicherer Treffer"))
        except apis.ApiError as e:
            flash(request, f"Fehler: {e}", "error")
    return RedirectResponse(f"/title/{media_id}", status_code=303)


# ------------------------------------------------------------------------------- settings
INT_FIELDS = ("min_film_minutes", "min_episode_minutes", "min_doku_minutes", "max_concurrent_downloads",
              "weight_imdb", "weight_rt", "min_votes_top", "omdb_daily_limit", "ratings_refresh_days")
STR_FIELDS = ("movies_dir", "series_dir", "temp_dir", "tmdb_api_key", "omdb_api_key", "plex_url", "plex_token",
              "quality", "filmlist_url")


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    s = settings.all_settings()
    checks = {k: settings.check_dir(s[k]) for k in ("movies_dir", "series_dir", "temp_dir")}
    all_channels = sorted(set(catalog.channels()) | set(s["disabled_channels"]) | {
        r["channel"] for r in db.query("SELECT DISTINCT channel FROM sources")})
    return render(request, "settings.html", {
        **_jobs_ctx(), "s": s, "checks": checks, "all_channels": all_channels, "stats": catalog.stats(),
        "omdb_used": apis.omdb_used_today(), "last_import": db.kv_get("last_import"),
        "last_import_stats": db.kv_get("last_import_stats"), "ffmpeg": downloader.ffmpeg_bin(),
        "pv": autodl.preview(s["auto_download"]),
        "tracks_stats": db.query_one(
            "SELECT COUNT(*) total, SUM(tracks_checked_at IS NULL) unchecked, "
            "SUM(tracks_checked_at IS NOT NULL AND COALESCE(audio_langs,'') LIKE '%en%') with_en "
            "FROM items WHERE downloaded_path IS NOT NULL"),
        "autodl_last_run": db.kv_get("autodl_last_run"), "autodl_skipped": autodl.skipped(),
    })


def _autodl_from_form(form, current: dict) -> dict:
    """Auto-download rule from the settings form; fields that were not submitted keep their current value."""
    ad = dict(current)
    if "ad_mode" in form:
        ad["enabled"] = form.get("ad_enabled") == "on"
        ad["kinds"] = form.getlist("ad_kinds")
        ad["mode"] = "all" if form.get("ad_mode") == "all" else "any"
    for k, cast in (("min_imdb", float), ("min_rt", float), ("min_votes", int), ("max_per_run", int),
                    ("min_year", int)):
        if f"ad_{k}" in form:
            try:
                ad[k] = cast(float(str(form.get(f"ad_{k}") or 0).replace(",", ".")))
            except ValueError:
                pass
    if "ad_time" in form:
        h, mi = autodl.parse_time(str(form["ad_time"]))
        ad["time"] = f"{h:02d}:{mi:02d}"
    ad["max_per_run"] = max(1, int(ad.get("max_per_run") or 1))
    return ad


@router.post("/settings")
async def settings_save(request: Request):
    form = await request.form()
    new: dict = {}
    for k in STR_FIELDS:
        if k in form:
            new[k] = str(form[k]).strip()
    for k in INT_FIELDS:
        if k in form:
            try:
                new[k] = int(float(str(form[k])))
            except ValueError:
                pass
    if "update_interval_hours" in form:
        try:
            new["update_interval_hours"] = max(1.0, float(str(form["update_interval_hours"])))
        except ValueError:
            pass
    # checkboxes are absent when unchecked: only evaluate them if their section was submitted
    if "quality" in form:
        new["download_subtitles"] = form.get("download_subtitles") == "on"
        new["extra_tracks"] = form.get("extra_tracks") == "on"
    if "channels_present" in form:
        enabled = set(form.getlist("channels"))
        new["disabled_channels"] = sorted(set(form.getlist("all_channels")) - enabled)
    if "exclude_topics" in form:
        new["exclude_topics"] = [l.strip() for l in str(form["exclude_topics"]).splitlines() if l.strip()]
    ad = _autodl_from_form(form, settings.get("auto_download"))
    new["auto_download"] = ad
    if "max_concurrent_downloads" in new:
        new["max_concurrent_downloads"] = min(max(new["max_concurrent_downloads"], 1), 8)

    filter_before = {k: settings.get(k) for k in ("min_film_minutes", "min_episode_minutes", "min_doku_minutes",
                                                   "disabled_channels", "exclude_topics")}
    weights_before = (settings.get("weight_imdb"), settings.get("weight_rt"))
    keys_before = (settings.get("tmdb_api_key"), settings.get("omdb_api_key"))
    settings.update(new)

    msgs = ["Gespeichert."]
    for k, label in (("movies_dir", "Filmordner"), ("series_dir", "Serienordner"), ("temp_dir", "Temp-Ordner")):
        ok, why = settings.check_dir(settings.get(k))
        if not ok:
            msgs.append(f"{label}: {why}.")
    if (settings.get("weight_imdb"), settings.get("weight_rt")) != weights_before:
        matcher.update_scores()
    if {k: settings.get(k) for k in filter_before} != filter_before:
        msgs.append("Filter geändert – Filmliste wird neu eingelesen.")
        jobs.trigger("import")
    if (settings.get("tmdb_api_key"), settings.get("omdb_api_key")) != keys_before:
        jobs.trigger("match")
    flash(request, " ".join(msgs), "ok" if len(msgs) == 1 or "Filter" in msgs[-1] else "warn")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/autodl-preview", response_class=HTMLResponse)
async def autodl_preview(request: Request):
    """Live count while editing the auto-download rule (nothing is saved)."""
    cfg = _autodl_from_form(await request.form(), settings.get("auto_download"))
    return render(request, "partials/autodl_preview.html", {"pv": autodl.preview(cfg), "live": True})


@router.post("/settings/autodl-reset", response_class=HTMLResponse)
def autodl_reset(request: Request):
    """Give items that failed repeatedly another chance in the auto download."""
    n = autodl.reset_skipped()
    return render(request, "partials/test_result.html",
                  {"ok": True, "msg": f"{n} Titel wieder für den Auto-Download freigegeben."})


@router.post("/settings/tracks-check", response_class=HTMLResponse)
def tracks_check(request: Request):
    """Start the job that adds English audio / subtitles to existing downloads."""
    job = jobs.JOBS.get("tracks")
    if job and job.running:
        return render(request, "partials/test_result.html", {"ok": True, "msg": "Läuft bereits – Fortschritt unter Status."})
    jobs.trigger("tracks")
    return render(request, "partials/test_result.html",
                  {"ok": True, "msg": "Gestartet. Das kann dauern (pro Film wird ggf. die OV geladen) – Ergebnis unter Status."})


@router.post("/settings/structure-check", response_class=HTMLResponse)
def structure_check(request: Request):
    """Start the job that moves existing downloads into the current Plex structure."""
    job = jobs.JOBS.get("structure")
    if job and job.running:
        return render(request, "partials/test_result.html", {"ok": True, "msg": "Läuft bereits – Fortschritt unter Status."})
    jobs.trigger("structure")
    return render(request, "partials/test_result.html",
                  {"ok": True, "msg": "Gestartet – Ergebnis (Anzahl verschobener Dateien) unter Status."})


@router.post("/settings/library-check", response_class=HTMLResponse)
def library_check(request: Request):
    """Start the job that re-marks titles whose files are already in the library."""
    job = jobs.JOBS.get("library")
    if job and job.running:
        return render(request, "partials/test_result.html", {"ok": True, "msg": "Läuft bereits – Fortschritt unter Status."})
    jobs.trigger("library")
    return render(request, "partials/test_result.html",
                  {"ok": True, "msg": "Gestartet – Ergebnis (wiedergefundene Titel) unter Status."})


@router.post("/settings/check-path", response_class=HTMLResponse)
def check_path(request: Request, path: str = Form("")):
    ok, why = settings.check_dir(path.strip())
    return render(request, "partials/path_check.html", {"ok": ok, "why": why, "path": path.strip()})


@router.post("/settings/mkdir", response_class=HTMLResponse)
def make_dir(request: Request, path: str = Form("")):
    p = Path(path.strip())
    try:
        if not p.is_absolute():
            raise OSError("Pfad muss absolut sein")
        p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return render(request, "partials/path_check.html", {"ok": False, "why": f"Anlegen fehlgeschlagen: {e}",
                                                              "path": str(p)})
    ok, why = settings.check_dir(str(p))
    return render(request, "partials/path_check.html", {"ok": ok, "why": why, "path": str(p)})


@router.post("/settings/test/{what}", response_class=HTMLResponse)
def test_service(request: Request, what: str, url: str = Form(""), token: str = Form(""), key: str = Form("")):
    ok, msg = False, ""
    try:
        if what == "plex":
            secs = plex.sections(url.strip() or None, token.strip() or None)
            ok = True
            msg = "Verbunden. Bibliotheken: " + ", ".join(
                f"{s['title']} ({', '.join(s['locations'])})" for s in secs) if secs else "Verbunden, keine Bibliotheken"
        elif what == "tmdb":
            params = {"query": "Das Boot", "language": "de-DE"}
            headers = {}
            if key.strip().startswith("eyJ"):
                headers["Authorization"] = f"Bearer {key.strip()}"
            else:
                params["api_key"] = key.strip()
            r = httpx.get(apis.TMDB_BASE + "/search/movie", params=params, headers=headers, timeout=10)
            ok = r.status_code == 200
            msg = "TMDB-Key funktioniert" if ok else f"Fehler {r.status_code}: {r.json().get('status_message', '')}"
        elif what == "omdb":
            r = httpx.get(apis.OMDB_BASE, params={"i": "tt0082096", "apikey": key.strip()}, timeout=10)
            data = r.json()
            ok = data.get("Response") == "True"
            msg = "OMDb-Key funktioniert (zählt als 1 Anfrage)" if ok else f"Fehler: {data.get('Error')}"
    except (httpx.HTTPError, ValueError) as e:
        msg = f"Nicht erreichbar: {e}"
    return render(request, "partials/test_result.html", {"ok": ok, "msg": msg})


@router.post("/settings/password")
def set_password(request: Request, password: str = Form(""), password2: str = Form("")):
    if not password:
        settings.update({"auth_password_hash": ""})
        flash(request, "Login deaktiviert")
    elif password != password2:
        flash(request, "Passwörter stimmen nicht überein", "error")
    elif len(password) < 10:
        flash(request, "Passwort muss mindestens 10 Zeichen haben", "error")
    else:
        settings.update({"auth_password_hash": hash_password(password)})
        request.session["auth"] = True
        flash(request, "Passwort gesetzt – Login ist aktiv")
    return RedirectResponse("/settings#zugang", status_code=303)


def _jobs_ctx() -> dict:
    return {"jobs": list(jobs.JOBS.values()), "ov": catalog.overview(), "usage": apis.usage(),
            "review": catalog.probe_review(), "match_review": catalog.match_review(),
            "imdb": imdb.info(), "tmdb_ok": apis.tmdb_configured(), "omdb_ok": apis.omdb_configured(),
            "omdb_limit": int(settings.get("omdb_daily_limit"))}


@router.post("/probes/{probe_id}/accept", response_class=HTMLResponse)
def probe_accept(request: Request, probe_id: int):
    """Manual override from the review list: import this title as a film."""
    db.execute("UPDATE probes SET status='film', reason='von Hand übernommen' WHERE rowid=?", (probe_id,))
    jobs.request_local_import()
    return render(request, "partials/jobs.html", _jobs_ctx())


@router.post("/jobs/{name}/run", response_class=HTMLResponse)
def run_job(request: Request, name: str):
    jobs.trigger(name)
    return render(request, "partials/jobs.html", {**_jobs_ctx(), "triggered": name})


@router.get("/jobs", response_class=HTMLResponse)
def jobs_status(request: Request):
    return render(request, "partials/jobs.html", _jobs_ctx())


# ------------------------------------------------------------------------------- login
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", {"next": next})


@router.post("/login")
def login(request: Request, password: str = Form(""), next: str = Form("/")):
    stored = settings.get("auth_password_hash")
    host = client_host(request)
    if not login_throttle.acquire(host):
        log.warning("Login gesperrt für %s: zu viele Fehlversuche", host)
        return render(request, "login.html", {"next": next, "error": "Zu viele Fehlversuche – bitte in 15 Minuten "
                                              "erneut versuchen"}, status=429)
    if stored and verify_password(password, stored):
        login_throttle.reset(host)
        request.session["auth"] = True
        return RedirectResponse(next if next.startswith("/") and not next.startswith(("//", "/\\")) else "/", status_code=303)
    time.sleep(1)
    return render(request, "login.html", {"next": next, "error": "Falsches Passwort"}, status=401)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/healthz")
def healthz():
    return Response("ok", media_type="text/plain")
