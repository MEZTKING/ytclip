# PyInstaller build spec for ytclip.
#   pyinstaller ytclip.spec
# Put ffmpeg / ffprobe / deno executables in ./bin before building to bundle them.
from pathlib import Path

bins = [(str(f), "bin") for f in Path("bin").glob("*") if f.is_file()] if Path("bin").is_dir() else []

a = Analysis(
    ["app.py"],
    pathex=["."],
    binaries=bins,
    datas=[("web/index.html", "web")],
    hiddenimports=["ytclip", "webui", "highlights"],
    excludes=["tkinter", "numpy", "matplotlib", "PIL", "pytest"],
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
