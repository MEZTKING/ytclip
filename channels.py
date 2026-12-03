"""Watch YouTube channels and list the videos worth clipping.

New uploads (and past live streams) are listed with one quick request per channel,
then each new video's "Most replayed" graph is read - no download needed - and scored
by how strongly its best moments stand out. Videos too new to have replay data yet are
checked again on later scans.

    python channels.py add @SomeChannel
    python channels.py scan
    python channels.py list
"""
from __future__ import annotations

import json
import re
import statistics
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import yt_dlp

import aititles  # shares the app's settings folder
import highlights

DEFAULTS = {
    "auto_scan": True,
    "interval_hours": 6,      # how often to check while the app is open
    "max_age_days": 14,       # ignore videos older than this
    "per_channel": 10,        # newest N uploads (and N past streams) per channel
    "min_minutes": 2,         # skip Shorts and tiny videos
    "include_streams": True,  # past live streams (long VODs)
    "clip_length": 30,        # length of the suggested moments
}
TAB_SUFFIX = re.compile(r"/(videos|streams|shorts|featured|live|playlists|community|about)/?$")


def store_path() -> Path:
    return aititles.config_path().parent / "channels.json"


# ---------------------------------------------------------------- storage
_lock = threading.RLock()


def load() -> dict:
    with _lock:
        try:
            data = json.loads(store_path().read_text(encoding="utf-8"))
        except Exception:
            data = {}
        data.setdefault("channels", [])
        data.setdefault("videos", {})
        data["settings"] = {**DEFAULTS, **data.get("settings", {})}
        data.setdefault("last_scan", 0)
        return data


def save(data: dict) -> None:
    with _lock:
        p = store_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)


def update(fn) -> dict:
    """Load, change with fn(data), save - atomically with respect to other threads."""
    with _lock:
        data = load()
        fn(data)
        save(data)
        return data


# ---------------------------------------------------------------- channels
def normalise_channel(text: str) -> str:
    """'@name', a channel id, or any channel/playlist link -> a canonical URL."""
    t = text.strip()
    if re.fullmatch(r"@[\w.\-]{2,100}", t):
        return f"https://www.youtube.com/{t}"
    if re.fullmatch(r"UC[\w-]{22}", t):
        return f"https://www.youtube.com/channel/{t}"
    if not re.match(r"^https?://", t):
        if re.match(r"^(www\.|m\.)?youtube\.com/", t):
            t = "https://" + t
        else:
            raise ValueError("enter a channel link, @handle or channel ID")
    if "list=" in t:  # a playlist works too
        return t
    t = re.sub(r"[?#].*$", "", t).rstrip("/")
    t = TAB_SUFFIX.sub("", t)
    t = t.replace("://m.youtube.com", "://www.youtube.com").replace("://youtube.com", "://www.youtube.com")
    return t


def _ydl(extra: dict | None = None, cookies: dict | None = None) -> yt_dlp.YoutubeDL:
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 30,
            "retries": 3, **(cookies or {}), **(extra or {})}
    return yt_dlp.YoutubeDL(opts)


def list_tab(url: str, n: int, cookies: dict | None = None) -> tuple[dict, list[dict]]:
    """Newest n entries of a channel tab (or playlist), without opening each video."""
    with _ydl({"extract_flat": "in_playlist", "playlistend": n}, cookies) as y:
        info = y.extract_info(url, download=False)
    return info, [e for e in (info.get("entries") or []) if e and e.get("id")]


def add_channel(text: str, cookies: dict | None = None) -> dict:
    url = normalise_channel(text)
    data = load()
    if any(c["url"] == url for c in data["channels"]):
        raise ValueError("that channel is already in the list")
    probe = url if "list=" in url else url + "/videos"
    try:
        info, _ = list_tab(probe, 1, cookies)
    except yt_dlp.utils.DownloadError as e:
        raise ValueError("couldn't open that channel: " + str(e).replace("ERROR: ", "")[:200])
    ch = {"url": url, "name": info.get("channel") or info.get("uploader") or info.get("title") or url,
          "id": info.get("channel_id") or info.get("id"), "added": time.time(), "last_scan": 0}
    update(lambda d: d["channels"].append(ch))
    return ch


def remove_channel(url: str) -> None:
    def fn(d):
        d["channels"] = [c for c in d["channels"] if c["url"] != url]
        d["videos"] = {k: v for k, v in d["videos"].items() if v.get("channel_url") != url}
    update(fn)


# ---------------------------------------------------------------- scoring
def score_video(info: dict, duration: float, clip_length: float) -> dict:
    """Score how clippable a video is from its 'Most replayed' graph.
    score = how far the best moment rises above the video's typical level (0-100)."""
    hm = info.get("heatmap") or []
    if not hm:
        return {"has_heatmap": False, "score": None, "moments": []}
    duration = duration or info.get("duration") or hm[-1]["end_time"]
    series = highlights.heatmap_series({**info, "duration": duration})
    if not series:
        return {"has_heatmap": False, "score": None, "moments": []}
    base = statistics.median(v for _, v in series)
    # Everyone starts at 0:00, so the opening always looks "replayed". Long streams have a
    # long warm-up, so ignore more of their start.
    intro = min(300.0, duration * 0.05) if duration > 1800 else highlights.intro_cutoff(duration, None)
    series = [(t, v) for t, v in series if t >= intro]
    count = 3 if duration < 600 else 5 if duration < 3600 else 8
    # keep moments apart so the list shows different parts of the video, not one peak 3 times
    gap = max(clip_length * 2, duration * 0.02)
    picks = highlights.pick_windows(series, 0.5, clip_length, count, duration, min_gap=gap, lo=intro)
    moments = [{"start": round(s, 1), "end": round(e, 1), "score": max(0, round((sc - base) * 100))}
               for s, e, sc in picks]
    moments.sort(key=lambda m: -m["score"])
    top = moments[0]["score"] if moments else 0
    return {"has_heatmap": True, "score": top, "moments": moments}


def _age_days(upload_date: str | None) -> float | None:
    if not upload_date:
        return None
    try:
        d = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - d).total_seconds() / 86400


def needs_scan(v: dict | None, max_age: float) -> bool:
    if v is None:
        return True
    if v.get("status") == "dismissed":
        return False
    age = _age_days(v.get("upload_date"))
    if age is not None and age > max_age:
        return False
    since = (time.time() - v.get("scanned_at", 0)) / 3600
    if not v.get("has_heatmap"):
        return since >= 3          # replay data appears after a while: look again
    if age is not None and age < 3:
        return since >= 12         # still changing in the first days
    return False


def fetch_video(vid: str, cookies: dict | None = None) -> dict:
    # Only metadata + replay graph: no stream URLs, so no player to solve (fast) and it
    # still works when YouTube asks to "confirm you're not a bot" for the streams.
    with _ydl({"ignore_no_formats_error": True, "extractor_args": {"youtube": {"player_skip": ["js"]}}},
              cookies) as y:
        return y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False)


# ---------------------------------------------------------------- scanning
class Scanner:
    """Runs scans in a background thread and re-checks on a timer while the app is open."""

    def __init__(self):
        self.running = False
        self.progress = {"done": 0, "total": 0, "label": ""}
        self.message = ""
        self.cookies: dict = {}
        self._thread: threading.Thread | None = None
        self._stop = False

    def status(self) -> dict:
        return {"running": self.running, "progress": dict(self.progress), "message": self.message}

    def start(self, only: str | None = None) -> bool:
        if self.running:
            return False
        self.running = True
        self._thread = threading.Thread(target=self._run, args=(only,), daemon=True)
        self._thread.start()
        return True

    def start_timer(self) -> None:
        def loop():
            while not self._stop:
                time.sleep(60)
                try:
                    d = load()
                    s = d["settings"]
                    oldest = min((c.get("last_scan") or 0) for c in d["channels"]) if d["channels"] else 0
                    due = time.time() - oldest >= float(s["interval_hours"]) * 3600
                    if s["auto_scan"] and d["channels"] and due and not self.running:
                        self.start()
                except Exception:
                    pass
        threading.Thread(target=loop, daemon=True).start()

    def _run(self, only: str | None) -> None:
        try:
            n_new = scan(only, self.cookies, progress=self._on_progress)
            self.message = (f"Found {n_new} new video(s) with clippable moments." if n_new
                            else "Up to date - no new clippable videos.")
        except Exception as e:
            self.message = "Check failed: " + str(e).replace("ERROR: ", "")[:200]
        finally:
            self.running = False
            self.progress = {"done": 0, "total": 0, "label": ""}

    def _on_progress(self, done: int, total: int, label: str) -> None:
        self.progress = {"done": done, "total": total, "label": label}


def scan(only: str | None = None, cookies: dict | None = None, progress=None, log=None) -> int:
    """Check every channel (or just `only`). Returns how many videos newly got moments."""
    data = load()
    s = data["settings"]
    channels = [c for c in data["channels"] if not only or c["url"] == only]
    max_age, min_len = float(s["max_age_days"]), float(s["min_minutes"]) * 60
    per = max(1, min(50, int(s["per_channel"])))

    # 1) list each channel's newest uploads and streams (one request per tab)
    todo: list[tuple[dict, dict, str]] = []
    for ci, ch in enumerate(channels):
        if progress:
            progress(0, 0, f"listing {ch['name']} ({ci + 1}/{len(channels)})")
        tabs = [ch["url"]] if "list=" in ch["url"] else \
            [ch["url"] + "/videos"] + ([ch["url"] + "/streams"] if s["include_streams"] else [])
        for tab in tabs:
            try:
                _, entries = list_tab(tab, per, cookies)
            except yt_dlp.utils.DownloadError as e:
                if "/streams" in tab and "does not have a streams tab" in str(e).lower():
                    continue
                if log:
                    log(f"  {ch['name']}: {str(e)[:150]}")
                continue
            for e in entries:
                if e.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                    continue  # not finished yet
                if e.get("duration") and e["duration"] < min_len:
                    continue
                if needs_scan(data["videos"].get(e["id"]), max_age):
                    todo.append((ch, e, "stream" if "/streams" in tab else "video"))

    # 2) read each new video's replay graph
    newly = 0
    for i, (ch, e, kind) in enumerate(todo):
        if progress:
            progress(i, len(todo), f"{ch['name']}: {e.get('title') or e['id']}")
        try:
            info = fetch_video(e["id"], cookies)
        except yt_dlp.utils.DownloadError as ex:
            if log:
                log(f"  {e['id']}: {str(ex)[:150]}")
            continue
        age = _age_days(info.get("upload_date"))
        if age is not None and age > max_age:
            continue
        duration = float(info.get("duration") or e.get("duration") or 0)
        if duration and duration < min_len:
            continue
        sc = score_video(info, duration, float(s["clip_length"]))
        vid = e["id"]

        def put(d, vid=vid, info=info, sc=sc, duration=duration):
            old = d["videos"].get(vid, {})
            d["videos"][vid] = {
                "id": vid, "title": info.get("title") or e.get("title") or vid, "kind": kind,
                "channel": ch["name"], "channel_url": ch["url"], "duration": duration,
                "views": info.get("view_count") or e.get("view_count"),
                "upload_date": info.get("upload_date"),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
                "first_seen": old.get("first_seen", time.time()), "scanned_at": time.time(),
                "status": old.get("status", "new"), **sc}
        if sc["has_heatmap"] and not (data["videos"].get(vid) or {}).get("has_heatmap"):
            newly += 1
        data = update(put)
        if log:
            log(f"  {'%3s' % (sc['score'] if sc['has_heatmap'] else '-')}  {info.get('title')}")
        time.sleep(0.5)  # be gentle with YouTube

    def finish(d):
        now = time.time()
        for c in d["channels"]:
            if not only or c["url"] == only:
                c["last_scan"] = now
        if not only:
            d["last_scan"] = now
        # forget videos well past the age limit
        d["videos"] = {k: v for k, v in d["videos"].items()
                       if (_age_days(v.get("upload_date")) or 0) <= max_age * 2}
    update(finish)
    return newly


def listing() -> dict:
    """Everything the UI needs: channels, settings and the ranked videos."""
    d = load()
    urls = {c["url"] for c in d["channels"]}
    vids = [v for v in d["videos"].values() if v.get("channel_url") in urls]
    vids.sort(key=lambda v: (v.get("score") is None, -(v.get("score") or 0), -(v.get("first_seen") or 0)))
    last = max([c.get("last_scan") or 0 for c in d["channels"]] or [0])
    return {"channels": d["channels"], "settings": d["settings"], "videos": vids, "last_scan": last}


def set_settings(values: dict) -> dict:
    clean = {}
    for k, default in DEFAULTS.items():
        if k not in values:
            continue
        v = values[k]
        if isinstance(default, bool):
            clean[k] = bool(v)
        else:
            v = float(v)
            lim = {"interval_hours": (0.5, 168), "max_age_days": (1, 365), "per_channel": (1, 50),
                   "min_minutes": (0, 600), "clip_length": (5, 600)}[k]
            clean[k] = max(lim[0], min(lim[1], v))
            if isinstance(default, int):
                clean[k] = int(round(clean[k])) if k != "interval_hours" else clean[k]
    return update(lambda d: d["settings"].update(clean))["settings"]


def set_status(vid: str, status: str) -> None:
    if status not in ("new", "dismissed", "clipped"):
        raise ValueError("bad status")
    def fn(d):
        if vid in d["videos"]:
            d["videos"][vid]["status"] = status
    update(fn)


# ---------------------------------------------------------------- command line
def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="Watch YouTube channels for clippable videos")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="add a channel (@handle, link or ID)")
    a.add_argument("channel")
    r = sub.add_parser("remove", help="remove a channel")
    r.add_argument("channel")
    sub.add_parser("scan", help="check all channels now")
    sub.add_parser("list", help="show clippable videos, best first")
    sub.add_parser("channels", help="show the channel list")
    args = p.parse_args(argv)
    if args.cmd == "add":
        ch = add_channel(args.channel)
        print(f"added {ch['name']}  ({ch['url']})")
    elif args.cmd == "remove":
        remove_channel(normalise_channel(args.channel))
    elif args.cmd == "channels":
        for c in load()["channels"]:
            print(f"{c['name']}\t{c['url']}")
    elif args.cmd == "scan":
        n = scan(progress=lambda d, t, l: None, log=print)
        print(f"{n} new video(s) with moments")
    else:
        for v in listing()["videos"]:
            if v.get("status") == "dismissed":
                continue
            moments = "  ".join(f"{highlights_fmt(m['start'])}(+{m['score']})" for m in v["moments"][:4])
            sc = "  -" if v.get("score") is None else f"{v['score']:3d}"
            print(f"{sc}  {v['title'][:60]:<60}  {v['url']}\n      {moments or '(no replay data yet)'}")
    return 0


def highlights_fmt(t: float) -> str:
    t = int(t)
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


if __name__ == "__main__":
    raise SystemExit(main())
