"""Stage 2: speech-to-text with word-level timestamps (faster-whisper), cached in transcript.json."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .errors import TranscriptionError

CACHE_VERSION = 1


def _resolve_device(device: str, compute_type: str) -> tuple[str, str]:
    if device == "auto":
        try:
            import ctranslate2

            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:
            device = "cpu"
    if compute_type == "auto":
        compute_type = "float16" if device == "cuda" else "int8"
    return device, compute_type


SAMPLE_RATE = 16000


def decode_audio(video: Path):
    """Decode the audio track to 16 kHz mono float32 with ffmpeg.

    Done here instead of inside faster-whisper so we don't depend on its PyAV
    integration (faster-whisper 1.2.1 breaks on PyAV >= 17).
    """
    import numpy as np

    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-map", "0:a:0",
           "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise TranscriptionError("ffmpeg nu este instalat sau nu e în PATH") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip().splitlines()
        raise TranscriptionError(
            "Nu pot extrage audio din video: " + (err[-1] if err else "eroare ffmpeg"),
            hint="Verifică dacă fișierul are o pistă audio (ffprobe <fișier>).",
        )
    audio = np.frombuffer(proc.stdout, dtype=np.float32)
    if audio.size < SAMPLE_RATE:  # less than one second
        raise TranscriptionError("Pista audio lipsește sau e prea scurtă.")
    return audio


def load_transcript(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscriptionError(
            f"transcript.json din cache este corupt: {path}",
            hint="Șterge-l sau rulează cu --force-transcribe.",
        ) from exc
    if not isinstance(data, dict) or "segments" not in data:
        raise TranscriptionError(f"transcript.json are un format necunoscut: {path}",
                                 hint="Rulează cu --force-transcribe.")
    return data


def transcribe(
    video: Path,
    out_json: Path,
    language: str | None,
    cfg: dict[str, Any],
    force: bool = False,
    log=print,
) -> dict[str, Any]:
    """Transcribe `video` and write `out_json`. Reuses `out_json` if it exists (unless force)."""
    if out_json.exists() and not force:
        data = load_transcript(out_json)
        cached_lang = data.get("language")
        if language and cached_lang and cached_lang != language:
            log(f"  Atenție: transcriptul din cache e în '{cached_lang}', ai cerut '{language}'. "
                f"Folosește --force-transcribe ca să-l refaci.")
        log(f"  Folosesc transcriptul din cache: {out_json}")
        return data

    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise TranscriptionError("faster-whisper nu este instalat",
                                 hint="pip install -r requirements.txt") from exc

    t0 = time.time()
    log("  Extrag audio...")
    audio = decode_audio(video)  # before loading the model: bad input fails fast

    device, compute_type = _resolve_device(cfg["device"], cfg["compute_type"])
    log(f"  Încarc modelul Whisper '{cfg['model']}' ({device}, {compute_type})...")
    try:
        model = WhisperModel(cfg["model"], device=device, compute_type=compute_type)
    except Exception as exc:  # network errors, unknown model names, missing CUDA libs
        raise TranscriptionError(
            f"Nu pot încărca modelul Whisper '{cfg['model']}': {exc}",
            hint="Prima rulare descarcă modelul de pe huggingface.co; verifică rețeaua. "
                 "Pe GPU fără CUDA/cuDNN folosește transcription.device: cpu.",
        ) from exc

    try:
        segments_iter, info = model.transcribe(
            audio,
            language=language,
            word_timestamps=True,
            vad_filter=bool(cfg["vad_filter"]),
            beam_size=int(cfg["beam_size"]),
        )
        duration = float(info.duration or 0.0)
        log(f"  Limbă: {info.language} (p={info.language_probability:.2f}), durată {duration:.0f}s")

        segments: list[dict[str, Any]] = []
        next_report = 0.0
        for seg in segments_iter:
            words = [
                {"start": round(float(w.start), 3), "end": round(float(w.end), 3),
                 "word": w.word.strip(), "prob": round(float(w.probability), 3)}
                for w in (seg.words or [])
                if w.word.strip()
            ]
            segments.append({
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": seg.text.strip(),
                "words": words,
            })
            if duration and seg.end >= next_report:
                log(f"  transcriere {min(100, int(seg.end * 100 / duration))}%")
                next_report = seg.end + duration / 10
    except Exception as exc:
        raise TranscriptionError(f"Transcrierea a eșuat: {exc}") from exc

    if not any(s["words"] for s in segments):
        raise TranscriptionError("Nu s-a detectat vorbire în video.",
                                 hint="Verifică pista audio sau parametrul --lang.")

    data = {
        "version": CACHE_VERSION,
        "source": str(video),
        "model": cfg["model"],
        "language": info.language,
        "duration": duration,
        "segments": segments,
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, out_json)  # atomic: an interrupted run never leaves a half-written cache
    n_words = sum(len(s["words"]) for s in segments)
    log(f"  {len(segments)} segmente, {n_words} cuvinte în {time.time() - t0:.0f}s -> {out_json}")
    return data


def all_words(transcript: dict[str, Any]) -> list[dict[str, Any]]:
    """Flat, time-ordered list of words across all segments."""
    raw = sorted((w for s in transcript["segments"] for w in s.get("words", [])),
                 key=lambda w: w["start"])
    words: list[dict[str, Any]] = []
    for w in raw:
        token = w["word"].strip()
        if not token:
            continue
        # Whisper splits clitics ("mi" + "-a") and sometimes emits bare punctuation:
        # glue them to the previous word so they are never shown or cut on their own.
        if words and (token.startswith("-") or not any(ch.isalnum() for ch in token)):
            prev = words[-1]
            words[-1] = {**prev, "word": prev["word"] + token, "end": max(prev["end"], w["end"])}
            continue
        words.append({**w, "word": token})
    return words
