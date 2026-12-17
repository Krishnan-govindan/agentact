"""Calls: who is on a call, what was said, and what the Listener did with it.

Operational state is local and fast: DATA_DIR/calls/CALL-n.json (participants, roles,
feed, recent lines) and DATA_DIR/calls/CALL-n.transcript.jsonl (every line heard).
Transcripts never go into Cognee or onto the timeline. What a call *means* does:
its charts (VIEW records on dashboard D-n), an analyst's call-only metrics, and a
CALL record when it starts and ends.

Roles decide authority, not what anyone says: the speaker label on a line picks the
role. Anyone can ask for a chart; an analyst's definitions apply to this call only;
a guest's are kept as proposals; nobody's request to act is carried out from a call.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import warehouse as wh

PRESETS = {
    "client": {"label": "Client call", "others": "guest"},
    "board": {"label": "Board / exec meeting", "others": "guest"},
    "internal": {"label": "Internal team call", "others": "analyst"},
}
ROLES = ("owner", "analyst", "guest")
CALL_ID = re.compile(r"^CALL-\d{1,4}$")
_NAME_OK = re.compile(r"^[A-Za-z0-9 .'\-]{1,60}$")
BUFFER = 40  # recent lines kept in the call state for context
FEED_MAX = 300
_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _dir() -> Path:
    d = wh.DATA_DIR / "calls"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(cid: str) -> Path:
    if not CALL_ID.match(cid or ""):
        raise KeyError(cid)
    return _dir() / f"{cid}.json"


def clean_name(name: str) -> str:
    """A speaker name safe to store and show: letters, digits, space . ' - ; at most 60."""
    n = re.sub(r"[^A-Za-z0-9 .'\-]", "", str(name or "")).strip()[:60]
    return n or "Unknown"


def get(cid: str) -> Optional[dict]:
    try:
        p = _path(cid)
    except KeyError:
        return None
    return json.loads(p.read_text()) if p.exists() else None


def save(state: dict) -> dict:
    with _LOCK:
        _path(state["id"]).write_text(json.dumps(state, indent=1))
    return state


def list_calls() -> list[dict]:
    out = []
    for p in sorted(_dir().glob("CALL-*.json"), key=lambda x: int(x.stem.split("-")[1]), reverse=True):
        try:
            s = json.loads(p.read_text())
        except Exception:
            continue
        out.append({k: s.get(k) for k in ("id", "title", "preset", "status", "created", "dashboard", "host")}
                   | {"asks": sum(1 for f in s.get("feed", []) if f.get("type") != "skipped")})
    return out


def new_call(title: str, preset: str = "client", host: str = "Owner") -> dict:
    if preset not in PRESETS:
        raise ValueError(f"preset must be one of {', '.join(PRESETS)}")
    with _LOCK:
        n = 1 + max([int(p.stem.split("-")[1]) for p in _dir().glob("CALL-*.json")] or [0])
        cid = f"CALL-{n}"
        host = clean_name(host)
        state = {"id": cid, "title": str(title).strip()[:120] or cid, "preset": preset, "host": host,
                 "dashboard": f"D-{n}", "status": "live", "created": _now(), "ended": None,
                 "participants": {host: "owner"}, "busy": 0, "lines": 0, "buffer": [], "feed": []}
        _path(cid).write_text(json.dumps(state, indent=1))
    return state


def set_roles(cid: str, participants: dict[str, str]) -> dict:
    state = get(cid)
    if state is None:
        raise KeyError(cid)
    for name, role in participants.items():
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        if not _NAME_OK.match(name.strip()):
            raise ValueError(f"unsafe name {name!r}")
        state["participants"][name.strip()] = role
    return save(state)


def role_of(state: dict, speaker: str) -> str:
    """The speaker's role: an exact (case-insensitive) name, else a unique first-name match,
    else the preset's default for everyone else. 'Unknown' speakers get the default too."""
    parts = state.get("participants", {})
    s = (speaker or "").strip().casefold()
    for name, role in parts.items():
        if name.casefold() == s:
            return role
    first = s.split(" ")[0] if s else ""
    hits = [role for name, role in parts.items() if first and name.casefold().split(" ")[0] == first]
    if len(hits) == 1:
        return hits[0]
    return PRESETS.get(state.get("preset"), PRESETS["client"])["others"]


def end(cid: str) -> dict:
    state = get(cid)
    if state is None:
        raise KeyError(cid)
    state.update(status="ended", ended=_now())
    return save(state)


def append_transcript(cid: str, lines: list[dict]) -> None:
    """Keep every line heard, locally (never in memory or on the timeline)."""
    _path(cid)
    with _LOCK, (_dir() / f"{cid}.transcript.jsonl").open("a") as f:
        for ln in lines:
            f.write(json.dumps(ln) + "\n")


def add_feed(state: dict, item: dict) -> None:
    state.setdefault("feed", []).append({"ts": _now(), **item})
    state["feed"] = state["feed"][-FEED_MAX:]


# ---- transcripts: pasted text, .txt, .vtt or .srt -> [{speaker, text}] ------------------------

_TS = re.compile(r"^\[?\(?\d{1,2}:\d{2}(:\d{2})?([.,]\d{1,3})?\]?\)?\s*")
_ARROW = re.compile(r"-->")
_VOICE = re.compile(r"^<v(?:\.[^ >]*)?\s+([^>]{1,60})>(.*?)(</v>)?$")
_SPEAKER = re.compile(r"^([A-Za-z][A-Za-z.'\- ]{0,39}?)\s*(\([^)]{0,30}\))?\s*:\s+(\S.*)$")


def parse_transcript(text: str) -> list[dict]:
    """Lines as {"speaker", "text"}. 'Name: words', 'Name (host): words', VTT voice tags and
    SRT/VTT cue numbers and timestamps are understood; a line without a speaker continues
    the previous speaker, or is 'Unknown' at the start."""
    out: list[dict] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.upper().startswith("WEBVTT") or line.isdigit() or _ARROW.search(line):
            continue
        line = _TS.sub("", line).strip()
        if not line:
            continue
        m = _VOICE.match(line)
        if m:
            out.append({"speaker": clean_name(m.group(1)), "text": re.sub(r"<[^>]+>", "", m.group(2)).strip()})
            continue
        m = _SPEAKER.match(line)
        if m and len(m.group(1).split()) <= 4:
            out.append({"speaker": clean_name(m.group(1)), "text": m.group(3).strip()})
        elif out:
            out.append({"speaker": out[-1]["speaker"], "text": line})
        else:
            out.append({"speaker": "Unknown", "text": line})
    return [u for u in out if u["text"]]


# ---- live audio: the browser sends short chunks; these keep them in one clean transcript ------

AUDIO_SOURCES = {"mic": None, "tab": "Meeting audio"}  # tab audio has no names: the preset's default role
AUDIO_PER_MINUTE = 40  # chunks per call per minute (two sources cutting at every pause stay well under)
_TAILS: dict[tuple[str, str], str] = {}
_AUDIO_HITS: dict[str, list[float]] = {}
_FILLER = {"", "you", "thank you", "thanks", "thanks for watching", "bye", "okay", "ok", "um", "uh", "hmm", "mm"}
_WORD = re.compile(r"[a-z0-9%$.']+")


def _norm_words(text: str) -> list[str]:
    return [w.strip(".'") for w in _WORD.findall(text.lower()) if w.strip(".'")]


def audio_rate_limited(cid: str, now: float) -> bool:
    hits = [t for t in _AUDIO_HITS.get(cid, []) if now - t < 60]
    limited = len(hits) >= AUDIO_PER_MINUTE
    _AUDIO_HITS[cid] = hits if limited else hits + [now]
    return limited


def clean_heard(text: str) -> str:
    """What transcription returned, minus the filler it invents for near-silence ("Thank you.")."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()[:2000]
    return "" if " ".join(_norm_words(text)) in _FILLER else text


def trim_overlap(prev: str, text: str, max_words: int = 12) -> str:
    """Drop the words at the start of `text` that repeat the end of `prev`: when a chunk is cut
    mid-speech, the browser starts the next one a moment early, so both hold those words."""
    a, toks = _norm_words(prev)[-max_words:], text.split()
    b = [_norm_words(t) for t in toks]
    flat = [w for ws in b for w in ws]
    best, cut = 0, 0
    # The repeat may start up to 3 words in: the cut can split a word, and one piece may say "2%"
    # where the other heard "percent". Skipping words needs a longer match, so real speech stays.
    for skip in range(0, 4):
        for k in range(min(len(a), len(flat) - skip), 0 if skip == 0 else 1, -1):
            if k > best and a[-k:] == flat[skip:skip + k]:
                best, cut = k, skip + k
                break
    if not best:
        return text
    used, i = 0, 0
    while i < len(toks) and used < cut:  # map matched words back to the original tokens
        used += len(b[i])
        i += 1
    return " ".join(toks[i:]).lstrip(",.;:- ").strip()


def heard_tail(cid: str, source: str) -> str:
    return _TAILS.get((cid, source), "")


def set_tail(cid: str, source: str, text: str) -> None:
    if text:
        _TAILS[(cid, source)] = " ".join(text.split()[-30:])
