"""Is a TMDB candidate really the title from the film list?

A similar title alone is not enough: "SWR Junge Opernstars 2025 - Der Film" became "F1 - Der Film", because both
end in "Der Film". So parts of a title only count if they say something on their own, and everything else that is
known (running time, year, broadcast date, documentary or fiction) must not contradict the candidate.
Pure functions, no database or network.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from difflib import SequenceMatcher

from .classify import norm

ARTICLES = frozenset("der die das ein eine the a an le la les".split())
SMALL = ARTICLES | frozenset("und im in am an auf von vom zu zum zur mit den dem des fur of and".split())
# words that say what something is, not which one
GENERIC = SMALL | frozenset(
    "film filme movie spielfilm fernsehfilm kinofilm dokumentarfilm doku dokumentation dokumentationen reportage "
    "serie reihe teil folge episode staffel special spezial extra portrait portrat konzert finale pilot pilotfilm "
    "story geschichte anfang ende neu neue neuen folgen".split())
ROMAN = {"ii": "2", "iii": "3", "iv": "4"}
SEPARATORS = (" - ", " – ", " — ", ": ", ". ")
SAME = 0.98  # at least this: same title apart from a leading article

DOC_GENRES_MOVIE = {99}
DOC_GENRES_TV = {99, 10763, 10764, 10767}  # documentary, news, reality, talk
SLACK_DAYS = 60  # online before TV: TMDB often has the TV date


@dataclass
class Wanted:
    """What the film list says about a title."""
    title: str
    original: str | None = None
    year: int | None = None
    minutes: int | None = None
    aired: int | None = None      # broadcast (timestamp)
    doku: bool = False
    episodes: bool = False        # a programme with its own topic, not a single title
    strict: bool = False          # guess: a single entry of a programme that might be a film


def words(s: str) -> list[str]:
    w = [ROMAN.get(t, t) for t in norm(s).split()]
    return w[1:] if len(w) > 1 and w[0] in ARTICLES else w


def telling(tokens) -> int:
    """Number of words that identify a title ("Der Film" = 0, "Teil 2" = 0, "Seraphim Falls" = 2)."""
    return sum(t not in GENERIC and not t.isdigit() for t in tokens)


def split_title(title: str) -> tuple[str, str] | None:
    """'Seraphim Falls - Gnadenlose Jagd' -> ('Seraphim Falls', 'Gnadenlose Jagd')."""
    hits = [(title.find(s), s) for s in SEPARATORS if title.find(s) > 0]
    if not hits:
        return None
    pos, sep = min(hits)
    return title[:pos].strip(), title[pos + len(sep):].strip()


def same_title(a: str, b: str) -> float:
    """1.0 = same title, SAME = only the article differs, 0.97 = different spelling, 0 = another title."""
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    if wa == wb or "".join(wa) == "".join(wb):
        return 1.0 if norm(a).replace(" ", "") == norm(b).replace(" ", "") else SAME
    rest_a, rest_b = [t for t in wa if t not in wb], [t for t in wb if t not in wa]
    if not telling(t for t in wa if t not in rest_a) and len(wa) > 1:
        return 0.0
    for t in list(rest_a):  # "Mörder" / "Mörders" yes, "Bern" / "Berlin" and "Teil 1" / "Teil 2" no
        twin = next((u for u in rest_b if not t.isdigit() and not u.isdigit()
                     and SequenceMatcher(None, t, u).ratio() >= 0.85), None)
        if twin:
            rest_a.remove(t)
            rest_b.remove(twin)
    return 0.97 if all(t in SMALL or t in ("teil", "vol", "part") for t in rest_a + rest_b) else 0.0


def title_match(w: Wanted, cand: dict, tv: bool = False) -> tuple[float, str, int]:
    """(similarity, how, telling words in common): how = full | part (of our title) |
    longer (ours is part of TMDB's title) | contained | none."""
    ctitles = [c for c in dict.fromkeys((cand.get("title") or cand.get("name"),
                                         cand.get("original_title") or cand.get("original_name"))) if c]
    names = [n for n in (w.title, w.original) if n]
    full = max((same_title(n, c) for n in names for c in ctitles), default=0.0)
    if full:
        return full, "full", telling(words(w.title))
    ours = split_title(w.title) or ()
    if tv:
        ours = ours[:1]  # "Serie - Folge": the episode title is not the name of a show
    for part in ours:
        same = max(same_title(part, c) for c in ctitles) if ctitles and telling(words(part)) else 0
        if same >= SAME:
            return 0.95 * same, "part", telling(words(part))
    for c in ctitles:
        # a show is named by the first part: "Der Anschlag" is not "11.22.63 - Der Anschlag"
        for part in (split_title(c) or ())[:1 if tv else 2]:
            same = max(same_title(part, n) for n in names) if telling(words(part)) else 0
            if same >= SAME:
                return 0.95 * same, "longer", telling(words(part))
    for n in () if tv else names:
        for c in ctitles:
            a, b = sorted((words(n), words(c)), key=len)
            if telling(a) >= 2 and f" {' '.join(a)} " in f" {' '.join(b)} ":
                return 0.9, "contained", telling(a)
    return 0.0, "none", 0


def cand_date(cand: dict) -> str:
    return cand.get("release_date") or cand.get("first_air_date") or ""


def cand_year(cand: dict) -> int | None:
    d = cand_date(cand)
    return int(d[:4]) if d[:4].isdigit() else None


def _genres(cand: dict) -> set[int]:
    return set(cand.get("genre_ids") or ()) | {g["id"] for g in cand.get("genres") or () if g.get("id")}


def runtime_gap(runtime: int | None, minutes: int | None) -> float | None:
    """Difference in minutes; films run 4 % faster on TV (PAL)."""
    if not runtime or not minutes:
        return None
    return min(abs(runtime - minutes), abs(runtime * 0.96 - minutes))


def objection(w: Wanted, cand: dict, tv: bool = False, final: bool = True) -> str | None:
    """Why the candidate cannot be this title; None = plausible.
    final=False: the running time is not known yet (TMDB only gives it with the details)."""
    sim, how, common = title_match(w, cand, tv)
    if not sim:
        return "Titel weicht ab"
    strong = common >= 2
    year = cand_year(cand)
    genres = _genres(cand)
    fiction = bool(w.doku and genres and not genres & (DOC_GENRES_TV if tv else DOC_GENRES_MOVIE))
    # feature films end up as "doku" too (topic "Geschichte"); then a longer title and the running time must agree
    if fiction and (how != "full" or not strong or (tv and not w.episodes)):
        return f"Doku, aber TMDB führt {'eine fiktionale Serie' if tv else 'einen Spielfilm'}"
    if tv and sim < 1 and how == "full" and not strong:
        return "Titel weicht ab"  # "Universum" is not "Das Universum"
    if tv and w.doku and how == "part" and genres and 99 not in genres:
        return "Doku, aber TMDB führt keine Dokureihe"
    if w.aired and w.aired > 86400 * 365:
        try:
            early = (date.fromisoformat(cand_date(cand)) - datetime.fromtimestamp(w.aired).date()).days
        except ValueError:
            early = 0
        if early > SLACK_DAYS:
            return f"lief schon {datetime.fromtimestamp(w.aired):%m/%Y}, TMDB-Titel erst ab {cand_date(cand)[:7]}"
    if tv and how == "longer" and not (w.year and year and abs(w.year - year) <= 2):
        return "zu wenig Übereinstimmung (nur der Titel ähnelt sich)"
    if tv:
        return f"Jahr {w.year}, Serie erst ab {year}" if w.year and year and year > w.year + 1 else None

    diff = abs(w.year - year) if w.year and year else None
    if diff is not None and diff > 2:
        return f"Jahr {w.year} statt {year}"
    if not final:
        return None
    runtime = cand.get("_runtime") or cand.get("runtime")
    gap = runtime_gap(runtime, w.minutes)
    close = gap is not None and gap <= 5
    year_ok = diff is not None and (diff <= 1 or (diff == 2 and close))
    if gap is not None:
        # shortened TV versions are common, but only believable if title and year are right
        if how == "full" and year_ok and not w.strict:
            allowed = max(15, runtime * (1 if w.doku else 0.35))
        elif how in ("part", "longer"):
            allowed = max(15, runtime * 0.2) if diff == 0 else 10
        else:
            allowed = max(15, runtime * 0.15)
        if gap > allowed:
            return f"Laufzeit {w.minutes} statt {runtime} Min."
    if fiction and not (close and (year_ok or common >= 3)):
        return "Doku, aber TMDB führt einen Spielfilm"
    known = int(cand.get("vote_count") or 0) >= 100
    if w.strict:
        ok = how == "full" and gap is not None and (year_ok or (close and diff is None))
    elif how == "full":
        # without a year, the shorter the title the closer the running time has to be ("Mein Vietnam", "Verloren")
        ok = year_ok or close or (diff is None and (
            common >= 3 or (strong and not w.doku and (gap is None or gap <= 10))
            # ZDF and ARTE often show the same documentary in 44 and 52 minutes
            or (strong and 99 in genres and gap is not None and gap <= 10)
            or (known and not w.doku and gap is not None and gap <= 10)))
    elif how in ("part", "longer"):
        # 45, 52 and 90 minutes are standard TV slots and prove little ("Che Guevara", "Billy Kuckuck - Mutterliebe");
        # other lengths do ("Memento – Kultfilm von Christopher Nolan")
        telling_length = common >= 3 or (w.minutes or 0) >= (75 if w.doku or strong else 95)
        ok = (year_ok and (gap is not None or strong)) or (close and diff is None and telling_length)
    else:
        ok = year_ok and gap is not None
    return None if ok else "zu wenig Übereinstimmung (nur der Titel ähnelt sich)"
