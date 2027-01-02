"""Why a topic's conversations end badly (CONTRACT C6, E13).

One thinking-model call over up to 20 failing summaries of the topic. The
reply is checked before it is kept: the cause and fix are clipped, and an
evidence quote is kept only when it was copied from a quote or summary it was
given, for a unit it was given. The result is stored on ``Topic.root_cause``
as ``{text, evidence: [{quote, unit_id}], fix, as_of}``, with the yes/no
``question`` Ask about it starts with and the ``track`` names of its Yes and
No conversations when the reply gives them.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from ee.agenthub.insights import llm
from tracer.models.topics import Topic
from tracer.services.topics import store

TEXT_CHARS = 240
FIX_CHARS = 200
QUOTE_CHARS = 200
# The yes/no question Ask about it starts with, and the names Track as
# topic gives the Yes and No conversations.
QUESTION_CHARS = 160
TRACK_CHARS = 40
EVIDENCE_KEPT = 2
MAX_SUMMARIES = 20
MAX_TOKENS = 900
TEMPERATURE = 0.2
NL = chr(10)

SYSTEM = (
    "You explain why conversations in one topic of an AI agent's traffic end "
    "badly. Read the failing session summaries. Reply in JSON: "
    '{"text": one plain sentence of at most 30 words naming the cause (name a '
    "version or change only when the summaries show it), "
    '"evidence": up to 2 objects {"quote": copied word for word from a quote '
    'given, "unit_id": its unit}, "fix": one concrete change to the agent in '
    'at most 25 words, or null, "question": one yes/no question of at most 16 '
    "words that one conversation answers, whose Yes means the cause shows "
    '(e.g. "Did the agent say a refund was done while the tool said '
    'pending?"), "track": two names of at most 5 words each, for the '
    "conversations answered Yes and those answered No (e.g. "
    '["said done while pending", "status reported correctly"])}. No ids, '
    "model names or internal terms in text, fix, question or track."
)


def _flat(value) -> str:
    return " ".join(str(value or "").split())


def _norm(value) -> str:
    return _flat(value).casefold()


def _cut(value, limit: int) -> str:
    """``value`` in at most ``limit`` characters, cut at a word with "…"."""
    text = _flat(value)
    if len(text) <= limit:
        return text
    head = text[: max(1, limit - 1)]
    space = head.rfind(" ")
    if space > limit // 2:
        head = head[:space]
    return head.rstrip(" ,;:.") + "…"


def _line(index: int, item: dict) -> str:
    attrs = item.get("attrs") or {}
    parts = [
        f"[{index}] unit {item.get('unit_id')}",
        str(item.get("outcome") or "unclear"),
        _flat(item.get("summary")),
    ]
    if item.get("failure_mode"):
        parts.append(f"failure: {_flat(item['failure_mode'])}")
    for key, word in (
        ("prompt_version", "prompt"),
        ("service_version", "version"),
        ("model", "model"),
    ):
        if attrs.get(key) not in (None, ""):
            parts.append(f"{word} {attrs[key]}")
    quotes = [_flat(q) for q in item.get("quotes") or [] if _flat(q)]
    if quotes:
        parts.append("quotes: " + " | ".join(f'"{q}"' for q in quotes))
    return " · ".join(parts)


def build_prompt(topic, summaries: list[dict]) -> str:
    """The user prompt: the topic, then one numbered line per summary."""
    lines = [
        f"Topic: {_flat(getattr(topic, 'name', ''))}",
        f"About: {_flat(getattr(topic, 'description', ''))}",
    ]
    lines += [
        _line(index, item)
        for index, item in enumerate(summaries[:MAX_SUMMARIES], start=1)
    ]
    return NL.join(lines)


def _evidence(raw, summaries: list[dict]) -> list[dict]:
    """The reply's evidence, kept only when its quote is found word for word
    (case and spacing aside) in what that unit was given."""
    given: dict[str, str] = {}
    for item in summaries:
        unit_id = str(item.get("unit_id") or "")
        if not unit_id:
            continue
        texts = [item.get("summary"), *(item.get("quotes") or [])]
        given[unit_id] = given.get(unit_id, "") + NL + NL.join(_norm(t) for t in texts)
    kept: list[dict] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        unit_id = str(entry.get("unit_id") or "")
        quote = _flat(entry.get("quote"))
        if not quote or unit_id not in given:
            continue
        if _norm(quote) not in given[unit_id]:
            continue
        kept.append({"quote": _cut(quote, QUOTE_CHARS), "unit_id": unit_id})
        if len(kept) >= EVIDENCE_KEPT:
            break
    return kept


def _question(raw) -> str | None:
    """A yes/no question that fits whole, else None: a cut one would not
    ask anything."""
    text = _flat(raw) if isinstance(raw, str) else ""
    if not text.endswith("?") or len(text) > QUESTION_CHARS:
        return None
    return text


def _track(raw) -> list[str] | None:
    """The Yes and No names, each cut to TRACK_CHARS; None unless both are
    given."""
    if not isinstance(raw, list) or len(raw) != 2:
        return None
    names = [_cut(name, TRACK_CHARS) if isinstance(name, str) else "" for name in raw]
    return names if all(names) else None


def validate(reply, summaries: list[dict]) -> dict:
    """The reply as ``{text, evidence, fix}``, with ``question`` and
    ``track`` when the reply gives them usable; ``{}`` when it names no
    cause."""
    if not isinstance(reply, dict):
        return {}
    text = _cut(reply.get("text"), TEXT_CHARS)
    if not text:
        return {}
    fix = reply.get("fix")
    fix = _cut(fix, FIX_CHARS) if isinstance(fix, str) and _flat(fix) else None
    kept: dict = {
        "text": text,
        "evidence": _evidence(reply.get("evidence"), summaries),
        "fix": fix,
    }
    question = _question(reply.get("question"))
    if question:
        kept["question"] = question
        track = _track(reply.get("track"))
        if track:
            kept["track"] = track
    return kept


def write_root_cause(project, topic, summaries: list[dict], *, spend) -> dict:
    """Reads why the topic's units end badly and keeps it on the topic.
    Returns ``{text, evidence, fix, as_of}``, or ``{}`` (nothing stored) when
    the reply names no cause, or when every unit it was read from has been
    removed meanwhile. Model errors raise ``InsightModelError``."""
    summaries = list(summaries or [])[:MAX_SUMMARIES]
    reply = llm.chat_json(
        SYSTEM,
        build_prompt(topic, summaries),
        tier=llm.THINKING,
        max_tokens=MAX_TOKENS + llm.THINKING_TOKENS,
        temperature=TEMPERATURE,
        spend=spend,
    )
    kept = validate(reply, summaries)
    if not kept:
        return {}
    with transaction.atomic():
        # A removal takes the project before it drops the quotes of a unit, so
        # one that landed during the model call is seen here, and none can
        # land between this look and the save.
        store.lock_project(project)
        live = _live_units(project, summaries)
        if not live:
            return {}
        out = {
            **kept,
            "evidence": [e for e in kept["evidence"] if e["unit_id"] in live],
            "as_of": timezone.now().isoformat(),
        }
        Topic.all_objects.filter(id=topic.id).update(root_cause=out)
    return out


def _live_units(project, summaries: list[dict]) -> set[str]:
    """The units of these summaries that have not been removed since they
    were read (``fact_id`` names the reading: one removed and read again is
    another)."""
    given = {str(item.get("unit_id") or ""): item.get("fact_id") for item in summaries}
    rows = store.facts(project, unit_ids=set(given)).values_list("unit_id", "pk")
    return {unit_id for unit_id, pk in rows if str(given.get(unit_id) or pk) == str(pk)}
