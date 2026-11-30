"""Stage 4: cut the segment, reframe it to 9:16 (1080x1920) following the speaker's face,
and burn the subtitles - all in a single ffmpeg pass.

Face tracking
  1. Sample frames at `sample_fps` with OpenCV and detect faces with MediaPipe
     (BlazeFace). Small faces in wide shots are retried on overlapping square tiles.
  2. Choose the speaker: the biggest/most confident face, but stick with the face we were
     following when it is still a reasonable candidate (avoids ping-ponging between people).
  3. Fill short gaps by interpolation; with too few detections, fall back to a centre crop.
  4. Smooth: dead zone (ignore small head movements) -> Gaussian smoothing -> speed limit.
     Hard scene cuts are detected and smoothed separately, so the crop jumps exactly on the
     cut (invisible) instead of gliding across it.
  5. Feed the per-frame crop x position to ffmpeg's crop filter through `sendcmd`.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .errors import RenderError

# MediaPipe / TFLite are very chatty on stderr; keep only real errors.
os.environ.setdefault("GLOG_minloglevel", "2")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
from .subtitles import ass_filter, clip_words, write_ass

FACE_MODEL_URL = ("https://storage.googleapis.com/mediapipe-models/face_detector/"
                  "blaze_face_short_range/float16/latest/blaze_face_short_range.tflite")
TILE_SIZE = 512
SCENE_CUT_CORR = 0.55  # histogram correlation below this between samples = hard cut


@dataclass
class VideoInfo:
    width: int
    height: int
    duration: float
    fps: float
    has_audio: bool


def check_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RenderError(f"{tool} nu este instalat sau nu e în PATH.",
                              hint="Ubuntu: sudo apt install ffmpeg | macOS: brew install ffmpeg")
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True)
    if " ass " not in out.stdout:
        raise RenderError("ffmpeg nu are filtrul 'ass' (libass).",
                          hint="Instalează un build de ffmpeg compilat cu --enable-libass.")


def probe(video: Path) -> VideoInfo:
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
           str(video)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RenderError(f"ffprobe nu poate citi fișierul: {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout)
    vstreams = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    if not vstreams:
        raise RenderError(f"Fișierul nu conține o pistă video: {video}")
    v = vstreams[0]
    w, h = int(v["width"]), int(v["height"])
    rotation = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rotation = int(sd["rotation"])
    if "rotate" in (v.get("tags") or {}):
        rotation = int(v["tags"]["rotate"])
    if abs(rotation) % 180 == 90:  # ffmpeg auto-rotates; the frames we crop are rotated
        w, h = h, w
    num, _, den = (v.get("avg_frame_rate") or "30/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    duration = float(data.get("format", {}).get("duration") or v.get("duration") or 0)
    has_audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    return VideoInfo(w, h, duration, fps if fps > 0 else 30.0, has_audio)


# --------------------------------------------------------------------------- face detection

@contextlib.contextmanager
def _quiet_native_stderr():
    """MediaPipe's C++ core logs straight to file descriptor 2 (Python can't filter it).
    Silence it around MediaPipe calls; real failures still raise Python exceptions."""
    try:
        fd = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        yield
        return
    sys.stderr.flush()
    saved = os.dup(fd)
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, fd)
        yield
    finally:
        os.dup2(saved, fd)
        os.close(saved)
        os.close(devnull)


class FaceFinder:
    """MediaPipe face detector with an OpenCV Haar cascade fallback."""

    def __init__(self, min_confidence: float, log=print):
        self.min_confidence = min_confidence
        self.kind = None
        self._detector = None
        try:
            import mediapipe as mp
            from mediapipe.tasks.python import BaseOptions, vision

            model = self._model_path(log)
            opts = vision.FaceDetectorOptions(
                base_options=BaseOptions(model_asset_path=str(model)),
                min_detection_confidence=min_confidence,
            )
            with _quiet_native_stderr():
                self._detector = vision.FaceDetector.create_from_options(opts)
            self._mp = mp
            self.kind = "mediapipe"
        except Exception as exc:  # missing package, no network for the model, bad wheel
            log(f"  Atenție: MediaPipe indisponibil ({exc}); încerc OpenCV Haar.")
            import cv2

            path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
            cascade = cv2.CascadeClassifier(path)
            if not cascade.empty():
                self._detector = cascade
                self.kind = "haar"

    def close(self) -> None:
        """Release the detector now (MediaPipe's own __del__ crashes at interpreter exit)."""
        if self.kind == "mediapipe" and self._detector is not None:
            try:
                with _quiet_native_stderr():
                    self._detector.close()
            except Exception:
                pass
        self._detector = None
        self.kind = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    @staticmethod
    def _model_path(log) -> Path:
        cache = Path(os.environ.get("CLIPPER_CACHE", Path.home() / ".cache" / "clipper"))
        path = cache / "blaze_face_short_range.tflite"
        if not path.exists():
            cache.mkdir(parents=True, exist_ok=True)
            log("  Descarc modelul de detecție a feței (o singură dată)...")
            tmp = path.with_suffix(".part")
            with urllib.request.urlopen(FACE_MODEL_URL, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            os.replace(tmp, path)
        return path

    def _detect_raw(self, rgb) -> list[tuple[float, float, float, float]]:
        """Faces as (cx, cy, area, score) in pixel units of `rgb`."""
        if self.kind == "mediapipe":
            import numpy as np

            # MediaPipe silently finds nothing in non-contiguous arrays (e.g. slices).
            img = self._mp.Image(image_format=self._mp.ImageFormat.SRGB,
                                 data=np.ascontiguousarray(rgb))
            with _quiet_native_stderr():
                res = self._detector.detect(img)
            out = []
            for d in res.detections:
                b = d.bounding_box
                score = d.categories[0].score if d.categories else 1.0
                out.append((b.origin_x + b.width / 2, b.origin_y + b.height / 2,
                            float(b.width * b.height), float(score)))
            return out
        if self.kind == "haar":
            import cv2

            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            min_side = max(24, rgb.shape[0] // 12)
            faces = self._detector.detectMultiScale(gray, 1.1, 6, minSize=(min_side, min_side))
            return [(x + w / 2, y + h / 2, float(w * h), 0.8) for (x, y, w, h) in faces]
        return []

    def detect(self, rgb) -> list[tuple[float, float, float, float]]:
        """Faces as (cx, cy, area, score) normalised to the frame (0..1)."""
        h, w = rgb.shape[:2]
        found = [(cx / w, cy / h, a / (w * h), s) for cx, cy, a, s in self._detect_raw(rgb)]
        if found or self.kind != "mediapipe" or w <= h:
            return found
        # BlazeFace short-range misses small faces in wide shots: retry on square tiles.
        side = h
        n_tiles = max(2, math.ceil(w / side) + 1)
        for k in range(n_tiles):
            x0 = int(round(k * (w - side) / (n_tiles - 1)))
            tile = rgb[:, x0:x0 + side]
            scale = 1.0
            if side > TILE_SIZE:  # the model works at 128px anyway; resizing is much faster
                import cv2

                scale = side / TILE_SIZE
                tile = cv2.resize(tile, (TILE_SIZE, TILE_SIZE), interpolation=cv2.INTER_AREA)
            for cx, cy, a, s in self._detect_raw(tile):
                found.append(((x0 + cx * scale) / w, cy * scale / h,
                              a * scale * scale / (w * h), s))
        return found


def pick_face(faces: list[tuple[float, float, float, float]], prev_x: float | None
              ) -> float | None:
    """Choose the face to follow; returns its normalised centre x."""
    if not faces:
        return None
    best = max(faces, key=lambda f: f[2] * f[3])
    if prev_x is not None:
        # Stick with the current subject if it is still a decent candidate.
        close = [f for f in faces if abs(f[0] - prev_x) < 0.12]
        if close:
            near = max(close, key=lambda f: f[2] * f[3])
            if near[2] * near[3] >= 0.5 * best[2] * best[3]:
                return near[0]
    return best[0]


def analyze_faces(video: Path, start: float, end: float, ft_cfg: dict[str, Any],
                  finder: FaceFinder | None) -> tuple[list[float], list[float | None], list[int]]:
    """Sample the segment. Returns (times, face_x or None, indices of scene cuts)."""
    import cv2

    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise RenderError(f"OpenCV nu poate deschide video-ul: {video}")
    try:
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        step = max(1, int(round(src_fps / float(ft_cfg["sample_fps"]))))
        cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000.0)
        times: list[float] = []
        xs: list[float | None] = []
        cuts: list[int] = []
        prev_hist = None
        prev_x = None
        frame_i = 0
        while True:
            ok = cap.grab()
            if not ok:
                break
            t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
            if t > end:
                break
            if frame_i % step == 0 and t >= start - 0.05:
                ok, frame = cap.retrieve()
                if not ok:
                    break
                small = cv2.resize(frame, (160, 90))
                hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
                hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
                cv2.normalize(hist, hist)
                if prev_hist is not None and \
                        cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL) < SCENE_CUT_CORR:
                    cuts.append(len(times))
                    prev_x = None  # new shot: choose the subject afresh
                prev_hist = hist
                x = None
                if finder is not None and finder.kind:
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    x = pick_face(finder.detect(rgb), prev_x)
                    if x is not None:
                        prev_x = x
                times.append(max(0.0, t - start))
                xs.append(x)
            frame_i += 1
    finally:
        cap.release()
    return times, xs, cuts


# --------------------------------------------------------------------------- smoothing

def _fill_gaps(xs: list[float | None]) -> list[float] | None:
    known = [i for i, x in enumerate(xs) if x is not None]
    if not known:
        return None
    out = [0.0] * len(xs)
    for i in range(len(xs)):
        if xs[i] is not None:
            out[i] = xs[i]
            continue
        before = [k for k in known if k < i]
        after = [k for k in known if k > i]
        if before and after:
            a, b = before[-1], after[0]
            out[i] = xs[a] + (xs[b] - xs[a]) * (i - a) / (b - a)
        else:
            out[i] = xs[before[-1]] if before else xs[after[0]]
    return out


def _smooth_segment(xs: list[float], dt: float, cfg: dict[str, Any]) -> list[float]:
    import numpy as np

    x = np.asarray(xs, dtype=float)
    if len(x) == 0:
        return []
    # 1. dead zone: only re-target when the face leaves a band around the current target
    dz = float(cfg["dead_zone"])
    target = np.empty_like(x)
    target[0] = x[0]
    for i in range(1, len(x)):
        diff = x[i] - target[i - 1]
        target[i] = target[i - 1] if abs(diff) <= dz else x[i] - math.copysign(dz / 2, diff)
    # 2. zero-phase Gaussian smoothing (edge padded, so no drift at the ends)
    sigma = max(1e-6, float(cfg["smoothing_seconds"]) / dt / 2.5)
    radius = int(math.ceil(3 * sigma))
    if radius > 0 and len(x) > 1:
        k = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
        k /= k.sum()
        padded = np.pad(target, radius, mode="edge")
        target = np.convolve(padded, k, mode="valid")
    # 3. speed limit, applied forwards and backwards so it stays symmetric
    vmax = float(cfg["max_speed"]) * dt
    for rng in (range(1, len(target)), range(len(target) - 2, -1, -1)):
        for i in rng:
            j = i - 1 if rng.step == 1 else i + 1
            d = target[i] - target[j]
            if abs(d) > vmax:
                target[i] = target[j] + math.copysign(vmax, d)
    return target.tolist()


def smooth_track(times: list[float], xs: list[float | None], cuts: list[int],
                 cfg: dict[str, Any]) -> list[float] | None:
    """Return a smoothed normalised centre-x per sample, or None for "use centre crop"."""
    if not xs:
        return None
    ratio = sum(x is not None for x in xs) / len(xs)
    if ratio < float(cfg["min_detection_ratio"]):
        return None
    dt = (times[-1] - times[0]) / max(1, len(times) - 1) if len(times) > 1 else 0.2
    dt = dt or 0.2
    bounds = [0] + [c for c in cuts if 0 < c < len(xs)] + [len(xs)]
    out: list[float] = []
    for a, b in zip(bounds, bounds[1:]):
        seg = _fill_gaps(xs[a:b])
        if seg is None:  # no face in this shot: keep the previous framing, else centre
            seg = [out[-1] if out else 0.5] * (b - a)
            out.extend(seg)
        else:
            out.extend(_smooth_segment(seg, dt, cfg))
    return out


def crop_positions(times: list[float], centers: list[float] | None, src_w: int, crop_w: int,
                   duration: float, fps: float) -> list[tuple[float, int]]:
    """Per-output-frame (t, x) for the crop filter, linearly interpolated between samples."""
    import numpy as np

    max_x = src_w - crop_w
    n = max(1, int(math.ceil(duration * fps)))
    ts = np.arange(n) / fps
    if centers is None:
        cx = np.full(n, 0.5)
    else:
        cx = np.interp(ts, times, centers)
    xs = np.clip(np.round(cx * src_w - crop_w / 2), 0, max_x).astype(int)
    return list(zip(ts.tolist(), xs.tolist()))


# --------------------------------------------------------------------------- ffmpeg

def _run_ffmpeg(cmd: list[str], cwd: Path, duration: float,
                on_progress: Callable[[float], None] | None) -> None:
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, bufsize=1)
    assert proc.stdout is not None
    for line in proc.stdout:
        if line.startswith("out_time_us=") and on_progress and duration > 0:
            try:
                on_progress(min(1.0, int(line.split("=", 1)[1]) / 1e6 / duration))
            except ValueError:
                pass
    stderr = proc.stderr.read() if proc.stderr else ""
    if proc.wait() != 0:
        tail = "\n".join(stderr.strip().splitlines()[-8:])
        raise RenderError(f"ffmpeg a eșuat:\n{tail}")


def render_clip(video: Path, info: VideoInfo, start: float, end: float, out_path: Path,
                words: list[dict[str, Any]] | None, cfg: dict[str, Any], sub_cfg: dict[str, Any],
                finder: FaceFinder | None, log=print,
                on_progress: Callable[[float], None] | None = None) -> dict[str, Any]:
    """Render one clip. Returns stats about the framing (for clips.json / debugging)."""
    # ffmpeg runs inside a temp dir (so filter file names need no escaping): use absolute paths.
    video, out_path = Path(video).resolve(), Path(out_path).resolve()
    W, H = int(cfg["width"]), int(cfg["height"])
    fps = float(cfg["fps"])
    duration = end - start
    if duration <= 0:
        raise RenderError(f"Interval invalid: {start}-{end}")
    target_ar = W / H
    src_ar = info.width / info.height

    with tempfile.TemporaryDirectory(prefix="clipper_") as tmp_s:
        tmp = Path(tmp_s)
        filters: list[str] = []
        framing = "center"
        detected = 0.0
        if src_ar > target_ar:  # wider than 9:16: pick a horizontal window
            crop_w = int(round(info.height * target_ar)) // 2 * 2
            ft = cfg["face_tracking"]
            centers = None
            if ft["enabled"] and finder is not None and finder.kind:
                times, xs, cuts = analyze_faces(video, start, end, ft, finder)
                detected = (sum(x is not None for x in xs) / len(xs)) if xs else 0.0
                centers = smooth_track(times, xs, cuts, ft)
                if centers is not None:
                    framing = f"face ({finder.kind})"
            if centers is None:
                filters.append(f"crop={crop_w}:{info.height}:{(info.width - crop_w) // 2}:0")
            else:
                pos = crop_positions(times, centers, info.width, crop_w, duration, fps)
                lines = [f"{t:.4f} crop x {x};" for t, x in pos]
                (tmp / "crop.cmd").write_text("\n".join(lines) + "\n", encoding="utf-8")
                filters.append("sendcmd=f=crop.cmd")
                filters.append(f"crop={crop_w}:{info.height}:{pos[0][1]}:0")
            filters.append(f"scale={W}:{H}:flags=lanczos")
        else:  # already vertical (or narrower): fill the frame, crop the excess centrally
            filters.append(f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos")
            filters.append(f"crop={W}:{H}")
        filters += ["setsar=1", f"fps={fps:g}"]

        if sub_cfg["enabled"] and words:
            cw = clip_words(words, start, end)
            if cw:
                write_ass(tmp / "clip.ass", cw, sub_cfg, W, H, duration)
                filters.append(ass_filter("clip.ass", sub_cfg.get("fonts_dir")))
        filters.append("format=yuv420p")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        part = out_path.with_name(out_path.stem + ".part.mp4")
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-y", "-v", "error",
               "-progress", "pipe:1", "-nostats",
               "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{duration:.3f}",
               "-map", "0:v:0", "-map", "0:a:0?",
               "-vf", ",".join(filters),
               "-c:v", "libx264", "-preset", str(cfg["preset"]), "-crf", str(cfg["crf"]),
               "-c:a", "aac", "-b:a", str(cfg["audio_bitrate"]), "-ar", "48000",
               "-movflags", "+faststart", str(part)]
        try:
            _run_ffmpeg(cmd, tmp, duration, on_progress)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        os.replace(part, out_path)  # never leave a half-written clip_XX.mp4 behind
    return {"framing": framing, "face_detection_ratio": round(detected, 2)}
