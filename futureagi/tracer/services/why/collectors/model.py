"""Model lane: models and providers that started serving LLM spans, stopped or
came back, and the speech models a voice call names (speech-to-text and
text-to-speech, from the call's ``gen_ai.voice.stt.model`` and
``gen_ai.voice.tts.model``).

A speech model is read from its own hourly ramp, the share of the voice spans
that name it. It is never compared as an LLM model is: the comparison reads
each trace's LLM models, which a speech model is not among. A speech read
that cannot answer leaves the LLM models as the lane's answer, and the caller
is told the speech part was not checked (``SPEECH_PART``).

The speech read always runs. A project with no voice span costs it the spans'
key index and no row, and nothing else says a project has none: the observed
attribute catalog can list a project's other keys before its speech keys.
"""

import structlog

from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders.why_events import (
    model_ramp_query,
    speech_ramp_query,
)
from tracer.services.why import lanes

logger = structlog.get_logger(__name__)

# The part of the lane a ``partial`` set names when its read could not answer.
SPEECH_PART = "speech"

FROM_SPANS = "from span attribute model"
FROM_STT = "from span attribute gen_ai.voice.stt.model"
FROM_TTS = "from span attribute gen_ai.voice.tts.model"
STT = "stt"
TTS = "tts"
# What a model event that is no new model says of its model (``diff.change``).
STOPPED = "stopped"
BACK = "back"
# Each speech part: the row's model and provider columns, its origin and the
# words its event's diff names it by.
SPEECH = {
    STT: ("stt", "stt_provider", FROM_STT, "speech-to-text"),
    TTS: ("tts", "tts_provider", FROM_TTS, "text-to-speech"),
}


def _key(row) -> str:
    if not row["model"]:
        return ""
    if row["provider"]:
        return f"{row['provider']}/{row['model']}"
    return str(row["model"])


def _speech_key(part):
    model_column, provider_column = SPEECH[part][:2]

    def key(row) -> str:
        model = str(row.get(model_column) or "").strip()
        if not model:
            return ""
        provider = str(row.get(provider_column) or "").strip()
        return f"{provider}/{model}" if provider else model

    return key


def _with_provider(rows, model_column="model", provider_column="provider"):
    """``rows`` with the provider given to those that name only the model, when
    the other rows name exactly one provider for it: a model does not change
    because its spans start or stop saying who serves it. With two providers
    nobody can say which one it was, so the model's bare name stays."""
    providers: dict[str, set[str]] = {}
    for row in rows:
        model = str(row.get(model_column) or "").strip()
        provider = str(row.get(provider_column) or "").strip()
        if model and provider:
            providers.setdefault(model, set()).add(provider)

    def named(row):
        only = providers.get(str(row.get(model_column) or "").strip(), ())
        if str(row.get(provider_column) or "").strip() or len(only) != 1:
            return row
        return {**row, provider_column: next(iter(only))}

    return [named(row) for row in rows]


def is_speech(event: dict) -> bool:
    """Whether a model lane event is a speech model, not an LLM one."""
    diff = event.get("diff")
    return isinstance(diff, dict) and diff.get("part") in SPEECH


def replaced(event: dict) -> str:
    """The model an event's own took the place of; "" when it took none's."""
    diff = event.get("diff")
    # A prompt version's diff is the lines that changed, not named fields.
    return str(diff.get("replaces") or "") if isinstance(diff, dict) else ""


def is_return(event: dict) -> bool:
    """Whether a model lane event is a model used again after a stop."""
    diff = event.get("diff")
    return isinstance(diff, dict) and diff.get("change") == BACK


def _speech_rows(project, start, end, run, partial=None) -> list[dict]:
    """The voice spans' hourly speech-model rows. When the read cannot answer
    there are none, so the LLM models still do, and ``partial`` (a set) gets
    ``SPEECH_PART``: the speech models were not checked."""
    try:
        rows: list[dict] = run(*speech_ramp_query(project.id, start, end))
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        logger.info("why_speech_ramp_unavailable", project_id=str(project.id))
        if partial is not None:
            partial.add(SPEECH_PART)
        return []
    return rows or []


def _speech_events(rows, start) -> tuple[str, list[dict]]:
    """The origin of the first speech part any span names, and an event for
    each speech model new in the window, named by its model: "nova-3-medical"
    (the provider shows in its ref and diff), or by both when it took another
    one's place, as an LLM model's switch is (``_changes``)."""
    origin, found = "", []
    for part, (model, provider, part_origin, words) in SPEECH.items():
        key_of = _speech_key(part)
        rows = _with_provider(rows, model, provider)
        if not any(key_of(row) for row in rows):
            continue
        origin = origin or part_origin
        new = lanes.appeared(rows, key_of, start)
        stopped, _ = lanes.switched(rows, key_of, start - lanes.HANDOVER)
        arrived = [(key, first) for key, first, _ in new]
        took_over = lanes.handed_over(rows, key_of, arrived, stopped)
        for key, first, ramp in new:
            label, diff = key.split("/", 1)[-1], {"part": part, "words": words}
            replaced = took_over.get((key, first))
            if replaced is not None:
                label = switch_name(replaced[0], key)
                diff["replaces"] = replaced[0]
            event = lanes.event(
                "model", f"{part}:{key}", first, label, part_origin, key, ramp
            )
            event["diff"] = {**diff, "model": key}
            found.append(event)
    return origin, found


def switch_name(old: str, new: str) -> str:
    """One model giving way to another, "gpt-4o → gpt-5.1"; each with its
    provider when the two differ ("openai/gpt-4o → anthropic/claude-5")."""
    provider, _, model = old.partition("/")
    other, _, successor = new.partition("/")
    if model and successor and provider == other:
        return f"{model} → {successor}"
    return f"{old} → {new}"


def _changes(rows, start) -> list[dict]:
    """The models new in the window, the ones used again after a stop, and the
    ones that stopped being used, at the last hour they answered in.

    A model that took another's place (``lanes.handed_over``) is one change,
    named by both and dated by the new one: its stop is not listed again. It
    keeps the new model's id, ref and ramp, so it is compared as any new model
    is, and says which one it replaced (``diff.replaces``). Any other stop has
    no ref and no ramp: no session "has" it, so it is never compared. It is
    named by both when its calls went to a model already in use
    (``lanes.taken_on``), else as that model's last use: what came instead of
    it, if anything did, is not known."""
    # A stop just before the window can belong to an arrival inside it.
    stopped, returned = lanes.switched(rows, _key, start - lanes.HANDOVER)
    back = [one for one in returned if one[1] >= lanes.utc(start)]
    new = lanes.appeared(rows, _key, start)
    arrived = [(key, first) for key, first, _ in new + back]
    took_over = lanes.handed_over(rows, _key, arrived, stopped)

    def arrival(name, label, key, first, ramp, change=None) -> dict:
        replaced = took_over.get((key, first))
        if replaced is not None:
            label = switch_name(replaced[0], key)
        event = lanes.event("model", name, first, label, FROM_SPANS, key, ramp)
        diff = {
            **({"change": change} if change else {}),
            **({"replaces": replaced[0]} if replaced is not None else {}),
        }
        if diff:
            event["diff"] = {**diff, "model": key}
        return event

    found = [arrival(key, key, key, first, ramp) for key, first, ramp in new]
    found += [
        arrival(f"back:{key}", f"Return to {key}", key, first, ramp, BACK)
        for key, first, ramp in back
    ]
    replaced_ones = set(took_over.values())
    gone = [
        one
        for one in stopped
        if one not in replaced_ones and one[1] >= lanes.utc(start)
    ]
    took_on = lanes.taken_on(rows, _key, gone)
    for key, last in gone:
        other = took_on.get((key, last))
        label = switch_name(key, other) if other else f"Last use of {key}"
        event = lanes.event("model", f"stopped:{key}", last, label, FROM_SPANS)
        event["diff"] = {"change": STOPPED, "model": key}
        found.append(event)
    return sorted(found, key=lambda event: lanes.utc(event["at"]))


def is_stop(event: dict) -> bool:
    """Whether a model lane event is a model that stopped being used."""
    diff = event.get("diff")
    return isinstance(diff, dict) and diff.get("change") == STOPPED


def collect(project, start, end, run, *, partial=None) -> tuple[str, list[dict]]:
    """The lane's origin ("" when neither an LLM span names a model nor a
    voice span a speech model) and its events: the models new in the window,
    the ones that stopped being used and the ones used again, a model that
    took another's place as one change. ``partial``, a set when given, gets
    ``SPEECH_PART`` when the speech models could not be read.

    The ramps read from ``lanes.LOOKBACK`` before ``start``, so a model that
    already served then is not reported as new.
    """
    rows = run(*model_ramp_query(project.id, start - lanes.LOOKBACK, end))
    origin, events = "", []
    if any(_key(row) for row in rows):
        origin = FROM_SPANS
        events = _changes(_with_provider(rows), start)
    speech = _speech_rows(project, start - lanes.LOOKBACK, end, run, partial)
    speech_origin, speech_events = _speech_events(speech, start)
    if speech_events or speech_origin:
        origin = origin or speech_origin
        events.extend(speech_events)
        events.sort(key=lambda event: lanes.utc(event["at"]))
    return origin, events
