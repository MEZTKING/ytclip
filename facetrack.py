"""Face-following crop for vertical (9:16) clips.

Samples frames with OpenCV, finds the main face, smooths the path into calm camera
moves (dead zone + zero-phase easing, fast re-centre on scene cuts), and writes an
ffmpeg `sendcmd` script that moves the crop window over time.
Falls back to a centre crop if OpenCV isn't installed or no faces are found.
"""
from __future__ import annotations

import os
import statistics
from pathlib import Path

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")  # hide harmless backend warnings in the log


def available() -> bool:
    try:
        import cv2  # noqa: F401
        return True
    except Exception:
        return False


MODEL_NAME = "face_detection_yunet_2023mar.onnx"  # YuNet, MIT licence (opencv_zoo)


def _model_path() -> Path:
    import sys
    for root in (Path(getattr(sys, "_MEIPASS", "")), Path(__file__).resolve().parent):
        p = root / "models" / MODEL_NAME
        if p.is_file():
            return p
    raise RuntimeError(f"face model {MODEL_NAME} not found")


def detect_path(video: Path, sample_fps: float = 4.0, log=print, progress=None):
    """Return (src_w, src_h, fps, [(t, face_center_x or None, face_w)])."""
    import cv2
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise RuntimeError("cannot open video for face tracking")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    sw, sh = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    n_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    every = max(1, round(fps / sample_fps))
    scale = 640 / sw if sw > 640 else 1.0
    dw, dh = int(sw * scale), int(sh * scale)
    det = cv2.FaceDetectorYN.create(str(_model_path()), "", (dw, dh), 0.6, 0.3, 50)
    out, idx, prev = [], 0, None
    while True:
        if idx % every:
            if not cap.grab():
                break
            idx += 1
            continue
        ok, frame = cap.read()
        if not ok:
            break
        t = idx / fps
        idx += 1
        if progress and n_frames:
            progress(idx / n_frames, f"{t:.0f}s of {n_frames / fps:.0f}s")
        small = cv2.resize(frame, (dw, dh)) if scale != 1.0 else frame
        _, faces = det.detect(small)
        faces = [] if faces is None else [f for f in faces if f[3] >= dh * 0.05]
        if faces:
            def score(f):  # bigger + more confident faces win; stick with the one we follow
                cx = (f[0] + f[2] / 2) / scale
                stick = 0 if prev is None else abs(cx - prev) / sw
                return f[2] * f[3] * f[14] * (1.0 - min(0.8, stick * 2))
            f = max(faces, key=score)
            cx = (f[0] + f[2] / 2) / scale
            prev = cx
            out.append((t, cx, f[2] / scale))
        else:
            out.append((t, None, 0))
    cap.release()
    found = sum(1 for _, c, _ in out if c is not None)
    log(f"   face tracking: face found in {found}/{len(out)} sampled frames")
    return sw, sh, fps, out


def steady_faces(samples, min_run: int = 3, min_share: float = 0.2):
    """Keep only faces seen for several samples in a row, and only if they're on screen for a
    real share of the clip. Brief detections are usually false (a creeper or a villager in
    gameplay, a face-like pattern) and must not decide where the whole clip is cropped."""
    cs = [c for _, c, _ in samples]
    keep: list = [None] * len(cs)
    i = 0
    while i < len(cs):
        if cs[i] is None:
            i += 1
            continue
        j = i
        while j < len(cs) and cs[j] is not None:
            j += 1
        if j - i >= min_run:
            keep[i:j] = cs[i:j]
        i = j
    seen = sum(c is not None for c in keep)
    if not seen or seen / len(keep) < min_share:
        return None
    return [(t, c, w) for (t, _, w), c in zip(samples, keep)]


def smooth_path(samples, crop_w: int, src_w: int, dead_zone: float = 0.12, ease: float = 0.35):
    """Turn noisy face centres into smooth crop-left positions [(t, x)]."""
    if not samples:
        return None
    samples = steady_faces(samples)
    if samples is None:
        return None
    # fill gaps: hold last known position (and back-fill the beginning)
    cs = [c for _, c, _ in samples]
    first = next(c for c in cs if c is not None)
    filled, last = [], first
    for c in cs:
        last = c if c is not None else last
        filled.append(last)
    # median filter kills single-frame false detections
    med = [statistics.median(filled[max(0, i - 2): i + 3]) for i in range(len(filled))]
    # camera with a dead zone: only move when the face leaves the centre band.
    # Big persistent jumps are scene cuts: start a new shot there.
    cam, cuts, target = [], [0], med[0]
    band = crop_w * dead_zone
    for i, c in enumerate(med):
        jump = abs(c - target) > crop_w * 0.45
        persistent = all(abs(med[j] - c) < band for j in range(i + 1, min(i + 3, len(med))))
        if jump and persistent and i > 0:
            target = c
            cuts.append(i)
        elif abs(c - target) > band:
            target += (c - target) - (band if c > target else -band)
        cam.append(target)
    cuts.append(len(cam))
    # zero-phase exponential easing (forward + backward) within each shot
    smooth = []
    for a, b in zip(cuts, cuts[1:]):
        seg = cam[a:b]
        fwd, v = [], seg[0]
        for c in seg:
            v += (c - v) * ease
            fwd.append(v)
        bwd, v = [0.0] * len(fwd), fwd[-1]
        for i in range(len(fwd) - 1, -1, -1):
            v += (fwd[i] - v) * ease
            bwd[i] = v
        smooth += bwd
    path = []
    for (t, _, _), cx in zip(samples, smooth):
        x = min(max(0.0, cx - crop_w / 2), src_w - crop_w)
        path.append((t, x))
    return path, [samples[i][0] for i in cuts[1:-1]]


def write_sendcmd(path, out_file: Path, step: float = 1 / 15, target: str = "crop@fc",
                  cuts: list[float] = ()) -> float:
    """Write an ffmpeg sendcmd script; returns the initial x."""
    lines, i = [], 0
    cut_set = set(cuts)
    t_end = path[-1][0]
    t = 0.0
    while t <= t_end + 1e-6:
        while i + 1 < len(path) and path[i + 1][0] <= t:
            i += 1
        if i + 1 < len(path):
            (t0, x0), (t1, x1) = path[i], path[i + 1]
            # hold position up to a cut instead of sliding across it
            x = x0 if t1 in cut_set else x0 + (x1 - x0) * ((t - t0) / (t1 - t0) if t1 > t0 else 0)
        else:
            x = path[-1][1]
        lines.append(f"{t:.3f} {target} x {int(round(x))};")
        t += step
    out_file.write_text("\n".join(lines) + "\n")
    return path[0][1]


def plan_crop(video: Path, work_dir: Path, log=print, progress=None):
    """Return an ffmpeg filter string for a face-following 9:16 crop, or None to use centre."""
    sw, sh, fps, samples = detect_path(video, log=log, progress=progress)
    crop_w = int(min(sw, sh * 9 / 16)) // 2 * 2
    crop_h = int(min(sh, sw * 16 / 9)) // 2 * 2
    if crop_w >= sw:  # already vertical or narrower
        return None
    res = smooth_path(samples, crop_w, sw)
    if not res:
        log("   no steady face found - using centre crop")
        return None
    path, cuts = res
    cmd_file = work_dir / "facecrop.cmd"
    x0 = write_sendcmd(path, cmd_file, cuts=cuts)
    # relative filename: ffmpeg runs with cwd=work_dir (avoids Windows path escaping)
    return f"sendcmd=f={cmd_file.name},crop@fc={crop_w}:{crop_h}:{int(x0)}:{(sh - crop_h) // 2}"
