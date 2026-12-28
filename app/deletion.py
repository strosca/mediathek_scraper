"""Delete downloaded films, episodes and whole series from the library folders.

Only the files recorded for an item are touched (video plus its subtitles), then folders that became empty.
Deleted items stay in the catalogue and can be downloaded again by hand; the auto download leaves them alone."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from . import catalog, db, downloader, naming, plex

log = logging.getLogger(__name__)


def _marks(ids) -> str:
    return ",".join("?" * len(ids))


def _rows(item_ids: list[int]) -> list:
    return db.query(f"SELECT id, downloaded_path, available FROM items WHERE id IN ({_marks(item_ids)}) "
                    "AND downloaded_path IS NOT NULL", item_ids)


def title_items(media_ids: list[int]) -> list[int]:
    return [r["id"] for r in db.query(f"SELECT id FROM items WHERE media_id IN ({_marks(media_ids)})", media_ids)]


def _active_downloads(media_ids: list[int]) -> list[int]:
    return [r["id"] for r in db.query(
        "SELECT d.id FROM downloads d JOIN items i ON i.id=d.item_id "
        f"WHERE i.media_id IN ({_marks(media_ids)}) AND d.status IN ('queued','running')", media_ids)]


def preview(item_ids: list[int], media_ids: list[int] | None = None) -> dict:
    """What the confirmation dialog shows: number of files, their size, how many cannot be downloaded again."""
    rows = _rows(item_ids)
    size = 0
    for p in {r["downloaded_path"] for r in rows}:
        try:
            size += Path(p).stat().st_size
        except OSError:
            pass
    return {"files": len({r["downloaded_path"] for r in rows}), "bytes": size,
            "gone": sum(not r["available"] for r in rows),
            "active": len(_active_downloads(media_ids)) if media_ids else 0}


def _delete_file(video: Path, roots: list[Path]) -> int:
    """Remove one video with its subtitles and return the bytes freed. Raises OSError if the video is still there."""
    root = next((r for r in roots if video.is_relative_to(r)), None)
    try:
        subs = naming.sidecars(video)
        size = video.stat().st_size
        video.unlink()
    except FileNotFoundError:
        # an unmounted drive looks the same as a deleted file: do not forget the download in that case
        if root and not downloader.root_online(root):
            raise OSError("Bibliotheksordner nicht erreichbar (Platte nicht eingehängt?)") from None
        subs, size = naming.sidecars(video), 0
    for sub in subs:
        try:
            sub.unlink(missing_ok=True)
        except OSError as e:
            log.warning("Untertitel nicht gelöscht: %s (%s)", sub, e)
    if root:
        downloader._remove_empty_dirs(video.parent, set(roots))
    return size


def delete_items(item_ids: list[int]) -> dict:
    """Delete the files of these items. An item whose file could not be removed stays "in Plex"."""
    roots = downloader.library_roots()
    res = {"files": 0, "bytes": 0, "errors": []}
    folders = set()
    for path in sorted({r["downloaded_path"] for r in _rows(item_ids)}):
        try:
            res["bytes"] += _delete_file(Path(path), roots)
        except OSError as e:
            log.warning("Löschen fehlgeschlagen: %s (%s)", path, e)
            res["errors"].append(e.strerror or str(e))
            continue
        res["files"] += 1
        folders.add(Path(path).parent)
        log.info("Gelöscht: %s", path)
        with db.tx() as conn:
            # several items can point to the same file (same film in two entries)
            conn.execute("DELETE FROM downloads WHERE status='done' AND item_id IN "
                         "(SELECT id FROM items WHERE downloaded_path=?)", (path,))
            conn.execute("UPDATE items SET downloaded_path=NULL, downloaded_at=NULL, audio_langs=NULL, sub_langs=NULL, "
                         "tracks_checked_at=NULL, deleted_at=? WHERE downloaded_path=?", (int(time.time()), path))
    if res["files"]:
        from .importer import refresh_expiry_aggregate
        refresh_expiry_aggregate()
        catalog.forget("library_stats")
        for folder in {_existing(f) for f in folders}:
            plex.scan_path(folder)
    return res


def _existing(folder: Path) -> Path:
    while not folder.is_dir() and folder.parent != folder:
        folder = folder.parent
    return folder


def delete_title(media_ids: list[int]) -> dict:
    """Delete everything downloaded of a title, cancel what is still being loaded and keep the auto download
    from fetching the title (or new episodes of it) again."""
    for d in _active_downloads(media_ids):
        downloader.manager.cancel(d)
    res = delete_items(title_items(media_ids))
    if res["files"]:
        db.execute(f"UPDATE media SET deleted_at=? WHERE id IN ({_marks(media_ids)})",
                   (int(time.time()), *media_ids))
    return res
