"""Automatic highlight detection for ytclip.

Methods
  heatmap   YouTube's "Most replayed" graph (no download needed, best signal)
  audio     loudest / most energetic stretches of the audio track
  keywords  every moment a word or phrase is said (uses captions/auto-captions)
  chapters  one clip per chapter (trimmed to the clip length)
  auto      heatmap if the video has one, otherwise audio
"""
from __future__ import annotations

import math
import re
import subprocess
import tempfile
from array import array
from pathlib import Path

import yt_dlp

METHODS = ["auto", "heatmap", "audio", "keywords", "chapters"]


def _log(msg: str, log=print):
    if log:
        log(msg)


# ---------------------------------------------------------------- picking
def pick_windows(series: list[tuple[float, float]], step: float, length: float, count: int,
                 total: float, min_gap: float = 5.0) -> list[tuple[float, float, float]]:
    """Given an evenly spaced score series [(t, score)], return up to `count`
    non-overlapping windows (start, end, score) of `length` seconds with the
    highest average score, sorted by start time."""
    if not series or total <= 0:
        return []
    length = min(length, total)
    width = max(1, round(length / step))
    vals = [v for _, v in series]
    # prefix sums for O(1) window means
    pre = [0.0]
    for v in vals:
        pre.append(pre[-1] + v)
    cands = []
    for i in range(0, max(1, len(vals) - width + 1)):
        j = min(len(vals), i + width)
        cands.append(((pre[j] - pre[i]) / (j - i), series[i][0]))
    cands.sort(reverse=True)
    picked: list[tuple[float, float, float]] = []
    for score, start in cands:
        start = max(0.0, min(start, total - length))
        end = start + length
        if all(end + min_gap <= s or start >= e + min_gap for s, e, _ in picked):
            picked.append((start, end, score))
            if len(picked) >= count:
                break
    return sorted(picked)


# ---------------------------------------------------------------- heatmap
def from_heatmap(info: dict, count: int, length: float, log=print) -> list[dict]:
    hm = info.get("heatmap") or []
    if not hm:
        return []
    total = float(info.get("duration") or hm[-1]["end_time"])
    step = (hm[-1]["end_time"] - hm[0]["start_time"]) / len(hm)
    series = [(p["start_time"], float(p["value"])) for p in hm]
    picks = pick_windows(series, step, length, count, total)
    _log(f"   found {len(picks)} highlight(s) from 'Most replayed' data", log)
    return [{"start": s, "end": e, "name": f"replayed_{i}", "score": round(sc * 100)}
            for i, (s, e, sc) in enumerate(picks, 1)]


# ---------------------------------------------------------------- audio
def _download_audio(url: str, tmp: Path, ydl_opts: dict) -> Path:
    opts = {**ydl_opts, "format": "bestaudio/best", "outtmpl": str(tmp / "audio.%(ext)s")}
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    files = [f for f in tmp.glob("audio.*") if not f.name.endswith(".part")]
    if not files:
        raise RuntimeError("audio download produced no file")
    return files[0]


def loudness_series(path: Path, step: float = 0.5, rate: int = 8000) -> list[tuple[float, float]]:
    """Decode audio to mono PCM with ffmpeg and return [(t, loudness_dB)] buckets."""
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
                             "-ar", str(rate), "-f", "s16le", "-"], stdout=subprocess.PIPE)
    per = int(rate * step)
    out, t = [], 0.0
    while True:
        buf = proc.stdout.read(per * 2)
        if len(buf) < 4:
            break
        a = array("h")
        a.frombytes(buf[: len(buf) // 2 * 2])
        rms = math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0
        out.append((t, 20 * math.log10(rms + 1.0)))  # dB-ish, >= 0
        t += step
    proc.wait()
    return out


def from_audio(source: str | Path, info: dict, count: int, length: float,
               ydl_opts: dict, log=print) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="ytclip_audio_") as tmp:
        p = Path(source)
        if not p.is_file():
            _log("   downloading audio for loudness analysis...", log)
            p = _download_audio(str(source), Path(tmp), ydl_opts)
        _log("   analysing audio...", log)
        series = loudness_series(p)
    if not series:
        return []
    total = float(info.get("duration") or series[-1][0])
    # emphasise sustained energy relative to the video's typical level
    base = sorted(v for _, v in series)[len(series) // 2]
    series = [(t, max(0.0, v - base)) for t, v in series]
    picks = pick_windows(series, 0.5, length, count, total)
    _log(f"   found {len(picks)} loud/energetic section(s)", log)
    return [{"start": s, "end": e, "name": f"highlight_{i}", "score": round(sc, 1)}
            for i, (s, e, sc) in enumerate(picks, 1)]


# ---------------------------------------------------------------- keywords
_VTT_TIME = re.compile(r"(\d+:)?(\d+):(\d+\.\d+)\s+-->\s+(\d+:)?(\d+):(\d+\.\d+)")


def _t(h, m, s) -> float:
    return int((h or "0:")[:-1]) * 3600 + int(m) * 60 + float(s)


def parse_vtt(text: str) -> list[tuple[float, float, str]]:
    cues, cur = [], None
    for line in text.splitlines():
        m = _VTT_TIME.search(line)
        if m:
            cur = [_t(*m.group(1, 2, 3)), _t(*m.group(4, 5, 6)), []]
            cues.append(cur)
        elif cur is not None and line.strip():
            cur[2].append(re.sub(r"<[^>]+>", "", line).strip())
        elif not line.strip():
            cur = None
    return [(s, e, " ".join(t)) for s, e, t in cues]


def pick_caption_track(info: dict, lang: str) -> tuple[str, bool] | None:
    """Choose ONE caption track: manual subs first, then original-language auto captions.
    Returns (track_key, is_auto) or None."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    for key in (lang, f"{lang}-orig"):
        if key in manual:
            return key, False
    for key in manual:
        if key.split("-")[0] == lang:
            return key, False
    for key in (f"{lang}-orig", lang):  # "-orig" = captions of the spoken language, not a translation
        if key in auto:
            return key, True
    return None


def fetch_captions(url: str, ydl_opts: dict, lang: str = "en",
                   info: dict | None = None) -> list[tuple[float, float, str]]:
    track = pick_caption_track(info or {}, lang) if info else (lang, True)
    if not track:
        return []
    key, is_auto = track
    with tempfile.TemporaryDirectory(prefix="ytclip_subs_") as tmp:
        opts = {**ydl_opts, "skip_download": True, "writesubtitles": not is_auto,
                "writeautomaticsub": is_auto, "subtitleslangs": [key],
                "subtitlesformat": "vtt", "outtmpl": str(Path(tmp) / "subs.%(ext)s")}
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        files = sorted(Path(tmp).glob("*.vtt"))
        if not files:
            return []
        return parse_vtt(files[0].read_text(encoding="utf-8", errors="replace"))


def from_keywords(url: str, info: dict, keywords: list[str], count: int, length: float,
                  ydl_opts: dict, lang: str = "en", log=print) -> list[dict]:
    kws = [k.strip().lower() for k in keywords if k.strip()]
    if not kws:
        raise ValueError("no keywords given")
    _log("   fetching captions...", log)
    cues = fetch_captions(url, ydl_opts, lang, info if info.get("id") else None)
    if not cues:
        raise RuntimeError(f"no '{lang}' captions available for this video")
    total = float(info.get("duration") or cues[-1][1])
    hits: list[tuple[float, str]] = []
    seen_text = set()
    for s, _, text in cues:
        low = text.lower()
        for k in kws:
            if re.search(r"\b" + re.escape(k) + r"\b", low) and (s // 2, k) not in seen_text:
                seen_text.add((s // 2, k))
                hits.append((s, k))
    hits.sort()
    clips: list[dict] = []
    for s, k in hits:
        start = max(0.0, s - length * 0.3)
        end = min(total, start + length)
        if clips and start < clips[-1]["end"] and end - clips[-1]["start"] <= length * 2:
            # merge with previous overlapping hit (capped at 2x length)
            clips[-1]["end"] = max(clips[-1]["end"], end)
            continue
        if clips and start < clips[-1]["end"]:
            start = clips[-1]["end"]
            end = min(total, start + length)
        clips.append({"start": start, "end": end, "name": re.sub(r"\W+", "_", k), "score": None})
        if len(clips) >= count:
            break
    for i, c in enumerate(clips, 1):
        c["name"] = f"{c['name']}_{i}"
    _log(f"   found {len(hits)} mention(s), {len(clips)} clip(s)", log)
    return clips


# ---------------------------------------------------------------- chapters
def from_chapters(info: dict, count: int, length: float | None, log=print) -> list[dict]:
    out = []
    for c in (info.get("chapters") or [])[:count]:
        end = c["end_time"] if not length else min(c["end_time"], c["start_time"] + length)
        out.append({"start": c["start_time"], "end": end, "name": c["title"], "score": None})
    _log(f"   using {len(out)} chapter(s)", log)
    return out


# ---------------------------------------------------------------- entry
def suggest(source: str, info: dict, method: str = "auto", count: int = 5, length: float = 30,
            keywords: list[str] | None = None, ydl_opts: dict | None = None,
            lang: str = "en", log=print) -> list[dict]:
    """Return a list of {start, end, name, score} suggestions."""
    ydl_opts = ydl_opts or {"quiet": True, "no_warnings": True, "noprogress": True}
    if method not in METHODS:
        raise ValueError(f"unknown method {method!r}")
    if method == "auto":
        if info.get("heatmap"):
            method = "heatmap"
        else:
            _log("   no 'Most replayed' data for this video, using audio analysis", log)
            method = "audio"
    if method == "heatmap":
        res = from_heatmap(info, count, length, log)
        if not res:
            raise RuntimeError("this video has no 'Most replayed' data; try audio or keywords")
        return res
    if method == "audio":
        return from_audio(source, info, count, length, ydl_opts, log)
    if method == "keywords":
        return from_keywords(source, info, keywords or [], count, length, ydl_opts, lang, log)
    res = from_chapters(info, count, length, log)
    if not res:
        raise RuntimeError("this video has no chapters")
    return res
