"""Word-level captions: fetch them from YouTube, or transcribe locally with Whisper,
and render TikTok-style burned-in subtitles (ASS format for ffmpeg/libass).
"""
from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yt_dlp


@dataclass
class Word:
    start: float
    end: float
    text: str


SENTENCE_END = re.compile(r"[.!?…]['\")\]]*$")


# ---------------------------------------------------------------- fetching
def pick_caption_track(info: dict, lang: str) -> tuple[str, bool] | None:
    """Choose ONE caption track: original-language auto captions (they have per-word
    timing) first, then manual subs. Returns (track_key, is_auto) or None."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    for key in (f"{lang}-orig", lang):  # "-orig" = spoken language, not a translation
        if key in auto:
            return key, True
    for key in (lang, f"{lang}-orig"):
        if key in manual:
            return key, False
    for key in manual:
        if key.split("-")[0] == lang:
            return key, False
    return None


def parse_json3(data: dict) -> list[Word]:
    """Parse YouTube's json3 caption format into timed words."""
    raw: list[tuple[float, float, str]] = []  # (start, event_end, text)
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs or "tStartMs" not in ev:
            continue
        t0 = ev["tStartMs"] / 1000
        t_end = t0 + ev.get("dDurationMs", 0) / 1000
        texts = [(s.get("tOffsetMs"), s.get("utf8", "")) for s in segs]
        if not any(t.strip() for _, t in texts):
            continue
        if len(texts) == 1 or all(o is None for o, _ in texts):
            # manual-style line: spread words over the event by length
            words = " ".join(t for _, t in texts).split()
            total_chars = sum(len(w) for w in words) or 1
            t = t0
            for w in words:
                d = (t_end - t0) * len(w) / total_chars
                raw.append((t, t + d, w))
                t += d
        else:
            for off, txt in texts:
                for w in txt.split():
                    raw.append((t0 + (off or 0) / 1000, t_end, w))
    raw.sort(key=lambda r: r[0])
    words = []
    for i, (s, ev_end, w) in enumerate(raw):
        nxt = raw[i + 1][0] if i + 1 < len(raw) else ev_end
        end = min(nxt, s + 1.5) if nxt > s else s + 0.3
        words.append(Word(round(s, 3), round(max(end, s + 0.05), 3), w))
    return words


NOISE_TAG = re.compile(r"^[\[(♪].*[\])♪]$")


def clean_words(words: list[Word]) -> list[Word]:
    """Drop what auto-captions add that nobody says: '>>' speaker-change marks, sound tags
    like [Music] / [Laughter] / (applause) / ♪, and doubled words from rolling captions."""
    out: list[Word] = []
    in_tag = False
    for w in words:
        t = w.text.strip()
        if in_tag:                      # inside a multi-word tag like "[crowd cheering]"
            in_tag = not t.endswith(("]", ")"))
            continue
        t = t.lstrip(">").strip()
        if not t or t in ("-", "♪", "♪♪"):
            continue
        if NOISE_TAG.match(t):
            continue
        if t[0] in "[(" and not t.endswith(("]", ")")):
            in_tag = True
            continue
        if out and out[-1].text.lower() == t.lower() and w.start - out[-1].start < 0.3:
            continue                    # same word twice at the same moment
        out.append(Word(w.start, w.end, t))
    return out


def fetch_words(url: str, info: dict, lang: str = "en", ydl_opts: dict | None = None) -> list[Word]:
    """Download one caption track for the video and return timed words ([] if none)."""
    track = pick_caption_track(info, lang)
    if not track:
        return []
    key, is_auto = track
    opts = {**(ydl_opts or {"quiet": True, "no_warnings": True}), "skip_download": True,
            "writesubtitles": not is_auto, "writeautomaticsub": is_auto,
            "subtitleslangs": [key], "subtitlesformat": "json3", "noprogress": True}
    with tempfile.TemporaryDirectory(prefix="ytclip_subs_") as tmp:
        opts["outtmpl"] = str(Path(tmp) / "subs.%(ext)s")
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        files = sorted(Path(tmp).glob("*.json3"))
        if not files:
            return []
        return clean_words(parse_json3(json.loads(files[0].read_text(encoding="utf-8", errors="replace"))))


def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def transcribe(media: Path, model_size: str = "small", lang: str | None = None, log=print,
               progress=None) -> list[Word]:
    """Transcribe locally with faster-whisper (optional dependency)."""
    from faster_whisper import WhisperModel
    log(f"   transcribing with Whisper ({model_size}) - first run downloads the model...")
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, info = model.transcribe(str(media), word_timestamps=True, vad_filter=True, language=lang)
    words = []
    for seg in segments:  # a generator: transcription happens as we iterate
        words += [Word(w.start, w.end, w.word.strip()) for w in (seg.words or []) if w.word.strip()]
        if progress and getattr(info, "duration", 0):
            progress(seg.end / info.duration, f"{seg.end:.0f}s of {info.duration:.0f}s")
    return words


def words_between(words: list[Word], start: float, end: float) -> list[Word]:
    return [w for w in words if w.end > start and w.start < end]


def text_between(words: list[Word], start: float, end: float) -> str:
    return " ".join(w.text for w in words_between(words, start, end))


# ---------------------------------------------------------------- boundaries
def snap_to_pauses(words: list[Word], start: float, end: float, total: float,
                   reach: float = 3.0) -> tuple[float, float]:
    """Move clip edges to the nearest natural break in speech (sentence end or pause)
    so clips don't start or stop mid-word."""
    if not words:
        return start, end

    def in_pause(t: float) -> bool:
        return any(a.end <= t <= b.start and b.start - a.end >= 0.3 for a, b in zip(words, words[1:])) \
            or t < words[0].start or t > words[-1].end

    def best_break(t: float, prefer_before: bool) -> float | None:
        if in_pause(t):  # already between sentences / in a silent part: nothing to fix
            return None
        cands = []
        for a, b in zip(words, words[1:]):
            gap_mid = (a.end + b.start) / 2 if b.start > a.end else a.end
            dist = abs(gap_mid - t)
            if dist > reach:
                continue
            gap = min(1.0, max(0.0, b.start - a.end))  # long silences shouldn't dominate
            score = gap * 2 + (1.0 if SENTENCE_END.search(a.text) else 0) - dist * 0.25
            if prefer_before and gap_mid > t:
                score -= 0.3  # slight preference for starting a bit earlier / ending a bit later
            if not prefer_before and gap_mid < t:
                score -= 0.3
            cands.append((score, a, b))
        if not cands:
            return None
        _, a, b = max(cands, key=lambda c: c[0])
        return b.start - 0.15 if prefer_before else a.end + 0.25

    length = end - start
    s = best_break(start, True)
    if s is not None and abs(s - start) <= length * 0.25:
        start = max(0.0, s)
    e = best_break(end, False)
    if e is not None and abs(e - end) <= length * 0.25:
        end = min(total, e) if total else e
    return round(start, 2), round(end, 2)


# ---------------------------------------------------------------- rendering
def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _clean(text: str) -> str:
    return re.sub(r"[{}\\]", "", text)


def _ass_color(hex_rgb: str) -> str:
    h = hex_rgb.lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        h = "FFE600"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H00{b}{g}{r}&".upper()


def build_ass(words: list[Word], clip_start: float, clip_end: float, width: int, height: int,
              style: str = "bold", words_per_line: int = 3, position: str = "bottom",
              highlight: str = "#FFE600", font: str = "Arial") -> str | None:
    """Build an ASS subtitle file for the clip (times relative to the clip start).
    style: "bold"  - big uppercase words, current word highlighted (TikTok style)
           "clean" - sentence-case white text, no highlight"""
    ws = [Word(max(0.0, w.start - clip_start), min(clip_end, w.end) - clip_start, w.text)
          for w in words_between(words, clip_start, clip_end)]
    ws = [w for w in clean_words(ws) if w.end > w.start and _clean(w.text).strip()]
    if not ws:
        return None
    short = min(width, height)
    fs = round(short * (0.075 if style == "bold" else 0.055))
    outline = max(2, round(fs * 0.08))
    align = {"bottom": 2, "center": 5, "top": 8}.get(position, 2)
    margin_v = round(height * (0.18 if height > width else 0.08)) if align != 5 else 0
    hl = _ass_color(highlight)

    # group words into short lines, breaking on pauses and sentence ends
    chunks: list[list[Word]] = []
    for w in ws:
        if (not chunks or len(chunks[-1]) >= words_per_line
                or w.start - chunks[-1][-1].end > 0.6 or SENTENCE_END.search(chunks[-1][-1].text)):
            chunks.append([w])
        else:
            chunks[-1].append(w)

    def fmt_word(w: Word) -> str:
        t = _clean(w.text)
        return t.upper() if style == "bold" else t

    events: list[tuple[float, float, str]] = []
    for ci, ch in enumerate(chunks):
        nxt = chunks[ci + 1][0].start if ci + 1 < len(chunks) else ch[-1].end + 0.4
        chunk_end = min(nxt, ch[-1].end + 0.4, clip_end - clip_start)
        if style == "bold":
            for wi, w in enumerate(ch):
                w_end = ch[wi + 1].start if wi + 1 < len(ch) else chunk_end
                parts = [(f"{{\\c{hl}\\fscx108\\fscy108}}{fmt_word(x)}{{\\c&HFFFFFF&\\fscx100\\fscy100}}"
                          if x is w else fmt_word(x)) for x in ch]
                start = w.start if wi else w.start
                events.append((start, max(w_end, start + 0.05), " ".join(parts)))
        else:
            events.append((ch[0].start, chunk_end, " ".join(fmt_word(x) for x in ch)))
    # one caption on screen at a time: cut each line off when the next one starts
    # (overlapping lines get stacked by the renderer, showing two captions at once)
    events.sort(key=lambda e: e[0])
    lines = []
    for i, (a, b, text) in enumerate(events):
        if i + 1 < len(events):
            b = min(b, events[i + 1][0])
        if b - a < 0.04:
            continue
        lines.append(f"Dialogue: 0,{_ass_time(a)},{_ass_time(b)},Default,,0,0,0,,{text}")

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{fs},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{outline},{round(outline * 0.6)},{align},{round(width * 0.06)},{round(width * 0.06)},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    return header + "\n".join(lines) + "\n"
