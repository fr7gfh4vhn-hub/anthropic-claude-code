#!/usr/bin/env python3
"""clipper - transformă un video lung în clipuri verticale scurte (TikTok / Shorts / Reels).

    python main.py <URL sau fișier> --clips 8 --lang ro
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from clipper.config import load_config
from clipper.errors import ClipperError

HERE = Path(__file__).resolve().parent


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="clipper",
        description="Transformă un video lung (podcast/stream) în clipuri verticale scurte.",
    )
    p.add_argument("source", help="URL (YouTube etc.) sau cale către un fișier video local")
    p.add_argument("--clips", type=int, help="numărul de clipuri (implicit din config.yaml)")
    p.add_argument("--lang", help="limba vorbită, ex. ro, en (implicit: detectare automată)")
    p.add_argument("--config", help="cale către config.yaml (implicit: ./config.yaml)")
    p.add_argument("--output", help="folderul de ieșire (implicit: output)")
    p.add_argument("--whisper-model", help="model faster-whisper: tiny/base/small/medium/large-v3")
    p.add_argument("--min-duration", type=float, help="durata minimă a unui clip (s)")
    p.add_argument("--max-duration", type=float, help="durata maximă a unui clip (s)")
    p.add_argument("--no-subs", action="store_true", help="fără subtitrări")
    p.add_argument("--no-face", action="store_true", help="fără urmărirea feței (crop central)")
    p.add_argument("--force-transcribe", action="store_true", help="ignoră transcript.json din cache")
    p.add_argument("--reselect", action="store_true", help="cere o selecție nouă de clipuri de la Claude")
    return p.parse_args(argv)


def find_config(arg: str | None) -> Path | None:
    if arg:
        return Path(arg)
    for candidate in (Path.cwd() / "config.yaml", HERE / "config.yaml"):
        if candidate.is_file():
            return candidate
    return None


def apply_overrides(cfg: dict, args: argparse.Namespace) -> dict:
    if args.clips is not None:
        cfg["selection"]["num_clips"] = args.clips
    if args.output:
        cfg["output_dir"] = args.output
    if args.whisper_model:
        cfg["transcription"]["model"] = args.whisper_model
    if args.min_duration is not None:
        cfg["selection"]["min_duration"] = args.min_duration
    if args.max_duration is not None:
        cfg["selection"]["max_duration"] = args.max_duration
    if args.no_subs:
        cfg["subtitles"]["enabled"] = False
    if args.no_face:
        cfg["render"]["face_tracking"]["enabled"] = False
    from clipper.config import validate

    validate(cfg)
    return cfg


def stage(n: int, total: int, title: str) -> None:
    print(f"\n[{n}/{total}] {title}", flush=True)


def progress_printer(prefix: str):
    tty = sys.stdout.isatty()
    state = {"last": -1}

    def show(frac: float) -> None:
        pct = int(frac * 100)
        if tty:
            bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
            print(f"\r{prefix} [{bar}] {pct:3d}%", end="", flush=True)
        elif pct >= state["last"] + 25:
            state["last"] = pct
            print(f"{prefix} {pct}%", flush=True)

    def done(msg: str) -> None:
        if tty:
            print(f"\r{prefix} {msg}" + " " * 30, flush=True)
        else:
            print(f"{prefix} {msg}", flush=True)

    return show, done


def run(args: argparse.Namespace) -> int:
    from clipper.download import fetch, safe_name
    from clipper.render import FaceFinder, check_ffmpeg, probe, render_clip
    from clipper.select_clips import select_clips
    from clipper.transcribe import all_words, transcribe

    t_start = time.time()
    cfg = apply_overrides(load_config(find_config(args.config)), args)
    check_ffmpeg()  # fail before any slow work

    stage(1, 5, "Sursa video")
    video = fetch(args.source, Path(cfg["work_dir"]), cfg["download"]["max_height"])
    info = probe(video)
    print(f"  {info.width}x{info.height}, {info.duration:.0f}s, {info.fps:.0f} fps")
    if not info.has_audio:
        raise ClipperError("Video-ul nu are pistă audio, nu am ce transcrie.")

    out_dir = Path(cfg["output_dir"]) / safe_name(video.stem)
    out_dir.mkdir(parents=True, exist_ok=True)
    selection_cache = out_dir / "selection.json"
    if (args.reselect or not selection_cache.exists()) and not os.environ.get("ANTHROPIC_API_KEY"):
        # Check now rather than after a long transcription.
        raise ClipperError("Lipsește variabila de mediu ANTHROPIC_API_KEY.",
                           hint="export ANTHROPIC_API_KEY=sk-ant-... (cheie din console.anthropic.com)")

    stage(2, 5, "Transcriere (faster-whisper)")
    transcript = transcribe(video, out_dir / "transcript.json", args.lang, cfg["transcription"],
                            force=args.force_transcribe)
    lang = args.lang or transcript.get("language")

    stage(3, 5, "Selectarea clipurilor (Claude)")
    clips = select_clips(transcript, cfg["selection"]["num_clips"], lang, cfg["selection"],
                         cache_path=selection_cache,
                         force=args.reselect)
    print(f"  {len(clips)} clipuri selectate")

    stage(4, 5, "Randare 9:16 + subtitrări")
    words = all_words(transcript)
    finder = FaceFinder(cfg["render"]["face_tracking"]["min_confidence"]) \
        if cfg["render"]["face_tracking"]["enabled"] else None
    results, failed = [], []
    try:
        for i, clip in enumerate(clips, 1):
            name = f"clip_{i:02d}.mp4"
            prefix = f"  {name} ({clip.start:.0f}-{clip.end:.0f}s, scor {clip.score})"
            show, done = progress_printer(prefix)
            t0 = time.time()
            try:
                stats = render_clip(video, info, clip.start, clip.end, out_dir / name, words,
                                    cfg["render"], cfg["subtitles"], finder, on_progress=show)
            except ClipperError as exc:
                done(f"EȘUAT: {exc}")
                failed.append(name)
                continue
            done(f"gata în {time.time() - t0:.0f}s, încadrare: {stats['framing']}")
            results.append({"rank": i, "file": name, **clip.to_dict(), **stats})
    finally:
        if finder is not None:
            finder.close()

    stage(5, 5, "Rezultate")
    keep = {r["file"] for r in results}
    for old in out_dir.glob("clip_*.mp4"):  # leftovers from a previous run with more clips
        if re.fullmatch(r"clip_\d+\.mp4", old.name) and old.name not in keep:
            old.unlink()
    manifest = {
        "source": args.source,
        "video": str(video),
        "language": lang,
        "selection_model": cfg["selection"]["model"],
        "clips": results,  # already sorted by score, best first
    }
    (out_dir / "clips.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    for r in results:
        print(f"  {r['file']}  [{r['score']}/10]  {r['title']}")
    print(f"\n  {len(results)} clipuri în {out_dir}/ ({time.time() - t_start:.0f}s total)")
    if failed:
        print(f"  Atenție: {len(failed)} clipuri au eșuat: {', '.join(failed)}")
    return 0 if results else 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except ClipperError as exc:
        print(f"\nEroare: {exc}", file=sys.stderr)
        if exc.hint:
            print(f"Sugestie: {exc.hint}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nÎntrerupt.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
