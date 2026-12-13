"""Plex naming convention.

Movies:  <movies>/Titel (Jahr)/Titel (Jahr).mp4
Series:  <series>/Serie/Season 01/Serie - s01e03 - Folgentitel.mp4
         <series>/Serie/Season 2026/Serie - 2026-11-29 - Folgentitel.mp4   (no season/episode known)
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from pathlib import Path

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe(name: str, max_len: int = 120) -> str:
    name = unicodedata.normalize("NFC", name or "")
    name = name.replace(": ", " - ").replace(":", "-").replace("/", "-")
    name = _BAD.sub("", name)
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    if len(name) > max_len:
        name = name[:max_len].rsplit(" ", 1)[0].rstrip(" .-")
    return name or "Unbenannt"


def movie_path(movies_dir: str, title: str, year: int | None) -> Path:
    base = safe(title) + (f" ({year})" if year else "")
    return Path(movies_dir) / base / f"{base}.mp4"


def episode_path(series_dir: str, show: str, season: int | None, episode: int | None,
                 ep_title: str | None, air_ts: int | None) -> Path:
    show_s = safe(show)
    title_part = f" - {safe(ep_title, 90)}" if ep_title and ep_title.strip() and ep_title.strip() != show else ""
    if season is not None and episode is not None:
        folder = f"Season {season:02d}"
        name = f"{show_s} - s{season:02d}e{episode:02d}{title_part}.mp4"
    else:
        d = datetime.fromtimestamp(air_ts) if air_ts else datetime.now()
        folder = f"Season {d.year}"
        name = f"{show_s} - {d:%Y-%m-%d}{title_part}.mp4"
    return Path(series_dir) / show_s / folder / name


def target_for(media, item, movies_dir: str, series_dir: str) -> Path:
    """media/item: sqlite rows (or dicts) from the media/items tables."""
    title = media["tmdb_title"] or media["title"]
    # an episode imported as a single documentary/film but matched to a TMDB show belongs to that show in Plex
    # (otherwise all episodes would get the same "Show (Year)" movie path and overwrite each other)
    tv = "tmdb_type" in media.keys() and media["tmdb_type"] == "tv" and media["tmdb_title"]
    if media["kind"] == "serie" or tv:
        season = item["tmdb_season"] if item["tmdb_season"] is not None else item["season"]
        episode = item["tmdb_episode"] if item["tmdb_episode"] is not None else item["episode"]
        if season is None or episode is None:
            season = episode = None
        ep_title = item["ep_title"]
        if not ep_title and media["kind"] != "serie":  # "Vietnam - Déjà vu" -> "Déjà vu"
            ep_title = re.sub(rf"^{re.escape(title)}\s*[-–:]\s*", "", item["title"] or "", flags=re.I) or None
        return episode_path(series_dir, title, season, episode, ep_title, item["air_ts"])
    year = media["tmdb_year"] or media["year"]
    return movie_path(movies_dir, title, year)


def subtitle_path(video: Path) -> Path:
    return video.with_suffix(".de.srt")
