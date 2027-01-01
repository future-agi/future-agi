"""What Topics keeps of a unit besides its reading (CONTRACT §2.2.12): the
root span's attributes and the system dims Split by uses, the unit's evals,
and its numbers (cost, latency, tokens, errors, traces, turns, duration).

Every read is bounded by the project, an id list (at most BATCH ids per
call) and the window, and shares one 15-second deadline; past it, what was
read so far is returned. Nothing here calls a model.
"""

from __future__ import annotations

import json
import statistics
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from simulate.utils.recording_visibility import (
    EVERY_URL_KEYS,
    names_recording,
    recording_urls_in,
    text_without_recordings,
    without_recordings,
)
from tracer.services.topics import change_dimensions as versions
from tracer.utils.skill_files_read import (
    reserved_value_key,
    stored_attribute_value,
    stored_file_attributes,
)

logger = structlog.get_logger(__name__)

BATCH = 500
DEADLINE_MS = 15000
MAX_ATTRS = 64
VALUE_CHARS = 200
TRACES = "traces"
SESSIONS = "sessions"
PROMPT_VERSION_KEYS = (
    "prompt.version",
    "llm.prompt_template.version",
    "fi.prompt.version",
)
ENVIRONMENT_KEYS = ("deployment.environment", "environment")
SERVICE_VERSION_KEY = "service.version"
# The system dims, in the order they are kept when the cap cuts.
SYSTEM_DIMS = (
    "model",
    "provider",
    "prompt_version",
    versions.PROMPT_VERSION_ID,
    versions.PROMPT_TEMPLATE,
    "service_version",
    "environment",
    "user_id",
    "tool_name",
    "session_id",
    "code_sha",
    "agent_version",
    "project_version",
    "tool_version",
    "kb_version",
    "gateway_route",
    "evaluator_version",
    "config_version",
)
ANNOTATION_PREFIX = "annotation."
# Beside a unit's cost and tokens: that they are of all its spans. Numbers kept
# without it (read from its roots alone, or while its spans could not be read)
# are read again (``usage_refresh``).
USAGE_OF = "usage_of"
ALL_SPANS = "spans"
# How long before a unit's first root a span of it is looked for: a span below a
# root can carry another machine's clock.
USAGE_SLACK = timedelta(days=1)
# Attributes that carry the conversation, never a value to split by.
_CONTENT_PREFIXES = (
    "input.",
    "output.",
    "llm.input_messages",
    "llm.output_messages",
    "llm.prompts",
    "gen_ai.prompt",
    "gen_ai.completion",
    "gen_ai.input",
    "gen_ai.output",
    "raw.",
)


def _batches(ids):
    ids = [str(i) for i in dict.fromkeys(ids or []) if i]
    for start in range(0, len(ids), BATCH):
        yield ids[start : start + BATCH]


def _deadline():
    from tracer.services.clickhouse.read_budget import ReadDeadline

    return ReadDeadline.start(DEADLINE_MS)


def _expired(deadline) -> bool:
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    try:
        deadline.remaining_ms()
    except ReadDeadlineExceeded:
        return True
    return False


def _canonical(value) -> str:
    from tracer.services.topics.store import canonical_unit_id

    return canonical_unit_id(value)


def _as_utc(value: datetime) -> datetime:
    """ClickHouse hands span times back naive (UTC); windows are aware."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _in_window(span, window) -> bool:
    if not window:
        return True
    start = getattr(span, "start_time", None)
    if start is None:
        return True
    end = window[1]
    if isinstance(start, datetime) and isinstance(end, datetime):
        return _as_utc(start) < _as_utc(end)
    return bool(start < end)


def _roots(
    project_id: str, unit: str, ids: list[str], window, lost: set[str] | None = None
) -> dict[str, list]:
    """{unit id: root spans, oldest first} for one batch of ids, without those
    of a trace or session deleted in Postgres, which ClickHouse can hold for
    a while longer; the units they were of are added to ``lost``. Raises
    ``AnalysisSourceExpired`` when it can't tell."""
    from tracer.services.analysis_retention import retained_spans
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        if unit == TRACES:
            spans = reader.roots_by_trace_ids(ids, project_id=str(project_id))
        else:
            spans = reader.roots_by_session_ids(ids, project_id=str(project_id))
    wanted = [
        span
        for span in spans or []
        if str(getattr(span, "project_id", project_id)) == str(project_id)
        and _in_window(span, window)
    ]
    kept = retained_spans(project_id, wanted)
    grouped: dict[str, list] = defaultdict(list)
    for span in kept:
        key = span.trace_id if unit == TRACES else span.trace_session_id
        if key:
            grouped[_canonical(key)].append(span)
    for spans_of in grouped.values():
        spans_of.sort(key=lambda s: s.start_time)
    if lost is not None and len(kept) < len(wanted):
        there = {id(span) for span in kept}
        lost.update(
            _canonical(span.trace_id if unit == TRACES else span.trace_session_id)
            for span in wanted
            if id(span) not in there
        )
    return grouped


def roots_for_units(
    project_id: str, unit: str, unit_ids, window, *, deadline=None, lost=None
) -> dict[str, list]:
    """Every batch's roots, until the deadline; ``lost`` as ``_roots`` fills
    it."""
    deadline = deadline or _deadline()
    found: dict[str, list] = {}
    for batch in _batches(unit_ids):
        if _expired(deadline):
            logger.warning("topics_unit_data_deadline", project_id=str(project_id))
            break
        found.update(_roots(project_id, unit, batch, window, lost))
    return found


def _is_error(span) -> bool:
    return str(getattr(span, "status", "") or "").upper() == "ERROR"


def _json(text) -> dict:
    if isinstance(text, dict):
        return text
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _content_key(key: str) -> bool:
    return any(key.startswith(prefix) for prefix in _CONTENT_PREFIXES)


def _cleaned(attrs, keep) -> dict:
    """The entries of one span attribute map that ``scalar_attrs`` can keep,
    read without skill file-read evidence (``stored_file_attributes``).

    The conversation (``_content_key``), keys whose values are never read back
    (``reserved_value_key``: skill file-read evidence, its counts, and the
    ``fi`` and ``fi.skill`` containers) and values ``keep`` refuses are left
    out before the map is cleaned, so their text is never decoded or walked.
    Each top-level value is cleaned on its own, so what is left out changes
    nothing for the rest.

    A span attribute named ``eval_attributes`` is a value like any other: it
    is cleaned on its own as the value of its key (``stored_attribute_value``)
    and kept unless that reads empty."""
    if not isinstance(attrs, dict):
        return {}
    wanted = {
        key: value
        for key, value in attrs.items()
        if not _content_key(key) and not reserved_value_key(key) and keep(value)
    }
    # stored_file_attributes would read a top-level eval_attributes as an
    # attribute map of its own, so it is cleaned apart from the map.
    has_legacy = "eval_attributes" in wanted
    legacy = wanted.pop("eval_attributes", None)
    cleaned: dict = stored_file_attributes(wanted)
    if has_legacy:
        value = stored_attribute_value(legacy, key="eval_attributes")
        if value != "":
            cleaned = {**cleaned, "eval_attributes": value}
    return cleaned


_RECORDING_LOCATION_TOKENS = (
    "url",
    "uri",
    "href",
    "path",
    "key",
    "file",
    "mono",
    "stereo",
    "combined",
    "track",
)
_RECORDING_EXTS = (
    ".wav",
    ".mp3",
    ".ogg",
    ".mp4",
    ".webm",
    ".m4a",
    ".flac",
    ".opus",
)


def _names_recording_link(key: str, value: str = "") -> bool:
    """Whether a string attribute is a recording URL or storage path rather
    than a flag or duration. Drops recording keys whose name indicates a
    location (``*url*``, ``conversation.recording.mono.*``, ``*.stereo``,
    ``*.path``/``*.key``/``*.file``) OR any recording key whose string value
    looks like a URL or storage path (contains ``/`` or ``://`` or a media
    extension), while keeping non-URL flags like ``conversation.recording.enabled``."""
    if not names_recording(key):
        return False
    name = str(key).lower()
    if any(tok in name for tok in _RECORDING_LOCATION_TOKENS):
        return True
    val = str(value).strip().lower()
    if not val:
        return False
    return "://" in val or "/" in val or val.endswith(_RECORDING_EXTS)


def _without_recording_links(strings: dict, attrs) -> dict:
    """``strings`` without the call recordings that ``attrs``, the map they
    were read from, links to, under any key or inside a value's text.

    What is kept here is shown as a value to split by and as a session's
    chip, with no recording gate: whether the run keeps its recordings is not
    known, so no link to one is kept, and it is never a value to split by. A
    recording key that holds no link (a flag, a duration) is kept."""
    kept = {
        key: value
        for key, value in strings.items()
        if not _names_recording_link(key, value)
    }
    if without_recordings(kept, EVERY_URL_KEYS) == kept:
        return kept  # no URL left, so the whole map need not be read for them
    urls = recording_urls_in(attrs)
    served = without_recordings(kept, urls)
    return {
        key: text
        for key, value in served.items()
        if (text := text_without_recordings(value, urls))
    }


def scalar_attrs(span) -> dict:
    """A span's string, number and bool attributes that are values (not the
    conversation): strings up to VALUE_CHARS. A key whose values are never
    read back (``reserved_value_key``) is never kept, every value is read
    without skill file-read evidence (``_cleaned``), and no link to a call
    recording is kept (``_without_recording_links``)."""
    # Each map is cleaned with only the values its loop below can keep. Text
    # longer than VALUE_CHARS is still cleaned: cleaning can shorten it.
    strings = _cleaned(
        getattr(span, "attrs_string", None),
        lambda value: isinstance(value, str) and value != "",
    )
    numbers = _cleaned(
        getattr(span, "attrs_number", None),
        lambda value: isinstance(value, int | float) and not isinstance(value, bool),
    )
    bools = _cleaned(
        getattr(span, "attrs_bool", None),
        lambda value: value is not None and not isinstance(value, dict | list),
    )
    found: dict = {}
    for key, value in strings.items():
        if _content_key(key) or not isinstance(value, str):
            continue
        if value and len(value) <= VALUE_CHARS:
            found[key] = value
    found = _without_recording_links(found, getattr(span, "attrs_string", None))
    for key, value in numbers.items():
        if _content_key(key) or isinstance(value, bool):
            continue
        if isinstance(value, int | float):
            number = float(value)
            found[key] = int(number) if number.is_integer() else number
    for key, value in bools.items():
        if _content_key(key) or value is None or isinstance(value, dict | list):
            continue
        found[key] = bool(value)
    return found


def _first(mapping: dict, keys) -> str:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _user_labels(end_user_ids) -> dict[str, str]:
    ids = [str(i) for i in end_user_ids if i]
    if not ids:
        return {}
    try:
        from ee.agenthub.insights.units import _user_labels as labels_of
    except ImportError:
        return {i: i for i in ids}
    try:
        return {str(k): str(v) for k, v in (labels_of(ids) or {}).items()}
    except Exception:  # noqa: BLE001 - the id stands for a label it can't read
        return {i: i for i in ids}


def system_dims(span, *, user_label: str = "", unit: str = SESSIONS) -> dict:
    """The dims every unit has (CONTRACT §2.1.3 attrs), from its last root."""
    attrs = getattr(span, "attrs_string", None) or {}
    resource = _json(getattr(span, "resource_attrs", None))
    model = (
        getattr(span, "model", "")
        or getattr(span, "llm_response_model", "")
        or getattr(span, "llm_request_model", "")
    )
    dims = {
        "model": model or "",
        "provider": getattr(span, "provider", "") or "",
        "prompt_version": _first(attrs, PROMPT_VERSION_KEYS),
        "service_version": attrs.get(SERVICE_VERSION_KEY)
        or str(resource.get(SERVICE_VERSION_KEY) or ""),
        "environment": _first(attrs, ENVIRONMENT_KEYS)
        or _first({k: str(v) for k, v in resource.items()}, ENVIRONMENT_KEYS),
        "user_id": user_label,
    }
    kept = {key: value for key, value in dims.items() if value not in (None, "")}
    if unit == TRACES:
        # A trace fact names its session ("" when none), so a delete that
        # names only sessions still reaches it (retention).
        session = getattr(span, "trace_session_id", None)
        kept["session_id"] = _canonical(session) if session else ""
    return kept


def _annotations(project_id: str, unit: str, unit_ids: list[str]) -> dict[str, dict]:
    """{unit id: {"annotation.<label>": value}}, the latest score per label."""
    try:
        from django.db.models import Q

        from model_hub.models.score import Score
    except ImportError:
        return {}
    column = "trace_id" if unit == TRACES else "trace_session_id"
    found: dict[str, dict] = defaultdict(dict)
    try:
        rows = (
            Score.no_workspace_objects.filter(**{f"{column}__in": unit_ids})
            .filter(Q(tracer_project_id=project_id) | Q(tracer_project_id__isnull=True))
            .order_by("updated_at")
            .values_list(column, "label__name", "value")
        )
        for unit_id, label, value in rows:
            if isinstance(value, dict):
                value = value.get("value", value.get("score"))
            if not label or not isinstance(value, str | int | float | bool):
                continue
            if isinstance(value, str) and len(value) > VALUE_CHARS:
                continue
            found[_canonical(unit_id)][f"{ANNOTATION_PREFIX}{label}"] = value
    except Exception:  # noqa: BLE001 - annotations are optional dims
        logger.warning(
            "topics_unit_data_annotations_unread", project_id=str(project_id)
        )
        return {}
    return found


def capped(dims: dict, annotations: dict, attrs: dict) -> dict:
    """At most MAX_ATTRS keys: system dims first, then annotations, then the
    rest by key."""
    kept: dict = {}
    for key in SYSTEM_DIMS:
        if key in dims:
            kept[key] = dims[key]
    for key in sorted(annotations):
        if len(kept) >= MAX_ATTRS:
            break
        kept.setdefault(key, annotations[key])
    for key in sorted(attrs):
        if len(kept) >= MAX_ATTRS:
            break
        kept.setdefault(key, attrs[key])
    return dict(list(kept.items())[:MAX_ATTRS])


def _version_attrs(project_id, roots, window, deadline):
    # Only follow trace ids returned by the scoped reader. Preserve the exact
    # ClickHouse trace id spelling, including compact UUIDs.
    ids = {
        str(span.trace_id)
        for members in roots.values()
        for span in members
        if getattr(span, "trace_id", None)
        and str(getattr(span, "project_id", "")) == str(project_id)
    }
    if not ids or not window:
        return {}
    result = {}
    for batch in _batches(sorted(ids)):
        if _expired(deadline):
            return {}
        try:
            rows = versions.trace_batch(project_id, batch, window, deadline)
        except Exception:  # noqa: BLE001 - optional enrichment, keep root attributes
            logger.warning(
                "topics_change_dimensions_unavailable", project_id=str(project_id)
            )
            return {}
        if rows is None:
            return {}
        result.update(rows)
    return result


def _version_root(span):
    return versions.span_dimensions(
        {
            "strings": getattr(span, "attrs_string", None),
            "numbers": getattr(span, "attrs_number", None),
            "resources": _json(getattr(span, "resource_attrs", None)),
            "model_name": getattr(span, "llm_response_model", "")
            or getattr(span, "model", "")
            or getattr(span, "llm_request_model", ""),
            "vendor": getattr(span, "provider", ""),
            "prompt_id": getattr(span, "prompt_version_id", None),
            "project_version_id": getattr(span, "project_version_id", None),
        }
    )


def attrs_for_units(
    project_id: str, unit: str, unit_ids: list[str], window
) -> dict[str, dict]:
    """{unit id: attrs}: the last root's scalar attributes, the system dims
    and the annotations, at most MAX_ATTRS keys."""
    deadline = _deadline()
    roots = roots_for_units(project_id, unit, unit_ids, window, deadline=deadline)
    if not roots:
        return {}
    by_trace = _version_attrs(project_id, roots, window, deadline)
    last_roots = {unit_id: spans[-1] for unit_id, spans in roots.items() if spans}
    labels = _user_labels(
        {getattr(s, "end_user_id", None) for spans in roots.values() for s in spans}
    )
    annotations: dict[str, dict] = {}
    for batch in _batches(list(last_roots)):
        annotations.update(_annotations(str(project_id), unit, batch))
    found = {}
    for unit_id, span in last_roots.items():
        user = next(
            (
                labels.get(str(s.end_user_id), "")
                for s in reversed(roots[unit_id])
                if getattr(s, "end_user_id", None)
            ),
            "",
        )
        dims = system_dims(span, user_label=user, unit=unit)
        for key in versions.CHANGE_KEYS:
            dims.pop(key, None)
        dims.update(
            versions.combine(
                (_version_root(s) for s in roots[unit_id]),
                (by_trace.get(str(s.trace_id), {}) for s in roots[unit_id]),
            )
        )
        # Keep unrelated customer split fields as before. A raw alias cannot
        # reintroduce an ambiguous or invalid version into a later comparison.
        attributes = scalar_attrs(span)
        # Only the spans' link and template name tell prompt versions apart.
        for key in versions.LINKED_ID_KEYS:
            attributes.pop(key, None)
        for key in versions.ATTRIBUTE_KEYS.intersection(attributes):
            canonical = versions.canonical_dimensions({key: attributes[key]})
            if not canonical or not canonical.items() <= dims.items():
                attributes.pop(key)
        found[unit_id] = capped(dims, annotations.get(unit_id, {}), attributes)
    return found


def _iso(value: datetime | None) -> str | None:
    """An ISO time with its zone: ClickHouse gives UTC times without one, and
    the drain compares these with the clock."""
    return _as_utc(value).isoformat() if isinstance(value, datetime) else None


def usage_for_units(
    project_id: str, unit: str, unit_ids, *, since=None, deadline=None
) -> dict[str, Any]:
    """{unit id: ``SpanUsage``}: what each unit cost over all of its spans, as
    Observe's Sessions and Trace lists count it, for a model call reports its
    usage on its own span as often as on the root. ``since``: when the first of
    the units started, so that no older day is read. One statement a batch; a
    batch that can't be read leaves its units out, never at zero."""
    from tracer.services.clickhouse.v2 import get_reader

    deadline = deadline or _deadline()
    found: dict[str, Any] = {}
    for batch in _batches(unit_ids):
        if _expired(deadline):
            logger.warning("topics_unit_usage_deadline", project_id=str(project_id))
            break
        try:
            with get_reader() as reader:
                read = (
                    reader.usage_by_trace_ids
                    if unit == TRACES
                    else reader.usage_by_session_ids
                )
                usage = read(
                    batch,
                    project_id=str(project_id),
                    since=since and since - USAGE_SLACK,
                    deadline=deadline,
                )
        except Exception:  # noqa: BLE001 - its units' usage is unknown, and read later
            logger.warning(
                "topics_unit_usage_unread", project_id=str(project_id), exc_info=True
            )
            continue
        found.update((_canonical(unit_id), used) for unit_id, used in usage.items())
    return found


def _usage_by_trace(
    project_id: str, roots: dict[str, list], *, since=None, deadline=None
) -> dict[str, Any]:
    """{session id: ``SpanUsage``} added up over the traces of ``roots``: a
    session that lost a trace is read by those it has left, for ClickHouse can
    still hold the lost one's spans. One with a trace that can't be read is
    left out."""
    from tracer.services.clickhouse.v2.span_reader import SpanUsage

    left = {
        unit_id: list(dict.fromkeys(_canonical(span.trace_id) for span in spans))
        for unit_id, spans in roots.items()
    }
    trace_ids = [trace_id for ids in left.values() for trace_id in ids]
    used = usage_for_units(
        project_id, TRACES, trace_ids, since=since, deadline=deadline
    )
    found: dict[str, Any] = {}
    for unit_id, ids in left.items():
        parts = [used[trace_id] for trace_id in ids if trace_id in used]
        if len(parts) < len(ids):
            continue
        costs = [part.cost for part in parts]
        found[unit_id] = SpanUsage(
            cost=None if None in costs else sum(costs),
            tokens=sum(part.tokens for part in parts),
            failed_traces=sum(part.failed_traces for part in parts),
        )
    return found


def usage_metrics(usage) -> dict:
    """The part of a unit's numbers its usage gives, marked as read over all
    of its spans. An unknown price is None, never a zero. Its errors are its
    traces that hold a failed span: a tool that failed below a reply that did
    not is an error on the way, and Error Feed holds it."""
    return {
        "cost_usd": None if usage.cost is None else round(usage.cost, 6),
        "tokens": usage.tokens,
        "error_count": usage.failed_traces,
        USAGE_OF: ALL_SPANS,
    }


def unit_metrics(spans: list, unit: str, usage=None) -> dict:
    """A unit's numbers: its times and turns from its roots, oldest first, its
    cost, tokens and errors from its ``usage`` (``usage_for_units``). Without
    it the first two are unknown, and the errors are its roots'."""
    latencies = [s.latency_ms for s in spans if getattr(s, "latency_ms", None)]
    used = (
        {
            "cost_usd": None,
            "tokens": None,
            "error_count": sum(1 for s in spans if _is_error(s)),
        }
        if usage is None
        else usage_metrics(usage)
    )
    first = spans[0].start_time
    ends = [s.end_time or s.start_time for s in spans]
    last_seen = max(ends) if ends else first
    starts = [s.start_time for s in spans if s.start_time]
    duration = (
        (last_seen - first).total_seconds() * 1000 if first and last_seen else None
    )
    return {
        **used,
        "latency_ms": statistics.median(latencies) if latencies else None,
        "traces": len(spans),
        "turns": 1 if unit == TRACES else len(spans),
        "duration_ms": max(0.0, duration) if duration is not None else None,
        "started_at": _iso(first),
        "last_started_at": _iso(max(starts, default=None)),
        "last_seen_at": _iso(last_seen),
    }


def metrics_for_units(
    project_id: str, unit: str, unit_ids: list[str], window
) -> dict[str, dict]:
    """{unit id: {cost_usd, latency_ms, tokens, error_count, traces, turns,
    duration_ms, started_at, last_started_at, last_seen_at}}; the times (its
    first exchange began, its last one began, it was last active) are ISO
    strings the drain reads for readiness, re-reads and where to look again."""
    deadline = _deadline()
    lost: set[str] = set()
    roots = roots_for_units(
        project_id, unit, unit_ids, window, deadline=deadline, lost=lost
    )
    since = min((s[0].start_time for s in roots.values() if s), default=None)
    whole = [unit_id for unit_id in roots if unit_id not in lost]
    usage = usage_for_units(project_id, unit, whole, since=since, deadline=deadline)
    if some := {unit_id: roots[unit_id] for unit_id in roots if unit_id in lost}:
        usage.update(_usage_by_trace(project_id, some, since=since, deadline=deadline))
    return {
        unit_id: unit_metrics(spans, unit, usage.get(unit_id))
        for unit_id, spans in roots.items()
        if spans
    }


def project_eval_config_ids(project_id: str) -> list[str]:
    """The project's eval configs: the only ones a unit's evals are read
    from (the eval table has no project column)."""
    from tracer.models.custom_eval_config import CustomEvalConfig

    return [
        str(pk)
        for pk in CustomEvalConfig.no_workspace_objects.filter(
            project_id=project_id
        ).values_list("id", flat=True)
    ]


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _eval_rows(
    trace_ids: list[str], config_ids: list[str], window, deadline
) -> list[dict]:
    """The latest completed result per trace and eval config (columns as in
    the eval logger table: trace_id, custom_eval_config_id, output_bool,
    output_float, output_str, created_at).

    Each result is read by its newest stored version, without ``FINAL``: the
    ids and the window prune first, then ``LIMIT 1 BY id``, and only that
    version is asked whether it is live and completed. A result scored again
    gives its new value, and a deleted one gives none. Trace ids that are not
    UUIDs are left out: the table can't hold them."""
    from tracer.services.clickhouse.eval_logger_table import (
        eval_completed_predicate,
        eval_logger_source,
        eval_logger_version_column,
    )
    from tracer.services.clickhouse.query_builders.base import _unix_microseconds
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    traces = tuple(trace_id for trace_id in trace_ids if _is_uuid(trace_id))
    if not traces:
        return []
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    version = eval_logger_version_column(table)
    params: dict = {"tu_ids": traces, "tu_configs": tuple(config_ids)}
    # Compared as UUIDs, so the table's sort key finds the rows.
    bounds = [
        "trace_id IN %(tu_ids)s",
        "custom_eval_config_id IN %(tu_configs)s",
    ]
    if window:
        # As instants: one eval table keeps this column in UTC, the other in
        # the server's own zone.
        params["tu_start_us"] = _unix_microseconds(window[0])
        params["tu_end_us"] = _unix_microseconds(window[1])
        bounds += [
            "created_at >= fromUnixTimestamp64Micro(%(tu_start_us)s, 'UTC')",
            "created_at < fromUnixTimestamp64Micro(%(tu_end_us)s, 'UTC')",
        ]
    where = " AND ".join(bounds)
    sql = f"""
        SELECT toString(trace_id) AS trace_id,
            toString(custom_eval_config_id) AS config_id,
            argMax(output_bool, created_at) AS passed,
            argMax(output_float, created_at) AS score,
            argMax(output_str, created_at) AS label
        FROM (
            SELECT id, trace_id, custom_eval_config_id, created_at,
                output_bool, output_float, output_str, ({live}) AS row_live,
                ({eval_completed_predicate(table)}) AS row_completed
            FROM {table}
            PREWHERE {where}
            ORDER BY {version} DESC
            LIMIT 1 BY id
        )
        WHERE row_live AND row_completed
        GROUP BY trace_id, custom_eval_config_id
    """  # noqa: S608 - fragments built in code; values are bound
    result = V2AnalyticsQueryService().execute_ch_query(
        sql, params, server_execution_cap_ms=deadline.remaining_ms(), settings={}
    )
    rows: Any = getattr(result, "data", result)
    return list(rows or [])


def _eval_value(row: dict) -> dict:
    passed = row.get("passed")
    score = row.get("score")
    label = row.get("label")
    return {
        "passed": None if passed is None else bool(passed),
        "score": float(score) if isinstance(score, int | float) else None,
        "label": str(label) if label not in (None, "") else None,
    }


def rollup(values: list[dict]) -> dict:
    """One session's eval from its traces': passed when every trace passed
    (only when all are yes/no), the mean score, the most common label."""
    passes = [v.get("passed") for v in values]
    scores = [v["score"] for v in values if isinstance(v.get("score"), int | float)]
    labels = [v["label"] for v in values if v.get("label")]
    return {
        "passed": all(passes)
        if passes and all(isinstance(p, bool) for p in passes)
        else None,
        "score": sum(scores) / len(scores) if scores else None,
        "label": Counter(labels).most_common(1)[0][0] if labels else None,
    }


def evals_for_units(
    project_id: str, unit: str, unit_ids: list[str], window
) -> dict[str, dict]:
    """{unit id: {custom_eval_config_id: {passed, score, label}}}: the latest
    result per trace and eval; a session's traces rolled up (``rollup``).
    A trace deleted in Postgres is left out here too, whichever the unit, and
    this raises when it can't tell."""
    from tracer.services.analysis_retention import deleted_source_ids

    deadline = _deadline()
    config_ids = project_eval_config_ids(str(project_id))
    if not config_ids:
        return {}
    if unit == TRACES:
        ids = [_canonical(i) for i in unit_ids or [] if i]
        gone, _ = deleted_source_ids(project_id, ids)
        owner = {i: i for i in ids if i not in gone}
    else:
        owner = {}
        for session_id, spans in roots_for_units(
            project_id, unit, unit_ids, window
        ).items():
            for span in spans:
                owner[_canonical(span.trace_id)] = session_id
    if not owner:
        return {}
    by_unit: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for batch in _batches(list(owner)):
        if _expired(deadline):
            break
        try:
            rows = _eval_rows(batch, config_ids, window, deadline)
        except Exception:  # noqa: BLE001 - a fact is still written without evals
            logger.exception(
                "topics_unit_data_evals_unread", project_id=str(project_id)
            )
            break
        for row in rows:
            unit_id = owner.get(_canonical(row.get("trace_id")))
            config_id = row.get("config_id")
            if unit_id and config_id:
                by_unit[unit_id][str(config_id)].append(_eval_value(row))
    return {
        unit_id: {
            config_id: (
                values[0] if unit == TRACES and len(values) == 1 else rollup(values)
            )
            for config_id, values in configs.items()
        }
        for unit_id, configs in by_unit.items()
    }
