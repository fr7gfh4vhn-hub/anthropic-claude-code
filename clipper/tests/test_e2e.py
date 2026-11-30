"""End-to-end run of main.py on a synthetic video.

Needs ffmpeg (with libass) but no network, no Whisper model and no API key: the transcript
is pre-seeded in the cache and the Claude client is replaced by a scripted fake.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
import clipper.select_clips as sc  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")


def _words(n_sentences=12):
    words, t = [], 0.0
    for i in range(n_sentences):
        for w in f"Aceasta este fraza {i} despre un subiect interesant.".split():
            words.append({"word": w, "start": round(t, 2), "end": round(t + 0.4, 2), "prob": 0.9})
            t += 0.45
        t += 0.5
    return words, t


def test_pipeline_end_to_end(tmp_path, monkeypatch):
    words, total = _words()
    video = tmp_path / "my podcast.mp4"   # space in the name on purpose
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30",
         "-f", "lavfi", "-i", "sine=f=440:r=48000", "-t", f"{total:.1f}",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
         str(video)], check=True)

    out_root = tmp_path / "out"
    out_dir = out_root / "my_podcast"
    out_dir.mkdir(parents=True)
    (out_dir / "transcript.json").write_text(json.dumps({
        "version": 1, "language": "ro", "duration": total,
        "segments": [{"start": 0, "end": total, "text": " ".join(w["word"] for w in words),
                      "words": words}]}), encoding="utf-8")

    cfg = tmp_path / "config.yaml"
    cfg.write_text("render:\n  preset: ultrafast\n  crf: 30\n", encoding="utf-8")

    answers = iter([
        "not json at all",   # forces one retry
        json.dumps({"clips": [
            {"start": 0, "end": 21, "title": "Primul", "hook": "Aceasta este", "reason": "r", "score": 6},
            {"start": 26, "end": 49, "title": "Al doilea", "hook": "Aceasta este", "reason": "r", "score": 9},
        ]}),
    ])

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            return NS(stop_reason="end_turn", content=[NS(type="text", text=next(answers))])

    fake = NS(beta=NS(messages=NS(stream=lambda **kw: Stream())),
              messages=NS(stream=lambda **kw: Stream()))
    monkeypatch.setattr(sc, "_client", lambda: fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")

    rc = main.main([str(video), "--clips", "2", "--lang", "ro", "--config", str(cfg),
                    "--output", str(out_root)])
    assert rc == 0

    manifest = json.loads((out_dir / "clips.json").read_text(encoding="utf-8"))
    assert [c["score"] for c in manifest["clips"]] == [9, 6]      # sorted by score
    assert [c["file"] for c in manifest["clips"]] == ["clip_01.mp4", "clip_02.mp4"]
    for c in manifest["clips"]:
        assert 20 <= c["duration"] <= 61
        assert c["framing"] == "center" or c["framing"].startswith("face")
        probe = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
             str(out_dir / c["file"])], capture_output=True, text=True, check=True).stdout)
        v = next(s for s in probe["streams"] if s["codec_type"] == "video")
        assert (v["width"], v["height"]) == (1080, 1920)
        assert any(s["codec_type"] == "audio" for s in probe["streams"])
