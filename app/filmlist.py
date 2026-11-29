"""Download and stream-parse the MediathekView film list (Filmliste-akt.xz).

Format: one big JSON object with *duplicate* keys:
  {"Filmliste": [meta...], "Filmliste": [column names...], "X": [...], "X": [...], ...}
Empty "Sender"/"Thema" mean "same as previous entry". "Url Klein"/"Url HD" are stored
relative to "Url" as "<offset>|<suffix>" (= Url[:offset] + suffix).
"""
from __future__ import annotations

import json
import logging
import lzma
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator

import httpx

from .config import config

log = logging.getLogger(__name__)

FILMLIST_URL = "https://liste.mediathekview.de/Filmliste-akt.xz"
USER_AGENT = "mediathek-plex/1.0"


@dataclass(slots=True)
class Entry:
    channel: str
    topic: str
    title: str
    ts: int | None
    duration: int          # seconds
    size_mb: int | None
    description: str
    url: str
    website: str
    url_sub: str
    url_low: str
    url_hd: str
    geo: str


def download_filmlist(url: str = FILMLIST_URL, force: bool = False) -> tuple[Path, bool]:
    """Download the list if it changed. Returns (path, changed)."""
    target = config.data_dir / "Filmliste-akt.xz"
    etag_file = target.with_suffix(".etag")
    headers = {"User-Agent": USER_AGENT}
    if target.exists() and etag_file.exists() and not force:
        headers["If-None-Match"] = etag_file.read_text().strip()
    tmp = target.with_suffix(".part")
    with httpx.stream("GET", url, headers=headers, timeout=60, follow_redirects=True) as r:
        if r.status_code == 304:
            log.info("Filmliste unverändert (ETag)")
            return target, False
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
        etag = r.headers.get("etag")
    tmp.replace(target)
    if etag:
        etag_file.write_text(etag)
    log.info("Filmliste heruntergeladen: %.1f MB", target.stat().st_size / 1e6)
    return target, True


def _expand(base: str, rel: str) -> str:
    if not rel:
        return ""
    if "|" in rel:
        off, _, suffix = rel.partition("|")
        try:
            return base[: int(off)] + suffix
        except ValueError:
            return ""
    return rel


def _duration(s: str) -> int:
    try:
        h, m, sec = s.split(":")
        return int(h) * 3600 + int(m) * 60 + int(sec)
    except ValueError:
        return 0


def _timestamp(datum_l: str, datum: str, zeit: str) -> int | None:
    if datum_l and datum_l.isdigit():
        return int(datum_l)
    if datum:
        try:
            return int(datetime.strptime(f"{datum} {zeit or '00:00:00'}", "%d.%m.%Y %H:%M:%S").timestamp())
        except (ValueError, OSError, OverflowError):
            return None
    return None


def iter_raw(path: Path, chunk_chars: int = 4 << 20) -> Iterator[list[str]]:
    """Yield raw "X" arrays from the xz file without loading it fully into memory."""
    dec = json.JSONDecoder()
    marker = '"X":'
    with lzma.open(path, "rt", encoding="utf-8", errors="replace") as f:
        buf = ""
        pos = 0
        eof = False
        while True:
            idx = buf.find(marker, pos)
            if idx == -1:
                if eof:
                    return
                buf = buf[max(pos, len(buf) - len(marker)):]
                pos = 0
                chunk = f.read(chunk_chars)
                if not chunk:
                    eof = True
                buf += chunk
                continue
            try:
                arr, end = dec.raw_decode(buf, idx + len(marker))
            except json.JSONDecodeError:
                if eof:
                    return
                buf = buf[idx:]
                pos = 0
                chunk = f.read(chunk_chars)
                if not chunk:
                    eof = True
                buf += chunk
                continue
            pos = end
            if len(buf) > 4 * chunk_chars and pos > chunk_chars:
                buf = buf[pos:]
                pos = 0
            yield arr


def iter_entries(path: Path) -> Iterator[Entry]:
    channel = topic = ""
    for a in iter_raw(path):
        if len(a) < 19:
            continue
        channel = a[0] or channel
        topic = a[1] or topic
        url = a[8]
        try:
            size = int(a[6]) if a[6] else None
        except ValueError:
            size = None
        yield Entry(
            channel=channel,
            topic=topic,
            title=a[2],
            ts=_timestamp(a[16], a[3], a[4]),
            duration=_duration(a[5]),
            size_mb=size,
            description=a[7],
            url=url,
            website=a[9],
            url_sub=a[10],
            url_low=_expand(url, a[12]),
            url_hd=_expand(url, a[14]),
            geo=a[18],
        )
