"""Entry point for the packaged app (ytclip.exe).

  ytclip.exe                      -> starts the web UI and opens it in your browser
  ytclip.exe --ytclip-cli ARGS    -> runs the command-line clipper (used internally, works for you too)
"""
import os
import sys
from pathlib import Path


def _setup_path() -> None:
    # Make bundled ffmpeg/ffprobe/deno (shipped next to the exe or inside the bundle) findable.
    dirs = [Path(sys.executable).parent, Path(getattr(sys, "_MEIPASS", ".")), Path(__file__).parent]
    extra = [str(d / sub) for d in dirs for sub in ("", "bin") if (d / sub).is_dir()]
    os.environ["PATH"] = os.pathsep.join(extra + [os.environ.get("PATH", "")])


def main() -> int:
    _setup_path()
    import updater
    updater.activate()  # use a newer downloaded yt-dlp if we have one (must run before importing it)
    if len(sys.argv) > 1 and sys.argv[1] == "--ytclip-cli":
        try:
            sys.stdout.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
        except Exception:
            pass
        import ytclip
        return ytclip.main(sys.argv[2:]) or 0
    no_browser = "--no-browser" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--no-browser"]
    import threading
    import webui

    def bg_update():  # YouTube changes often; keep yt-dlp fresh without a new app release
        r = updater.update(log=print)
        if r.get("error"):
            print(f"(yt-dlp update check failed: {r['error'][:100]})")
    threading.Thread(target=bg_update, daemon=True).start()
    webui.main(args, open_browser=not no_browser)
    return 0


if __name__ == "__main__":
    sys.exit(main())
