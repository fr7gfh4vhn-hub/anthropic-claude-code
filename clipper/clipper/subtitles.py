"""Stage 5: karaoke-style .ass subtitles.

2-4 words on screen at a time, big bold font with a black outline, the word being spoken
highlighted in yellow. The .ass file is burned into the video by render.py in the same
ffmpeg pass as the crop (one encode instead of two = faster and no extra quality loss).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .errors import RenderError

MIN_EVENT = 0.05   # seconds; libass drops zero-length events
TAIL_HOLD = 0.5    # how long the last group of a phrase stays after its last word


def ass_color(hex_color: str, alpha: int = 0) -> str:
    """'#RRGGBB' -> '&HAABBGGRR' (ASS stores colors as BGR)."""
    h = hex_color.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_time(t: float) -> str:
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass(text: str) -> str:
    # Braces start override blocks and backslashes start tags; newlines would break the line.
    return (text.replace("\\", "⧵").replace("{", "(").replace("}", ")")
            .replace("\n", " "))


def clip_words(words: list[dict[str, Any]], start: float, end: float) -> list[dict[str, Any]]:
    """Words inside [start, end], re-timed relative to the clip start and clamped to it."""
    out = []
    for w in words:
        if w["end"] <= start or w["start"] >= end:
            continue
        s = max(0.0, w["start"] - start)
        e = min(end - start, w["end"] - start)
        if e - s < MIN_EVENT:
            e = s + MIN_EVENT
        out.append({"word": w["word"], "start": s, "end": e})
    return out


def _chars(ws: list[dict[str, Any]]) -> int:
    return sum(len(w["word"]) for w in ws) + max(0, len(ws) - 1)


def _split_balanced(phrase: list[dict[str, Any]], max_words: int, max_chars: int
                    ) -> list[list[dict[str, Any]]]:
    """Split one phrase into the fewest, most even chunks that respect both limits."""
    n = len(phrase)
    for k in range(max(1, -(-n // max_words)), n + 1):
        base, extra = divmod(n, k)
        chunks, i = [], 0
        for c in range(k):
            size = base + (1 if c < extra else 0)
            chunks.append(phrase[i:i + size])
            i += size
        if all(_chars(c) <= max_chars or len(c) == 1 for c in chunks):
            return chunks
    return [[w] for w in phrase]


def group_words(words: list[dict[str, Any]], min_words: int = 2, max_words: int = 4,
                max_chars: int = 22, pause_split: float = 0.6) -> list[list[dict[str, Any]]]:
    """Split into on-screen groups of 2-4 words.

    First cut into phrases at sentence ends, clause ends (,;:) and long pauses, then split each
    phrase evenly ("ACUM ÎNTREBARE | PENTRU TINE." rather than "ACUM ÎNTREBARE PENTRU | TINE.").
    A clause shorter than `min_words` is joined to the following words instead of standing alone.
    """
    phrases: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        strong_end = w["word"].rstrip("\"'»”)").endswith((".", "!", "?", "…"))
        clause_end = w["word"].endswith((",", ";", ":")) and len(cur) >= min_words
        long_pause = nxt is not None and nxt["start"] - w["end"] > pause_split
        if strong_end or clause_end or long_pause:
            phrases.append(cur)
            cur = []
    if cur:
        phrases.append(cur)

    groups: list[list[dict[str, Any]]] = []
    for ph in phrases:
        groups.extend(_split_balanced(ph, max_words, max_chars))
    return groups


def build_ass(words: list[dict[str, Any]], cfg: dict[str, Any], width: int, height: int,
              clip_duration: float) -> str:
    """Return the full .ass document for clip-relative `words`."""
    font = cfg["font"]
    primary = ass_color(cfg["primary_color"])
    highlight = ass_color(cfg["highlight_color"])
    outline_c = ass_color(cfg["outline_color"])
    shadow_c = ass_color("#000000", alpha=0x80)
    bold = -1 if cfg["bold"] else 0
    margin_h = int(width * 0.06)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Karaoke,{font},{cfg['font_size']},{primary},{highlight},{outline_c},{shadow_c},{bold},0,0,0,100,100,0,0,1,{cfg['outline']},{cfg['shadow']},2,{margin_h},{margin_h},{cfg['margin_v']},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    groups = group_words(words, cfg["min_words"], cfg["max_words"], cfg["max_chars"],
                         cfg["pause_split"])
    pop = r"\fscx112\fscy112" if cfg.get("pop") else ""
    lines = []
    for gi, group in enumerate(groups):
        next_start = groups[gi + 1][0]["start"] if gi + 1 < len(groups) else clip_duration
        tokens = [escape_ass(w["word"].upper() if cfg["uppercase"] else w["word"]) for w in group]
        for wi, w in enumerate(group):
            start = w["start"]
            if wi + 1 < len(group):
                end = group[wi + 1]["start"]  # stay on this word until the next one starts
            else:
                end = min(next_start, w["end"] + TAIL_HOLD)
            end = max(end, start + MIN_EVENT)
            parts = []
            for ti, tok in enumerate(tokens):
                if ti == wi:
                    parts.append(f"{{\\1c{highlight}{pop}}}{tok}{{\\1c{primary}\\fscx100\\fscy100}}")
                else:
                    parts.append(tok)
            lines.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Karaoke,,0,0,0,,"
                         + " ".join(parts))
    return header + "\n".join(lines) + "\n"


def write_ass(path: Path, words: list[dict[str, Any]], cfg: dict[str, Any], width: int,
              height: int, clip_duration: float) -> Path:
    path.write_text(build_ass(words, cfg, width, height, clip_duration), encoding="utf-8")
    return path


def ass_filter(ass_name: str, fonts_dir: str | None) -> str:
    """ffmpeg filter that burns `ass_name` (a plain file name in ffmpeg's working directory -
    avoids filtergraph escaping problems with spaces/colons in absolute paths)."""
    if any(c in ass_name for c in ":'\\,;[] "):
        raise RenderError(f"Nume de fișier .ass nesigur pentru ffmpeg: {ass_name}")
    f = f"ass={ass_name}"
    if fonts_dir:
        fd = Path(fonts_dir).expanduser().resolve()
        if not fd.is_dir():
            raise RenderError(f"subtitles.fonts_dir nu există: {fd}")
        esc = str(fd).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
        f += f":fontsdir='{esc}'"
    return f
