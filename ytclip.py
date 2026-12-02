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

clips.txt format (one clip per line, '#' comments allowed):
  0:30   0:45   intro
  12:03  12:40  best-moment
  1:02:00 +20   ending          (+N = duration in seconds)
"""
from __future__ import annotations

import argparse
import re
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
            raise ValueError(f"{path}:{n}: expected 'START END [name]'")
        start = parse_time(parts[0])
        clips.append(Clip(start, resolve_end(start, parts[1], None),
                          parts[2].strip() if len(parts) > 2 else None))
    return clips


# ---------------------------------------------------------------- yt-dlp
def base_opts(args) -> dict:
    opts = {"quiet": not args.verbose, "no_warnings": not args.verbose,
            "noprogress": not args.verbose}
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


def _ytdl(url: str, dest_stem: Path, args, extra: dict) -> Path:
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
        ydl.download([url])
    files = [f for f in dest_stem.parent.glob(dest_stem.name + ".*")
             if not f.name.endswith((".part", ".ytdl"))]
    if not files:
        raise RuntimeError("download produced no file")
    return files[0]


def download_section(url: str, clip: Clip, dest_stem: Path, args) -> Path:
    """Download just [start, end] of the video (fast path). Returns the file path."""
    return _ytdl(url, dest_stem, args, {
        "download_ranges": download_range_func(None, [(clip.start, clip.end)]),
        "force_keyframes_at_cuts": True,  # frame-accurate cuts
    })


def download_full(url: str, dest_stem: Path, args) -> Path:
    """Download the whole video with yt-dlp's native downloader (fallback path)."""
    return _ytdl(url, dest_stem, args, {})


def cut_local(src: Path, clip: Clip, dest: Path, args) -> Path:
    """Frame-accurate cut of a local file."""
    out = dest.with_suffix(src.suffix if args.format == "mp3" else ".mp4")
    codec = (["-vn", "-c:a", "copy"] if args.format == "mp3" else
             ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"])
    ffmpeg("-ss", f"{clip.start:.3f}", "-i", str(src), "-t", f"{clip.duration:.3f}",
           *codec, str(out), verbose=args.verbose)
    return out


# ---------------------------------------------------------------- ffmpeg
def ffmpeg(*a: str, verbose: bool = False) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "info" if verbose else "error", *a]
    subprocess.run(cmd, check=True)


def finish(src: Path, out: Path, args) -> None:
    """Convert the downloaded section to the requested output."""
    v = args.verbose
    vf = []
    if args.vertical:
        # center-crop to 9:16, then scale to 1080x1920 (or smaller if source is small)
        vf.append("crop='min(iw,ih*9/16)':'min(ih,iw*16/9)'")
        vf.append("scale=-2:'min(1920,ih)'")
    if args.speed != 1.0:
        vf.append(f"setpts=PTS/{args.speed}")

    if args.format == "mp3":
        af = [f"atempo={args.speed}"] if args.speed != 1.0 else []
        ffmpeg("-i", str(src), "-vn", *(["-af", ",".join(af)] if af else []),
               "-c:a", "libmp3lame", "-q:a", "2", str(out), verbose=v)
    elif args.format == "gif":
        fps, w = args.gif_fps, args.gif_width
        chain = ",".join(vf + [f"fps={fps}", f"scale={w}:-1:flags=lanczos",
                               "split[a][b]", "[a]palettegen=stats_mode=diff[p]",
                               "[b][p]paletteuse=dither=bayer:bayer_scale=4"])
        ffmpeg("-i", str(src), "-filter_complex", chain, "-loop", "0", str(out), verbose=v)
    else:  # mp4
        if not vf and args.speed == 1.0 and not args.mute:
            shutil.move(str(src), out)  # already a clean mp4 clip
            return
        a_args = ["-an"] if args.mute else (
            ["-af", f"atempo={args.speed}"] if args.speed != 1.0 else []) + ["-c:a", "aac", "-b:a", "160k"]
        ffmpeg("-i", str(src), *(["-vf", ",".join(vf)] if vf else []),
               "-c:v", "libx264", "-preset", "medium", "-crf", str(args.crf),
               "-pix_fmt", "yuv420p", *a_args, "-movflags", "+faststart", str(out), verbose=v)


# ---------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ytclip", description="Cut clips from YouTube videos.",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog=__doc__.split("Examples:", 1)[1])
    p.add_argument("url", help="YouTube URL (or any yt-dlp supported site, or a local video file)")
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
    p.add_argument("--vertical", action="store_true", help="center-crop to 9:16 for Shorts/TikTok/Reels")
    p.add_argument("--speed", type=float, default=1.0, help="playback speed, 0.5-2.0")
    p.add_argument("--mute", action="store_true", help="drop audio (mp4 only)")
    p.add_argument("--crf", type=int, default=20, help="x264 quality when re-encoding (lower=better)")
    p.add_argument("--gif-fps", type=int, default=15)
    p.add_argument("--gif-width", type=int, default=480)
    p.add_argument("--padding", type=float, default=0.0, help="seconds of extra context on each side")
    p.add_argument("--full-download", action="store_true",
                   help="skip section downloading; fetch whole video once and cut locally "
                        "(more reliable, faster for many clips from one video)")
    g = p.add_argument_group("automatic mode")
    g.add_argument("--auto", type=int, metavar="N", help="automatically find up to N highlights and clip them")
    g.add_argument("--method", choices=["auto", "heatmap", "audio", "keywords", "chapters"], default="auto",
                   help="auto = 'Most replayed' data if available, else audio loudness")
    g.add_argument("--length", type=float, default=30, help="length of auto clips in seconds (default 30)")
    g.add_argument("--keywords", help="comma-separated words/phrases for --method keywords")
    g.add_argument("--lang", default="en", help="caption language for --method keywords")
    g.add_argument("--list-only", action="store_true",
                   help="only print the found clips (clips-file format) so you can edit them; don't download")
    p.add_argument("--info", action="store_true", help="print video info and chapters, then exit")
    p.add_argument("--cookies", help="cookies.txt for age-restricted/members videos")
    p.add_argument("--cookies-from-browser", metavar="BROWSER", help="e.g. chrome, firefox")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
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
        print("Fetching video info...")
        info = get_info(args.url, args)
    title, total = info.get("title", "video"), info.get("duration") or 0
    chapters = info.get("chapters") or []

    if args.info:
        print(f"Title:    {title}\nChannel:  {info.get('channel')}\nDuration: {fmt_time(total)}")
        for c in chapters:
            print(f"  {fmt_time(c['start_time']):>11} - {fmt_time(c['end_time']):<11} {c['title']}")
        if not chapters:
            print("  (no chapters)")
        return 0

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
        log = (lambda m: print(m, file=sys.stderr)) if args.list_only else print
        try:
            found = highlights.suggest(str(local or args.url), info, args.method, args.auto, args.length,
                                       (args.keywords or "").split(","), base_opts(args), args.lang, log)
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
    full_video: Path | None = local  # cached full video (local file or fallback download)
    use_fallback = args.full_download or local is not None
    with tempfile.TemporaryDirectory(prefix="ytclip_") as tmp:
        for i, c in enumerate(clips, 1):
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
                    try:
                        raw = download_section(args.url, c, Path(tmp) / f"part{i}", args)
                    except yt_dlp.utils.DownloadError:
                        print("   section download blocked; falling back to full download + local cut")
                        use_fallback = True
                if raw is None:
                    if full_video is None:
                        print("   downloading full video (once, reused for all clips)...")
                        try:
                            full_video = download_full(args.url, Path(tmp) / "full", args)
                        except yt_dlp.utils.DownloadError as e:
                            print(f"   ! download failed: {e}\n   aborting remaining clips", file=sys.stderr)
                            break
                    raw = cut_local(full_video, c, Path(tmp) / f"cut{i}", args)
                finish(raw, dest, args)
            except (yt_dlp.utils.DownloadError, subprocess.CalledProcessError, RuntimeError) as e:
                print(f"   ! failed: {e}", file=sys.stderr)
                continue
            print(f"   -> {dest}")
            made.append(dest)

    print(f"Done: {len(made)}/{len(clips)} clip(s) written.")
    return 0 if len(made) == len(clips) else 1


if __name__ == "__main__":
    sys.exit(main())
