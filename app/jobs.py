"""Background scheduler: film list import, TMDB/OMDb matching, expiry lookup, auto downloads."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from . import autodl, db, downloader, expiry, imdb, importer, matcher, settings, tracks

log = logging.getLogger(__name__)


class Job:
    def __init__(self, name: str, label: str):
        self.name = name
        self.label = label
        self.running = False
        self.last_run: float | None = None
        self.last_result: str = ""
        self.last_error: str = ""
        self.trigger = asyncio.Event()

    async def run(self, fn, *args):
        if self.running:
            return
        self.running = True
        try:
            res = await asyncio.to_thread(fn, *args)
            self.last_result = _summary(res)
            self.last_error = ""
            return res
        except Exception as e:  # noqa: BLE001
            log.exception("Job %s fehlgeschlagen", self.name)
            self.last_error = str(e)[:300]
        finally:
            self.running = False
            self.last_run = time.time()


# readable job results ("media_updated: 21147, items: 54991, …" -> "21.147 Titel · 54.991 Einträge · …")
LABELS = {"media_updated": "Titel", "items": "Einträge", "media_new": "neue Titel", "items_new": "neue Einträge",
          "matched": "zugeordnet", "unmatched": "ohne Treffer", "errors": "Fehler", "ratings": "Wertungen",
          "probes_checked": "Filmsuche geprüft", "probes_found": "Filme gefunden", "skipped": "übersprungen",
          "rechecked": "Zuordnungen geprüft", "corrected": "korrigiert", "flagged": "bitte prüfen"}


def _num(v) -> str:
    if isinstance(v, bool):
        return "ja" if v else "nein"
    if isinstance(v, float):
        return f"{v:.1f}".replace(".", ",")
    if isinstance(v, int):
        return f"{v:,}".replace(",", ".")
    return str(v)


def summary(res) -> str:
    if isinstance(res, str):
        import json
        try:
            res = json.loads(res)
        except ValueError:
            return res
    if isinstance(res, dict):
        if set(res) == {"skipped"}:
            return "übersprungen"
        parts = []
        for k, v in res.items():
            if k == "seconds":
                parts.append(f"{_num(float(v))} s")
            elif k in LABELS:
                if v:  # zero counters are noise
                    parts.append(f"{_num(v)} {LABELS[k]}")
            else:
                parts.append(f"{k}: {_num(v)}" if not isinstance(v, int) or v else "")
        parts = [p for p in parts if p]
        return " · ".join(parts) or "nichts zu tun"
    return "" if res is None else str(res)


_summary = summary


JOBS: dict[str, Job] = {}
_tasks: list[asyncio.Task] = []


async def _wait(job: Job, seconds: float) -> bool:
    """Sleep until timeout or manual trigger. Returns True when triggered."""
    triggered = False
    try:
        await asyncio.wait_for(job.trigger.wait(), timeout=seconds)
        triggered = True
    except asyncio.TimeoutError:
        pass
    job.trigger.clear()
    return triggered


async def import_loop() -> None:
    job = JOBS["import"]
    await asyncio.sleep(3)
    forced = False
    while True:
        interval = max(1.0, float(settings.get("update_interval_hours"))) * 3600
        last = float(db.kv_get("last_import", "0"))
        due = time.time() - last >= interval
        if forced or due or importer.filter_changed():
            # "local": re-read the film list already on disk (new films from the TMDB search), no download
            local = db.kv_get("import_local") == "1" and not due
            db.kv_set("import_local", 0)
            await job.run(importer.run_import, forced, local)
            JOBS["match"].trigger.set()
        forced = await _wait(job, 60)


async def match_loop() -> None:
    job = JOBS["match"]
    await asyncio.sleep(10)
    while True:
        res = await job.run(matcher.run_batch)
        busy = bool(res) and any(res.values())
        # films confirmed by the TMDB search: bring them into the catalogue in batches (every 25 finds,
        # at least hourly, and at the end of the run) instead of only after thousands of checks
        new = int(db.kv_get("probes_new", "0"))
        if new and not JOBS["import"].running:
            since = time.time() - float(db.kv_get("probes_import_at", "0"))
            if new >= 25 or since > 3600 or await asyncio.to_thread(matcher.probes_pending) == 0:
                request_local_import()
        # idle: new titles arrive with the film list import, which triggers this job directly
        await _wait(job, 5 if busy else 1800)


def request_local_import() -> None:
    """Re-read the film list on disk (no download), e.g. after films were confirmed by the TMDB search."""
    db.kv_set("probes_new", 0)
    db.kv_set("probes_import_at", int(time.time()))
    db.kv_set("import_local", 1)
    if "import" in JOBS:
        JOBS["import"].trigger.set()


async def imdb_loop() -> None:
    """IMDb ratings dataset: checked about once a day, downloaded only when it changed."""
    job = JOBS["imdb"]
    await asyncio.sleep(15)
    forced = False
    while True:
        if forced or imdb.due():
            await job.run(imdb.refresh, forced)
        forced = await _wait(job, 600)


async def autodl_loop() -> None:
    """Once a day at the configured time: auto download (if enabled), then maintenance right after it.
    Both touch the library disk, so running them back to back lets it spin down for the rest of the day.
    "Jetzt starten" runs the auto download alone."""
    job = JOBS["autodl"]
    await asyncio.sleep(30)
    forced = False
    while True:
        now = datetime.now()
        cfg = settings.get("auto_download")
        if forced and not cfg.get("enabled"):
            job.last_run, job.last_result = time.time(), "deaktiviert – nichts geprüft"
        elif forced or autodl.due(now, cfg, db.kv_get("autodl_last_run")):
            await job.run(autodl.run_daily)
        if not forced and autodl.time_reached(now, cfg, db.kv_get("maintenance_last_run")):
            db.kv_set("maintenance_last_run", now.date().isoformat())
            await JOBS["maintenance"].run(_maintenance_work)
        forced = await _wait(job, 60)


async def expiry_loop() -> None:
    job = JOBS["expiry"]
    await asyncio.sleep(20)
    while True:
        res = await job.run(expiry.run_batch)
        await _wait(job, 30 if res else 1800)


async def tracks_loop() -> None:
    """Existing downloads: English audio / subtitles. Only on demand (settings button or "Jetzt starten")."""
    job = JOBS["tracks"]
    while True:
        if await _wait(job, 24 * 3600):
            await job.run(tracks.check_library)


def _structure_work() -> dict:
    return {"geprüft": "alle Downloads", "verschoben": downloader.relocate_library()}


async def structure_loop() -> None:
    """Existing downloads into the current Plex structure. On demand (settings button); also part of the maintenance."""
    job = JOBS["structure"]
    while True:
        if await _wait(job, 24 * 3600):
            await job.run(_structure_work)


def _library_work() -> dict:
    res = downloader.rescan_library()
    if "Fehler" not in res:
        res["verschoben"] = downloader.relocate_library()
    return res


async def library_loop() -> None:
    """Re-mark files that are already in the library. On demand (settings button)."""
    job = JOBS["library"]
    while True:
        if await _wait(job, 24 * 3600):
            await job.run(_library_work)


def _maintenance_work() -> dict:
    found = downloader.rescan_library().get("wiedergefunden", 0)
    removed = downloader.verify_library()
    moved = downloader.relocate_library()
    downloader.cleanup_temp()
    db.execute("DELETE FROM api_cache WHERE fetched_at < ?", (int(time.time()) - 120 * 86400,))
    db.execute("PRAGMA optimize")
    return {"wiedergefunden": found, "fehlende Dateien": removed, "umbenannt": moved}


async def maintenance_loop() -> None:
    """Scheduled run: see autodl_loop (daily, right after the auto download). Here only "Jetzt starten"."""
    job = JOBS["maintenance"]
    while True:
        if await _wait(job, 24 * 3600):
            await job.run(_maintenance_work)


def start() -> None:
    for name, label in [("import", "Filmliste aktualisieren"), ("match", "Abgleich TMDB/OMDb"),
                        ("imdb", "IMDb-Wertungen (Datensatz)"),
                        ("autodl", "Auto-Download (täglich)"), ("expiry", "Ablaufdaten"),
                        ("tracks", "Tonspuren & Untertitel (bestehende Downloads)"),
                        ("structure", "Plex-Ordnerstruktur (bestehende Downloads)"),
                        ("library", "Bibliothek abgleichen (was ist schon in Plex)"), ("maintenance", "Wartung")]:
        JOBS[name] = Job(name, label)
    loop_fns = [import_loop, match_loop, imdb_loop, autodl_loop, expiry_loop, tracks_loop, structure_loop, library_loop, maintenance_loop]
    for fn in loop_fns:
        _tasks.append(asyncio.create_task(fn(), name=fn.__name__))
    downloader.manager.start()


async def stop() -> None:
    downloader.manager.stop()
    for t in _tasks:
        t.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)


def trigger(name: str) -> None:
    if name in JOBS:
        JOBS[name].trigger.set()
