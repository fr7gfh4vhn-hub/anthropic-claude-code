"""Fast unit tests for the pure logic (no network, no models, no ffmpeg)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipper.config import load_config  # noqa: E402
from clipper.download import is_url, safe_name  # noqa: E402
from clipper.errors import ConfigError  # noqa: E402
from clipper.render import crop_positions, pick_face, smooth_track  # noqa: E402
from clipper.select_clips import parse_response, snap_clip, validate_clips  # noqa: E402
from clipper.subtitles import ass_color, ass_time, build_ass, clip_words, group_words  # noqa: E402
from clipper.transcribe import all_words  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def make_words(sentences, t0=0.0, word_dur=0.4, gap=0.05, sentence_gap=0.5):
    """Build a fake Whisper word list from sentences."""
    words, t = [], t0
    for sent in sentences:
        for w in sent.split():
            words.append({"word": w, "start": round(t, 3), "end": round(t + word_dur, 3)})
            t += word_dur + gap
        t += sentence_gap
    return words


SENTS = [f"Aceasta este propoziția numărul {i} și are câteva cuvinte." for i in range(1, 40)]
WORDS = make_words(SENTS)  # ~ 9 words * 0.45 + 0.5 = ~4.55s per sentence


# ------------------------------------------------------------------ config

def test_repo_config_loads():
    cfg = load_config(ROOT / "config.yaml")
    assert cfg["selection"]["model"] == "claude-sonnet-5-5"
    assert cfg["render"]["width"] == 1080 and cfg["render"]["height"] == 1920


def test_config_unknown_key(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("selection:\n  num_clip: 3\n")
    with pytest.raises(ConfigError, match="num_clip"):
        load_config(p)


def test_config_bad_color(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("subtitles:\n  highlight_color: yellow\n")
    with pytest.raises(ConfigError):
        load_config(p)


# ------------------------------------------------------------------ download helpers

def test_is_url_and_safe_name():
    assert is_url("https://youtu.be/abc")
    assert not is_url("video.mp4") and not is_url("C:/x/video.mp4")
    assert safe_name("Podcast: Ștefan & Țara — ep. 3") == "Podcast_Stefan_Tara_ep._3"
    assert safe_name("???") == "video"


# ------------------------------------------------------------------ transcript words

def test_all_words_merges_clitics_and_punctuation():
    tr = {"segments": [{"words": [
        {"word": " mi", "start": 0, "end": 0.2}, {"word": "-a", "start": 0.2, "end": 0.3},
        {"word": " spus", "start": 0.3, "end": 0.6}, {"word": " .", "start": 0.6, "end": 0.65}]}]}
    assert [w["word"] for w in all_words(tr)] == ["mi-a", "spus."]


# ------------------------------------------------------------------ clip selection

def test_snap_to_sentence_boundaries():
    # Ask for a start slightly after a sentence start and an end mid-sentence.
    s0 = next(w for w in WORDS if w["word"] == "Aceasta" and w["start"] > 20)["start"]
    res = snap_clip(s0 + 0.7, s0 + 31.0, WORDS, 20, 60)
    assert not isinstance(res, str), res
    s, e, i0, i1 = res
    assert WORDS[i0]["word"] == "Aceasta"          # starts a sentence
    assert WORDS[i1]["word"].endswith(".")         # ends a sentence
    assert 20 <= e - s <= 60 + 1


def test_snap_rejects_bad_duration_and_range():
    assert isinstance(snap_clip(0, 200, WORDS, 20, 60), str)
    assert isinstance(snap_clip(5000, 5030, WORDS, 20, 60), str)
    assert isinstance(snap_clip(30, 10, WORDS, 20, 60), str)


def test_parse_response_errors():
    with pytest.raises(ValueError):
        parse_response("{bad")
    with pytest.raises(ValueError, match="clips"):
        parse_response(json.dumps({"x": []}))
    with pytest.raises(ValueError, match="score"):
        parse_response(json.dumps({"clips": [{"start": 0, "end": 30, "title": "t", "hook": "h",
                                              "reason": "r"}]}))
    ok = parse_response(json.dumps({"clips": [{"start": 0, "end": 30, "title": "t", "hook": "h",
                                               "reason": "r", "score": 7}]}))
    assert ok[0]["score"] == 7


def test_validate_drops_overlaps_and_clamps_score():
    raw = [
        {"start": 0, "end": 30, "title": "A", "hook": "h", "reason": "r", "score": 9},
        {"start": 10, "end": 40, "title": "B", "hook": "h", "reason": "r", "score": 8},
        {"start": 60, "end": 90, "title": "C", "hook": "h", "reason": "r", "score": 15},
    ]
    v = validate_clips(raw, WORDS, 20, 60)
    assert [c.title for c in v.accepted] == ["A", "C"]
    assert v.accepted[1].score == 10
    assert any("suprapune" in p for p in v.problems)


# ------------------------------------------------------------------ subtitles

def test_ass_helpers():
    assert ass_color("#FFE000") == "&H0000E0FF"
    assert ass_time(3661.239) == "1:01:01.24"


def test_group_words_sizes_and_sentence_breaks():
    words = make_words(["Acum o întrebare pentru tine.", "Când ai citit ultima dată o carte întreagă?"])
    groups = group_words(words, 2, 4, 22, 0.6)
    texts = [" ".join(w["word"] for w in g) for g in groups]
    assert all(1 <= len(g) <= 4 for g in groups)
    assert all(len(t) <= 22 or len(g) == 1 for t, g in zip(texts, groups))
    assert texts[1].endswith("tine.")          # a group never spans two sentences
    assert len(groups[1]) >= 2                 # no orphan last word


def test_build_ass_highlights_each_word():
    cfg = load_config(ROOT / "config.yaml")["subtitles"]
    words = clip_words(make_words(["Unu doi trei patru."], t0=10), 10, 20)
    doc = build_ass(words, cfg, 1080, 1920, 10)
    events = [ln for ln in doc.splitlines() if ln.startswith("Dialogue:")]
    assert len(events) == 4
    assert all("\\1c&H0000E0FF" in e for e in events)
    assert "UNU" in events[0] and "{" not in events[0].split(",,", 1)[1].split("}")[-1]


# ------------------------------------------------------------------ face track smoothing

FT = {"min_detection_ratio": 0.15, "smoothing_seconds": 0.8, "dead_zone": 0.08, "max_speed": 0.35}


def test_smooth_track_no_jumps_and_gaps_filled():
    times = [i * 0.2 for i in range(100)]
    xs = [0.3 if i < 50 else 0.7 for i in range(100)]   # the face jumps (no scene cut)
    for i in range(60, 70):
        xs[i] = None                                     # and disappears for 2 seconds
    out = smooth_track(times, xs, [], FT)
    steps = [abs(b - a) for a, b in zip(out, out[1:])]
    assert max(steps) <= 0.35 * 0.2 + 1e-9               # speed limit respected
    assert abs(out[-1] - 0.7) < 0.05                     # reaches the new position


def test_smooth_track_cut_allows_jump_and_center_fallback():
    times = [i * 0.2 for i in range(40)]
    xs = [0.2] * 20 + [0.8] * 20
    out = smooth_track(times, xs, [20], FT)
    assert abs(out[19] - 0.2) < 0.01 and abs(out[20] - 0.8) < 0.05  # snaps exactly on the cut
    assert smooth_track(times, [None] * 40, [], FT) is None         # no face -> centre crop


def test_pick_face_sticky_and_crop_bounds():
    faces = [(0.3, 0.4, 0.010, 0.9), (0.7, 0.4, 0.012, 0.9)]
    assert pick_face(faces, None) == 0.7
    assert pick_face(faces, 0.31) == 0.3     # keeps following the current speaker
    pos = crop_positions([0, 1], [0.0, 1.0], 1920, 608, 1.0, 30)
    assert pos[0][1] == 0 and all(0 <= x <= 1920 - 608 for _, x in pos)
