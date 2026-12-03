# PyInstaller build spec for ytclip.
#   pyinstaller ytclip.spec
# Put ffmpeg / ffprobe / deno executables in ./bin before building to bundle them.
from pathlib import Path
from PyInstaller.utils.hooks import copy_metadata

bins = [(str(f), "bin") for f in Path("bin").glob("*") if f.is_file()] if Path("bin").is_dir() else []

datas = [("web/index.html", "web"), ("models/*.onnx", "models")]
# the updater compares the bundled yt-dlp version with PyPI, so keep the package metadata
for dist in ("yt-dlp", "yt-dlp-ejs", "anthropic"):
    try:
        datas += copy_metadata(dist)
    except Exception:
        pass

a = Analysis(
    ["app.py"],
    pathex=["."],
    binaries=bins,
    datas=datas,
    hiddenimports=["ytclip", "webui", "highlights", "captions", "facetrack", "aititles", "updater", "channels", "cv2", "anthropic"],
    excludes=["tkinter", "matplotlib", "PIL", "pytest", "faster_whisper", "torch"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="ytclip",
    console=True,          # console window shows progress; closing it quits the app
    icon=None,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="ytclip", upx=False)
