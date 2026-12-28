"""Extra languages for downloaded videos: English audio track and German/English subtitles.

Plex only plays audio tracks that are inside the video file (there is no sidecar audio), so an English
track is remuxed into the MP4 – stream copy, no re-encoding. Subtitles are stored next to the video as
`<name>.de.srt` / `<name>.en.srt`, which Plex picks up on its own.

Where English audio can come from:
1. HLS master playlists of the item's sources: alternate audio renditions (EXT-X-MEDIA TYPE=AUDIO,
   e.g. LANGUAGE="en" or NAME="Originalton" for an English-language film). Same timeline as the video.
2. An original-version source of the same item (variant "ov"): English when its title says so
   ("Englische Originalfassung") or, for a plain "OV"/"OmU", when TMDB lists English as original language.
   It is a separate recording, so it is only used when its running time matches the downloaded video –
   otherwise the track would drift out of sync.
Subtitles: url_sub of the sources (German), SUBTITLES renditions in HLS masters (WebVTT segments, read directly
because ffmpeg does not expose them).
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin

import httpx

from . import apis, db, settings, subtitles

log = logging.getLogger(__name__)

UA = "Mozilla/5.0 mediathek-plex/1.0"
LANGS = {"de": ("deu", "Deutsch"), "en": ("eng", "English")}
_LANG_ALIASES = {
    "de": "de", "deu": "de", "ger": "de", "german": "de", "deutsch": "de",
    "en": "en", "eng": "en", "english": "en", "englisch": "en",
}
# audio description / sign language / simple language: never used as a language track
_AD_RE = re.compile(r"audiodeskription|audio ?descri|\bAD\b|hörfassung|hoerfassung|describes-video|"
                    r"klare sprache|leichte sprache", re.I)
_ORIGINAL_RE = re.compile(r"original|\bOV\b|\bOmU\b", re.I)
SYNC_TOLERANCE = 10.0         # seconds a separate OV recording may differ from the video in total length
MAX_MASTERS = 3               # HLS master playlists probed per item
PROBE_TIMEOUT = 120
MUX_TIMEOUT = 4 * 3600


def norm_lang(value: str | None) -> str | None:
    """'eng', 'en-GB', 'English' -> 'en'; unknown -> None."""
    if not value:
        return None
    v = str(value).strip().lower().replace("_", "-").split("-")[0]
    return _LANG_ALIASES.get(v)


# ------------------------------------------------------------------------------------- ffprobe
_remote_cache: dict[str, dict | None] = {}


def probe(target: str | Path, timeout: int = PROBE_TIMEOUT) -> dict | None:
    """ffprobe streams + format as dict (None if ffprobe is missing or the input cannot be read).
    Remote inputs are cached for the current enrich() call (masters are probed for audio and subtitles)."""
    key = str(target)
    if key.startswith("http") and key in _remote_cache:
        return _remote_cache[key]
    info = _probe(target, timeout)
    if key.startswith("http"):
        _remote_cache[key] = info
    return info


def _probe(target: str | Path, timeout: int) -> dict | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    cmd = [exe, "-v", "error", "-show_streams", "-show_format", "-show_programs", "-of", "json"]
    if str(target).startswith("http"):
        cmd += ["-user_agent", UA, "-rw_timeout", "30000000"]
    try:
        out = subprocess.run([*cmd, str(target)], capture_output=True, text=True, timeout=timeout)
        return json.loads(out.stdout) if out.returncode == 0 and out.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _tags(st: dict) -> dict:
    return {k.lower(): v for k, v in (st.get("tags") or {}).items()}


def _label(st: dict) -> str:
    t = _tags(st)
    return " ".join(filter(None, [t.get("title"), t.get("comment"), t.get("name"), t.get("handler_name")]))


def stream_lang(st: dict, original_language: str | None = None) -> str | None:
    """Language of an audio/subtitle stream: language tag, else its name ("English", "Originalton" + TMDB)."""
    t = _tags(st)
    lang = norm_lang(t.get("language"))
    if lang:
        return lang
    label = _label(st)
    for word in re.findall(r"[A-Za-zäöü]+", label):
        if norm_lang(word):
            return norm_lang(word)
    if original_language and _ORIGINAL_RE.search(label):
        return norm_lang(original_language)
    return None


def is_ad(st: dict) -> bool:
    return bool(_AD_RE.search(_label(st))) or bool((st.get("disposition") or {}).get("visual_impaired"))


def duration(info: dict | None) -> float | None:
    try:
        return float(info["format"]["duration"])
    except (TypeError, KeyError, ValueError):
        return None


def file_langs(info: dict | None) -> list[str]:
    """Audio languages present in a local file. Untagged tracks count as German (the downloaded version)."""
    out = []
    for st in (info or {}).get("streams", []):
        if st.get("codec_type") == "audio" and not is_ad(st):
            out.append(stream_lang(st) or "de")
    return out


def program_audio(info: dict | None, program: int | None, orig_lang: str | None = None) -> list[dict]:
    """Audio streams of one HLS program (variant) in ffmpeg's order: [{"index", "lang", "ad"}]."""
    progs = (info or {}).get("programs") or []
    if program is not None and 0 <= program < len(progs):
        streams = progs[program].get("streams") or []
    else:
        streams = (info or {}).get("streams") or []
    return [{"index": st["index"], "lang": stream_lang(st, orig_lang), "ad": is_ad(st)}
            for st in streams if st.get("codec_type") == "audio"]


def hls_audio_args(info: dict | None, program: int | None, orig_lang: str | None, with_english: bool) -> list[str] | None:
    """ffmpeg -map/-metadata arguments for the audio of an HLS download: the German track (no audio
    description) first and as default, English second if wanted. HLS language codes ("de") get lost in MP4,
    so the tracks are tagged with ISO 639-2 codes. None = nothing to choose (keep ffmpeg's default mapping)."""
    audio = [a for a in program_audio(info, program, orig_lang) if not a["ad"]]
    if not audio:
        return None
    de = next((a for a in audio if a["lang"] == "de"), None) or next((a for a in audio if a["lang"] is None), None)
    if de is None:
        return None  # no German track recognisable – leave it to ffmpeg
    chosen = [(de, "de")]
    en = next((a for a in audio if a["lang"] == "en" and a is not de), None)
    if with_english and en:
        chosen.append((en, "en"))
    args: list[str] = []
    for a, _ in chosen:
        args += ["-map", f"0:{a['index']}"]
    for i, (_, lang) in enumerate(chosen):
        code3, title = LANGS[lang]
        args += [f"-metadata:s:a:{i}", f"language={code3}", f"-metadata:s:a:{i}", f"handler_name={title}",
                 f"-disposition:a:{i}", "default" if i == 0 else "0"]
    return args


# ------------------------------------------------------------------------------------- sources
def original_language(media_id: int) -> str | None:
    """TMDB original language of a title (stored once, looked up via the cached TMDB details)."""
    m = db.query_one("SELECT original_language, tmdb_id, tmdb_type FROM media WHERE id=?", (media_id,))
    if not m:
        return None
    if m["original_language"]:
        return m["original_language"]
    if not (m["tmdb_id"] and m["tmdb_type"] and apis.tmdb_configured()):
        return None
    try:
        lang = apis.tmdb_details(m["tmdb_type"], m["tmdb_id"]).get("original_language") or None
    except Exception as e:  # noqa: BLE001 – missing metadata must not break a download
        log.debug("TMDB-Originalsprache für %s nicht abrufbar: %s", media_id, e)
        return None
    if lang:
        db.execute("UPDATE media SET original_language=? WHERE id=?", (lang, media_id))
    return lang


def _hls_masters(sources) -> list[str]:
    seen: list[str] = []
    for s in sorted(sources, key=lambda s: s["variant"] != ""):  # German version first
        for f in ("url_hd", "url", "url_low"):
            u = s[f]
            if u and ".m3u8" in u and u not in seen:
                seen.append(u)
    return seen[:MAX_MASTERS]


def _ov_url(s) -> str | None:
    # only the audio is used, but progressive MP4 has to be read completely: the SD file is the compromise
    return s["url"] or s["url_hd"] or s["url_low"]


def find_audio(item_id: int, lang: str, ref_duration: float | None, orig_lang: str | None) -> dict | None:
    """Best input for an audio track in `lang`: {"url", "index", "why"} or None."""
    sources = db.query("SELECT * FROM sources WHERE item_id=?", (item_id,))
    # 1) alternate renditions in the HLS masters (same timeline as the video)
    for url in _hls_masters(sources):
        info = probe(url)
        for st in (info or {}).get("streams", []):
            if st.get("codec_type") == "audio" and not is_ad(st) and stream_lang(st, orig_lang) == lang:
                return {"url": url, "index": st["index"], "why": "HLS-Tonspur"}
    # 2) original-version sources in that language with a matching running time
    for s in sources:
        if s["variant"] != "ov":
            continue
        src_lang = norm_lang(s["lang"]) or (norm_lang(orig_lang) if not s["lang"] else None)
        url = _ov_url(s)
        if src_lang != lang or not url:
            continue
        if ".m3u8" in url and url in _hls_masters(sources):
            continue  # already probed above
        info = probe(url)
        audio = [st for st in (info or {}).get("streams", []) if st.get("codec_type") == "audio" and not is_ad(st)]
        if not audio:
            continue
        d = duration(info) or s["duration"]
        if ref_duration and d and abs(d - ref_duration) > max(SYNC_TOLERANCE, ref_duration * 0.002):
            log.info("OV für Item %d übersprungen: Laufzeit %.0f s statt %.0f s", item_id, d, ref_duration)
            continue
        best = next((st for st in audio if stream_lang(st) == lang), audio[0])
        return {"url": url, "index": best["index"], "why": f"OV ({s['channel']})"}
    return None


_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _read_text(url: str) -> str:
    if url.startswith("http"):
        r = httpx.get(url, timeout=30, follow_redirects=True, headers={"User-Agent": UA})
        r.raise_for_status()
        return r.text
    return Path(url).read_text(encoding="utf-8", errors="replace")


def _resolve(base: str, ref: str) -> str:
    if ref.startswith("http") or not base.startswith("http") and Path(ref).is_absolute():
        return ref
    return urljoin(base, ref) if base.startswith("http") else str(Path(base).parent / ref)


def hls_subtitles(master: str) -> list[dict]:
    """SUBTITLES renditions of an HLS master (ffmpeg does not expose them as streams)."""
    try:
        text = _read_text(master)
    except (httpx.HTTPError, OSError) as e:
        log.debug("Master %s nicht lesbar: %s", master, e)
        return []
    out = []
    for line in text.splitlines():
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        a = {k: v.strip('"') for k, v in _ATTR_RE.findall(line[len("#EXT-X-MEDIA:"):])}
        if a.get("TYPE") != "SUBTITLES" or not a.get("URI") or a.get("FORCED", "NO").upper() == "YES":
            continue
        lang = norm_lang(a.get("LANGUAGE")) or next(
            (norm_lang(w) for w in re.findall(r"[A-Za-zäöü]+", a.get("NAME", "")) if norm_lang(w)), None)
        out.append({"lang": lang, "uri": _resolve(master, a["URI"]), "name": a.get("NAME", "")})
    return out


_MAP_RE = re.compile(r"X-TIMESTAMP-MAP=([^\r\n]+)")


def hls_vtt_to_srt(playlist: str, start_time: float = 0.0) -> str | None:
    """Download all WebVTT segments of a subtitle playlist and join them into one SRT.
    Cue times follow X-TIMESTAMP-MAP (MPEG-TS clock) and are shifted to the video's start."""
    segs = [_resolve(playlist, l.strip()) for l in _read_text(playlist).splitlines()
            if l.strip() and not l.startswith("#")]
    cues, seen = [], set()
    for seg in segs:
        data = _read_text(seg)
        offset = 0.0
        m = _MAP_RE.search(data[:500])
        if m:
            parts = dict(p.split(":", 1) for p in m.group(1).split(",") if ":" in p)
            try:
                offset = int(parts.get("MPEGTS", "0")) / 90000 - subtitles._vtt_sec(parts.get("LOCAL", "00:00:00.000"))
                offset -= start_time
            except ValueError:
                offset = 0.0
        for block in re.split(r"\r?\n\r?\n", data):
            lines = block.strip().splitlines()
            for i, line in enumerate(lines):
                t = subtitles._VTT_TIME.search(line)
                if not t:
                    continue
                text = "\n".join(re.sub(r"<[^>]+>", "", x) for x in lines[i + 1:]).strip()
                a, b = subtitles._vtt_sec(t.group(1)) + offset, subtitles._vtt_sec(t.group(2)) + offset
                key = (round(a, 2), round(b, 2), text)
                if text and b > 0 and key not in seen:  # cues spanning two segments are repeated in both
                    seen.add(key)
                    cues.append((max(a, 0.0), b, text))
                break
    cues.sort()
    return "".join(f"{n}\n{subtitles._fmt(a)} --> {subtitles._fmt(b)}\n{t}\n\n"
                   for n, (a, b, t) in enumerate(cues, 1)) or None


def find_subtitle(item_id: int, lang: str, orig_lang: str | None) -> tuple | None:
    """('http', url) for a subtitle file, ('hls', master, playlist) for an HLS rendition, or None."""
    sources = db.query("SELECT * FROM sources WHERE item_id=?", (item_id,))
    if lang == "de":
        # url_sub of the German version; OmU sources carry German subtitles too
        for s in sorted(sources, key=lambda s: s["variant"] != ""):
            if s["url_sub"]:
                return ("http", s["url_sub"])
    for url in _hls_masters(sources):
        for r in hls_subtitles(url):
            if r["lang"] == lang:
                return ("hls", url, r["uri"])
    return None


# ------------------------------------------------------------------------------------- ffmpeg
def _run(cmd: list[str], timeout: int, on_proc: Callable | None) -> tuple[int, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace")
    if on_proc:
        on_proc(proc)
    try:
        _, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err = proc.communicate()
        return -1, "Zeitüberschreitung"
    return proc.returncode, (err or "")[-500:]


def mux_audio(video: Path, src: dict, lang: str, out: Path, info: dict, on_proc: Callable | None = None) -> bool:
    """Write `video` + one extra audio track from src into `out` (stream copy). Existing untagged
    audio tracks are tagged German, the new one gets its language and a title; German stays default."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    n_audio = sum(1 for st in info["streams"] if st.get("codec_type") == "audio")
    code3, title = LANGS[lang]
    cmd = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(video)]
    if src["url"].startswith("http"):
        cmd += ["-user_agent", UA, "-rw_timeout", "30000000"]
    cmd += ["-i", src["url"], "-map", "0", "-map", f"1:{src['index']}", "-c", "copy",
            f"-bsf:a:{n_audio}", "aac_adtstoasc"]
    for i, st in enumerate(s for s in info["streams"] if s.get("codec_type") == "audio"):
        if not norm_lang(_tags(st).get("language")):
            cmd += [f"-metadata:s:a:{i}", "language=deu"]
        cmd += [f"-disposition:a:{i}", "default" if i == 0 else "0"]
    # MP4 stores a track name only as handler name; Plex shows it next to the language
    cmd += [f"-metadata:s:a:{n_audio}", f"language={code3}", f"-metadata:s:a:{n_audio}", f"title={title}",
            f"-metadata:s:a:{n_audio}", f"handler_name={title}",
            f"-disposition:a:{n_audio}", "0", "-movflags", "+faststart", "-f", "mp4", str(out)]
    code, err = _run(cmd, MUX_TIMEOUT, on_proc)
    if code != 0:
        log.warning("Tonspur %s für %s nicht ergänzt: %s", lang, video.name, err.strip() or code)
        out.unlink(missing_ok=True)
        return False
    # sanity check: one audio track more, same length (an aborted stream would be shorter)
    new = probe(out)
    n_new = sum(1 for st in (new or {}).get("streams", []) if st.get("codec_type") == "audio")
    d_old, d_new = duration(info), duration(new)
    if n_new != n_audio + 1 or (d_old and d_new and abs(d_new - d_old) > max(5.0, d_old * 0.01)):
        log.warning("Tonspur %s für %s verworfen: Ergebnis unplausibel (%d Spuren, %s s)", lang, video.name,
                    n_new, d_new)
        out.unlink(missing_ok=True)
        return False
    return True


def fetch_subtitle(found: tuple) -> str | None:
    """SRT text for a subtitle found by find_subtitle()."""
    try:
        if found[0] == "http":
            return subtitles.to_srt(_read_text(found[1]))
        start = 0.0
        info = probe(found[1])
        try:
            start = float((info or {}).get("format", {}).get("start_time") or 0)
        except ValueError:
            pass
        return hls_vtt_to_srt(found[2], start)
    except (httpx.HTTPError, ValueError, OSError) as e:
        log.warning("Untertitel nicht geladen (%s): %s", found[1], e)
        return None


def sub_path(video: Path, lang: str) -> Path:
    return video.with_suffix(f".{lang}.srt")


def retag_old_hls(item_id: int, video: Path, info: dict, orig: str | None, on_proc: Callable | None) -> bool:
    """Earlier HLS downloads copied every audio track of the variant without usable language tags
    (German, audio description, English all "unknown"). Re-derive the order from the master playlist and
    rewrite the file with German + English only, properly tagged. Only when the track count matches exactly."""
    from .downloader import MAX_HEIGHT, _move_into_place, pick_hls_variant
    audio = [st for st in info.get("streams", []) if st.get("codec_type") == "audio"]
    if len(audio) < 2 or any(norm_lang(_tags(st).get("language")) for st in audio):
        return False
    sources = db.query("SELECT * FROM sources WHERE item_id=?", (item_id,))
    for master in _hls_masters(sources):
        try:
            idx = pick_hls_variant(_read_text(master), MAX_HEIGHT.get(settings.get("quality"), 1080))
        except (httpx.HTTPError, OSError):
            continue
        prog = program_audio(probe(master), idx, orig)
        if len(prog) != len(audio):
            continue
        keep = [(i, a["lang"] or "de") for i, a in enumerate(prog) if not a["ad"] and (a["lang"] or "de") in LANGS]
        keep = [k for n, k in enumerate(keep) if k[1] not in [x[1] for x in keep[:n]]]  # one track per language
        if not keep or keep[0][1] != "de":
            return False
        exe = shutil.which("ffmpeg")
        out = Path(settings.get("temp_dir")) / f"tracks-{item_id}.retag.mp4.part"
        out.parent.mkdir(parents=True, exist_ok=True)
        cmd = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(video), "-map", "0:v"]
        for i, _ in keep:
            cmd += ["-map", f"0:a:{i}"]
        for n, (_, lang) in enumerate(keep):
            code3, title = LANGS[lang]
            cmd += [f"-metadata:s:a:{n}", f"language={code3}", f"-metadata:s:a:{n}", f"handler_name={title}",
                    f"-disposition:a:{n}", "default" if n == 0 else "0"]
        cmd += ["-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(out)]
        code, err = _run(cmd, MUX_TIMEOUT, on_proc)
        if code != 0:
            log.warning("Tonspuren von %s nicht neu markiert: %s", video.name, err.strip() or code)
            out.unlink(missing_ok=True)
            return False
        _move_into_place(out, video)
        log.info("Tonspuren von %s neu markiert: %s", video.name, ", ".join(l for _, l in keep))
        return True
    return False


# ------------------------------------------------------------------------------------- main entry
def enrich(item_id: int, video: Path, on_proc: Callable | None = None) -> dict:
    """Add what is missing to a downloaded video (in place): English audio, German/English subtitles.
    Never raises for missing material; returns what the file has afterwards and what was added."""
    from .downloader import _move_into_place  # late import: downloader imports this module

    want_audio = bool(settings.get("extra_tracks"))
    want_subs = bool(settings.get("download_subtitles"))
    res = {"audio": [], "subs": [], "added": []}
    _remote_cache.clear()
    if not video.exists():
        return res
    item = db.query_one("SELECT media_id FROM items WHERE id=?", (item_id,))
    orig = original_language(item["media_id"]) if item else None
    info = probe(video)
    if info and retag_old_hls(item_id, video, info, orig, on_proc):
        info = probe(video)
        res["added"].append("Spuren markiert")
    res["audio"] = file_langs(info)

    if want_audio and info and "en" not in res["audio"]:
        src = find_audio(item_id, "en", duration(info), orig)
        if src:
            tmp_dir = Path(settings.get("temp_dir"))
            tmp_dir.mkdir(parents=True, exist_ok=True)
            out = tmp_dir / f"tracks-{item_id}.mp4.part"
            log.info("Englische Tonspur für %s aus %s", video.name, src["why"])
            if mux_audio(video, src, "en", out, info, on_proc):
                if not video.exists():  # deleted in the meantime: do not bring it back
                    out.unlink(missing_ok=True)
                    return res
                _move_into_place(out, video)
                res["audio"].append("en")
                res["added"].append("Ton EN")

    sub_langs = (["de"] if want_subs else []) + (["en"] if want_audio else [])
    for lang in sub_langs:
        path = sub_path(video, lang)
        if not path.exists():
            found = find_subtitle(item_id, lang, orig)
            srt = fetch_subtitle(found) if found else None
            if srt and video.exists():
                staging = Path(settings.get("temp_dir")) / f"tracks-{item_id}.{lang}.srt.part"
                staging.parent.mkdir(parents=True, exist_ok=True)
                staging.write_text(srt, encoding="utf-8")
                _move_into_place(staging, path)
                res["added"].append(f"UT {lang.upper()}")
    res["subs"] = [lang for lang in LANGS if sub_path(video, lang).exists()]
    db.execute("UPDATE items SET audio_langs=?, sub_langs=?, tracks_checked_at=? WHERE id=?",
               (",".join(dict.fromkeys(res["audio"])), ",".join(res["subs"]), int(time.time()), item_id))
    return res


def missing_sql() -> str:
    """Downloaded items that still lack something the settings ask for."""
    conds = []
    if settings.get("extra_tracks"):
        conds += ["COALESCE(audio_langs,'') NOT LIKE '%en%'", "COALESCE(sub_langs,'') NOT LIKE '%en%'"]
    if settings.get("download_subtitles"):
        conds.append("COALESCE(sub_langs,'') NOT LIKE '%de%'")
    return "(" + " OR ".join(conds) + ")" if conds else "0"


def check_library(limit: int | None = None) -> dict:
    """Manual job: look for extra tracks for everything already downloaded."""
    rows = db.query(f"SELECT id, downloaded_path FROM items WHERE downloaded_path IS NOT NULL AND {missing_sql()} "
                    "ORDER BY downloaded_at DESC" + (f" LIMIT {int(limit)}" if limit else ""))
    stats = {"geprüft": 0, "Ton EN": 0, "Untertitel": 0, "neu markiert": 0}
    for r in rows:
        p = Path(r["downloaded_path"])
        if not p.exists():
            continue
        res = enrich(r["id"], p)
        stats["geprüft"] += 1
        stats["Ton EN"] += "Ton EN" in res["added"]
        stats["Untertitel"] += sum(a.startswith("UT") for a in res["added"])
        stats["neu markiert"] += "Spuren markiert" in res["added"]
        if res["added"]:
            from . import plex
            plex.scan_path(p.parent)
    return stats
