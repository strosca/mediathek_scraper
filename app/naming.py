"""Plex naming convention.

Movies:  <movies>/Titel (Jahr)/Titel (Jahr).mp4
Series:  <series>/Serie/Season 01/Serie - S01E03 - Folgentitel.mp4
         Episodes without any number are numbered by air date after the numbered ones of season 1
         (ep_index, see downloader.episode_index) – no year/date seasons, Plex wants SxxEyy.
Subtitles sit next to the video with the same name: Serie - S01E03 - Folgentitel.de.srt
Extra audio tracks are muxed into the MP4 (Plex has no sidecar audio).

An episode number without a season ("Folge 2", "(2/3)" – typical for mini series) goes to season 1.
The date-based name below is only a last resort when no index is known.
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
        name = f"{show_s} - S{season:02d}E{episode:02d}{title_part}.mp4"
    else:
        d = datetime.fromtimestamp(air_ts) if air_ts else datetime.now()
        folder = f"Season {d.year}"
        name = f"{show_s} - {d:%Y-%m-%d}{title_part}.mp4"
    return Path(series_dir) / show_s / folder / name


def is_series(media) -> bool:
    """A series in Plex. An episode imported as a single documentary/film but matched to a TMDB show belongs to
    that show (otherwise all episodes would get the same "Show (Year)" movie path and overwrite each other)."""
    if media["kind"] == "serie":
        return True
    return bool("tmdb_type" in media.keys() and media["tmdb_type"] == "tv" and media["tmdb_title"])


def target_for(media, item, movies_dir: str, series_dir: str, ep_index: int | None = None) -> Path:
    """media/item: sqlite rows (or dicts) from the media/items tables.
    ep_index: running number for an episode without any episode number (season 1)."""
    title = media["tmdb_title"] or media["title"]
    if is_series(media):
        season = item["tmdb_season"] if item["tmdb_season"] is not None else item["season"]
        episode = item["tmdb_episode"] if item["tmdb_episode"] is not None else item["episode"]
        if episode is None and ep_index is not None:
            season, episode = 1, ep_index
        if episode is None:
            season = None
        elif season is None:
            season = 1
        ep_title = item["ep_title"]
        if not ep_title and media["kind"] != "serie":  # "Vietnam - Déjà vu" -> "Déjà vu"
            ep_title = re.sub(rf"^{re.escape(title)}\s*[-–:]\s*", "", item["title"] or "", flags=re.I) or None
        return episode_path(series_dir, title, season, episode, ep_title, item["air_ts"])
    year = media["tmdb_year"] or media["year"]
    return movie_path(movies_dir, title, year)


def subtitle_path(video: Path) -> Path:
    return video.with_suffix(".de.srt")


def sidecars(video: Path) -> list[Path]:
    """Files that belong to a video: 'Name.de.srt', 'Name.en.srt', ..."""
    if not video.parent.is_dir():
        return []
    prefix = video.stem + "."
    return [f for f in video.parent.iterdir()
            if f.is_file() and f != video and f.name.startswith(prefix) and f.suffix.lower() == ".srt"]
