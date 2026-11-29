"""Optional Plex integration: trigger a (partial) library scan after a download."""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

from . import settings

log = logging.getLogger(__name__)


def configured() -> bool:
    return bool(settings.get("plex_url") and settings.get("plex_token"))


def _get(path: str, params: dict | None = None, url: str | None = None, token: str | None = None) -> httpx.Response:
    base = (url or settings.get("plex_url")).rstrip("/")
    params = dict(params or {})
    params["X-Plex-Token"] = token or settings.get("plex_token")
    r = httpx.get(base + path, params=params, timeout=10, verify=False,
                  headers={"Accept": "application/xml"})
    r.raise_for_status()
    return r


def sections(url: str | None = None, token: str | None = None) -> list[dict]:
    r = _get("/library/sections", url=url, token=token)
    root = ET.fromstring(r.content)
    out = []
    for d in root.findall("Directory"):
        out.append({"key": d.get("key"), "title": d.get("title"), "type": d.get("type"),
                    "locations": [loc.get("path") for loc in d.findall("Location")]})
    return out


def scan_path(path: Path) -> bool:
    """Refresh the library section that contains `path` (only that folder)."""
    if not configured():
        return False
    target = str(path).replace("\\", "/").rstrip("/")
    try:
        for s in sections():
            for loc in s["locations"]:
                loc_n = (loc or "").replace("\\", "/").rstrip("/")
                if loc_n and (target == loc_n or target.startswith(loc_n + "/")):
                    _get(f"/library/sections/{s['key']}/refresh", {"path": str(path)})
                    log.info("Plex-Scan ausgelöst: %s (%s)", s["title"], path)
                    return True
        log.warning("Keine Plex-Bibliothek enthält %s – Scan übersprungen", path)
    except (httpx.HTTPError, ET.ParseError) as e:
        log.warning("Plex-Scan fehlgeschlagen: %s", e)
    return False
