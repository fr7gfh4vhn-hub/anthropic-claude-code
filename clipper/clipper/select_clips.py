"""Stage 3: ask Claude to pick the best short-form clips from the transcript.

The model returns JSON (enforced by structured outputs); we then validate it ourselves,
snap every start/end to real word boundaries from Whisper (so clips never cut mid-word and
prefer to end on a sentence end), drop overlaps, and retry with precise feedback if the
answer is unusable or yields too few valid clips.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import SelectionError
from .transcribe import all_words

FALLBACK_BETA = "server-side-fallback-2026-07-01"
SENTENCE_END = (".", "!", "?", "…")
START_PAD = 0.10   # seconds of air before the first word
END_PAD = 0.30     # seconds of air after the last word
START_SNAP = 2.0   # how far we may move a start to land on a sentence start
END_SNAP = 3.0     # how far we may move an end to land on a sentence end

CLIP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "number", "description": "start time in seconds"},
                    "end": {"type": "number", "description": "end time in seconds"},
                    "title": {"type": "string"},
                    "hook": {"type": "string"},
                    "reason": {"type": "string"},
                    "score": {"type": "integer"},
                },
                "required": ["start", "end", "title", "hook", "reason", "score"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}

LANG_NAMES = {"ro": "Romanian", "en": "English", "es": "Spanish", "fr": "French", "de": "German",
              "it": "Italian", "pt": "Portuguese", "hu": "Hungarian", "ru": "Russian"}


@dataclass
class Clip:
    start: float
    end: float
    title: str
    hook: str
    reason: str
    score: int
    text: str = ""

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict[str, Any]:
        return {"start": round(self.start, 2), "end": round(self.end, 2),
                "duration": round(self.duration, 2), "title": self.title, "hook": self.hook,
                "reason": self.reason, "score": self.score, "text": self.text}


@dataclass
class Validation:
    accepted: list[Clip] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- prompt

def format_transcript(transcript: dict[str, Any]) -> str:
    lines = []
    for seg in transcript["segments"]:
        text = seg["text"].strip()
        if text:
            lines.append(f"[{seg['start']:.1f}-{seg['end']:.1f}] {text}")
    return "\n".join(lines)


def build_system(min_d: float, max_d: float) -> str:
    return f"""You are an expert short-form video editor who turns long podcasts and streams into viral TikTok / YouTube Shorts / Instagram Reels clips.

You receive a transcript where each line is "[start-end] text", times in seconds from the start of the video.

Pick self-contained moments that work for a viewer who has never seen the rest of the video. Rules for every clip:
- Duration between {min_d:g} and {max_d:g} seconds (end - start).
- It must START on a sentence that grabs attention immediately: a bold claim, a surprising fact, a question, a strong emotion, a conflict. Never start with filler ("so", "and", "yeah", "like") or mid-thought.
- It must END on a complete idea: a punchline, a conclusion, an answer. Never end mid-sentence.
- Never cut in the middle of a sentence: start exactly at the start time of a sentence and end exactly at the end time of a sentence, using the timestamps in the transcript.
- Clips must not overlap.
- Prefer moments with a clear payoff, strong opinions, stories, practical advice, humor or controversy.

For each clip give:
- start, end: seconds (numbers).
- title: a short catchy title for the post (max ~60 characters), no hashtags.
- hook: the exact words spoken in the first ~3 seconds of the clip (they must appear in the transcript at the clip start).
- reason: one sentence on why this moment will perform well.
- score: integer 1-10, your honest estimate of viral potential (10 = exceptional). Use the full range; do not give everything 8+.

Respond only with the JSON object described by the schema."""


def build_request(n: int, lang: str | None, feedback: str | None) -> str:
    lang_name = LANG_NAMES.get(lang or "", lang) if lang else None
    out_lang = (f"Write title and reason in {lang_name} (language code '{lang}'). "
                if lang_name else "Write title and reason in the language of the transcript. ")
    msg = (f"Select the {n} best clips from the transcript above, ordered from best to worst. "
           f"{out_lang}The hook must be quoted verbatim from the transcript.")
    if feedback:
        msg += "\n\n" + feedback
    return msg


# --------------------------------------------------------------------------- validation

def _is_sentence_end(word: str) -> bool:
    return word.rstrip("\"'»”)").endswith(SENTENCE_END)


def _starts_sentence(words: list[dict], i: int) -> bool:
    if i == 0:
        return True
    prev = words[i - 1]
    return _is_sentence_end(prev["word"]) or (words[i]["start"] - prev["end"]) > 0.7


def snap_clip(start: float, end: float, words: list[dict], min_d: float, max_d: float
              ) -> tuple[float, float, int, int] | str:
    """Move (start, end) onto word boundaries. Returns (start, end, i0, i1) or an error string.

    - start snaps to a sentence start within START_SNAP seconds if possible, else the nearest word.
    - end snaps to a sentence end within END_SNAP seconds that keeps the duration valid, else the
      nearest word end that does.
    """
    if not words:
        return "transcriptul nu are cuvinte"
    if end <= start:
        return f"end ({end:.1f}) <= start ({start:.1f})"
    last_t = words[-1]["end"]
    if start < -1 or start > last_t:
        return f"start {start:.1f}s e în afara videoclipului (0-{last_t:.1f}s)"

    # --- start index
    idx = range(len(words))
    near = [i for i in idx if abs(words[i]["start"] - start) <= START_SNAP]
    sent = [i for i in near if _starts_sentence(words, i)]
    pool = sent or near or list(idx)
    i0 = min(pool, key=lambda i: abs(words[i]["start"] - start))
    s = words[i0]["start"]

    # --- end index: must give a valid duration
    def dur_ok(i: int) -> bool:
        return min_d <= words[i]["end"] - s <= max_d

    cands = [i for i in idx if i >= i0 and dur_ok(i)]
    if not cands:
        return (f"nu există un final valid: clipul de la {s:.1f}s nu poate avea "
                f"{min_d:g}-{max_d:g}s (video prea scurt după acest punct)")
    near_end = [i for i in cands if abs(words[i]["end"] - end) <= END_SNAP]
    sent_end = [i for i in near_end if _is_sentence_end(words[i]["word"])]
    pool = sent_end or near_end
    if not pool:
        return (f"durata {end - start:.1f}s nu poate fi ajustată în intervalul "
                f"{min_d:g}-{max_d:g}s fără a muta finalul cu peste {END_SNAP:g}s")
    i1 = min(pool, key=lambda i: abs(words[i]["end"] - end))

    # Pad a little, but never into neighbouring words.
    s_pad = max(0.0, s - START_PAD)
    if i0 > 0:
        s_pad = max(s_pad, words[i0 - 1]["end"])
    e = words[i1]["end"]
    e_pad = e + END_PAD
    if i1 + 1 < len(words):
        e_pad = min(e_pad, words[i1 + 1]["start"])
    e_pad = max(e_pad, e)
    return s_pad, e_pad, i0, i1


def parse_response(text: str) -> list[dict[str, Any]]:
    """Strict parse + schema check. Raises ValueError with a readable message."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"răspunsul nu este JSON valid ({exc.msg} la poziția {exc.pos})") from exc
    if not isinstance(data, dict) or not isinstance(data.get("clips"), list):
        raise ValueError('JSON-ul trebuie să fie un obiect {"clips": [...]}')
    out = []
    for n, c in enumerate(data["clips"], 1):
        if not isinstance(c, dict):
            raise ValueError(f"clipul #{n} nu este un obiect")
        for k, typ in (("start", (int, float)), ("end", (int, float)), ("title", str),
                       ("hook", str), ("reason", str), ("score", (int, float))):
            if k not in c:
                raise ValueError(f"clipul #{n} nu are câmpul '{k}'")
            if not isinstance(c[k], typ) or isinstance(c[k], bool):
                raise ValueError(f"clipul #{n}: câmpul '{k}' are tip greșit")
        out.append(c)
    return out


def validate_clips(raw: list[dict[str, Any]], words: list[dict], min_d: float, max_d: float,
                   existing: list[Clip] | None = None, min_gap: float = 0.0) -> Validation:
    """Snap, check and de-overlap. Clips in `existing` are kept and block overlapping new ones."""
    v = Validation()
    taken = list(existing or [])
    for n, c in enumerate(raw, 1):
        label = f"clipul #{n} ({c['start']:.1f}-{c['end']:.1f}s)"
        score = int(round(c["score"]))
        if not 1 <= score <= 10:
            v.problems.append(f"{label}: score {c['score']} nu e între 1 și 10")
            score = max(1, min(10, score))
        if not c["title"].strip():
            v.problems.append(f"{label}: titlul e gol")
            continue
        snapped = snap_clip(float(c["start"]), float(c["end"]), words, min_d, max_d)
        if isinstance(snapped, str):
            v.problems.append(f"{label}: {snapped}")
            continue
        s, e, i0, i1 = snapped
        clash = next((t for t in taken if s < t.end + min_gap and t.start < e + min_gap), None)
        if clash:
            v.problems.append(f"{label}: se suprapune cu clipul {clash.start:.1f}-{clash.end:.1f}s")
            continue
        text = " ".join(w["word"] for w in words[i0:i1 + 1])
        clip = Clip(s, e, c["title"].strip(), c["hook"].strip(), c["reason"].strip(), score, text)
        v.accepted.append(clip)
        taken.append(clip)
    return v


def feedback_message(problems: list[str], accepted: list[Clip], missing: int) -> str:
    lines = ["Your previous answer had problems:"]
    lines += [f"- {p}" for p in problems[:20]]
    if accepted:
        lines.append("These clips were accepted; do NOT repeat or overlap them: " +
                     ", ".join(f"{c.start:.1f}-{c.end:.1f}" for c in accepted))
    lines.append(f"Return {missing} NEW clips that follow all the rules.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- API

def _client():
    try:
        import anthropic
    except ImportError as exc:
        raise SelectionError("pachetul anthropic nu este instalat",
                             hint="pip install -r requirements.txt") from exc
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SelectionError("Lipsește variabila de mediu ANTHROPIC_API_KEY.",
                             hint="export ANTHROPIC_API_KEY=sk-ant-... (cheie din console.anthropic.com)")
    return anthropic.Anthropic(max_retries=4)


def call_model(client, cfg: dict[str, Any], system: list[dict], user_msg: str) -> str:
    """One request. Returns the JSON text. Raises SelectionError for non-retryable problems,
    ValueError for answers worth retrying."""
    import anthropic

    params: dict[str, Any] = dict(
        model=cfg["model"],
        max_tokens=32000,
        system=system,
        messages=[{"role": "user", "content": user_msg}],
        output_config={
            "effort": cfg["effort"],
            "format": {"type": "json_schema", "schema": CLIP_SCHEMA},
        },
    )
    try:
        # Streaming: transcripts of long podcasts are big; avoids HTTP timeouts.
        if cfg.get("refusal_fallback"):
            with client.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default",
                                             **params) as stream:
                msg = stream.get_final_message()
        else:
            with client.messages.stream(**params) as stream:
                msg = stream.get_final_message()
    except anthropic.AuthenticationError as exc:
        raise SelectionError("Cheia ANTHROPIC_API_KEY este invalidă.",
                             hint="Verifică cheia în console.anthropic.com.") from exc
    except anthropic.PermissionDeniedError as exc:
        raise SelectionError(f"Cheia API nu are acces la modelul {cfg['model']}.") from exc
    except anthropic.NotFoundError as exc:
        raise SelectionError(f"Modelul '{cfg['model']}' nu există.",
                             hint="Schimbă selection.model în config.yaml.") from exc
    except anthropic.RateLimitError as exc:
        raise SelectionError("Limită de rată depășită la API-ul Claude (429).",
                             hint="Așteaptă un minut și rulează din nou.") from exc
    except anthropic.BadRequestError as exc:
        raise SelectionError(f"Cerere respinsă de API: {exc.message}") from exc
    except anthropic.APIStatusError as exc:
        raise SelectionError(f"Eroare API Claude ({exc.status_code}): {exc.message}",
                             hint="Reîncearcă mai târziu.") from exc
    except anthropic.APIConnectionError as exc:
        raise SelectionError("Nu mă pot conecta la API-ul Claude.",
                             hint="Verifică conexiunea la internet.") from exc

    if msg.stop_reason == "refusal":
        cat = getattr(getattr(msg, "stop_details", None), "category", None)
        raise SelectionError(f"Modelul a refuzat cererea (categorie: {cat}).")
    if msg.stop_reason == "max_tokens":
        raise ValueError("răspunsul a fost tăiat (max_tokens)")
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    if not text:
        raise ValueError("răspuns gol")
    return text


def select_clips(transcript: dict[str, Any], num_clips: int, lang: str | None,
                 cfg: dict[str, Any], cache_path: Path | None = None, force: bool = False,
                 log=print, client=None) -> list[Clip]:
    """Return up to `num_clips` validated clips, sorted by score (best first)."""
    words = all_words(transcript)
    if not words:
        raise SelectionError("Transcriptul nu conține cuvinte.")
    min_d, max_d = float(cfg["min_duration"]), float(cfg["max_duration"])
    total = words[-1]["end"] - words[0]["start"]
    if total < min_d:
        raise SelectionError(f"Video-ul are doar {total:.0f}s de vorbire; un clip trebuie să aibă "
                             f"minim {min_d:g}s.")
    possible = max(1, int(total // min_d))
    if num_clips > possible:
        log(f"  Atenție: video-ul permite cel mult ~{possible} clipuri de {min_d:g}s; cer {possible}.")
        num_clips = possible

    transcript_text = format_transcript(transcript)
    key = hashlib.sha256(json.dumps(
        [transcript_text, num_clips, lang, cfg["model"], min_d, max_d], ensure_ascii=False
    ).encode()).hexdigest()[:16]
    if cache_path and cache_path.exists() and not force:
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("key") == key:
                log(f"  Folosesc selecția din cache: {cache_path} (--reselect pentru alta nouă)")
                return [Clip(**{k: c[k] for k in Clip.__dataclass_fields__}) for c in cached["clips"]]
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            pass  # unusable cache: just select again

    client = client or _client()
    system = [
        {"type": "text", "text": build_system(min_d, max_d)},
        {"type": "text", "text": "<transcript>\n" + transcript_text + "\n</transcript>",
         "cache_control": {"type": "ephemeral"}},  # retries reuse the cached transcript
    ]

    accepted: list[Clip] = []
    feedback = None
    attempts = int(cfg["max_attempts"])
    for attempt in range(1, attempts + 1):
        want = num_clips - len(accepted)
        log(f"  Cer {want} clipuri de la {cfg['model']} (încercarea {attempt}/{attempts})...")
        try:
            text = call_model(client, cfg, system, build_request(want, lang, feedback))
            raw = parse_response(text)
        except ValueError as exc:
            log(f"  Răspuns invalid: {exc}")
            feedback = (f"Your previous answer was invalid: {exc}. "
                        f"Respond with a valid JSON object matching the schema.")
            continue
        v = validate_clips(raw, words, min_d, max_d, accepted, float(cfg.get("min_gap", 0)))
        accepted += v.accepted
        for p in v.problems:
            log(f"  respins: {p}")
        log(f"  {len(v.accepted)} clipuri valide în această încercare, {len(accepted)} total")
        if len(accepted) >= num_clips:
            break
        feedback = feedback_message(v.problems or ["too few clips"], accepted,
                                    num_clips - len(accepted))

    if not accepted:
        raise SelectionError(f"Nu am obținut niciun clip valid după {attempts} încercări.",
                             hint="Mărește selection.max_attempts sau relaxează duratele.")
    if len(accepted) < num_clips:
        log(f"  Atenție: doar {len(accepted)} din {num_clips} clipuri cerute sunt valide.")

    accepted.sort(key=lambda c: (-c.score, c.start))
    accepted = accepted[:num_clips]
    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"key": key, "clips": [c.to_dict() for c in accepted]},
                                         ensure_ascii=False, indent=2), encoding="utf-8")
    return accepted
