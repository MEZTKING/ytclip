"""Automatic highlight detection for ytclip.

Methods
  auto      best overall: "Most replayed" blended with audio energy (audio alone if
            the video has no replay data)
  heatmap   YouTube's "Most replayed" graph only (instant, no download)
  audio     loudest / most energetic stretches of the audio track
  keywords  every moment a word or phrase is said (uses captions)
  chapters  one clip per chapter (trimmed to the clip length)

Clip edges are then snapped to pauses / sentence ends in the speech (from captions)
or to quiet moments in the audio, so clips don't cut people off mid-word.
"""
from __future__ import annotations

import math
import re
import captions
import subprocess
import tempfile
from array import array
from pathlib import Path

import yt_dlp
from yt_dlp.utils import download_range_func

METHODS = ["auto", "heatmap", "audio", "keywords", "chapters"]


def _log(msg: str, log=print):
    if log:
        log(msg)


# ---------------------------------------------------------------- picking
def pick_windows(series: list[tuple[float, float]], step: float, length: float, count: int,
                 total: float, min_gap: float = 5.0, lo: float = 0.0) -> list[tuple[float, float, float]]:
    """Given an evenly spaced score series [(t, score)], return up to `count`
    non-overlapping windows (start, end, score) of `length` seconds with the
    highest average score, sorted by start time."""
    if not series or total <= lo:
        return []
    length = min(length, total - lo)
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
        start = max(lo, min(start, total - length))
        end = start + length
        if all(end + min_gap <= s or start >= e + min_gap for s, e, _ in picked):
            picked.append((start, end, score))
            if len(picked) >= count:
                break
    return sorted(picked)


# ---------------------------------------------------------------- shared helpers
def intro_cutoff(total: float, skip_intro: float | None) -> float:
    """Seconds at the start to avoid. 'Most replayed' almost always spikes at 0:00
    because everyone starts there, which isn't a real highlight."""
    if skip_intro is not None:
        return max(0.0, skip_intro)
    return 0.0 if total < 90 else min(20.0, total * 0.04)


def dampen_intro(series: list[tuple[float, float]], cutoff: float) -> list[tuple[float, float]]:
    return [(t, v * 0.25 if t < cutoff else v) for t, v in series]


def normalise(series: list[tuple[float, float]]) -> list[tuple[float, float]]:
    vals = [v for _, v in series]
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        return [(t, 0.0) for t, _ in series]
    return [(t, (v - lo) / (hi - lo)) for t, v in series]


def heatmap_series(info: dict, step: float = 0.5) -> list[tuple[float, float]]:
    """Resample the heatmap onto an even grid."""
    hm = info.get("heatmap") or []
    if not hm:
        return []
    total = float(info.get("duration") or hm[-1]["end_time"])
    out, i, t = [], 0, 0.0
    while t < total:
        while i < len(hm) - 1 and hm[i]["end_time"] <= t:
            i += 1
        out.append((t, float(hm[i]["value"])))
        t += step
    return out


def restrict(series: list[tuple[float, float]], window) -> list[tuple[float, float]]:
    if not window:
        return series
    a, b = window
    return [(t, v) for t, v in series if a <= t < b]


def bounds(info: dict, window, fallback_total: float = 0.0) -> tuple[float, float]:
    """(lo, hi) of the part of the video being searched."""
    total = float(info.get("duration") or fallback_total or 0)
    if not window:
        return 0.0, total
    a, b = window
    return max(0.0, a), min(total, b) if (b and total) else (b or total)


def to_clips(picks, prefix: str, scale: float = 100) -> list[dict]:
    return [{"start": round(s, 2), "end": round(e, 2), "name": f"{prefix}_{i}", "score": round(sc * scale)}
            for i, (s, e, sc) in enumerate(picks, 1)]


# ---------------------------------------------------------------- heatmap
def from_heatmap(info: dict, count: int, length: float, skip_intro=None, log=print, window=None) -> list[dict]:
    series = heatmap_series(info)
    if not series:
        return []
    total = float(info.get("duration") or series[-1][0])
    series = restrict(dampen_intro(series, intro_cutoff(total, skip_intro)), window)
    lo, hi = bounds(info, window, total)
    picks = pick_windows(series, 0.5, length, count, hi, lo=lo)
    _log(f"   found {len(picks)} highlight(s) from 'Most replayed' data", log)
    return to_clips(picks, "replayed")


# ---------------------------------------------------------------- audio
def _download_audio(url: str, tmp: Path, ydl_opts: dict, info: dict | None = None, window=None) -> Path:
    # loudness analysis doesn't need quality: the smallest audio stream keeps long videos fast
    opts = {**ydl_opts, "format": "worstaudio[abr>=32]/worstaudio/bestaudio/worst",
            "outtmpl": str(tmp / "audio.%(ext)s")}
    if window:  # only the part being searched
        opts["download_ranges"] = download_range_func(None, [window])
    with yt_dlp.YoutubeDL(opts) as ydl:
        if info and (info.get("formats") or info.get("url")):
            try:  # reuse the already-fetched info instead of reading the page again
                ydl.process_ie_result(yt_dlp.YoutubeDL.sanitize_info(info), download=True)
            except yt_dlp.utils.DownloadError:
                ydl.download([url])
        else:
            ydl.download([url])
    files = [f for f in tmp.glob("audio.*") if not f.name.endswith(".part")]
    if not files:
        raise RuntimeError("audio download produced no file")
    return files[0]


def loudness_series(path: Path, step: float = 0.5, rate: int = 4000, total: float = 0,
                    progress=None, offset: float = 0.0, seek: tuple[float, float] | None = None
                    ) -> list[tuple[float, float]]:
    """Decode audio to mono PCM with ffmpeg and return [(t, loudness_dB)] buckets.
    Reads in big chunks (a minute at a time) and uses numpy when available, so
    multi-hour videos take seconds rather than minutes."""
    try:
        import numpy as np
    except ImportError:
        np = None
    cut = ["-ss", f"{seek[0]:.3f}", "-t", f"{seek[1] - seek[0]:.3f}"] if seek else []
    proc = subprocess.Popen(["ffmpeg", "-v", "error", *cut, "-i", str(path), "-vn", "-ac", "1",
                             "-ar", str(rate), "-f", "s16le", "-"], stdout=subprocess.PIPE)
    per = int(rate * step)                # samples per bucket
    chunk = per * 120                     # 60 s of audio per read
    out, t = [], 0.0
    t0 = offset  # times are reported relative to the whole video
    while True:
        buf = proc.stdout.read(chunk * 2)
        if len(buf) < 4:
            break
        buf = buf[: len(buf) // 2 * 2]
        if np is not None:
            a = np.frombuffer(buf, dtype=np.int16).astype(np.float64)
            n = len(a) // per
            if n:
                rms = np.sqrt((a[: n * per].reshape(n, per) ** 2).mean(axis=1))
                out += [(t0 + t + i * step, float(v)) for i, v in enumerate(20 * np.log10(rms + 1.0))]
            rest = a[n * per:]
            if len(rest):
                out.append((t0 + t + n * step, float(20 * np.log10(np.sqrt((rest ** 2).mean()) + 1.0))))
            t += len(a) / rate
        else:
            a = array("h")
            a.frombytes(buf)
            for i in range(0, len(a), per):
                seg = a[i:i + per]
                rms = math.sqrt(sum(x * x for x in seg) / len(seg))
                out.append((t0 + t, 20 * math.log10(rms + 1.0)))  # dB-ish, >= 0
                t += len(seg) / rate
        if progress and total:
            progress(0.5 + 0.5 * min(1.0, t / total), f"analysing audio: {t / 60:.0f} of {total / 60:.0f} min")
    proc.wait()
    return out


def audio_energy(source: str | Path, ydl_opts: dict, log=print, total: float = 0,
                 progress=None, info: dict | None = None, window=None) -> list[tuple[float, float]]:
    """Normalised 0..1 'energy above typical level' per 0.5 s.
    With a window (start, end) only that part of the audio is downloaded and analysed."""
    if window:
        window = (math.floor(window[0] * 2) / 2, window[1])  # keep the 0.5 s grid aligned
    span = (window[1] - window[0]) if window else total
    with tempfile.TemporaryDirectory(prefix="ytclip_audio_") as tmp:
        p = Path(source)
        if p.is_file():
            seek, offset = window, (window[0] if window else 0.0)
        else:
            what = f"{span / 60:.0f} min of audio" if window else "audio"
            _log(f"   downloading {what} for analysis...", log)
            if progress:  # first half of the bar: download (yt-dlp hooks report into it)
                progress(0.0, f"downloading {what}")
            p = _download_audio(str(source), Path(tmp), ydl_opts, info, window)
            seek, offset = None, (window[0] if window else 0.0)
        _log("   analysing audio...", log)
        series = loudness_series(p, total=span, progress=progress, offset=offset, seek=seek)
        if window:
            series = restrict(series, window)
    if not series:
        return []
    base = sorted(v for _, v in series)[len(series) // 2]
    return normalise([(t, max(0.0, v - base)) for t, v in series])


def from_audio(series, info: dict, count: int, length: float, skip_intro=0.0, log=print, window=None) -> list[dict]:
    if not series:
        return []
    total = float(info.get("duration") or series[-1][0])
    series = dampen_intro(series, intro_cutoff(total, skip_intro))
    lo, hi = bounds(info, window, total)
    picks = pick_windows(series, 0.5, length, count, hi, lo=lo)
    _log(f"   found {len(picks)} loud/energetic section(s)", log)
    return to_clips(picks, "highlight")


def from_blend(hm, au, info: dict, count: int, length: float, skip_intro=None,
               w_heatmap: float = 0.65, log=print, window=None) -> list[dict]:
    audio_at = {round(t * 2): v for t, v in au}  # match the two series by time, not position
    series = [(t, w_heatmap * v + (1 - w_heatmap) * audio_at[round(t * 2)])
              for t, v in restrict(hm, window) if round(t * 2) in audio_at]
    if not series:
        return []
    total = float(info.get("duration") or series[-1][0])
    series = dampen_intro(series, intro_cutoff(total, skip_intro))
    lo, hi = bounds(info, window, total)
    picks = pick_windows(series, 0.5, length, count, hi, lo=lo)
    _log(f"   found {len(picks)} highlight(s) (replays + audio)", log)
    return to_clips(picks, "best")


# ---------------------------------------------------------------- keywords
def _norm(w: str) -> str:
    return re.sub(r"[^\w']", "", w.lower())


def from_keywords(words: list, info: dict, keywords: list[str], count: int, length: float,
                  log=print, window=None) -> list[dict]:
    phrases = [[_norm(t) for t in k.split() if _norm(t)] for k in keywords]
    phrases = [p for p in phrases if p]
    if not phrases:
        raise ValueError("no keywords given")
    if not words:
        raise RuntimeError("no captions available for this video in that language")
    total = float(info.get("duration") or words[-1].end)
    lo, total = bounds(info, window, total)
    if window:
        words = [w for w in words if lo <= w.start < total]
    toks = [_norm(w.text) for w in words]
    hits: list[tuple[float, str]] = []
    for i in range(len(toks)):
        for p in phrases:
            if toks[i:i + len(p)] == p:
                hits.append((words[i].start, " ".join(p)))
    hits.sort()
    clips: list[dict] = []
    for s, k in hits:
        start = max(lo, s - length * 0.3)
        end = min(total, start + length)
        if clips and start < clips[-1]["end"]:
            if end - clips[-1]["start"] <= length * 2:  # merge nearby mentions (capped)
                clips[-1]["end"] = max(clips[-1]["end"], end)
                continue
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
def from_chapters(info: dict, count: int, length: float | None, log=print, window=None) -> list[dict]:
    out = []
    lo, hi = bounds(info, window)
    chs = [c for c in (info.get("chapters") or []) if not window or (c["end_time"] > lo and c["start_time"] < hi)]
    for c in chs[:count]:
        start = max(c["start_time"], lo) if window else c["start_time"]
        end = c["end_time"] if not length else min(c["end_time"], start + length)
        if window:
            end = min(end, hi)
        out.append({"start": start, "end": end, "name": c["title"], "score": None})
    _log(f"   using {len(out)} chapter(s)", log)
    return out


# ---------------------------------------------------------------- snapping
def snap_to_quiet(series, start: float, end: float, total: float, reach: float = 2.0):
    """Fallback when there are no captions: move edges to the quietest nearby moment."""
    if not series:
        return start, end
    def quietest(t):
        near = [(v, abs(tt - t), tt) for tt, v in series if abs(tt - t) <= reach]
        return min(near)[2] if near else t
    s, e = max(0.0, quietest(start)), min(total, quietest(end) + 0.5)
    return (s, e) if e - s >= (end - start) * 0.6 else (start, end)


# ---------------------------------------------------------------- entry
def suggest(source: str, info: dict, method: str = "auto", count: int = 5, length: float = 30,
            keywords: list[str] | None = None, ydl_opts: dict | None = None, lang: str = "en",
            skip_intro: float | None = None, snap: bool = True, words: list | None = None,
            log=print, progress=None, window: tuple[float, float | None] | None = None) -> list[dict]:
    """Return a list of {start, end, name, score} suggestions.
    window=(start, end) limits the search to that part of the video (end None = to the end);
    for long videos only that part of the audio is downloaded."""
    ydl_opts = ydl_opts or {"quiet": True, "no_warnings": True, "noprogress": True}
    if method not in METHODS:
        raise ValueError(f"unknown method {method!r}")
    is_url = not Path(str(source)).is_file()
    duration = float(info.get("duration") or 0)
    if window:
        a, b = window
        b = duration if b is None else (min(b, duration) if duration else b)
        if b is None or b <= a:
            raise ValueError("the search range is empty")
        window = (max(0.0, a), b)
        if length > b - window[0]:
            length = b - window[0]

    def get_words():
        nonlocal words
        if words is None:
            words = []
            if is_url:
                try:
                    words = captions.fetch_words(source, info, lang, ydl_opts)
                except Exception as e:  # captions are a bonus; never fatal here
                    _log(f"   (captions unavailable: {str(e)[:120]})", log)
        return words

    au = None
    if method == "auto":
        hm = heatmap_series(info)
        au = audio_energy(source, ydl_opts, log, duration, progress, info, window)
        res = (from_blend(hm, au, info, count, length, skip_intro, log=log, window=window) if hm
               else from_audio(au, info, count, length, skip_intro if skip_intro is not None else 0, log, window))
        if not hm:
            _log("   (no 'Most replayed' data for this video - used audio only)", log)
    elif method == "heatmap":
        res = from_heatmap(info, count, length, skip_intro, log, window)
        if not res:
            raise RuntimeError("this video has no 'Most replayed' data; try auto, audio or keywords")
    elif method == "audio":
        au = audio_energy(source, ydl_opts, log, duration, progress, info, window)
        res = from_audio(au, info, count, length, skip_intro if skip_intro is not None else 0, log, window)
    elif method == "keywords":
        _log("   fetching captions...", log)
        res = from_keywords(get_words(), info, keywords or [], count, length, log, window)
    else:
        res = from_chapters(info, count, length, log, window)
        if not res:
            raise RuntimeError("this video has no chapters" + (" in that range" if window else ""))
        return res

    if snap and res:
        total = float(info.get("duration") or 0) or max(c["end"] for c in res)
        ws = get_words()
        for c in res:
            if ws:
                c["start"], c["end"] = captions.snap_to_pauses(ws, c["start"], c["end"], total)
            elif au:
                c["start"], c["end"] = snap_to_quiet(au, c["start"], c["end"], total)
        _log(f"   snapped clip edges to {'pauses in speech' if ws else 'quiet moments' if au else 'nothing (no captions/audio)'}", log)
    return res
