"""Load config.yaml, merge it over built-in defaults and validate the values."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError

DEFAULTS: dict[str, Any] = {
    "output_dir": "output",
    "work_dir": "work",
    "download": {"max_height": 1080},
    "transcription": {
        "model": "small",
        "device": "auto",
        "compute_type": "auto",
        "beam_size": 5,
        "vad_filter": True,
    },
    "selection": {
        "model": "claude-sonnet-5-5",
        "num_clips": 8,
        "min_duration": 20,
        "max_duration": 60,
        "max_attempts": 3,
        "effort": "high",
        "refusal_fallback": True,
        "min_gap": 0,
    },
    "render": {
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "crf": 20,
        "preset": "medium",
        "audio_bitrate": "192k",
        "face_tracking": {
            "enabled": True,
            "sample_fps": 5,
            "min_confidence": 0.5,
            "min_detection_ratio": 0.15,
            "smoothing_seconds": 0.8,
            "dead_zone": 0.08,
            "max_speed": 0.35,
        },
    },
    "subtitles": {
        "enabled": True,
        "font": "DejaVu Sans",
        "fonts_dir": None,
        "font_size": 84,
        "bold": True,
        "uppercase": True,
        "primary_color": "#FFFFFF",
        "highlight_color": "#FFE000",
        "outline_color": "#000000",
        "outline": 6,
        "shadow": 2,
        "margin_v": 520,
        "min_words": 2,
        "max_words": 4,
        "max_chars": 22,
        "pause_split": 0.6,
        "pop": True,
    },
}

_HEX = re.compile(r"^#?[0-9A-Fa-f]{6}$")


def _merge(base: dict, override: dict, path: str = "") -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        full = f"{path}{key}"
        if key not in base:
            raise ConfigError(f"Cheie necunoscută în config: '{full}'")
        if isinstance(base[key], dict):
            if not isinstance(value, dict):
                raise ConfigError(f"'{full}' trebuie să fie o secțiune (dicționar)")
            out[key] = _merge(base[key], value, full + ".")
        else:
            out[key] = value
    return out


def load_config(path: str | Path | None) -> dict[str, Any]:
    """Return the merged config. A missing explicit path is an error; no path means defaults."""
    data: dict[str, Any] = {}
    if path is not None:
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"Fișierul de configurare nu există: {p}")
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"config.yaml nu este YAML valid: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("config.yaml trebuie să conțină un dicționar la nivelul de sus")
    cfg = _merge(DEFAULTS, data)
    validate(cfg)
    return cfg


def validate(cfg: dict[str, Any]) -> None:
    sel = cfg["selection"]
    if not (isinstance(sel["num_clips"], int) and 1 <= sel["num_clips"] <= 50):
        raise ConfigError("selection.num_clips trebuie să fie un întreg între 1 și 50")
    if not (0 < sel["min_duration"] < sel["max_duration"]):
        raise ConfigError("Trebuie 0 < selection.min_duration < selection.max_duration")
    if sel["max_attempts"] < 1:
        raise ConfigError("selection.max_attempts trebuie să fie cel puțin 1")
    if sel["effort"] not in ("low", "medium", "high", "xhigh", "max"):
        raise ConfigError("selection.effort trebuie să fie low | medium | high | xhigh | max")

    r = cfg["render"]
    if r["width"] % 2 or r["height"] % 2:
        raise ConfigError("render.width și render.height trebuie să fie numere pare")
    ft = r["face_tracking"]
    if ft["sample_fps"] <= 0:
        raise ConfigError("render.face_tracking.sample_fps trebuie să fie > 0")

    s = cfg["subtitles"]
    for key in ("primary_color", "highlight_color", "outline_color"):
        if not isinstance(s[key], str) or not _HEX.match(s[key]):
            raise ConfigError(f"subtitles.{key} trebuie să fie o culoare hex, ex. \"#FFE000\"")
    if not (1 <= s["min_words"] <= s["max_words"]):
        raise ConfigError("Trebuie 1 <= subtitles.min_words <= subtitles.max_words")
