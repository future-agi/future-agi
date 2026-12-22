"""Model lane: models and providers that started serving LLM spans, and the
speech models a voice call names (speech-to-text and text-to-speech, from the
call's ``gen_ai.voice.stt.model`` and ``gen_ai.voice.tts.model``).

A speech model is read from its own hourly ramp, the share of the voice spans
that name it. It is never compared as an LLM model is: the comparison reads
each trace's LLM models, which a speech model is not among. A speech read
that cannot answer leaves the LLM models as the lane's answer, and the caller
is told the speech part was not checked (``SPEECH_PART``).

The speech read is skipped when the project's observed attribute catalog
lists the project's keys and neither speech model key among them: no span of
the project ever named one. A catalog that cannot answer, or holds no key of
the project yet, says nothing, and the speech read runs.
"""

import structlog
from django.conf import settings

from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.property_catalog.reader import (
    ObservedRead,
    PropertyCatalogUnavailable,
    observed_table,
)
from tracer.services.clickhouse.v2.query_builders.why_events import (
    STT_MODEL,
    TTS_MODEL,
    model_ramp_query,
    speech_ramp_query,
)
from tracer.services.why import lanes

logger = structlog.get_logger(__name__)

# The part of the lane a ``partial`` set names when its read could not answer.
SPEECH_PART = "speech"
# Wall-time cap for the catalog lookup that decides whether to read speech:
# one project's key rows, so a slow catalog costs the events read little.
CATALOG_CAP_MS = 500

FROM_SPANS = "from span attribute model"
FROM_STT = "from span attribute gen_ai.voice.stt.model"
FROM_TTS = "from span attribute gen_ai.voice.tts.model"
STT = "stt"
TTS = "tts"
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


def is_speech(event: dict) -> bool:
    """Whether a model lane event is a speech model, not an LLM one."""
    diff = event.get("diff")
    return isinstance(diff, dict) and diff.get("part") in SPEECH


def speech_observed(project) -> bool | None:
    """Whether the project's observed attribute catalog lists a speech model
    key: False only when it lists keys of the project and neither of them.
    None when it cannot say: the project has no workspace, the catalog
    cannot answer, or it holds no key of the project (not filled yet)."""
    organization_id = getattr(project, "organization_id", None)
    workspace_id = getattr(project, "workspace_id", None)
    if not (organization_id and workspace_id and project.pk):
        return None
    try:
        reader = ObservedRead(
            catalog_database=settings.PROPERTY_CATALOG_DATABASE,
            deadline=ReadDeadline.start(CATALOG_CAP_MS),
        )
        table = observed_table(reader.database, "observed_attribute_keys")
        sql = f"""
SELECT count() AS key_count,
       countIf(k.attribute_key IN %(speech_keys)s) AS speech_count
FROM {table} AS k
PREWHERE k.organization_id = %(organization_id)s
  AND k.workspace_id = %(workspace_id)s AND k.project_id = %(project_id)s
"""  # noqa: S608 - the table name is validated; values are bound
        rows = reader.execute(
            sql,
            {
                "organization_id": str(organization_id),
                "workspace_id": str(workspace_id),
                "project_id": str(project.pk),
                "speech_keys": (STT_MODEL, TTS_MODEL),
            },
            1,
        )
    except (PropertyCatalogUnavailable, ValueError):
        logger.info("why_speech_catalog_unavailable", project_id=str(project.pk))
        return None
    if not rows or not rows[0].get("key_count"):
        return None
    return bool(rows[0].get("speech_count"))


def _speech_rows(project, start, end, run, partial=None) -> list[dict]:
    """The voice spans' hourly speech-model rows. None are read when the
    catalog shows the project never sent a speech model. When the read
    cannot answer there are none either, so the LLM models still do, and
    ``partial`` (a set) gets ``SPEECH_PART``: the speech models were not
    checked."""
    if speech_observed(project) is False:
        return []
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
    (the provider shows in its ref and diff)."""
    origin, found = "", []
    for part, (_, _, part_origin, words) in SPEECH.items():
        key_of = _speech_key(part)
        if not any(key_of(row) for row in rows):
            continue
        origin = origin or part_origin
        for key, first, ramp in lanes.appeared(rows, key_of, start):
            model = key.split("/", 1)[-1]
            event = lanes.event(
                "model", f"{part}:{key}", first, model, part_origin, key, ramp
            )
            event["diff"] = {"part": part, "words": words, "model": key}
            found.append(event)
    return origin, found


def collect(project, start, end, run, *, partial=None) -> tuple[str, list[dict]]:
    """The lane's origin ("" when neither an LLM span names a model nor a
    voice span a speech model) and its events. ``partial``, a set when
    given, gets ``SPEECH_PART`` when the speech models could not be read.

    The ramps read from ``lanes.LOOKBACK`` before ``start``, so a model that
    already served then is not reported as new.
    """
    rows = run(*model_ramp_query(project.id, start - lanes.LOOKBACK, end))
    origin, events = "", []
    if any(_key(row) for row in rows):
        origin = FROM_SPANS
        events = [
            lanes.event("model", key, first, key, FROM_SPANS, key, ramp)
            for key, first, ramp in lanes.appeared(rows, _key, start)
        ]
    speech = _speech_rows(project, start - lanes.LOOKBACK, end, run, partial)
    speech_origin, speech_events = _speech_events(speech, start)
    if speech_events or speech_origin:
        origin = origin or speech_origin
        events.extend(speech_events)
        events.sort(key=lambda event: lanes.utc(event["at"]))
    return origin, events
