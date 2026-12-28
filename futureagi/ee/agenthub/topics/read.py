"""Reading one unit for Topics (CONTRACT C3): the analysis model when it can
be used, else basic reading (``basic.py``).

``read_unit`` returns the reading and how it was made: ``"model"`` or
``"basic"``. A setup the model can't work with (no service token, a model
the gateway refuses) reads in basic mode at once. A call that fails for
another reason raises ``InsightModelError``: the caller counts it, and after
three in a row reads the rest of its batch in basic mode.

A model words the same conversation differently each time it reads it, and
differently worded answers can be sorted apart. So a conversation is read by a
model once: ``mark_of`` names what the reader was given, and a unit whose mark
was read before takes that reading (``copied``) instead of a new one.
"""

from __future__ import annotations

import hashlib
import json

from ee.agenthub.insights import facets, llm
from ee.agenthub.insights.llm import InsightModelSetupError
from ee.agenthub.topics import basic, summarise

MODEL = "model"
BASIC = "basic"
# A project's reading model: the tier it reads on and how much more room
# the reply gets (CONTRACT §2.1.2).
READING_MODELS = {
    "fast": (llm.FAST, 1.0),
    "balanced": (llm.THINKING, 1.5),
    "thorough": (llm.THINKING, 2.0),
}


def reading_tier(reading_model) -> tuple[str, float]:
    return READING_MODELS.get(str(reading_model or "fast"), READING_MODELS["fast"])


def _content(unit_text) -> str:
    content = getattr(unit_text, "content", unit_text)
    return content if isinstance(content, str) else str(content or "")


def mark_of(
    unit_text,
    lenses: list[dict],
    *,
    agent_description: str = "",
    redact_pii: bool = False,
    reading_model: str = "fast",
) -> str:
    """A digest of everything a reading comes from: the text, the lenses
    (``summarise.resolve_lenses``) and the prompt around them, and how the
    project reads. Two units with one mark are read the same."""
    asked = facets._system("sessions", "") + summarise.build_prompt(
        "", lenses, agent_description
    )
    ids = [lens["id"] for lens in lenses]
    how = json.dumps([asked, ids, bool(redact_pii), str(reading_model or "fast")])
    digest = hashlib.sha256(how.encode())
    digest.update(_content(unit_text).encode("utf-8", "surrogatepass"))
    return digest.hexdigest()[:24]


def copied(fact, lenses: list[dict]) -> dict:
    """The reading a stored fact was written from, for another unit with the
    same mark."""
    stored = fact.lens_readings or {}
    return {
        "summary": fact.summary,
        "lenses": {lens["id"]: dict(stored.get(lens["id"]) or {}) for lens in lenses},
        "outcome": fact.outcome,
        "sentiment": fact.sentiment,
        "feeling": fact.feeling,
        "failure_present": fact.failure_present,
        "failure_mode": fact.failure_mode,
        "signals": dict(fact.signals or {}),
        "no_tool": fact.no_tool,
        "silent_failure": fact.silent_failure,
        "language": fact.language,
        "evidence": [dict(item) for item in fact.quotes or []],
        "broke_turn": fact.broke_turn,
    }


def read_unit(
    unit_text,
    lenses,
    *,
    agent_description: str = "",
    redact_pii: bool = False,
    reading_model: str = "fast",
    spend=None,
) -> tuple[dict, str]:
    """``(reading, reading_mode)`` for one unit (its text, or a UnitText).
    InsightModelError (not a setup error) when the model call failed."""
    content = _content(unit_text)
    try:
        llm.check_setup()
    except InsightModelSetupError:
        return basic.basic_reading(content, lenses), BASIC
    tier, scale = reading_tier(reading_model)
    try:
        reading = summarise.summarise(
            content,
            lenses,
            agent_description=agent_description,
            redact_pii=redact_pii,
            spend=spend,
            key=str(getattr(unit_text, "unit_id", "") or ""),
            tier=tier,
            token_scale=scale,
        )
    except InsightModelSetupError:
        return basic.basic_reading(content, lenses), BASIC
    return reading, MODEL
