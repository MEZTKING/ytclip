#!/usr/bin/env python3
"""Simple web UI for ytclip. No extra dependencies beyond ytclip's own.

    python webui.py            # then open http://127.0.0.1:8765
    python webui.py --port 9000 --host 0.0.0.0
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import ytclip

FROZEN = getattr(sys, "frozen", False)  # running as a packaged exe (PyInstaller)
HERE = Path(__file__).resolve().parent
RES = Path(getattr(sys, "_MEIPASS", HERE))
JOBS_DIR = (Path.home() / "Videos" / "ytclip") if FROZEN else (HERE / "web_clips")
INDEX_HTML = RES / "web" / "index.html"
CLIP_LINE = re.compile(r"^(\S+)\t(\S+)\t(.*)$")
CLIP_LABEL = re.compile(r"^\[(\d+)/(\d+)\] (\S+) -> (\S+) \(")   # "[2/5] 1:02.00 -> 1:32.00 (30.0s)  name"
CLIP_DONE = re.compile(r"^\s+-> (.+)$")
CLIP_FRAME = re.compile(r"^\s+framing: fixed at ([0-9.]+)%")


def ytclip_cmd() -> list[str]:
    """Command prefix that runs the ytclip CLI (works from source and from the exe)."""
    if FROZEN:
        return [sys.executable, "--ytclip-cli", "--progress"]
    return [sys.executable, "-u", str(HERE / "ytclip.py"), "--progress"]
FORMATS = {"mp4", "gif", "mp3"}

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


# ---------------------------------------------------------------- jobs
def run_job(job_id: str, cmd: list[str]) -> None:
    job = jobs[job_id]
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}  # no extra console window
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", bufsize=1, env=env, **kw)
    with jobs_lock:
        job["proc"] = proc
    current = None
    for line in proc.stdout:
        line = line.rstrip()
        if line.startswith("@@progress "):
            try:
                prog = json.loads(line[11:])
            except ValueError:
                continue
            with jobs_lock:
                job["progress"] = prog
            continue
        with jobs_lock:
            m = CLIP_LINE.match(line) if job["kind"] == "suggest" else None
            if m:
                job["suggestions"].append({"start": m[1], "end": m[2], "name": m[3]})
                continue
            job["log"].append(line)
            # remember which times each output file was cut from, so a clip can be redone
            if (m := CLIP_LABEL.match(line)):
                try:
                    current = {"start": ytclip.parse_time(m[3]), "end": ytclip.parse_time(m[4]),
                               "name": line.split(")", 1)[1].strip() if ")" in line else ""}
                except ValueError:
                    current = None
            elif (m := CLIP_FRAME.match(line)) and current:
                current["crop_x"] = float(m[1]) / 100
            elif (m := CLIP_DONE.match(line)) and current:
                job["clips"][Path(m[1].strip()).name] = current
    proc.wait()
    out_dir = JOBS_DIR / job_id
    with jobs_lock:
        job.pop("proc", None)
        job["files"] = sorted(f.name for f in out_dir.iterdir()
                              if f.suffix.lower() in (".mp4", ".gif", ".mp3")) if out_dir.exists() else []
        job["meta"] = {}
        for f in job["files"]:  # AI titles saved next to each clip
            side = out_dir / (Path(f).stem + ".json")
            if side.exists():
                try:
                    job["meta"][f] = json.loads(side.read_text(encoding="utf-8"))
                except ValueError:
                    pass
        if job.get("cancelled"):
            job["status"] = "cancelled"
        elif job["kind"] == "suggest":
            job["status"] = "done" if proc.returncode == 0 and job["suggestions"] else "failed"
        else:
            job["status"] = "done" if proc.returncode == 0 else ("partial" if job["files"] else "failed")


def check_url(data: dict) -> str:
    url = str(data.get("url", "")).strip()
    if not re.match(r"^https?://", url):
        raise ValueError("URL must start with http:// or https://")
    return url


def auto_args(data: dict) -> list[str]:
    a = data.get("auto") or {}
    method = a.get("method", "auto")
    if method not in ("auto", "heatmap", "audio", "keywords", "chapters"):
        raise ValueError("bad auto method")
    args = ["--auto", str(max(1, min(50, int(a.get("count", 5))))), "--method", method,
            "--length", str(max(3.0, min(600.0, float(a.get("length", 30)))))]
    if a.get("skip_intro") not in (None, "", "auto"):
        args += ["--skip-intro", str(max(0.0, float(a["skip_intro"])))]
    if a.get("snap") is False:
        args.append("--no-snap")
    for key, flag in (("search_from", "--search-from"), ("search_to", "--search-to")):
        v = str(a.get(key) or "").strip()
        if v:
            if not re.fullmatch(r"[0-9hms:. ]{1,20}", v):
                raise ValueError("couldn't read the search range")
            args += [flag, v.replace(" ", "")]
    if method == "keywords":
        kw = str(a.get("keywords", "")).strip()
        if not kw:
            raise ValueError("enter one or more keywords")
        args += ["--keywords", kw, "--lang", re.sub(r"[^\w-]", "", str(a.get("lang", "en"))) or "en"]
    return args


def launch(kind: str, job_id: str, cmd: list[str], request: dict | None = None) -> str:
    with jobs_lock:
        jobs[job_id] = {"kind": kind, "status": "running", "log": [], "files": [], "suggestions": [],
                        "progress": None, "started": time.time(), "clips": {},
                        # what was asked for (minus the clip list): lets the UI redo one clip the same way
                        "request": {k: v for k, v in (request or {}).items() if k not in ("clips", "auto")}}
    threading.Thread(target=run_job, args=(job_id, cmd), daemon=True).start()
    return job_id


def start_suggest(data: dict) -> str:
    url = check_url(data)
    job_id = uuid.uuid4().hex[:12]
    return launch("suggest", job_id, [*ytclip_cmd(), url, *auto_args(data), *cookie_args(data), "--list-only"])


def start_job(data: dict) -> str:
    url = check_url(data)
    clips = [] if data.get("auto") else (data.get("clips") or [])
    if not clips and not data.get("auto"):
        raise ValueError("add at least one clip")

    lines = []
    for i, c in enumerate(clips, 1):
        start, end = str(c.get("start", "")).strip(), str(c.get("end", "")).strip()
        try:
            s = ytclip.parse_time(start)
            e = s + float(end[1:]) if end.startswith("+") else ytclip.parse_time(end)
        except ValueError:
            raise ValueError(f"clip {i}: bad time format")
        if e <= s:
            raise ValueError(f"clip {i}: end must be after start")
        name = re.sub(r"[^\w\s-]", "", str(c.get("name", "")))[:60].strip()
        crop = ""
        if c.get("crop_x") not in (None, ""):
            crop = f"crop={min(1.0, max(0.0, float(c['crop_x']))):.4f} "
        lines.append(f"{s} {e} {crop}{name}".rstrip())

    fmt = data.get("format", "mp4")
    if fmt not in FORMATS:
        raise ValueError("bad format")

    job_id = uuid.uuid4().hex[:12]
    out_dir = JOBS_DIR / job_id
    out_dir.mkdir(parents=True)
    cmd = [*ytclip_cmd(), url, "-o", str(out_dir), "-f", fmt,
           "--height", str(int(data.get("height", 1080))),
           "--speed", str(float(data.get("speed", 1.0))),
           "--padding", str(float(data.get("padding", 0)))]
    if data.get("vertical"):
        cmd += ["--vertical", "--vertical-mode", "center" if data.get("vertical_mode") == "center" else "face"]
    cap = data.get("captions") or {}
    if cap.get("enabled"):
        style = cap.get("style") if cap.get("style") in ("bold", "clean") else "bold"
        pos = cap.get("position") if cap.get("position") in ("bottom", "center", "top") else "bottom"
        color = cap.get("color", "#FFE600")
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", str(color)):
            color = "#FFE600"
        cmd += ["--captions", "--caption-style", style, "--caption-position", pos, "--caption-color", color,
                "--caption-words", str(max(1, min(8, int(cap.get("words", 3)))))]
        lang = re.sub(r"[^\w-]", "", str(cap.get("lang", "en"))) or "en"
        if not data.get("auto") or (data.get("auto") or {}).get("method") != "keywords":
            cmd += ["--lang", lang]
    if data.get("ai_titles"):
        cmd.append("--ai-titles")
    if data.get("mute"):
        cmd.append("--mute")
    if data.get("full_download"):
        cmd.append("--full-download")
    if data.get("auto"):
        cmd += auto_args(data)
    else:
        clips_file = out_dir / "clips.txt"
        clips_file.write_text("\n".join(lines) + "\n")
        cmd += ["--clips", str(clips_file)]
    return launch("clip", job_id, cmd + cookie_args(data), data)


def cookie_args(data: dict) -> list[str]:
    browser = str(data.get("cookies_browser", "")).strip().lower()
    if browser in ("chrome", "firefox", "edge", "brave", "opera", "vivaldi", "safari", "chromium"):
        return ["--cookies-from-browser", browser]
    return []


def video_info(url: str) -> dict:
    args = SimpleNamespace(verbose=False, cookies=None, cookies_from_browser=None)
    info = ytclip.get_info(url, args)
    return {
        "id": info.get("id"),
        "extractor": info.get("extractor_key"),
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "duration": info.get("duration") or 0,
        "width": info.get("width"), "height": info.get("height"),
        "thumbnail": info.get("thumbnail"),
        "chapters": [{"title": c["title"], "start": c["start_time"], "end": c["end_time"]}
                     for c in info.get("chapters") or []],
    }


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = "ytclip-web"

    def log_message(self, fmt, *a):  # quieter console
        if self.path.startswith("/api/job/"):
            return
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % a))

    def send_json(self, obj, status=HTTPStatus.OK):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        path = unquote(self.path.split("?", 1)[0])
        if path == "/api/config":
            return self.send_json(app_config())
        if path == "/api/channels":
            import channels
            return self.send_json({**channels.listing(), **SCANNER.status()})
        if path == "/":
            body = INDEX_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif m := re.fullmatch(r"/api/job/([0-9a-f]{12})", path):
            with jobs_lock:
                job = jobs.get(m[1])
                snap = {k: v for k, v in job.items() if k != "proc"} if job else None
                snap = json.loads(json.dumps(snap)) if snap else None
            if snap is None:
                return self.send_json({"error": "no such job"}, HTTPStatus.NOT_FOUND)
            self.send_json(snap)
        elif m := re.fullmatch(r"/files/([0-9a-f]{12})/([^/]+)", path):
            self.serve_file(JOBS_DIR / m[1] / m[2], download="dl=1" in self.path)
        else:
            self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def serve_file(self, f: Path, download: bool):
        try:
            f = f.resolve()
            f.relative_to(JOBS_DIR.resolve())
        except ValueError:
            return self.send_json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
        if not f.is_file():
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        size = f.stat().st_size
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and (m := re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())):
            if m[1]:
                start = int(m[1])
                end = int(m[2]) if m[2] else end
            elif m[2]:
                start = max(0, size - int(m[2]))
            end = min(end, size - 1)
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{f.name}"')
        self.end_headers()
        with f.open("rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    def do_POST(self):
        # Browsers can't add this header cross-site without a CORS preflight (which we never
        # approve), so other websites can't drive this local server.
        if self.headers.get("X-Ytclip") != "1":
            return self.send_json({"error": "missing X-Ytclip header"}, HTTPStatus.FORBIDDEN)
        try:
            data = self.read_json()
            if self.path == "/api/info":
                url = str(data.get("url", "")).strip()
                if not re.match(r"^https?://", url):
                    raise ValueError("URL must start with http:// or https://")
                self.send_json(video_info(url))
            elif self.path == "/api/clip":
                self.send_json({"job": start_job(data)})
            elif self.path == "/api/suggest":
                self.send_json({"job": start_suggest(data)})
            elif m := re.fullmatch(r"/api/job/([0-9a-f]{12})/cancel", self.path):
                with jobs_lock:
                    job = jobs.get(m[1])
                    if job and job.get("proc"):
                        job["cancelled"] = True
                        job["proc"].terminate()
                self.send_json({"ok": True})
            elif self.path.startswith("/api/channels/"):
                self.send_json(channels_api(self.path.rsplit("/", 1)[1], data))
            elif self.path == "/api/settings":
                import aititles
                if "anthropic_api_key" in data:
                    key = str(data["anthropic_api_key"] or "").strip()
                    if key and not re.fullmatch(r"[\w-]{20,300}", key):
                        raise ValueError("that doesn't look like an Anthropic API key")
                    aititles.save_config(anthropic_api_key=key)
                self.send_json(app_config())
            elif self.path == "/api/update":
                import updater
                r = updater.update(force=True, log=lambda m: None)
                self.send_json({**r, "config": app_config()})
            elif self.path == "/api/open-folder":
                job = str(data.get("job", ""))
                folder = JOBS_DIR / job if re.fullmatch(r"[0-9a-f]{12}", job) else JOBS_DIR
                folder.mkdir(parents=True, exist_ok=True)
                open_path(folder)
                self.send_json({"ok": True})
            else:
                self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except (ValueError, json.JSONDecodeError) as e:
            self.send_json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
        except Exception as e:  # yt-dlp errors etc.
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
            self.send_json({"error": msg}, HTTPStatus.BAD_GATEWAY)


# ---------------------------------------------------------------- channels
class _LazyScanner:
    """channels.Scanner, created on first use (keeps startup fast)."""
    _s = None

    def get(self):
        if self._s is None:
            import channels
            self._s = channels.Scanner()
        return self._s

    def status(self) -> dict:
        return self.get().status()


SCANNER = _LazyScanner()


def channels_api(action: str, data: dict) -> dict:
    import channels
    if action == "add":
        ch = channels.add_channel(str(data.get("channel", "")))
        SCANNER.get().start(only=ch["url"])  # list its videos straight away
    elif action == "remove":
        channels.remove_channel(str(data.get("url", "")))
    elif action == "scan":
        SCANNER.get().start()
    elif action == "settings":
        channels.set_settings(data.get("settings") or {})
    elif action == "video":
        channels.set_status(str(data.get("id", "")), str(data.get("status", "")))
    else:
        raise ValueError("unknown action")
    return {**channels.listing(), **SCANNER.status()}


def app_config() -> dict:
    import aititles
    import captions
    import facetrack
    import updater
    ai_ok, ai_why = aititles.available()
    return {
        "output_dir": str(JOBS_DIR),
        "ytdlp_version": updater.current_version("yt-dlp"),
        "ai": {"available": ai_ok, "reason": ai_why, "has_key": bool(aititles.api_key()),
               "key_from_env": bool(os.environ.get("ANTHROPIC_API_KEY")), "model": aititles.DEFAULT_MODEL},
        "face_tracking": facetrack.available(),
        "whisper": captions.whisper_available(),
    }


def open_path(p: Path) -> None:
    if os.name == "nt":
        os.startfile(p)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(p)])
    else:
        subprocess.Popen(["xdg-open", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main(argv=None, open_browser=False):
    p = argparse.ArgumentParser(description="Web UI for ytclip")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", action="store_true", help="open the UI in your browser")
    a = p.parse_args(argv)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        srv = ThreadingHTTPServer((a.host, a.port), Handler)
    except OSError:  # port busy -> pick a free one
        srv = ThreadingHTTPServer((a.host, 0), Handler)
    url = f"http://{'127.0.0.1' if a.host in ('0.0.0.0', '') else a.host}:{srv.server_address[1]}"
    print(f"ytclip web UI running at {url}\nClips are saved in {JOBS_DIR}\nClose this window to quit.")
    SCANNER.get().start_timer()  # re-check watched channels every few hours while open
    if a.open or open_browser:
        import webbrowser
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
