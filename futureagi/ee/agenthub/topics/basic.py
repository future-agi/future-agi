"""Basic reading (CONTRACT C3): a unit read without any model, for when no
analysis model can be used (none is set up, the organization may not use
it, or it keeps failing).

It keeps what the unit's own text shows: the user's first message (the
summary, and the answer of "what users want" and of the project's own free
questions), the first failed step (the "where it falls short" answer), and
whether anything failed. It guesses nothing else: no feeling, no
sentiment, no signals; the outcome is "unresolved" when a step failed and
"unclear" otherwise.
"""

from __future__ import annotations

import json
import re

from ee.agenthub.topics import summarise

SUMMARY_CHARS = 200
SHORT_CHARS = 200
UNRESOLVED = "unresolved"
UNCLEAR = "unclear"
NONE = "none"
# What a failed step is called when its name and message hold no words.
FAILED_STEP = "failed step"

_USER = re.compile(r"^[ \t]*(?:\[Turn \d+\] )?User: (.*)$", re.MULTILINE)
_NAME = r'(?:"(?:[^"\\]|\\.)*"|\S+)'
# A call that failed on its own line: "Tool lookup {...} -> ERROR timeout".
_FAILED_INLINE = re.compile(rf"^[ \t]*(?:Tool|Step) ({_NAME}).*? -> ERROR ?(.*)$")
# A call whose failure is on the lines below it: "Tool lookup ..." then
# "  -> ERROR timeout".
_CALL = re.compile(rf"^[ \t]*(?:Tool|Step) ({_NAME})")
_FAILED_BELOW = re.compile(r"^[ \t]*-> ERROR ?(.*)$")


def _text(unit_text) -> str:
    content = getattr(unit_text, "content", unit_text)
    return content if isinstance(content, str) else str(content or "")


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _step_name(raw: str) -> str:
    """A step's name as written: bare, or as a JSON string when it holds a
    space."""
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except ValueError:
            return raw.strip('"')
        return str(value)
    return raw


def first_message(text: str) -> str:
    """The user's first message, at most SUMMARY_CHARS."""
    for match in _USER.finditer(text):
        message = match.group(1).strip()
        if message:
            return _clip(message, SUMMARY_CHARS)
    return ""


def first_failure(text: str) -> tuple[bool, str]:
    """(whether a step failed, "<step>: <message>" of the first one)."""
    lines = text.splitlines()
    call = None
    for line in lines:
        failed = _FAILED_INLINE.match(line)
        if failed:
            name, message = _step_name(failed.group(1)), failed.group(2).strip()
            return True, _clip(f"{name}: {message}" if message else name, SHORT_CHARS)
        below = _FAILED_BELOW.match(line)
        if below and call is not None:
            message = below.group(1).strip()
            return True, _clip(f"{call}: {message}" if message else call, SHORT_CHARS)
        started = _CALL.match(line)
        if started:
            call = _step_name(started.group(1))
        elif not line.startswith((" ", "\t")):
            call = None
    return False, ""


def _lenses(lenses) -> list[dict]:
    try:
        return summarise.resolve_lenses(lenses)
    except ValueError:
        # The lenses read as their ids; past the limits nothing is asked.
        resolved = []
        for raw in lenses or []:
            spec = {"id": raw} if isinstance(raw, str) else raw
            if isinstance(spec, dict) and spec.get("id"):
                mode = (
                    spec.get("mode") if spec.get("mode") in summarise.MODES else "auto"
                )
                resolved.append({"id": str(spec["id"]), "mode": mode})
        return resolved


def basic_reading(unit_text, lenses) -> dict:
    """The reading ``summarise.summarise`` returns, made without a model."""
    text = _text(unit_text)
    summary = first_message(text)
    failed, short = first_failure(text)
    readings = {}
    for lens in _lenses(lenses):
        lens_id = lens["id"]
        if lens.get("mode") == "list":
            readings[lens_id] = {"answer": "", "label": summarise.OTHER}
        elif lens_id == "short":
            readings[lens_id] = {"answer": short, "label": ""}
        elif lens_id == "feel" or lens_id in summarise.MAP_ONLY:
            readings[lens_id] = {"answer": "", "label": ""}
        else:
            readings[lens_id] = {"answer": summary, "label": ""}
    return {
        "lenses": readings,
        "summary": summary,
        "outcome": UNRESOLVED if failed else UNCLEAR,
        "sentiment": None,
        "failure_present": failed,
        "failure_basis": NONE,
        "failure_mode": short if failed else NONE,
        "language": "",
        "evidence": [],
        "dropped_quotes": 0,
        "unbacked_failure": None,
        "signals": dict.fromkeys(summarise.SIGNALS, 0),
        "no_tool": False,
        "silent_failure": False,
        "feeling": "",
        "broke_turn": None,
    }


def local_reading(unit_text, lenses, *, redact_pii: bool = False) -> dict:
    """Extract topic terms locally. Never use a whole message as a persisted summary.

    Personal-data redaction, when requested, happens before any extraction,
    including the path used when a configured model becomes unavailable.
    """
    from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS

    text = _text(unit_text)
    if redact_pii:
        text = summarise._redacted(text)
    reading = basic_reading(text, lenses)

    def terms(value: str) -> str:
        words = (
            word.casefold()
            for word in re.findall(r"(?<![\w@.])[^\W\d_]{3,32}(?![\w@]|\.\w)", value)
        )
        return " ".join(
            list(dict.fromkeys(w for w in words if w not in ENGLISH_STOP_WORDS))[:12]
        )

    reading["summary"] = terms(reading["summary"])
    for lens_id, lens in reading["lenses"].items():
        lens["answer"] = terms(lens["answer"])
        if lens_id == "short" and reading["failure_present"]:
            # Never blank beside a failure: blank is what "No problem" counts.
            lens["answer"] = lens["answer"] or FAILED_STEP
    if reading["failure_mode"] != NONE:
        reading["failure_mode"] = terms(reading["failure_mode"])
    return reading
