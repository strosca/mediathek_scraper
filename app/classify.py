"""Decide whether a film list entry is a feature film, a documentary or a series episode.

The film list has no reliable type field, so this is a set of heuristics tuned on the real list:
  * titles with episode markers ("(S01/E05)", "Staffel 2, Folge 4", "(3/6)", "Folge 12") -> episode
  * descriptions starting with "Spielfilm Deutschland 2021", "Fernsehfilm Österreich 2017", ...
    or a film collection topic ("Filme im Ersten", "Spielfilm", ...) -> film
    (a named topic like "Tatort" with a fiction entry -> episode of that series)
  * documentary topics/descriptions -> doku
Audio description, sign language, trailers and the configured topic blacklist are dropped.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime

from .filmlist import Entry

# --- variants that are dropped completely -----------------------------------------------
DROP_RE = re.compile(
    r"audiodeskription|\(ad\)|hörfassung|hoerfassung|gebärdensprache|\(dgs\)|\bdgs\b|"
    r"trailer|teaser|making[- ]of|\bvorschau\b|\bausschnitt|\bclip\b|\bhighlights?\b|"
    r"klare sprache|leichte sprache",
    re.I,
)
# always dropped by topic; the rest of DROP_RE only if the topic is not a film collection
# ("Spielfilm-Highlights" yes, "Super League - Highlights" no)
DROP_TOPIC_RE = re.compile(
    r"audiodeskription|\(ad\)|hörfassung|hoerfassung|gebärdensprache|\(dgs\)|\bdgs\b|"
    r"trailer|teaser|making[- ]of|klare sprache|leichte sprache",
    re.I,
)
# daily shows: "heute journal vom 6. Dezember 2022", "Sendung vom 24.05.2025"
DAILY_RE = re.compile(r"\b(?:vom|am)\s+\d{1,2}\.\s?(?:\d{1,2}\.|[a-zä]+)\s?\d{2,4}\b", re.I)

# --- variants that are kept but deprioritised -------------------------------------------
OV_RE = re.compile(r"\s*\((?:[^)]*\b(?:originalversion|originalfassung|OV|OmU|OmdU|englisch\w*|english|französisch\w*|"
                   r"italienisch\w*|spanisch\w*|dänisch\w*|schwedisch\w*|norwegisch\w*)\b[^)]*)\)", re.I)
_OV_LANGS = [(re.compile(r"englisch|english|\bengl\b", re.I), "en"),
             (re.compile(r"französisch|french|franz\b", re.I), "fr"),
             (re.compile(r"italienisch", re.I), "it"), (re.compile(r"spanisch", re.I), "es"),
             (re.compile(r"dänisch", re.I), "da"), (re.compile(r"schwedisch", re.I), "sv"),
             (re.compile(r"norwegisch", re.I), "no")]


def ov_language(title: str) -> str:
    """Language named in an original-version marker ("(Englische Originalfassung)" -> 'en'); '' = unknown."""
    m = OV_RE.search(title or "")
    if not m:
        return ""
    return next((code for rx, code in _OV_LANGS if rx.search(m.group(0))), "")


UT_RE = re.compile(r"\s*\((?:mit untertitel\w*|UT|untertitelt)\)", re.I)
NOISE_RE = re.compile(r"\s*(?:\|\s*(?:film|spielfilm|doku|dokumentation)\b.*$|"
                      r"\s[-–]\s(?:spielfilm|fernsehfilm|film|kinofilm)$|\((?:kinofilm|spielfilm|fernsehfilm)\))", re.I)

# --- episode markers ---------------------------------------------------------------------
SE_RE = re.compile(r"\(?\bS(\d{1,4})\s?/\s?E(\d{1,4})\b\)?", re.I)
STAFFEL_FOLGE_RE = re.compile(r"\(?\s*Staffel\s*(\d{1,3}),?\s*(?:Folge|Episode)\s*(\d{1,4})\s*\)?", re.I)
PART_RE = re.compile(r"\((\d{1,3})\s?/\s?(\d{1,3})\)")
STAFFEL_RE = re.compile(r"\s*[-–(]?\s*\bStaffel\s(\d{1,3})\)?", re.I)
FOLGE_RE = re.compile(r"(?:^|\s|\|)\s*(?:Folge|Episode|Teil)\s(\d{1,4})\b\s*:?", re.I)
DATE_SUFFIX_RE = re.compile(r"\s*[·•]\s*\d{1,2}\.\d{1,2}\.\d{2,4}")
# "Donna Leon (11) – Endstation Venedig", "Der Irland-Krimi (10): Zerrissene Seelen"
NUM_PAREN_RE = re.compile(r"^(.+?)\s\((\d{1,3})\)\s*(?:[-–:]\s*(.+))?$")
# 3sat: "Seraphim Falls - Gnadenlose Jagd - Spielfilm, USA 2006"
TITLE_GENRE_SUFFIX_RE = re.compile(
    r"\s[-–]\s(Spielfilm|Fernsehfilm|Kinofilm|Film|Komödie|Tragikomödie|Drama|Thriller|Krimi|"
    r"Dokumentarfilm|Dokumentation|Animationsfilm|Western|Liebesfilm|Psychothriller|Kriminalfilm)"
    r"\b(?:,?\s[^,]{2,60}?)??(?:,?\s((?:19|20)\d{2}))?\s*$", re.I)
DOC_GENRE_RE = re.compile(r"^(?:dokumentarfilm|dokumentation)$", re.I)
# cinema releases: fiction in a named topic is then a film of a film series
# ("James Bond 007 - In tödlicher Mission - Spielfilm, Großbritannien 1981"), not an episode like Tatort
KINO_RE = re.compile(r"\b(?:spielfilm|kinofilm)\b", re.I)

# --- type hints --------------------------------------------------------------------------
FILM_DESC_RE = re.compile(
    # "Der Film über SWR Junge Opernstars 2025" is a documentary about 2025, not a film from 2025
    r"^\s*(?:\w+\s){0,2}?(?:Spielfilm|Fernsehfilm|Kinofilm|Film(?!\s+(?:über|zeigt|begleitet|porträtiert|dokumentiert)\b)|Komödie|Tragikomödie|Drama|Thriller|"
    r"Krimi|Kriminalfilm|Animationsfilm|Zeichentrickfilm|Liebesfilm|Western|Abenteuerfilm|Actionfilm|"
    r"Horrorfilm|Fantasyfilm|Science-Fiction-Film|Musikfilm|Familienfilm|Heimatfilm|Märchenfilm|"
    r"Kinderfilm|Jugendfilm|Historienfilm|Mystery-?Thriller|Psychothriller|Liebeskomödie|Romanze)"
    r"\b[,]?\s[^.\n]{0,80}?\b((?:19|20)\d{2})\b",
    re.I,
)
FILM_TOPIC_RE = re.compile(
    r"\bfilm|filme\b|spielfilm|fernsehfilm|kino\b|herzkino|krimi und thriller|krimis im|"
    r"komödie im|filmmittwoch|filmdebüt|fernsehfilme", re.I)
DOC_TOPIC_RE = re.compile(
    r"doku|dokumentation|dokumentarfilm|reportage|terra x|universum|expedition|erlebnis erde|"
    r"\bnatur\b|geschichte|wissen|planet|history|zdfinfo|37 grad|wildnis|tiere|sterne|"
    r"die story|exclusiv im ersten|weltspiegel|\bwild\b|entdeck", re.I)
DOC_DESC_RE = re.compile(r"^\s*(?:\w+\s)?(?:Dokumentation|Dokumentarfilm|Doku|Dokureihe|Dokuserie|"
                         r"Reportage|Naturdokumentation|Dokudrama|"
                         r"Film\s+(?:über|begleitet|porträtiert|dokumentiert))\b", re.I)
# collection topics: the series name is not the topic but must come from the title
CONTAINER_RE = re.compile(
    r"\bfilm|filme|kino|serien|doku|dokumentation|dokumentar|reportage|fernsehfilm|spielfilm|"
    r"herzkino|krimi und thriller|krimis im|komödie im|kabarett|reihe|natur$|^geschichte$|^wissen$|"
    r"^reise$|^politik und gesellschaft$", re.I)

YEAR_GENERIC_RE = re.compile(
    r"\b(?:Deutschland|USA|Frankreich|Großbritannien|GB|Österreich|Schweiz|Italien|Spanien|Dänemark|"
    r"Schweden|Norwegen|Finnland|Kanada|Belgien|Niederlande|Polen|Tschechien|Irland|Australien|"
    r"Japan|Island|Luxemburg|Ungarn|Israel|Türkei|Argentinien|Mexiko|Südkorea|China|Indien|BRD|DDR)"
    r"(?:\s?[/,]\s?[A-ZÄÖÜ][\wäöüß]+)*\s((?:19|20)\d{2})\b")
ORIG_TITLE_RE = re.compile(r"\b(?:Originaltitel|OT)\s*[:]\s*[\"„“]?([^\"“”\n(),;]{2,80})", re.I)


def norm(s: str) -> str:
    """Normalise a title for keys and comparisons."""
    s = s.lower().replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"&", " und ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


@dataclass(slots=True)
class Candidate:
    kind: str             # film | doku | serie
    is_doku: bool
    name: str             # film title or series name
    ep_title: str | None
    season: int | None
    episode: int | None
    year: int | None
    orig_title: str | None
    variant: str          # '' | ov | ut
    named_topic: bool     # series derived from a named topic (e.g. "Tatort")
    entry: Entry
    weak: bool = False    # no type hint at all: only kept as extra source of a film found elsewhere

    @property
    def media_key(self) -> str:
        return ("s:" if self.kind == "serie" else "m:") + norm(self.name)

    def item_key(self) -> str:
        if self.kind != "serie":
            return self.media_key
        base = self.media_key
        if self.season is not None and self.episode is not None:
            return f"{base}|s{self.season}e{self.episode}"
        if self.ep_title and norm(self.ep_title):
            return f"{base}|t:{norm(self.ep_title)}"
        if self.episode is not None:
            return f"{base}|e{self.episode}"
        if self.entry.ts:
            return f"{base}|d:{datetime.fromtimestamp(self.entry.ts):%Y-%m-%d}"
        return f"{base}|u:{norm(self.entry.url)[-40:]}"


class Classifier:
    def __init__(self, *, min_film: int, min_episode: int, min_doku: int,
                 disabled_channels: list[str], exclude_topics: list[str]):
        self.min_film = min_film * 60
        self.min_episode = min_episode * 60
        self.min_doku = min_doku * 60
        self.min_any = min(self.min_film, self.min_episode, self.min_doku)
        self.disabled = {c.lower() for c in disabled_channels}
        pats = [p for p in exclude_topics if p.strip()]
        self.exclude = re.compile("|".join(f"(?:{p})" for p in pats), re.I) if pats else None

    @classmethod
    def from_settings(cls) -> "Classifier":
        from . import settings
        return cls(min_film=int(settings.get("min_film_minutes")),
                   min_episode=int(settings.get("min_episode_minutes")),
                   min_doku=int(settings.get("min_doku_minutes")),
                   disabled_channels=settings.get("disabled_channels"),
                   exclude_topics=settings.get("exclude_topics"))

    def classify(self, e: Entry) -> Candidate | None:
        if e.duration < self.min_any or not e.url:
            return None
        if e.channel.lower() in self.disabled:
            return None
        if DROP_RE.search(e.title) or DROP_TOPIC_RE.search(e.topic) or \
                (DROP_RE.search(e.topic) and not FILM_TOPIC_RE.search(e.topic)):
            return None
        if self.exclude and self.exclude.search(e.topic):
            return None

        title = e.title.strip()
        variant = ""
        if OV_RE.search(title):
            variant = "ov"
            title = OV_RE.sub("", title)
        if UT_RE.search(title):
            variant = variant or "ut"
            title = UT_RE.sub("", title)
        title = NOISE_RE.sub("", title).strip()
        suffix_year = None
        suffix_genre = ""
        m = TITLE_GENRE_SUFFIX_RE.search(title)
        if m:
            suffix_genre = m.group(1)
            suffix_year = int(m.group(2)) if m.group(2) else None
            title = title[: m.start()].strip()
        if not title:
            return None

        desc = e.description or ""
        topic = e.topic.strip()
        container = bool(CONTAINER_RE.search(topic))
        film_desc = FILM_DESC_RE.match(desc)
        suffix_doc = bool(DOC_GENRE_RE.match(suffix_genre))
        # a bare "Film" suffix is no hint: 3sat docs read "Nikola Tesla - Film von Martin Becker"
        suffix_fiction = bool(suffix_genre) and not suffix_doc and suffix_genre.lower() != "film"
        filmish = bool(film_desc) or bool(FILM_TOPIC_RE.search(topic)) or suffix_fiction
        docish = bool(DOC_TOPIC_RE.search(topic) or DOC_DESC_RE.match(desc)) or suffix_doc
        # only the 3sat title suffix: ARD describes its crime series as "Spielfilm Deutschland 2021" too
        kino = bool(KINO_RE.search(suffix_genre))
        if DAILY_RE.search(title) and not filmish:
            return None

        year = suffix_year
        if year:
            pass
        elif film_desc:
            year = int(film_desc.group(1))
        else:
            m = YEAR_GENERIC_RE.search(desc[:200])
            if m:
                year = int(m.group(1))
        m = ORIG_TITLE_RE.search(desc)
        orig_title = m.group(1).strip() if m else None

        ep = parse_episode(title)
        if ep["marked"] and ep["season"] and ep["season"] >= 1900 and container:
            # "Einzeldokus" numbered by year (S2024/E11): standalone titles, not a series
            ep["marked"] = False
            name = ep["clean"]
            if e.duration < (self.min_film if filmish else self.min_doku):
                return None
            return Candidate("film" if filmish and not docish else "doku", docish, name, None, None, None,
                             year, orig_title, variant, False, e)
        if not ep["marked"]:
            mn = NUM_PAREN_RE.match(title)
            if mn and (filmish or not container):
                ep.update(marked=True, episode=int(mn.group(2)), series_hint=mn.group(1).strip(),
                          rest=(mn.group(3) or "").strip() or None, clean=(mn.group(3) or mn.group(1)).strip())
        if ep["marked"]:
            if e.duration < self.min_episode:
                return None
            if container or norm(topic) == norm(ep["series_hint"] or "") or not topic:
                name, ep_title = ep["series_hint"], ep["rest"]
                if not name:
                    # collection topic without explicit series name: "Serie - Folgentitel"
                    parts = re.split(r"\s[-–]\s|:\s", ep["clean"], maxsplit=1)
                    name = parts[0]
                    ep_title = parts[1] if len(parts) > 1 else None
                named = False
            else:
                name = topic
                ep_title = strip_topic(ep["clean"], topic)
                named = True
            if not name:
                return None
            return Candidate("serie", docish and not filmish, name, ep_title or None, ep["season"],
                             ep["episode"], year, orig_title, variant, named, e)

        if filmish:
            if not container and topic and norm(topic) != norm(title) and not kino:
                # fiction in a named topic: crime series like Tatort, Polizeiruf 110, ...
                # ("Tatort: Der Mörder in mir" or just "Der Mörder in mir" in topic "Tatort")
                if e.duration < self.min_episode:
                    return None
                return Candidate("serie", False, topic, strip_topic(ep["clean"], topic) or title, None, None,
                                 year, orig_title, variant, True, e)
            if e.duration < self.min_film:
                return None
            return Candidate("film", False, title, None, None, None, year, orig_title, variant, False, e)

        if docish:
            if e.duration < self.min_doku:
                return None
            return Candidate("doku", True, title, None, None, None, year, orig_title, variant, False, e)
        if e.duration >= self.min_film:
            # 3sat "James Bond 007 - Goldfinger" (topic "James Bond 007", plot-only description): kept only
            # if the same title is a film elsewhere in the list (importer.collect)
            return Candidate("film", False, title, None, None, None, year, orig_title, variant, False, e, weak=True)
        return None


def strip_topic(title: str, topic: str) -> str:
    """'Rätselhafte Rituale - Mysterien des Altertums' (topic 'Mysterien des Altertums') -> 'Rätselhafte Rituale'."""
    t = title
    if topic:
        esc = re.escape(topic)
        t = re.sub(rf"\s*[-–:|]\s*{esc}\s*$", "", t, flags=re.I)
        t = re.sub(rf"^\s*{esc}\s*[-–:|]\s*", "", t, flags=re.I)
    return t.strip(" -–:|·")


def parse_episode(title: str) -> dict:
    """Extract season/episode markers. Returns season, episode, clean title, series_hint, rest."""
    season = episode = None
    marked = False
    t = DATE_SUFFIX_RE.sub("", title)
    series_hint = None
    rest = None

    m = SE_RE.search(t)
    if m:
        season, episode, marked = int(m.group(1)), int(m.group(2)), True
        t = (t[: m.start()] + " " + t[m.end():]).strip()
    m = STAFFEL_FOLGE_RE.search(t)
    if m:
        if season is None:
            season, episode = int(m.group(1)), int(m.group(2))
        marked = True
        t = (t[: m.start()] + " " + t[m.end():]).strip()

    # "Name - Staffel 2 (3/6) - Folgentitel"
    ms = STAFFEL_RE.search(t)
    mp = PART_RE.search(t)
    if ms:
        series_hint = t[: ms.start()].strip(" -–:|")
        if season is None:
            season = int(ms.group(1))
        marked = True
        after = t[ms.end():]
        mp2 = PART_RE.search(after)
        if mp2:
            if episode is None:
                episode = int(mp2.group(1))
            after = after[: mp2.start()] + after[mp2.end():]
        rest = after.strip(" -–:|")
        t = (series_hint + (" - " + rest if rest else "")).strip()
    elif mp:
        if episode is None:
            episode = int(mp.group(1))
        marked = True
        before = t[: mp.start()].strip(" -–:|")
        after = t[mp.end():].strip(" -–:|")
        if after:
            series_hint, rest = before, after
        elif ": " in before:
            series_hint, rest = (x.strip() for x in before.split(": ", 1))
        else:
            series_hint, rest = before, None
        t = (before + (" - " + after if after else "")).strip()

    mf = FOLGE_RE.search(t)
    if mf:
        if episode is None:
            episode = int(mf.group(1))
        marked = True
        t = (t[: mf.start()] + " " + t[mf.end():]).strip(" -–:|")
    t = re.sub(r"\s*\|\s*$", "", t)
    t = re.sub(r"\(\s*\)", "", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -–:|·")
    if season is not None and season > 3000:
        season = None
    if series_hint is None and marked:
        series_hint = None
    return {"season": season, "episode": episode, "marked": marked, "clean": t,
            "series_hint": series_hint, "rest": rest if rest is not None else (t if series_hint is None else None)}
