"""Stage 1: get the source video. Local files are used as-is; URLs are downloaded with yt-dlp."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

from .errors import DownloadError


def is_url(source: str) -> bool:
    parsed = urlparse(source)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def safe_name(name: str, max_len: int = 80) -> str:
    """Filesystem-safe folder name: strips diacritics and punctuation, keeps it readable."""
    norm = unicodedata.normalize("NFKD", name)
    ascii_name = norm.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", ascii_name).strip("._-")
    return (cleaned[:max_len].rstrip("._-")) or "video"


def fetch(source: str, work_dir: Path, max_height: int = 1080, log=print) -> Path:
    """Return a local path to an mp4/video file for `source` (URL or local path)."""
    if not is_url(source):
        path = Path(source).expanduser()
        if not path.exists():
            raise DownloadError(
                f"Fișierul nu există: {path}",
                hint="Dă un URL (http/https) sau calea către un fișier video local.",
            )
        if not path.is_file():
            raise DownloadError(f"Nu este un fișier: {path}")
        log(f"  Fișier local, sar peste descărcare: {path}")
        return path.resolve()

    try:
        import yt_dlp
    except ImportError as exc:
        raise DownloadError("yt-dlp nu este instalat", hint="pip install -r requirements.txt") from exc

    work_dir.mkdir(parents=True, exist_ok=True)
    h = int(max_height)
    # Prefer native mp4 (h264 + m4a); fall back to anything <= max_height, remuxed to mp4.
    fmt = (
        f"bv*[height<=?{h}][ext=mp4]+ba[ext=m4a]/"
        f"b[height<=?{h}][ext=mp4]/"
        f"bv*[height<=?{h}]+ba/"
        f"b[height<=?{h}]"
    )
    last_pct = {"v": -10}

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                pct = int(d.get("downloaded_bytes", 0) * 100 / total)
                if pct >= last_pct["v"] + 10:
                    last_pct["v"] = pct
                    log(f"  descărcare {pct}%")
        elif d.get("status") == "finished":
            last_pct["v"] = -10

    opts = {
        "format": fmt,
        "merge_output_format": "mp4",
        "outtmpl": str(work_dir / "%(title).80s_%(id)s.%(ext)s"),
        "restrictfilenames": True,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [hook],
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(source, download=True)
    except yt_dlp.utils.DownloadError as exc:
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "")
        msg = re.split(r";\s*please report this issue", msg)[0].strip()
        raise DownloadError(
            f"Descărcarea a eșuat: {msg}",
            hint="Verifică URL-ul și conexiunea; actualizează yt-dlp (pip install -U yt-dlp).",
        ) from exc

    if info is None:
        raise DownloadError("yt-dlp nu a returnat informații despre video")
    downloads = info.get("requested_downloads") or []
    filepath = downloads[0].get("filepath") if downloads else None
    if not filepath:
        filepath = yt_dlp.YoutubeDL(opts).prepare_filename(info)
    path = Path(filepath)
    if path.suffix != ".mp4" and path.with_suffix(".mp4").exists():
        path = path.with_suffix(".mp4")
    if not path.exists():
        raise DownloadError(f"Descărcarea s-a terminat, dar fișierul lipsește: {path}")
    log(f"  Salvat: {path}")
    return path.resolve()
