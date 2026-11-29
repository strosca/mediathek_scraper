"""Convert broadcaster subtitles (EBU-TT/TTML XML, WebVTT) to SRT."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET


def _fmt(sec: float) -> str:
    if sec < 0:
        sec = 0
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ttml_time(v: str, frame_rate: float, tick_rate: float) -> float:
    v = v.strip()
    if v.endswith("ms"):
        return float(v[:-2]) / 1000
    if v.endswith("s"):
        return float(v[:-1])
    if v.endswith("t"):
        return float(v[:-1]) / tick_rate
    parts = v.split(":")
    if len(parts) == 4:  # hh:mm:ss:frames
        h, m, s, f = parts
        return int(h) * 3600 + int(m) * 60 + int(s) + int(f) / frame_rate
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    return float(v)


def _text(el) -> str:
    out = []
    if el.text:
        out.append(el.text)
    for child in el:
        tag = child.tag.split("}")[-1]
        if tag == "br":
            out.append("\n")
        else:
            out.append(_text(child))
        if child.tail:
            out.append(child.tail)
    return "".join(out)


def ttml_to_srt(data: str) -> str:
    data = re.sub(r"^﻿", "", data)
    root = ET.fromstring(data.encode("utf-8"))
    frame_rate, tick_rate = 25.0, 10_000_000.0
    for k, v in root.attrib.items():
        if k.endswith("frameRate"):
            frame_rate = float(v)
        elif k.endswith("tickRate"):
            tick_rate = float(v)
    cues = []
    for p in root.iter():
        if p.tag.split("}")[-1] != "p" or "begin" not in p.attrib:
            continue
        try:
            start = _ttml_time(p.attrib["begin"], frame_rate, tick_rate)
            if "end" in p.attrib:
                end = _ttml_time(p.attrib["end"], frame_rate, tick_rate)
            else:
                end = start + _ttml_time(p.attrib.get("dur", "3s"), frame_rate, tick_rate)
        except ValueError:
            continue
        text = "\n".join(line.strip() for line in _text(p).splitlines() if line.strip())
        if text:
            cues.append((start, end, text))
    cues.sort()
    # ARD (EBU-TT) uses broadcast timecode starting at 10:00:00 -> shift to 0
    if cues and cues[0][0] >= 9.9 * 3600:
        cues = [(s - 36000, e - 36000, t) for s, e, t in cues]
    return "".join(f"{i}\n{_fmt(s)} --> {_fmt(e)}\n{t}\n\n" for i, (s, e, t) in enumerate(cues, 1))


_VTT_TIME = re.compile(r"((?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d+:)?\d{2}:\d{2}[.,]\d{3})")


def _vtt_sec(v: str) -> float:
    parts = v.replace(",", ".").split(":")
    if len(parts) == 2:
        parts.insert(0, "0")
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])


def vtt_to_srt(data: str) -> str:
    blocks = re.split(r"\r?\n\r?\n", data.replace("﻿", ""))
    out, n = [], 0
    for b in blocks:
        lines = b.strip().splitlines()
        for i, line in enumerate(lines):
            m = _VTT_TIME.search(line)
            if m:
                text = "\n".join(re.sub(r"<[^>]+>", "", t) for t in lines[i + 1:]).strip()
                if text:
                    n += 1
                    out.append(f"{n}\n{_fmt(_vtt_sec(m.group(1)))} --> {_fmt(_vtt_sec(m.group(2)))}\n{text}\n\n")
                break
    return "".join(out)


def to_srt(data: str) -> str | None:
    head = data.lstrip("﻿ \r\n")[:200]
    if head.startswith("WEBVTT"):
        return vtt_to_srt(data) or None
    if head.startswith("<"):
        try:
            return ttml_to_srt(data) or None
        except ET.ParseError:
            return None
    if _VTT_TIME.search(data[:2000]) and "-->" in data:
        return vtt_to_srt(data) or None  # SRT itself passes through vtt parser fine
    return None
