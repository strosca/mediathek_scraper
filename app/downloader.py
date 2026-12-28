"""Download queue: worker threads that fetch MP4 via HTTP or HLS via ffmpeg (stream copy),
store into a temp folder and then move the finished file into the Plex library."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import httpx

from . import db, naming, plex, settings, subtitles, tracks

log = logging.getLogger(__name__)

QUALITY_ORDER = {"hd": ["url_hd", "url", "url_low"], "sd": ["url", "url_hd", "url_low"],
                 "low": ["url_low", "url", "url_hd"]}
QUALITY_LABEL = {"url_hd": "HD", "url": "SD", "url_low": "niedrig"}
# upper bound for HLS variant selection per quality setting
MAX_HEIGHT = {"hd": 1080, "sd": 576, "low": 360}
VARIANT_PRIO = {"": 0, "ut": 1, "ov": 2}
MAX_ATTEMPTS = 3      # a failed download is retried automatically (other source if there is one)
STALL_SECONDS = 120   # no new data for this long -> the download is aborted instead of blocking a slot

_STREAM_INF = re.compile(r"#EXT-X-STREAM-INF:(.*)")


def pick_hls_variant(master: str, max_height: int) -> int | None:
    """Index of the variant (= ffmpeg program id) to download from an HLS master playlist:
    the highest resolution <= max_height (or the smallest one if all are bigger),
    preferring H.264 over HEVC and then the higher bitrate. None if it is not a master playlist."""
    variants = []
    for idx, m in enumerate(_STREAM_INF.finditer(master)):
        attrs = m.group(1)
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", attrs)
        bw = re.search(r"(?<![-A-Z])BANDWIDTH=(\d+)", attrs)
        height = int(res.group(2)) if res else 0
        avc = "avc1" in attrs or "hev" not in attrs and "hvc" not in attrs
        variants.append((idx, height, int(bw.group(1)) if bw else 0, avc))
    if not variants:
        return None
    if all(h == 0 for _, h, _, _ in variants):
        return max(variants, key=lambda v: v[2])[0]
    fitting = [v for v in variants if 0 < v[1] <= max_height]
    if fitting:
        best_h = max(v[1] for v in fitting)
        pool = [v for v in fitting if v[1] == best_h]
    else:
        low_h = min(v[1] for v in variants if v[1] > 0)
        pool = [v for v in variants if v[1] == low_h]
    return max(pool, key=lambda v: (v[3], v[2]))[0]


def probe_height(path: Path) -> int | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height",
                              "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60).stdout
        return int(out.strip().splitlines()[0]) if out.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        return None


class Cancelled(Exception):
    pass


def ffmpeg_bin() -> str | None:
    return shutil.which("ffmpeg")


def select_source(item_id: int, pref: str | None = None, exclude: set[str] | frozenset = frozenset()) -> dict | None:
    """Best source for an item: preferred quality first, then variant (German > UT > OV), then channel rank.
    exclude: URLs that already failed (retry with the next best source)."""
    pref = pref or settings.get("quality")
    order = QUALITY_ORDER.get(pref, QUALITY_ORDER["hd"])
    sources = db.query("SELECT * FROM sources WHERE item_id=?", (item_id,))
    best = None
    for s in sources:
        for qi, field in enumerate(order):
            if s[field] and s[field] not in exclude:
                key = (qi, VARIANT_PRIO.get(s["variant"], 3), ".m3u8" in s[field], -(s["size_mb"] or 0))
                if best is None or key < best[0]:
                    best = (key, {"url": s[field], "quality": QUALITY_LABEL[field], "sub": s["url_sub"],
                                  "channel": s["channel"], "source_id": s["id"], "variant": s["variant"]})
                break
    if best is None:
        return None
    # subtitles might only exist on another source of the same item
    if not best[1]["sub"]:
        best[1]["sub"] = next((s["url_sub"] for s in sources if s["url_sub"]), "")
    return best[1]


def _effective_ep(r) -> tuple[int | None, int | None]:
    if r["tmdb_episode"] is not None:
        return r["tmdb_season"], r["tmdb_episode"]
    return r["season"], r["episode"]


def episode_numbers(rows) -> dict[int, int]:
    """item id -> season-1 number for the episodes of one series that have no episode number at all:
    numbered by air date, after the highest numbered episode of season 1 so nothing collides."""
    top = 0
    unnumbered = []
    for r in rows:
        sn, ep = _effective_ep(r)
        if ep is None:
            unnumbered.append(r)
        elif sn in (None, 1):
            top = max(top, ep)
    unnumbered.sort(key=lambda r: (r["air_ts"] or 0, r["id"]))
    return {r["id"]: top + i for i, r in enumerate(unnumbered, 1)}


def episode_index(item) -> int | None:
    if _effective_ep(item)[1] is not None:
        return None
    rows = db.query("SELECT id, air_ts, season, episode, tmdb_season, tmdb_episode FROM items WHERE media_id=?",
                    (item["media_id"],))
    return episode_numbers(rows).get(item["id"])


def target_path(item_id: int) -> Path:
    item = db.query_one("SELECT * FROM items WHERE id=?", (item_id,))
    media = db.query_one("SELECT * FROM media WHERE id=?", (item["media_id"],))
    idx = episode_index(item) if naming.is_series(media) else None
    return naming.target_for(media, item, settings.get("movies_dir"), settings.get("series_dir"), idx)


# ------------------------------------------------------------------------------- queue API
def enqueue(item_id: int, origin: str = "manual") -> int | None:
    """Queue an item unless it is already queued/running or present in the library."""
    item = db.query_one("SELECT downloaded_path FROM items WHERE id=?", (item_id,))
    if item is None:
        return None
    if item["downloaded_path"] and Path(item["downloaded_path"]).exists():
        return None
    active = db.query_one("SELECT id FROM downloads WHERE item_id=? AND status IN ('queued','running')", (item_id,))
    if active:
        return active["id"]
    cur = db.execute("INSERT INTO downloads(item_id, origin, created_at) VALUES(?,?,?)",
                     (item_id, origin, int(time.time())))
    return cur.lastrowid


def enqueue_media(media_id: int, origin: str = "manual") -> int:
    """Queue every available item of a title – for a TMDB show group (see catalog.GROUP_IDS) of all its entries."""
    from .catalog import group_ids
    m = db.query_one("SELECT id, tmdb_type, tmdb_id FROM media WHERE id=?", (media_id,))
    ids = group_ids(m) if m else [media_id]
    if origin == "manual":  # wanted again after it was deleted
        db.execute(f"UPDATE media SET deleted_at=NULL WHERE deleted_at > 0 AND id IN ({','.join('?' * len(ids))})", ids)
    n = 0
    for it in db.query(f"SELECT id FROM items WHERE media_id IN ({','.join('?' * len(ids))}) AND available=1 "
                       "ORDER BY season, episode, air_ts", ids):
        if enqueue(it["id"], origin):
            n += 1
    return n


def retry(download_id: int) -> None:
    # manual retry: fresh set of attempts; sources that failed before are tried last
    db.execute("UPDATE downloads SET status='queued', error=NULL, progress=0, bytes_done=0, started_at=NULL, "
               "finished_at=NULL, attempts=0 WHERE id=? AND status IN ('failed','cancelled')", (download_id,))


def _temp_files(download_id: int) -> list[Path]:
    tmp = Path(settings.get("temp_dir"))
    return [tmp / f"dl-{download_id}.mp4.part", tmp / f"dl-{download_id}.srt.part"]


def remove(download_id: int) -> None:
    cur = db.execute("DELETE FROM downloads WHERE id=? AND status NOT IN ('running')", (download_id,))
    if cur.rowcount:
        for f in _temp_files(download_id):
            f.unlink(missing_ok=True)


def cleanup_temp() -> int:
    """Delete partial files that no queued/running/failed/cancelled download refers to."""
    tmp = Path(settings.get("temp_dir"))
    if not tmp.is_dir():
        return 0
    keep = {r["id"] for r in db.query("SELECT id FROM downloads WHERE status != 'done'")}
    n = 0
    for f in tmp.glob("dl-*.part"):
        m = re.match(r"dl-(\d+)\.", f.name)
        if m and int(m.group(1)) not in keep:
            f.unlink(missing_ok=True)
            n += 1
    return n


# ------------------------------------------------------------------------------- manager
class DownloadManager:
    def __init__(self):
        self._stop = threading.Event()
        self._workers: dict[int, threading.Thread] = {}
        self._cancel: set[int] = set()
        self._procs: dict[int, subprocess.Popen] = {}
        self._lock = threading.Lock()
        self._supervisor: threading.Thread | None = None

    def start(self) -> None:
        # interrupted by a restart: continue, without counting it as a failed attempt
        db.execute("UPDATE downloads SET status='queued', progress=0, attempts=MAX(attempts-1, 0) "
                   "WHERE status='running'")
        self._supervisor = threading.Thread(target=self._supervise, name="dl-supervisor", daemon=True)
        self._supervisor.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for p in self._procs.values():
                p.kill()  # on SIGTERM ffmpeg would first finish the (discarded) file, which can take minutes

    def cancel(self, download_id: int) -> None:
        row = db.query_one("SELECT status FROM downloads WHERE id=?", (download_id,))
        if row and row["status"] == "queued":
            db.execute("UPDATE downloads SET status='cancelled', finished_at=? WHERE id=?",
                       (int(time.time()), download_id))
            return
        with self._lock:
            self._cancel.add(download_id)
            p = self._procs.get(download_id)
            if p:
                p.terminate()

    def _supervise(self) -> None:
        while not self._stop.is_set():
            wanted = max(1, int(settings.get("max_concurrent_downloads") or 1))
            for i in range(wanted):
                t = self._workers.get(i)
                if t is None or not t.is_alive():
                    t = threading.Thread(target=self._work, args=(i,), name=f"dl-worker-{i}", daemon=True)
                    self._workers[i] = t
                    t.start()
            self._stop.wait(5)

    def _claim(self) -> int | None:
        with db.tx() as conn:
            # retries go behind fresh downloads, so one broken stream cannot hold up the queue
            row = conn.execute("SELECT id FROM downloads WHERE status='queued' ORDER BY origin='auto', attempts, id "
                               "LIMIT 1").fetchone()
            if not row:
                return None
            conn.execute("UPDATE downloads SET status='running', started_at=?, attempts=attempts+1, error=NULL "
                         "WHERE id=?", (int(time.time()), row["id"]))
            return row["id"]

    def _work(self, idx: int) -> None:
        while not self._stop.is_set():
            if idx >= max(1, int(settings.get("max_concurrent_downloads") or 1)):
                return  # concurrency was lowered
            try:
                job = self._claim()
            except Exception:
                log.exception("Queue-Fehler")
                job = None
            if job is None:
                self._stop.wait(2)
                continue
            try:
                self._run(job)
            except Cancelled:
                if self._stop.is_set() and job not in self._cancel:
                    return  # shutdown, not cancelled by the user: stays 'running', start() queues it again
                db.execute("UPDATE downloads SET status='cancelled', finished_at=? WHERE id=?",
                           (int(time.time()), job))
                log.info("Download %d abgebrochen", job)
            except Exception as e:  # noqa: BLE001 - report every failure in the UI
                if self._stop.is_set():
                    return
                log.exception("Download %d fehlgeschlagen", job)
                self._failed(job, str(e)[:500] or e.__class__.__name__)
            finally:
                with self._lock:
                    self._cancel.discard(job)
                    self._procs.pop(job, None)

    def _failed(self, job: int, msg: str) -> None:
        """Retry automatically (next time with another source, if any) until MAX_ATTEMPTS, then give up."""
        d = db.query_one("SELECT attempts, url, failed_urls FROM downloads WHERE id=?", (job,))
        failed = [u for u in (d["failed_urls"] or "").split("\n") if u]
        if d["url"] and d["url"] not in failed:
            failed.append(d["url"])
        if d["attempts"] < MAX_ATTEMPTS and "Keine Quelle" not in msg:
            log.info("Download %d: Versuch %d fehlgeschlagen, wird wiederholt", job, d["attempts"])
            db.execute("UPDATE downloads SET status='queued', error=?, failed_urls=?, progress=0, bytes_done=0, "
                       "speed=NULL WHERE id=?",
                       (f"Versuch {d['attempts']} fehlgeschlagen: {msg}", "\n".join(failed), job))
        else:
            db.execute("UPDATE downloads SET status='failed', error=?, failed_urls=?, finished_at=? WHERE id=?",
                       (msg, "\n".join(failed), int(time.time()), job))
            # failed again and again: the auto download must not pick this item up any more (e.g. after the
            # failed entry was removed from the list); a manual download is still possible
            db.execute("UPDATE items SET autodl_skip=1 WHERE id=(SELECT item_id FROM downloads WHERE id=?)", (job,))

    # --------------------------------------------------------------------------- one job
    def _check_cancel(self, job: int) -> None:
        if job in self._cancel or self._stop.is_set():
            raise Cancelled()

    def _run(self, job: int) -> None:
        d = db.query_one("SELECT * FROM downloads WHERE id=?", (job,))
        item_id = d["item_id"]
        failed = {u for u in (d["failed_urls"] or "").split("\n") if u}
        # retry: another source/quality if there is one, otherwise the same again
        src = select_source(item_id, exclude=failed) or select_source(item_id)
        if not src:
            raise RuntimeError("Keine Quelle verfügbar")
        final = target_path(item_id)
        db.execute("UPDATE downloads SET url=?, quality=?, target_path=? WHERE id=?",
                   (src["url"], f"{src['quality']} · {src['channel']}", str(final), job))

        if final.exists() and final.stat().st_size > 0:
            log.info("Bereits vorhanden: %s", final)
            self._finish(job, item_id, final, note="Datei war bereits vorhanden")
            return

        tmp_dir = Path(settings.get("temp_dir"))
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = tmp_dir / f"dl-{job}.mp4.part"
        if d["url"] and d["url"] != src["url"] and tmp.exists():
            tmp.unlink()  # partial file of another source: cannot be resumed with this one
        log.info("Download %d: %s -> %s", job, src["url"], final)

        duration = (db.query_one("SELECT duration FROM items WHERE id=?", (item_id,)) or {"duration": 0})["duration"]
        if ".m3u8" in src["url"]:
            self._ffmpeg(job, src["url"], tmp, duration)
        else:
            self._http(job, src["url"], tmp)

        sub_tmp = None
        if src["sub"] and settings.get("download_subtitles"):
            try:
                r = httpx.get(src["sub"], timeout=30, follow_redirects=True)
                r.raise_for_status()
                srt = subtitles.to_srt(r.text)
                if srt:
                    sub_tmp = tmp_dir / f"dl-{job}.srt.part"
                    sub_tmp.write_text(srt, encoding="utf-8")
            except (httpx.HTTPError, ValueError) as e:
                log.warning("Untertitel für %d nicht geladen: %s", job, e)

        self._check_cancel(job)
        height = probe_height(tmp)
        if height:
            db.execute("UPDATE downloads SET quality=? WHERE id=?", (f"{height}p · {src['channel']}", job))
        final.parent.mkdir(parents=True, exist_ok=True)
        _move_into_place(tmp, final)
        if sub_tmp:
            _move_into_place(sub_tmp, naming.subtitle_path(final))
        self._extra_tracks(job, item_id, final)
        self._finish(job, item_id, final)

    def _extra_tracks(self, job: int, item_id: int, final: Path) -> None:
        """English audio + subtitles right after the download; a failure here never fails the download."""
        if not (settings.get("extra_tracks") or settings.get("download_subtitles")):
            return
        db.execute("UPDATE downloads SET quality=COALESCE(quality,'') || ' · suche Tonspuren' WHERE id=?", (job,))

        def register(proc):
            with self._lock:
                self._procs[job] = proc
        try:
            res = tracks.enrich(item_id, final, on_proc=register)
            if res["added"]:
                log.info("Download %d: ergänzt %s", job, ", ".join(res["added"]))
        except Exception:  # noqa: BLE001
            log.exception("Zusatzspuren für Download %d fehlgeschlagen", job)
        finally:
            db.execute("UPDATE downloads SET quality=REPLACE(quality, ' · suche Tonspuren', '') WHERE id=?", (job,))

    def _finish(self, job: int, item_id: int, final: Path, note: str | None = None) -> None:
        now = int(time.time())
        with db.tx() as conn:
            conn.execute("UPDATE downloads SET status='done', progress=1, finished_at=?, error=? WHERE id=?",
                         (now, note, job))
            conn.execute("UPDATE items SET downloaded_path=?, downloaded_at=?, autodl_skip=0, deleted_at=NULL "
                         "WHERE id=?",
                         (str(final), now, item_id))
        from .importer import refresh_expiry_aggregate
        refresh_expiry_aggregate()
        log.info("Fertig: %s", final)
        plex.scan_path(final.parent)

    def _progress(self, job: int, done: int, total: int | None, speed: float | None, frac: float | None = None):
        if frac is None:
            frac = done / total if total else 0
        db.execute("UPDATE downloads SET bytes_done=?, bytes_total=?, speed=?, progress=? WHERE id=?",
                   (done, total, speed, min(frac, 0.999), job))

    def _http(self, job: int, url: str, tmp: Path) -> None:
        headers = {"User-Agent": "Mozilla/5.0 mediathek-plex/1.0"}
        pos = tmp.stat().st_size if tmp.exists() else 0
        if pos:
            headers["Range"] = f"bytes={pos}-"
        with httpx.stream("GET", url, headers=headers, timeout=httpx.Timeout(30, read=60),
                          follow_redirects=True) as r:
            if r.status_code == 416:  # already complete
                return
            if r.status_code == 200 and pos:
                pos = 0  # server ignores range
            r.raise_for_status()
            length = r.headers.get("content-length")
            total = (int(length) + pos) if length and length.isdigit() else None
            done = pos
            last = time.time()
            last_done = done
            with open(tmp, "ab" if pos else "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last >= 1:
                        self._check_cancel(job)
                        self._progress(job, done, total, (done - last_done) / (now - last))
                        last, last_done = now, done
            if total and done < total:
                raise RuntimeError(f"Download unvollständig ({done}/{total} Bytes)")

    def _ffmpeg(self, job: int, url: str, tmp: Path, duration: int) -> None:
        exe = ffmpeg_bin()
        if not exe:
            raise RuntimeError("ffmpeg nicht gefunden (für HLS-Streams nötig)")
        if tmp.exists():
            tmp.unlink()
        # master playlists list several variants (e.g. ARTE: 432p/1080p/720p in h264 and HEVC);
        # ffmpeg exposes each as a program in playlist order -> map exactly the chosen one
        maps = ["-map", "0:v:0?", "-map", "0:a?"]
        idx = None
        try:
            r = httpx.get(url, timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
            idx = pick_hls_variant(r.text, MAX_HEIGHT.get(settings.get("quality"), 1080)) if r.is_success else None
            if idx is not None:
                maps = ["-map", f"0:p:{idx}:v:0", "-map", f"0:p:{idx}:a?"]
                log.info("HLS-Variante %d gewählt für Download %d", idx, job)
        except httpx.HTTPError as e:
            log.debug("Master-Playlist nicht lesbar (%s), nehme Standard-Mapping", e)
        # several audio tracks (German, audio description, original): German first, English if wanted, no AD
        if len(maps) == 4 and maps[1].startswith("0:p:"):
            row = db.query_one("SELECT i.media_id FROM downloads d JOIN items i ON i.id=d.item_id WHERE d.id=?", (job,))
            orig = tracks.original_language(row["media_id"]) if row else None
            audio = tracks.hls_audio_args(tracks.probe(url), idx, orig, bool(settings.get("extra_tracks")))
            if audio:
                maps = ["-map", f"0:p:{idx}:v:0", *audio]
        cmd = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
               "-user_agent", "Mozilla/5.0 mediathek-plex/1.0",
               "-rw_timeout", "30000000",  # µs: give up on a dead connection instead of waiting forever
               "-i", url, *maps, "-c", "copy", "-bsf:a", "aac_adtstoasc",
               "-movflags", "+faststart", "-f", "mp4", "-progress", "pipe:1", "-nostats", str(tmp)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace")
        with self._lock:
            self._procs[job] = proc
        err_lines: list[str] = []
        t_err = threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True)
        t_err.start()
        last = 0.0
        out_us = 0
        size = 0
        # watchdog: ffmpeg prints nothing while it waits for the network, so the loop below would block;
        # a second thread kills it when no new data arrived for STALL_SECONDS
        state = {"grew": time.time(), "stalled": False, "done": False}

        def watchdog():
            while not state["done"]:
                if time.time() - state["grew"] > STALL_SECONDS and proc.poll() is None:
                    state["stalled"] = True
                    proc.kill()
                    return
                time.sleep(5)
        threading.Thread(target=watchdog, daemon=True, name=f"dl-watchdog-{job}").start()
        for line in proc.stdout:
            k, _, v = line.strip().partition("=")
            if k == "out_time_us" and v.isdigit():
                if int(v) > out_us:
                    state["grew"] = time.time()
                out_us = int(v)
            elif k == "total_size" and v.isdigit():
                if int(v) > size:
                    state["grew"] = time.time()
                size = int(v)
            elif k == "progress" and time.time() - last >= 1:
                last = time.time()
                frac = out_us / (duration * 1e6) if duration else 0
                self._progress(job, size, None, None, frac)
                if job in self._cancel:
                    proc.terminate()
        proc.wait()
        state["done"] = True
        t_err.join(timeout=2)
        self._check_cancel(job)
        if state["stalled"]:
            raise RuntimeError(f"Stream hängt: seit {STALL_SECONDS // 60} Min. keine neuen Daten")
        if proc.returncode != 0:
            msg = " ".join(l.strip() for l in err_lines[-3:]) or f"ffmpeg Exit-Code {proc.returncode}"
            raise RuntimeError(re.sub(r"\s+", " ", msg)[:400])


def _move_into_place(src: Path, final: Path) -> None:
    """Move across filesystems without Plex ever seeing a half-written file:
    copy to a hidden '.name.part' in the target folder, then atomically rename."""
    staging = final.with_name(f".{final.name}.part")
    shutil.move(str(src), str(staging))
    os.replace(staging, final)
    try:
        os.chmod(final, 0o664)
    except OSError:
        pass


def library_roots() -> list[Path]:
    return [Path(d) for d in (settings.get("movies_dir"), settings.get("series_dir")) if d]


def root_online(root: Path) -> bool:
    """A library folder that is missing or empty is most likely an unmounted drive, not a deleted library."""
    try:
        return root.is_dir() and any(root.iterdir())
    except OSError:
        return False


def verify_library() -> int:
    """Forget downloads whose file was deleted from the library.
    Skipped for library folders that are offline (unmounted), otherwise every download would be forgotten."""
    roots = library_roots()
    offline = [r for r in roots if not root_online(r)]
    for r in offline:
        log.warning("Bibliotheksordner leer oder nicht erreichbar (nicht gemountet?): %s – Prüfung übersprungen", r)
    n = 0
    for r in db.query("SELECT id, downloaded_path FROM items WHERE downloaded_path IS NOT NULL"):
        p = Path(r["downloaded_path"])
        if any(p.is_relative_to(o) for o in offline):
            continue
        if not p.exists():
            db.execute("UPDATE items SET downloaded_path=NULL, downloaded_at=NULL WHERE id=?", (r["id"],))
            n += 1
    return n


def _library_index(roots: list[Path]) -> dict[str, Path]:
    """Lower-cased path -> real path of every video file below the library roots."""
    index: dict[str, Path] = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for f in filenames:
                if f.lower().endswith((".mp4", ".mkv", ".m4v")) and not f.startswith("."):
                    p = Path(dirpath) / f
                    index[str(p).lower()] = p
    return index


def _candidates(media, item, ep_idx: int | None, movies_dir: str, series_dir: str) -> list[Path]:
    """Current name first, then names older versions of this program used (s01e01, date/year seasons)."""
    out = [naming.target_for(media, item, movies_dir, series_dir, ep_idx)]
    if naming.is_series(media):
        title = media["tmdb_title"] or media["title"]
        out.append(naming.episode_path(series_dir, title, None, None, item["ep_title"], item["air_ts"]))
        if media["tmdb_title"] and media["tmdb_title"] != media["title"]:
            out.append(naming.episode_path(series_dir, media["title"], None, None, item["ep_title"], item["air_ts"]))
    elif media["tmdb_title"] and media["tmdb_title"] != media["title"]:
        out.append(naming.movie_path(movies_dir, media["title"], media["year"]))
    return out


def rescan_library() -> dict:
    """Find files that are already in the library and mark their items as downloaded again
    (e.g. after the drive was unmounted and the daily check forgot them)."""
    movies_dir, series_dir = settings.get("movies_dir"), settings.get("series_dir")
    roots = [r for r in library_roots() if root_online(r)]
    if not roots:
        return {"Fehler": "Bibliotheksordner leer oder nicht erreichbar"}
    index = _library_index(roots)
    medias = {m["id"]: m for m in db.query("SELECT * FROM media")}
    by_media: dict[int, list] = {}
    for it in db.query("SELECT * FROM items"):
        by_media.setdefault(it["media_id"], []).append(it)
    found = already = 0
    now = int(time.time())
    with db.tx() as conn:
        for mid, items in by_media.items():
            m = medias.get(mid)
            if not m:
                continue
            numbers = episode_numbers(items) if naming.is_series(m) else {}
            for it in items:
                if it["downloaded_path"] and Path(it["downloaded_path"]).exists():
                    already += 1
                    continue
                for cand in _candidates(m, it, numbers.get(it["id"]), movies_dir, series_dir):
                    hit = index.get(str(cand).lower())
                    if hit:
                        conn.execute("UPDATE items SET downloaded_path=?, downloaded_at=COALESCE(downloaded_at, ?) "
                                     "WHERE id=?", (str(hit), now, it["id"]))
                        found += 1
                        break
    log.info("Bibliothek abgeglichen: %d wiedergefunden, %d schon markiert, %d Videodateien", found, already, len(index))
    return {"wiedergefunden": found, "schon markiert": already, "Videodateien": len(index)}


def _remove_empty_dirs(folder: Path, roots: set[Path]) -> None:
    while folder not in roots and folder.parent != folder:
        try:
            folder.rmdir()          # only succeeds when empty
        except OSError:
            return
        folder = folder.parent


def relocate_library() -> int:
    """Move downloads whose path no longer follows the current naming (e.g. after a TMDB match or a naming
    fix) to the right place, subtitles included, and let Plex rescan both folders."""
    roots = set(library_roots())
    moved = 0
    for r in db.query("SELECT id, downloaded_path FROM items WHERE downloaded_path IS NOT NULL"):
        old = Path(r["downloaded_path"])
        try:
            new = target_path(r["id"])
        except Exception as e:  # noqa: BLE001 – one bad row must not stop the run
            log.warning("Zielpfad für Item %s nicht bestimmbar: %s", r["id"], e)
            continue
        if new == old or not old.exists():
            continue
        if new.exists() and not new.samefile(old):
            log.warning("Umbenennen übersprungen, Ziel existiert schon: %s", new)
            continue
        new.parent.mkdir(parents=True, exist_ok=True)
        subs = naming.sidecars(old)
        os.replace(old, new)
        for sub in subs:
            dest = new.with_name(new.stem + sub.name[len(old.stem):])
            if not dest.exists():
                os.replace(sub, dest)
        db.execute("UPDATE items SET downloaded_path=? WHERE id=?", (str(new), r["id"]))
        log.info("Verschoben: %s -> %s", old, new)
        _remove_empty_dirs(old.parent, roots)
        plex.scan_path(old.parent if old.parent.exists() else old.parent.parent)
        plex.scan_path(new.parent)
        moved += 1
    return moved


manager = DownloadManager()
