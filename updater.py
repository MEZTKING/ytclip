"""Keep yt-dlp up to date without rebuilding the app.

YouTube changes often and old yt-dlp versions stop working within weeks. The packaged
exe can't `pip install`, so this module downloads the latest yt-dlp wheel (and the
matching yt-dlp-ejs helper) from PyPI, verifies its SHA-256, unpacks it into a user
folder, and puts it ahead of the bundled copy on sys.path.

Call `activate()` BEFORE anything imports yt_dlp.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

PACKAGES = {"yt-dlp": "yt_dlp", "yt-dlp-ejs": "yt_dlp_ejs"}
CHECK_EVERY = 12 * 3600  # seconds between automatic checks


def base_dir() -> Path:
    root = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(root) / "ytclip" / "packages"


def vtuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)) or (0,)


def bundled_version(dist: str) -> str:
    try:
        from importlib.metadata import version
        return version(dist)
    except Exception:
        return "0"


def installed_versions(dist: str) -> list[str]:
    d = base_dir() / dist
    if not d.is_dir():
        return []
    vs = [p.name for p in d.iterdir() if p.is_dir() and (p / ".complete").exists()]
    return sorted(vs, key=vtuple, reverse=True)


def activate() -> dict[str, str]:
    """Put downloaded packages that are newer than the bundled ones first on sys.path.
    Returns {dist: version_in_use}."""
    in_use = {}
    for dist, mod in PACKAGES.items():
        bundled = bundled_version(dist)
        inst = installed_versions(dist)
        if inst and vtuple(inst[0]) > vtuple(bundled) and mod not in sys.modules:
            sys.path.insert(0, str(base_dir() / dist / inst[0]))
            in_use[dist] = inst[0]
        else:
            in_use[dist] = bundled
    return in_use


def _pypi(dist: str, version: str | None = None, timeout: float = 8) -> dict:
    url = f"https://pypi.org/pypi/{dist}/{version + '/' if version else ''}json"
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def _install_wheel(dist: str, meta: dict, timeout: float) -> str:
    version = meta["info"]["version"]
    wheel = next((u for u in meta["urls"] if u["packagetype"] == "bdist_wheel"
                  and u["filename"].endswith("py3-none-any.whl")), None)
    if not wheel:
        raise RuntimeError(f"no universal wheel for {dist} {version}")
    with urllib.request.urlopen(wheel["url"], timeout=timeout * 6) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        raise RuntimeError(f"checksum mismatch for {wheel['filename']}")
    dest = base_dir() / dist / version
    tmp = dest.with_name(version + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():  # guard against path traversal
            if name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeError("unsafe path in wheel")
        z.extractall(tmp)
    (tmp / ".complete").write_text(version)
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    for old in installed_versions(dist)[2:]:  # keep the newest two
        shutil.rmtree(base_dir() / dist / old, ignore_errors=True)
    return version


def update(force: bool = False, timeout: float = 8, log=print) -> dict:
    """Check PyPI and install a newer yt-dlp if there is one.
    Returns {"checked": bool, "yt-dlp": version, "updated": bool, "error": str|None}."""
    stamp = base_dir() / ".last_check"
    result = {"checked": False, "updated": False, "error": None,
              "yt-dlp": current_version("yt-dlp")}
    if not force and stamp.exists() and time.time() - stamp.stat().st_mtime < CHECK_EVERY:
        return result
    try:
        base_dir().mkdir(parents=True, exist_ok=True)
        meta = _pypi("yt-dlp", timeout=timeout)
        latest = meta["info"]["version"]
        result["checked"] = True
        have = current_version("yt-dlp")
        if vtuple(latest) > vtuple(have):
            log(f"Updating yt-dlp {have} -> {latest} ...")
            _install_wheel("yt-dlp", meta, timeout)
            # install the exact yt-dlp-ejs version this yt-dlp expects
            pin = next((m[1] for r in meta["info"].get("requires_dist") or []
                        if (m := re.match(r"yt-dlp-ejs\s*==\s*([\d.]+)", r))), None)
            if pin and vtuple(pin) > vtuple(current_version("yt-dlp-ejs")):
                _install_wheel("yt-dlp-ejs", _pypi("yt-dlp-ejs", pin, timeout), timeout)
            result["updated"] = True
            result["yt-dlp"] = latest
            log(f"yt-dlp updated to {latest} (takes effect for new jobs; restart to update the info panel)")
        stamp.touch()
    except Exception as e:  # offline, PyPI down, etc. -> keep using what we have
        result["error"] = str(e)
    return result


def current_version(dist: str) -> str:
    inst = installed_versions(dist)
    b = bundled_version(dist)
    return inst[0] if inst and vtuple(inst[0]) > vtuple(b) else b


if __name__ == "__main__":
    print(update(force="--force" in sys.argv))
