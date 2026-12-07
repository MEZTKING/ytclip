#!/usr/bin/env python3
"""ytclip - cut clips out of YouTube videos.

Downloads only the requested sections (not the whole video) using yt-dlp,
then optionally converts them with ffmpeg (vertical 9:16, GIF, MP3).

Examples:
  ytclip.py "https://youtu.be/VIDEO" 1:23 1:45
  ytclip.py "https://youtu.be/VIDEO" 1:23 -d 30 --vertical
  ytclip.py "https://youtu.be/VIDEO" 2m10s 2m20s --format gif --height 480
  ytclip.py "https://youtu.be/VIDEO" --clips clips.txt -o out/
  ytclip.py "https://youtu.be/VIDEO" --info        # show title, duration, chapters
  ytclip.py "https://youtu.be/VIDEO" --auto 5      # find & clip the 5 best moments
  ytclip.py "https://youtu.be/VIDEO" --auto 10 --method keywords --keywords "goal,penalty"
  ytclip.py "https://youtu.be/VIDEO" --auto 5 --list-only > clips.txt   # review, edit, then --clips
  ytclip.py "https://youtu.be/VIDEO" --auto 3 --vertical --captions --ai-titles   # ready-to-post Shorts

clips.txt format (one clip per line, '#' comments allowed):
  0:30   0:45   intro
  12:03  12:40  best-moment
  1:02:00 +20   ending          (+N = duration in seconds)
"""
from __future__ import annotations

__version__ = "1.1.0"

import argparse
import concurrent.futures
import json
import re
import threading
import time
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

try:
    import yt_dlp
    from yt_dlp.utils import download_range_func
except ImportError:
    sys.exit("yt-dlp is required:  pip install yt-dlp")


# ---------------------------------------------------------------- time utils
def parse_time(s: str) -> float:
    """Accepts 83, 83.5, 1:23, 1:02:03.5, 1h2m3s, 2m10s, 45s."""
    s = s.strip().lower()
    if not s:
        raise ValueError("empty time")
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?", s)
    if m and any(m.groups()):
        h, mi, se = (float(g) if g else 0.0 for g in m.groups())
        return h * 3600 + mi * 60 + se
    parts = s.split(":")
    if len(parts) > 3:
        raise ValueError(f"bad time: {s!r}")
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total


def fmt_time(t: float) -> str:
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}" if h else f"{int(m)}:{s:05.2f}"


def slug(text: str, maxlen: int = 60) -> str:
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE).strip()
    return re.sub(r"[\s]+", "_", text)[:maxlen] or "clip"


@dataclass
class Clip:
    start: float
    end: float
    name: str | None = None
    crop_x: float | None = None  # vertical crop centre, 0..1 across the frame (None = automatic)

    @property
    def duration(self) -> float:
        return self.end - self.start


def resolve_end(start: float, end: str | None, duration: float | None) -> float:
    if end is not None:
        return start + float(end[1:]) if end.startswith("+") else parse_time(end)
    if duration is not None:
        return start + duration
    raise ValueError("need an END time or --duration")


def read_clips_file(path: Path) -> list[Clip]:
    clips = []
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 2:
            raise ValueError(f"{path}:{n}: expected 'START END [crop=0..1] [name]'")
        start = parse_time(parts[0])
        rest = parts[2].strip() if len(parts) > 2 else ""
        crop_x = None
        if (m := re.match(r"crop=([0-9.]+)\s*", rest)):  # fixed framing for --vertical
            crop_x = min(1.0, max(0.0, float(m[1])))
            rest = rest[m.end():]
        clips.append(Clip(start, resolve_end(start, parts[1], None), rest or None, crop_x))
    return clips


# ---------------------------------------------------------------- yt-dlp
class Progress:
    """Reports progress as machine-readable lines ('@@progress {json}') for the web UI.

    The work is split into phases: "info" -> "analyse" (finding highlights) -> "clips"
    -> "titles". During "clips" each clip goes through stages (download, face tracking or
    transcription, encode); `overall` is the fraction of all clips done."""
    STAGES = {"download": (0.0, 0.6), "cut": (0.45, 0.6), "face": (0.6, 0.7),
              "transcribe": (0.6, 0.7), "encode": (0.7, 1.0)}

    def __init__(self, enabled: bool = False):
        self.enabled = enabled
        self.phase, self.label, self.stage = "info", "", None
        self.clip = self.clips = 0
        self.t0 = None
        self.per_clip = 0.0
        self.last = 0.0
        self.lock = threading.Lock()

    def set_phase(self, phase: str, label: str) -> None:
        self.phase, self.label, self.stage = phase, label, None
        self.update(None, force=True)

    def start_clip(self, i: int, n: int, reset_clock: bool = False) -> None:
        if self.t0 is None or reset_clock:
            # time-left estimates extrapolate from clip work only (not one-off downloads)
            self.t0 = time.time() - (i - 1) * self.per_clip if reset_clock and self.per_clip else time.time()
        self.phase, self.clip, self.clips = "clips", i, n

    def set_stage(self, stage: str, label: str) -> None:
        self.stage, self.label = stage, label
        self.update(0.0 if stage in self.STAGES else None, force=True)

    def update(self, frac: float | None = None, detail: str = "", eta: float | None = None,
               force: bool = False) -> None:
        if not self.enabled:
            return
        now = time.time()
        with self.lock:
            if not force and now - self.last < 0.3:
                return
            self.last = now
        if frac is not None:
            frac = max(0.0, min(1.0, frac))
        overall = None
        if self.phase == "clips" and self.clips:
            a, b = self.STAGES.get(self.stage, (0.0, 0.0))
            overall = ((self.clip - 1) + a + (b - a) * (frac or 0.0)) / self.clips
            if eta is None and self.t0 and overall > 0.03:
                eta = (now - self.t0) * (1 - overall) / overall
        else:  # analyse / full download / titles: the bar shows this phase's own progress
            overall = frac
        msg = {"phase": self.phase, "label": self.label, "pct": None if frac is None else round(frac * 100, 1),
               "overall": None if overall is None else round(overall * 100, 1),
               "clip": self.clip, "clips": self.clips, "detail": detail,
               "eta": None if eta is None else round(eta)}
        print("@@progress " + json.dumps(msg), flush=True)


PROGRESS = Progress(False)
_THREAD = threading.local()  # .clip = which clip a background download thread is fetching


def _is_current(clip_no: int | None) -> bool:
    """Clips are downloaded ahead in the background; only the clip being worked on
    (or a non-clip download) may move the progress bar."""
    return not clip_no or PROGRESS.phase != "clips" or clip_no == PROGRESS.clip


def _fmt_bytes(n: float | None) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def _ydl_hook(d: dict) -> None:
    """yt-dlp progress hook -> PROGRESS."""
    if d.get("status") != "downloading" or not _is_current(getattr(_THREAD, "clip", None)):
        return
    total = d.get("total_bytes") or d.get("total_bytes_estimate")
    done = d.get("downloaded_bytes") or 0
    kind = "audio" if (d.get("info_dict") or {}).get("vcodec") == "none" else "video"
    speed = d.get("speed")
    detail = f"{kind}: {_fmt_bytes(done)} of {_fmt_bytes(total)}" + (f" · {_fmt_bytes(speed)}/s" if speed else "")
    frac = done / total if total else None
    if frac is not None and PROGRESS.phase == "analyse":
        frac *= 0.5  # audio download is the first half of "finding highlights"; analysis is the rest
    PROGRESS.update(frac, detail, d.get("eta") if PROGRESS.phase not in ("clips", "analyse") else None)


def _pp_hook(d: dict) -> None:
    if d.get("status") == "started" and d.get("postprocessor") in ("Merger", "FFmpegMerger"):
        PROGRESS.update(0.99, "merging video and audio", force=True)


def base_opts(args) -> dict:
    opts = {"quiet": not args.verbose, "no_warnings": not args.verbose,
            "noprogress": not args.verbose,
            # long videos: be patient with slow or flaky connections
            "retries": 10, "fragment_retries": 10, "socket_timeout": 30,
            "progress_hooks": [_ydl_hook], "postprocessor_hooks": [_pp_hook]}
    if args.cookies:
        opts["cookiefile"] = args.cookies
    if args.cookies_from_browser:
        opts["cookiesfrombrowser"] = (args.cookies_from_browser,)
    return opts


def get_info(url: str, args) -> dict:
    with yt_dlp.YoutubeDL({**base_opts(args), "skip_download": True}) as ydl:
        return ydl.extract_info(url, download=False)


def _format_selector(args) -> str:
    if args.format == "mp3":
        return "bestaudio/best"
    h = args.height
    return (f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/bv*[height<={h}]+ba/"
            f"b[height<={h}]/bv*+ba/b")


def _ytdl(url: str, dest_stem: Path, args, extra: dict, info: dict | None = None) -> Path:
    for old in dest_stem.parent.glob(dest_stem.name + ".*"):
        old.unlink()
    opts = {
        **base_opts(args),
        "format": _format_selector(args),
        "outtmpl": str(dest_stem) + ".%(ext)s",
        "overwrites": True,
        **extra,
    }
    if args.format != "mp3":
        opts["merge_output_format"] = "mp4"
    with yt_dlp.YoutubeDL(opts) as ydl:
        if info and (info.get("formats") or info.get("url")):
            # reuse the info we already have: no re-reading the YouTube page and
            # re-solving its player for every clip (that was most of the per-clip wait)
            ydl.process_ie_result(yt_dlp.YoutubeDL.sanitize_info(info), download=True)
        else:
            ydl.download([url])
    files = [f for f in dest_stem.parent.glob(dest_stem.name + ".*")
             if not f.name.endswith((".part", ".ytdl"))]
    if not files:
        raise RuntimeError("download produced no file")
    return files[0]


def estimate_bitrate(info: dict | None, args) -> float:
    """Rough bytes/second of the stream we'll download (for progress estimates)."""
    fmts = (info or {}).get("formats") or []
    if args.format == "mp3":
        rates = [f.get("abr") or f.get("tbr") for f in fmts if f.get("vcodec") == "none"]
    else:
        rates = [f.get("tbr") for f in fmts
                 if f.get("vcodec") not in (None, "none") and (f.get("height") or 0) <= args.height]
    rates = [r for r in rates if r]
    kbps = (max(rates) if rates else 2500) + (0 if args.format == "mp3" else 130)
    return kbps * 1000 / 8


def download_section(url: str, clip: Clip, dest_stem: Path, args, info: dict | None = None,
                     clip_no: int | None = None) -> Path:
    """Download just [start, end] of the video (fast path). Returns the file path.
    yt-dlp can't report progress for ranged downloads, so watch the file grow and
    compare with the size expected from the stream's bitrate."""
    expected = estimate_bitrate(info, args) * clip.duration
    stop = threading.Event()

    def watch():
        t0 = time.time()
        while not stop.wait(0.5):
            if not _is_current(clip_no):
                t0 = time.time()  # downloading ahead: measure speed from when it's shown
                continue
            size = sum(f.stat().st_size for f in dest_stem.parent.glob(dest_stem.name + ".*") if f.is_file())
            el = time.time() - t0
            if not size:  # ffmpeg is still connecting / seeking into the video
                PROGRESS.update(None, f"connecting and seeking to {fmt_time(clip.start)}… {el:.0f}s")
                continue
            PROGRESS.update(min(0.97, size / expected) if expected else None,
                            f"{_fmt_bytes(size)} of ~{_fmt_bytes(expected)}"
                            + (f" · {_fmt_bytes(size / el)}/s" if el > 1 else ""))
    th = threading.Thread(target=watch, daemon=True)
    th.start()
    _THREAD.clip = clip_no
    extra = {"download_ranges": download_range_func(None, [(clip.start, clip.end)]),
             "force_keyframes_at_cuts": True}  # frame-accurate cuts
    try:
        try:
            return _ytdl(url, dest_stem, args, extra, info)
        except yt_dlp.utils.DownloadError:
            if not info or local_source(url):
                raise
            # stream links expire after a few hours (long jobs on long videos): get fresh ones
            return _ytdl(url, dest_stem, args, extra)
    finally:
        stop.set()
        _THREAD.clip = None


def local_source(url: str) -> bool:
    return Path(url).expanduser().is_file()


def download_full(url: str, dest_stem: Path, args, info: dict | None = None) -> Path:
    """Download the whole video with yt-dlp's native downloader (fallback path)."""
    try:
        return _ytdl(url, dest_stem, args, {}, info)
    except yt_dlp.utils.DownloadError:
        if not info:
            raise
        return _ytdl(url, dest_stem, args, {})


def cut_local(src: Path, clip: Clip, dest: Path, args) -> Path:
    """Frame-accurate cut of a local file."""
    out = dest.with_suffix(src.suffix if args.format == "mp3" else ".mp4")
    codec = (["-vn", "-c:a", "copy"] if args.format == "mp3" else
             ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"])
    ffmpeg("-ss", f"{clip.start:.3f}", "-i", str(src), "-t", f"{clip.duration:.3f}",
           *codec, str(out), verbose=args.verbose, duration=clip.duration)
    return out


# ---------------------------------------------------------------- ffmpeg
def ffmpeg(*a: str, verbose: bool = False, cwd: Path | None = None, duration: float | None = None) -> None:
    """Run ffmpeg. With `duration` (seconds of output), report encoding progress."""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "info" if verbose else "error"]
    if not duration or not PROGRESS.enabled:
        subprocess.run(cmd + list(a), check=True, cwd=cwd)
        return
    proc = subprocess.Popen(cmd + ["-progress", "pipe:1", "-nostats", *a], stdout=subprocess.PIPE,
                            text=True, cwd=cwd)
    speed = ""
    for line in proc.stdout:
        key, _, val = line.strip().partition("=")
        if key == "speed":
            speed = val
        elif key in ("out_time_us", "out_time_ms") and val.lstrip("-").isdigit():
            done = int(val) / 1_000_000
            PROGRESS.update(done / duration, f"{done:.0f}s of {duration:.0f}s" + (f" · {speed}" if speed else ""))
    if proc.wait() != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd)


def probe_size(path: Path) -> tuple[int, int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True).stdout.strip().split(",")
    try:
        return int(out[0]), int(out[1])
    except (ValueError, IndexError):
        return 1920, 1080


def finish(src: Path, out: Path, args, clip: "Clip | None" = None, words=None,
           work: Path | None = None) -> list | None:
    """Convert the downloaded section to the requested output.
    Returns the words used for captions (relative to the clip), if any."""
    v = args.verbose
    src, out = src.resolve(), out.resolve()
    work = (work or src.parent).resolve()
    vf = []
    used_words = None
    out_w, out_h = probe_size(src) if args.format != "mp3" else (0, 0)
    if args.vertical and args.format != "mp3":
        face = None
        cx = clip.crop_x if clip is not None and clip.crop_x is not None else getattr(args, "crop_x", None)
        if cx is not None:  # position chosen by hand: no face tracking
            print(f"   framing: fixed at {cx * 100:.1f}%")
            face = (f"crop='min(iw,ih*9/16)':'min(ih,iw*16/9)':"
                    f"'max(0,min(iw-ow,iw*{cx:.4f}-ow/2))':'(ih-oh)/2'")
        elif getattr(args, "vertical_mode", "face") == "face":
            import facetrack
            if facetrack.available():
                PROGRESS.set_stage("face", "finding the speaker's face")
                try:
                    face = facetrack.plan_crop(src, work, progress=PROGRESS.update)
                except Exception as e:
                    print(f"   face tracking failed ({e}); using centre crop")
            else:
                print("   (face tracking needs opencv-python-headless; using centre crop)")
        # face-following crop, or a centre crop, to 9:16; then scale to <=1080x1920
        vf.append(face or "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)'")
        vf.append("scale=-2:'min(1920,ih)'")
        out_w, out_h = 1080, 1920
    if getattr(args, "captions", False) and args.format != "mp3":
        import captions
        rel = None
        if words and clip is not None:
            rel = [captions.Word(w.start - clip.start, w.end - clip.start, w.text)
                   for w in captions.words_between(words, clip.start, clip.end)]
        if not rel and args.caption_source in ("auto", "whisper") and captions.whisper_available():
            PROGRESS.set_stage("transcribe", "transcribing speech (Whisper)")
            try:
                rel = captions.transcribe(src, args.whisper_model, None, progress=PROGRESS.update)
            except Exception as e:
                print(f"   whisper failed: {e}")
        if rel:
            dur = (clip.end - clip.start) if clip else max(w.end for w in rel)
            ass = captions.build_ass(rel, 0.0, dur, out_w, out_h, args.caption_style,
                                     args.caption_words, args.caption_position, args.caption_color)
            if ass:
                (work / "captions.ass").write_text(ass, encoding="utf-8")
                vf.append("subtitles=captions.ass")  # relative: ffmpeg runs with cwd=work
                used_words = rel
        else:
            print("   no captions available for this clip"
                  + ("" if captions.whisper_available() else " (install faster-whisper to transcribe locally)"))
    if args.speed != 1.0:
        vf.append(f"setpts=PTS/{args.speed}")
    out_dur = (((clip.end - clip.start) if clip else 0) / args.speed) or None
    PROGRESS.set_stage("encode", "encoding" + (" with captions" if used_words else ""))

    if args.format == "mp3":
        af = [f"atempo={args.speed}"] if args.speed != 1.0 else []
        ffmpeg("-i", str(src), "-vn", *(["-af", ",".join(af)] if af else []),
               "-c:a", "libmp3lame", "-q:a", "2", str(out), verbose=v, duration=out_dur)
    elif args.format == "gif":
        fps, w = args.gif_fps, args.gif_width
        chain = ",".join(vf + [f"fps={fps}", f"scale={w}:-1:flags=lanczos",
                               "split[a][b]", "[a]palettegen=stats_mode=diff[p]",
                               "[b][p]paletteuse=dither=bayer:bayer_scale=4"])
        ffmpeg("-i", str(src), "-filter_complex", chain, "-loop", "0", str(out), verbose=v, cwd=work,
               duration=out_dur)
    else:  # mp4
        if not vf and args.speed == 1.0 and not args.mute:
            shutil.move(str(src), out)  # already a clean mp4 clip
            return used_words
        a_args = ["-an"] if args.mute else (
            ["-af", f"atempo={args.speed}"] if args.speed != 1.0 else []) + ["-c:a", "aac", "-b:a", "160k"]
        ffmpeg("-i", str(src), *(["-vf", ",".join(vf)] if vf else []),
               "-c:v", "libx264", "-preset", "medium", "-crf", str(args.crf),
               "-pix_fmt", "yuv420p", *a_args, "-movflags", "+faststart", str(out), verbose=v, cwd=work,
               duration=out_dur)
    return used_words


# ---------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ytclip", description="Cut clips from YouTube videos.",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog=__doc__.split("Examples:", 1)[1])
    p.add_argument("url", nargs="?", help="YouTube URL (or any yt-dlp supported site, or a local video file)")
    p.add_argument("start", nargs="?", help="start time (e.g. 1:23, 83, 1m23s)")
    p.add_argument("end", nargs="?", help="end time, or +SECONDS for a duration")
    p.add_argument("-d", "--duration", type=float, help="clip length in seconds (instead of END)")
    p.add_argument("--clips", type=Path, help="file with many clips: 'START END [name]' per line")
    p.add_argument("--chapter", action="append", default=[],
                   help="clip a whole chapter by (partial) title; repeatable")
    p.add_argument("-o", "--output", default=".", help="output file (single clip) or directory")
    p.add_argument("-n", "--name", help="output name for a single clip (no extension)")
    p.add_argument("-f", "--format", choices=["mp4", "gif", "mp3"], default="mp4")
    p.add_argument("--height", type=int, default=1080, help="max video height (default 1080)")
    p.add_argument("--vertical", action="store_true", help="crop to 9:16 for Shorts/TikTok/Reels")
    p.add_argument("--vertical-mode", choices=["face", "center"], default="face",
                   help="face = follow the speaker's face (default), center = fixed centre crop")
    p.add_argument("--crop-x", type=float, metavar="0-1",
                   help="with --vertical: fixed crop centre across the frame (0 = left, 0.5 = middle, 1 = right)")
    p.add_argument("--speed", type=float, default=1.0, help="playback speed, 0.5-2.0")
    p.add_argument("--mute", action="store_true", help="drop audio (mp4 only)")
    p.add_argument("--crf", type=int, default=20, help="x264 quality when re-encoding (lower=better)")
    p.add_argument("--gif-fps", type=int, default=15)
    p.add_argument("--gif-width", type=int, default=480)
    p.add_argument("--padding", type=float, default=0.0, help="seconds of extra context on each side")
    p.add_argument("--full-download", action="store_true",
                   help="skip section downloading; fetch whole video once and cut locally "
                        "(more reliable, faster for many clips from one video)")
    c = p.add_argument_group("captions")
    c.add_argument("--captions", action="store_true", help="burn word-by-word captions into the video")
    c.add_argument("--caption-style", choices=["bold", "clean"], default="bold",
                   help="bold = big words with the spoken word highlighted; clean = plain subtitles")
    c.add_argument("--caption-words", type=int, default=3, help="max words on screen at once")
    c.add_argument("--caption-position", choices=["bottom", "center", "top"], default="bottom")
    c.add_argument("--caption-color", default="#FFE600", help="highlight colour (hex)")
    c.add_argument("--caption-source", choices=["auto", "youtube", "whisper"], default="auto",
                   help="auto = YouTube captions, else local Whisper if installed")
    c.add_argument("--whisper-model", default="small", help="faster-whisper model size")

    a = p.add_argument_group("AI titles (Claude)")
    a.add_argument("--ai-titles", action="store_true",
                   help="write a title, hook, description and hashtags for each clip (needs ANTHROPIC_API_KEY)")
    a.add_argument("--ai-model", default=None, help="Claude model id (default claude-opus-5-5)")

    g = p.add_argument_group("automatic mode")
    g.add_argument("--auto", type=int, metavar="N", help="automatically find up to N highlights and clip them")
    g.add_argument("--method", choices=["auto", "heatmap", "audio", "keywords", "chapters"], default="auto",
                   help="auto = 'Most replayed' blended with audio energy (audio only if no replay data)")
    g.add_argument("--length", type=float, default=30, help="length of auto clips in seconds (default 30)")
    g.add_argument("--keywords", help="comma-separated words/phrases for --method keywords")
    g.add_argument("--lang", default="en", help="caption language (keywords, captions, snapping)")
    g.add_argument("--skip-intro", type=float, default=None,
                   help="seconds at the start to avoid (default: automatic, ~4%% of the video, max 20 s)")
    g.add_argument("--search-from", metavar="TIME",
                   help="only look for highlights after this time (long videos: only this part is analysed)")
    g.add_argument("--search-to", metavar="TIME", help="only look for highlights before this time")
    g.add_argument("--no-snap", action="store_true",
                   help="don't move clip edges to pauses in speech / quiet moments")
    g.add_argument("--list-only", action="store_true",
                   help="only print the found clips (clips-file format) so you can edit them; don't download")
    p.add_argument("--info", action="store_true", help="print video info and chapters, then exit")
    p.add_argument("--cookies", help="cookies.txt for age-restricted/members videos")
    p.add_argument("--cookies-from-browser", metavar="BROWSER", help="e.g. chrome, firefox")
    p.add_argument("--update", action="store_true", help="update yt-dlp to the latest version and exit")
    p.add_argument("--version", action="store_true", help="show the yt-dlp version in use and exit")
    p.add_argument("--progress", action="store_true", help=argparse.SUPPRESS)  # machine-readable, for the web UI
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.update:
        import updater
        r = updater.update(force=True)
        print(f"yt-dlp {r['yt-dlp']}" + (" (updated)" if r["updated"] else " (already latest)")
              + (f" - check failed: {r['error']}" if r["error"] else ""))
        return 0
    if args.version:
        print(f"ytclip {__version__}\nyt-dlp {yt_dlp.version.__version__} ({Path(yt_dlp.__file__).parent})")
        return 0
    if not args.url:
        parser.error("a video URL or file is required")
    PROGRESS.enabled = args.progress
    if shutil.which("ffmpeg") is None:
        sys.exit("ffmpeg is required and was not found on PATH")
    if not 0.5 <= args.speed <= 2.0:
        sys.exit("--speed must be between 0.5 and 2.0")

    local = Path(args.url).expanduser()
    if local.is_file():  # clip a file already on disk
        dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", str(local)], capture_output=True, text=True).stdout
        info = {"title": local.stem, "duration": float(dur or 0), "channel": "(local file)"}
    else:
        local = None
        print("Fetching video info...", file=sys.stderr if args.list_only else sys.stdout)
        PROGRESS.set_phase("info", "fetching video info")
        try:
            info = get_info(args.url, args)
        except yt_dlp.utils.DownloadError as e:
            sys.exit(f"couldn't load the video: {str(e).replace('ERROR: ', '')[:300]}")
    title, total = info.get("title", "video"), info.get("duration") or 0
    chapters = info.get("chapters") or []

    if args.info:
        print(f"Title:    {title}\nChannel:  {info.get('channel')}\nDuration: {fmt_time(total)}")
        for c in chapters:
            print(f"  {fmt_time(c['start_time']):>11} - {fmt_time(c['end_time']):<11} {c['title']}")
        if not chapters:
            print("  (no chapters)")
        return 0

    # Captions (word timings) are fetched once and shared by snapping, burned-in captions
    # and AI titles.
    words_cache: list | None = None
    out_stream = sys.stderr if args.list_only else sys.stdout  # keep --list-only stdout clean

    def get_words():
        nonlocal words_cache
        if words_cache is None:
            words_cache = []
            if local is None and args.caption_source != "whisper":
                import captions
                try:
                    words_cache = captions.fetch_words(args.url, info, args.lang, base_opts(args))
                    if words_cache:
                        print(f"   loaded captions ({len(words_cache)} words)", file=out_stream)
                except Exception as e:
                    print(f"   (captions unavailable: {str(e)[:150]})", file=out_stream)
        return words_cache

    # Collect clips
    clips: list[Clip] = []
    if args.clips:
        clips += read_clips_file(args.clips)
    for q in args.chapter:
        hits = [c for c in chapters if q.lower() in c["title"].lower()]
        if not hits:
            sys.exit(f"no chapter matching {q!r}  (use --info to list chapters)")
        clips += [Clip(c["start_time"], c["end_time"], c["title"]) for c in hits]
    if args.start is not None:
        if args.end is None and args.duration is None:
            # Allow pulling t= from the URL? Keep it explicit instead.
            sys.exit("give an END time or --duration")
        start = parse_time(args.start)
        clips.append(Clip(start, resolve_end(start, args.end, args.duration), args.name))
    if args.auto:
        import highlights
        print(f"Finding highlights ({args.method})...", file=sys.stderr if args.list_only else sys.stdout)
        PROGRESS.set_phase("analyse", "finding highlights")
        log = (lambda m: print(m, file=sys.stderr)) if args.list_only else print
        window = None
        if args.search_from or args.search_to:
            w0 = parse_time(args.search_from) if args.search_from else 0.0
            w1 = parse_time(args.search_to) if args.search_to else float(total or 0) or None
            if w1 is not None and w1 - w0 < 1:
                sys.exit("--search-to must be after --search-from")
            window = (w0, w1)
            print(f"   only searching {fmt_time(w0)} - {fmt_time(w1) if w1 else 'end'}", file=out_stream)
        try:
            found = highlights.suggest(str(local or args.url), info, args.method, args.auto, args.length,
                                       (args.keywords or "").split(","), base_opts(args), args.lang,
                                       skip_intro=args.skip_intro, snap=not args.no_snap,
                                       words=get_words() if (not args.no_snap or args.method == "keywords") else [],
                                       log=log, progress=PROGRESS.update, window=window)
        except (ValueError, RuntimeError, yt_dlp.utils.DownloadError) as e:
            sys.exit(f"auto mode failed: {e}")
        if not found:
            sys.exit("auto mode found nothing to clip")
        auto_clips = [Clip(f["start"], f["end"], f["name"]) for f in found]
        if args.list_only:
            for c in auto_clips:
                print(f"{fmt_time(c.start)}\t{fmt_time(c.end)}\t{c.name}")
            return 0
        clips += auto_clips
    if not clips:
        sys.exit("nothing to clip: give START END, --clips FILE, --chapter TITLE or --auto N (see --help)")

    # Validate + pad
    for c in clips:
        c.start = max(0.0, c.start - args.padding)
        c.end = c.end + args.padding
        if total:
            c.end = min(c.end, float(total))
        if c.end <= c.start:
            sys.exit(f"invalid clip {fmt_time(c.start)} -> {fmt_time(c.end)}: end must be after start")

    out = Path(args.output)
    single_file = len(clips) == 1 and out.suffix.lower() in (".mp4", ".gif", ".mp3")
    out_dir = out.parent if single_file else out
    out_dir.mkdir(parents=True, exist_ok=True)

    made = []
    to_title: list[dict] = []
    full_video: Path | None = local  # cached full video (local file or fallback download)
    use_fallback = args.full_download or local is not None
    # Downloading a section means opening a connection and seeking into the video, which
    # takes a few seconds on long videos. Fetch the next clips in the background while the
    # current one is being encoded.
    ahead = 3
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=ahead, thread_name_prefix="dl")
    futures: dict[int, concurrent.futures.Future] = {}

    def prefetch(first: int) -> None:
        for j in range(first, min(len(clips), first + ahead)):
            if j not in futures and not use_fallback:
                futures[j] = pool.submit(download_section, args.url, clips[j],
                                         Path(tmp) / f"part{j + 1:03d}", args, info, j + 1)

    def stop_prefetch() -> None:
        for f in futures.values():
            f.cancel()
        futures.clear()

    with tempfile.TemporaryDirectory(prefix="ytclip_") as tmp:
        try:
            for i, c in enumerate(clips, 1):
                PROGRESS.start_clip(i, len(clips))
                label = f"[{i}/{len(clips)}] {fmt_time(c.start)} -> {fmt_time(c.end)} ({c.duration:.1f}s)"
                print(label + (f"  {c.name}" if c.name else ""))
                if single_file:
                    dest = out
                else:
                    base = slug(c.name) if c.name else \
                        f"{slug(title, 40)}_{int(c.start)}-{int(c.end)}"
                    dest = out_dir / f"{base}.{args.format}"
                try:
                    raw = None
                    if not use_fallback:
                        prefetch(i - 1)
                        try:
                            PROGRESS.set_stage("download", "downloading")
                            raw = futures.pop(i - 1).result()
                        except yt_dlp.utils.DownloadError:
                            print("   section download blocked; falling back to full download + local cut")
                            use_fallback = True
                            stop_prefetch()
                    if raw is None:
                        if full_video is None:
                            print("   downloading full video (once, reused for all clips)...")
                            try:
                                PROGRESS.set_phase("download", "downloading the full video (only needed once)")
                                full_video = download_full(args.url, Path(tmp) / "full", args, info)
                                PROGRESS.start_clip(i, len(clips), reset_clock=True)
                            except yt_dlp.utils.DownloadError as e:
                                print(f"   ! download failed: {e}\n   aborting remaining clips", file=sys.stderr)
                                break
                        PROGRESS.set_stage("cut", "cutting")
                        raw = cut_local(full_video, c, Path(tmp) / f"cut{i}", args)
                    work = Path(tmp) / f"work{i}"
                    work.mkdir(exist_ok=True)
                    need_words = args.captions or args.ai_titles
                    ws = get_words() if need_words else None
                    used = finish(raw, dest, args, c, ws, work)
                except (yt_dlp.utils.DownloadError, subprocess.CalledProcessError, RuntimeError) as e:
                    print(f"   ! failed: {e}", file=sys.stderr)
                    continue
                print(f"   -> {dest}")
                made.append(dest)
                if args.ai_titles:
                    import captions
                    text = (" ".join(w.text for w in used) if used
                            else captions.text_between(ws or [], c.start, c.end))
                    to_title.append({"file": dest, "name": c.name, "start": c.start, "end": c.end,
                                     "transcript": text})

        finally:
            stop_prefetch()
            pool.shutdown(wait=True)  # let running downloads stop before the temp folder goes

    if args.ai_titles and to_title:
        import aititles
        try:
            PROGRESS.set_phase("titles", "writing titles with Claude")
            metas = aititles.generate(title, to_title, args.ai_model)
            for item, meta in zip(to_title, metas):
                aititles.write_sidecar(item["file"], meta)
                print(f"   AI title for {item['file'].name}: {meta['title']}")
        except Exception as e:
            print(f"   ! AI titles failed: {e}", file=sys.stderr)

    PROGRESS.set_phase("done", "done")
    print(f"Done: {len(made)}/{len(clips)} clip(s) written.")
    return 0 if len(made) == len(clips) else 1


if __name__ == "__main__":
    sys.exit(main())
