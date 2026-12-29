"""The topic filter on the Sessions and Trace lists (CONTRACT §2.2.11, E58),
and on a voice project's call list, which its Trace tab shows.

A list request may carry ``topic=<lens>:<topic_uuid>``. The topic does not
travel inside ``filters``: the list views validate filter columns strictly.
The list action calls ``apply_topic_filter`` first in its body, after
validation; it turns the topic into the id-list filter the lists already
accept (``session_id`` or ``trace_id`` ``in`` the newest MAX_IDS units of the
topic in the list's window). The ClickHouse client sends a list that long
as external data (``clickhouse.external_id_sets``), never as SQL text, so a
topic of any size stays under ``max_query_size``. The action passes its 200
response through ``attach_topic_meta``, which adds ``metadata.topic_filter``
so the page can say what it shows. These are calls, not a decorator: the
list deadline wrappers expect ``@action`` to sit directly on the handler.

An unknown topic, a topic of another project, or Topics off for the caller
leaves the list as it is, with no ``topic_filter`` in the response.

The parameter may carry a slice of the topic after it, as Explore's views
open one: ``;outcome=unresolved`` (how the unit ended), ``;signal=reasked``
(a behaviour users showed), ``;attr.prompt_version=v2.4`` (a group of one
attribute) or ``;errors=yes`` (units that logged an error, as Close the
loop's "N with errors" counts them). The list then holds the topic's units
in that slice, and the meta names it (``topic_filter.slice``) for the
page's chips.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from django.core.cache import cache
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from tracer.services.clickhouse.query_builders.session_filters import TOPIC_FILTER_COL
from tracer.services.postgres_read_policy import application_postgres_reads
from tracer.utils.skill_files_read import reserved_value_key

if TYPE_CHECKING:
    from tracer.models.topics import Topic

logger = structlog.get_logger(__name__)

TOPIC_PARAM = "topic"
# The most unit ids one filter carries (CONTRACT C1: "Newest 10,000 shown").
MAX_IDS = 10000
# The Trace lists' cap. Their bounded read classifies candidate traces
# against the id set slice by slice, and its cost grows with the set: on the
# demo data (about 180k sessions a week) a topic of up to 1,700 sessions
# listed its first page at once, 2,300 on the second page, 3,800 on the
# third, and 5,200 or more never within the read's deadline (every page
# "degraded", then a 503). The list reads newest first, so the newest 1,500
# units fill its first pages all the same; the meta says what it holds.
TRACE_LIST_MAX_IDS = 1500
# The most units a chart over the Sessions or Trace list reads for a topic, as
# many as a split of one reads. Its statement checks each unit against them in
# one read, so it does not take the Trace list's cap.
CHART_MAX_IDS = 200_000
# How long it is remembered whether a topic, or a slice of one, fits a chart,
# and how long the count of a slice may take (``refuse_too_large``).
FITS_PREFIX = "topics-chart-fits:v1"
FITS_KEPT_S = 300
FITS_WITHIN_MS = 2000
STATEMENT_CANCELLED = "57014"
# An empty topic matches nothing rather than everything.
NIL_ID = "00000000-0000-0000-0000-000000000000"
LENS_CHARS = 64
DEFAULT_DAYS = 30
SESSIONS = "sessions"
TRACES = "traces"
SUB_TOPIC_SEPARATOR = " › "
_DATE_COLUMNS = ("created_at", "start_time")
# A slice of the topic after it: how its units ended, a behaviour users
# showed, or a group of one attribute (``attr.prompt_version=v2.4``).
SLICE_SEPARATOR = ";"
ATTR_PREFIX = "attr."
ATTR_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
SLICE_VALUE_CHARS = 64
OUTCOME_BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
SIGNALS = ("reasked", "corrected", "left_mid", "asked_human")
# ``;errors=yes``: the topic's units that logged an error.
ERRORS_KEY = "errors"
ERRORS_VALUE = "yes"


def parse_topic_slice(param) -> dict:
    """The slice after the topic in ``<lens>:<topic_uuid>;outcome=…;signal=…;
    errors=yes;attr.<key>=…``: {"outcome": bucket, "signal": behaviour,
    "errors": True, "attrs": {key: value}}, each only when given and well
    formed; {} for none."""
    _, *parts = str(param or "").split(SLICE_SEPARATOR)
    found: dict = {}
    for part in parts:
        key, sep, value = part.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not value or len(value) > SLICE_VALUE_CHARS:
            continue
        if key == "outcome" and value in OUTCOME_BUCKETS:
            found["outcome"] = value
        elif key == "signal" and value in SIGNALS:
            found["signal"] = value
        elif key == ERRORS_KEY and value == ERRORS_VALUE:
            found["errors"] = True
        elif key.startswith(ATTR_PREFIX):
            name = key[len(ATTR_PREFIX) :]
            # A key whose values are never read back (skill file-read
            # evidence and its containers) is never matched on.
            readable = not reserved_value_key(name)
            if ATTR_KEY.match(name) and "__" not in name and readable:
                found.setdefault("attrs", {})[name] = value
    return found


def parse_topic_param(param) -> tuple[str, str] | None:
    """``(lens, topic uuid)`` from ``<lens>:<topic_uuid>`` (split at the last
    colon, so a lens id may hold one), with any slice after it left out;
    None for anything else."""
    text = str(param or "").split(SLICE_SEPARATOR)[0].strip()
    lens, sep, topic = text.rpartition(":")
    if not sep or not lens or len(lens) > LENS_CHARS:
        return None
    try:
        topic_id = str(uuid.UUID(topic))
    except ValueError:
        return None
    if len(topic) != 36:
        return None
    return lens, topic_id


def _parse_time(value, *, end: bool = False) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        parsed = (
            None if len(text) == 10 else parse_datetime(text.replace("Z", "+00:00"))
        )
        if parsed is None:
            day = parse_date(text[:10])
            if day is None:
                return None
            parsed = datetime.combine(day, datetime.min.time())
            if end:
                parsed += timedelta(days=1)
        moment = parsed
    if timezone.is_naive(moment):
        moment = moment.replace(tzinfo=UTC)
    return moment


def window_from_filters(
    filters, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """The list's date window from its ``created_at``/``start_time`` filter
    (between, after, before); the last 30 days without one, as the list
    reads by default."""
    now = now or timezone.now()
    lo, hi = now - timedelta(days=DEFAULT_DAYS), now
    for item in filters or []:
        if not isinstance(item, dict):
            continue
        column = item.get("column_id") or item.get("columnId")
        if column not in _DATE_COLUMNS:
            continue
        config = item.get("filter_config") or item.get("filterConfig") or {}
        op = config.get("filter_op") or config.get("filterOp")
        value = config.get("filter_value", config.get("filterValue"))
        if op == "between" and isinstance(value, list | tuple) and len(value) == 2:
            start, stop = _parse_time(value[0]), _parse_time(value[1], end=True)
            if start and stop:
                return start, stop
        elif op in ("greater_than", "greater_than_or_equal", "gt", "gte", "after"):
            start = _parse_time(value[0] if isinstance(value, list) else value)
            if start:
                return start, now
        elif op in ("less_than", "less_than_or_equal", "lt", "lte", "before"):
            stop = _parse_time(value[0] if isinstance(value, list) else value, end=True)
            if stop:
                return stop - timedelta(days=DEFAULT_DAYS), stop
    return lo, hi


def _unit_label(project_id: str, unit: str) -> dict:
    if unit == SESSIONS:
        return {"one": "session", "many": "sessions"}
    try:
        from tracer.models.project import Project
        from tracer.services.topics.setup_preview import unit_label

        project = Project._base_manager.filter(pk=project_id).first()
        if project is not None:
            return unit_label(project, unit)
    except Exception:  # noqa: BLE001 - the neutral words stand in
        logger.warning("topics_filter_unit_label_unread", project_id=str(project_id))
    return {"one": "run", "many": "runs"}


def _name(topic: Topic) -> str:
    """A topic's name; a subtopic's as "<parent> › <subtopic>"."""
    from tracer.models.topics import Topic

    if not topic.parent_id:
        return topic.name
    parent = Topic._base_manager.filter(pk=topic.parent_id).values_list(
        "name", flat=True
    )
    parent_name = parent.first()
    return (
        f"{parent_name}{SUB_TOPIC_SEPARATOR}{topic.name}" if parent_name else topic.name
    )


def _topic_named(project_id: str, topic_param: str | None) -> Topic | None:
    """The project's topic a parameter names, or None."""
    from tracer.models.topics import Topic

    parsed = parse_topic_param(topic_param)
    if parsed is None:
        return None
    lens, topic_id = parsed
    found: Topic | None = Topic.no_workspace_objects.filter(
        project_id=project_id, id=topic_id, lens=lens
    ).first()
    return found


def _in_topic(project_id: str, topic: Topic, narrowing: dict, window):
    """The (resolved) topic's assignments in the window; those of a slice,
    the units that ended that way, showed that behaviour or carried that
    attribute value."""
    from tracer.services.topics import store

    found = store.assignments(
        project_id,
        topic.lens,
        window=window,
        topic_ids=[str(topic.pk)],
        include_other=False,
    )
    return _narrowed(found, narrowing) if narrowing else found


def _newest_ids(in_topic, limit: int) -> tuple[list[str], bool]:
    """Their units, newest first, at most ``limit``; and whether more were
    left out."""
    rows = list(
        in_topic.order_by("-started_at", "unit_id").values_list("unit_id", flat=True)[
            : limit + 1
        ]
    )
    return rows[:limit], len(rows) > limit


def _ids_filter(unit: str, ids: list[str]) -> dict:
    """The lists' own id filter; one that matches nothing for no unit."""
    return {
        "column_id": "session_id" if unit == SESSIONS else "trace_id",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": list(ids) or [NIL_ID],
        },
    }


# ── The chart over a list ───────────────────────────────────────────────────
class TopicTooLarge(Exception):
    """A topic with more units in the window than a chart reads. Its words are
    the page's: asked again, the chart would only be refused again."""

    code = "topic_too_large"

    def __init__(self, units: str = SESSIONS):
        self.message = (
            f"This topic has more than {CHART_MAX_IDS:,} {units} in this time"
            " range, more than a chart can show. Choose a shorter one."
        )
        super().__init__(self.message)


def _of_topic(project_id: str, topic: Topic, param: str, window):
    """The assignments of the topic a chart's parameter names, slice and all."""
    from tracer.services.topics import store

    narrowing = parse_topic_slice(param)
    return _in_topic(project_id, store.resolve_topic(topic), narrowing, window)


def chart_topic_filters(request, project_id: str, param: str | None) -> list[dict]:
    """The chart's filter for the topic its list is narrowed to; none where
    the list shows every row (Topics off for the caller, an unknown topic).

    A chart's filters are part of its snapshot's key and cross to the worker
    that computes it, both of which bound them (64 values), so the filter
    holds the topic and not its units: ``with_topic_units`` reads those where
    the chart is computed, and ``refuse_too_large`` says before that whether
    there are too many."""
    text = str(param or "").strip()
    if not text:
        return []
    from tracer.services.topics.gate import topics_enabled
    from tracer.views.topics._common import scoped_project

    if not topics_enabled(request):
        return []
    project = scoped_project(request, project_id)
    topic = None if project is None else _topic_named(str(project.pk), text)
    if project is None or topic is None:
        return []
    return [
        {
            "column_id": TOPIC_FILTER_COL,
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": text,
            },
        }
    ]


def holds_topic(filters) -> bool:
    return any(
        isinstance(item, dict) and item.get("column_id") == TOPIC_FILTER_COL
        for item in filters or []
    )


def refuse_too_large(project_id: str, filters) -> None:
    """Raises TopicTooLarge where the chart's ``filters`` name a topic with
    more units in their window than a chart reads. Asked where a chart would
    have to be made (``read_or_schedule_exact_snapshot``), so that no job is
    started that could only fail: one that is kept, or on its way, is
    answered without a look at the topic's units."""
    from tracer.services.topics import store

    for item in filters or []:
        if not isinstance(item, dict) or item.get("column_id") != TOPIC_FILTER_COL:
            continue
        param = item["filter_config"]["filter_value"]
        topic = _topic_named(project_id, param)
        if topic is not None and _too_large(project_id, topic, param, filters):
            unit = getattr(store.config_for(project_id), "unit", None) or SESSIONS
            raise TopicTooLarge(_unit_label(project_id, unit)["many"])


def _fits_key(project_id: str, param: str, filters, stamp: str = "") -> str:
    """Where it is kept whether the topic a chart's parameter names fits one:
    as counted, under the lens's data ``stamp``; without one, that the read of
    its units found too many (``with_topic_units``). The window is the one
    asked for: one without an end moves with the hour here, not with every
    ask."""
    hour = timezone.now().replace(minute=0, second=0, microsecond=0)
    start, end = window_from_filters(filters, now=hour)
    raw = json.dumps([param, start.isoformat(), end.isoformat(), stamp])
    digest = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    return f"{FITS_PREFIX}:{project_id}:{digest}"


def _too_large(project_id: str, topic: Topic, param: str, filters) -> bool:
    """Whether the topic, or the slice of it, has more units in the window
    than a chart reads: counted once in FITS_KEPT_S while the lens's topics
    stay the same. The newest read is left out of what the answer is kept
    under: where sessions arrive all the time it moves between any two asks.
    One too many since is found when the units are read."""
    from tracer.services.topics import analytics

    stamp = analytics.data_stamp(
        None,
        analytics._taxonomy_version(project_id, topic.lens),
        analytics.topics_stamp(project_id, topic.lens),
    )
    counted = _fits_key(project_id, param, filters, stamp)
    try:
        kept = cache.get_many([_fits_key(project_id, param, filters), counted])
    except Exception:  # noqa: BLE001 - a cache outage only costs the count
        logger.warning("topics_chart_fits_unreadable", exc_info=True)
        kept = {}
    if kept:
        return any(kept.values())
    large = _past_a_chart(project_id, topic, param, window_from_filters(filters))
    _keep_fits(counted, large)
    return large


def _keep_fits(key: str, large: bool) -> None:
    try:
        cache.set(key, large, FITS_KEPT_S)
    except Exception:  # noqa: BLE001 - a cache outage only costs the count
        logger.warning("topics_chart_fits_unwritable", exc_info=True)


def _past_a_chart(project_id: str, topic: Topic, param: str, window) -> bool:
    """The count itself. The topic without its slice comes first: that reads
    no fact, and a slice holds no more than its topic. A slice's own count may
    read the facts of the whole topic, so it has FITS_WITHIN_MS: past that the
    chart is made, and the read of its units says it if they are too many."""
    from tracer.services.topics import store

    def past(assignments) -> bool:
        found: bool = assignments.order_by()[CHART_MAX_IDS : CHART_MAX_IDS + 1].exists()
        return found

    whole = _in_topic(project_id, store.resolve_topic(topic), {}, window)
    if not past(whole):
        return False
    narrowing = parse_topic_slice(param)
    if not narrowing:
        return True
    try:
        with application_postgres_reads(
            connection=connection,
            atomic=transaction.atomic,
            statement_timeout_ms=lambda: FITS_WITHIN_MS,
            read_only=True,
        ):
            return past(_narrowed(whole, narrowing))
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) != STATEMENT_CANCELLED:
            raise
        logger.info("topics_chart_slice_not_counted", project_id=project_id)
        return False


def with_topic_units(project_id: str, filters: list[dict]) -> list[dict]:
    """``filters`` with a topic's (``chart_topic_filters``) as the ids of all
    its units in their window: the list may stop at its newest, a chart that
    did would draw the days before them as empty. Raises TopicTooLarge past
    CHART_MAX_IDS. A topic that is gone since matches nothing, so a snapshot
    kept under a topic never holds the whole project."""
    from tracer.services.topics import store

    if not holds_topic(filters):
        return filters
    window = window_from_filters(filters)
    unit = getattr(store.config_for(project_id), "unit", None) or SESSIONS
    found = []
    for item in filters:
        if item.get("column_id") != TOPIC_FILTER_COL:
            found.append(item)
            continue
        param = item["filter_config"]["filter_value"]
        topic = _topic_named(project_id, param)
        ids: list[str] = []
        if topic is not None:
            in_topic = _of_topic(project_id, topic, param, window)
            ids, more = _newest_ids(in_topic, CHART_MAX_IDS)
            if more:
                # Said to the next ask of the chart (``refuse_too_large``).
                _keep_fits(_fits_key(project_id, param, filters), True)
                raise TopicTooLarge
        found.append(_ids_filter(unit, ids))
    return found


def topic_filter_entries(
    project_id: str,
    topic_param: str | None,
    unit: str,
    window,
    limit: int | None = None,
) -> tuple[list[dict], dict]:
    """``([], {})`` for an empty or unknown topic. Otherwise one id-list
    filter (the topic's newest ``limit`` units in the window, MAX_IDS by
    default, newest first; a topic with none matches nothing) and
    ``{"topic_filter": {topic_id, lens, name, matched, truncated, sorting,
    share, total_sorted, unit_label}}``, with ``cap`` (how many units the
    list holds) when the topic has more. A subtopic id filters to the
    subtopic."""
    from tracer.services.topics import store

    limit = limit or MAX_IDS
    topic = _topic_named(project_id, topic_param)
    if topic is None:
        return [], {}
    lens = topic.lens
    resolved = store.resolve_topic(topic)
    window = window or window_from_filters([])
    narrowing = parse_topic_slice(topic_param)
    in_topic = _in_topic(project_id, resolved, narrowing, window)
    ids, truncated = _newest_ids(in_topic, limit)
    matched = in_topic.count()
    total_sorted = store.facts(project_id, unit=unit, window=window).count()
    config = store.config_for(project_id)
    entries = [_ids_filter(unit, ids)]
    meta = {
        "topic_filter": {
            "topic_id": str(resolved.pk),
            "lens": lens,
            "name": _name(resolved),
            "matched": matched,
            "truncated": bool(truncated),
            "sorting": store.topic_sorting(resolved, getattr(config, "status", None)),
            "share": round(matched / total_sorted, 4) if total_sorted else None,
            "total_sorted": total_sorted,
            "unit_label": _unit_label(project_id, unit),
            **({"cap": limit} if truncated else {}),
            **({"slice": narrowing} if narrowing else {}),
        }
    }
    return entries, meta


def _narrowed(assignments, narrowing: dict):
    """The assignments whose facts are in the slice."""
    from django.db.models import Q
    from django.db.models.fields.json import KeyTextTransform

    from tracer.models.topics import OUTCOME_BUCKET
    from tracer.services.topics.measures import signal_q

    query = Q()
    if narrowing.get("outcome"):
        outcomes = [
            outcome
            for outcome, bucket in OUTCOME_BUCKET.items()
            if bucket == narrowing["outcome"]
        ]
        query &= Q(fact__outcome__in=outcomes)
    if narrowing.get("signal"):
        query &= signal_q("fact__", narrowing["signal"])
    if narrowing.get("errors"):
        # The topic page's own rule for "N with errors" (a logged error, never a
        # shortfall the reading saw), so the list holds as many as the line says.
        query &= Q(fact__metrics__error_count__gt=0)
    assignments = assignments.filter(query)
    for index, (key, value) in enumerate((narrowing.get("attrs") or {}).items()):
        # The value as text, as Who is hit hardest groups it (a number or a
        # yes/no too); the key is one key, whatever its name.
        name = f"slice_attr_{index}"
        assignments = assignments.annotate(
            **{name: KeyTextTransform(key, "fact__attrs")}
        ).filter(**{name: value})
    return assignments


def _page_result(response) -> dict | None:
    """The list page of a response: its ``result``, or the page itself when
    it is sent without one (the voice call list)."""
    data = getattr(response, "data", None)
    result = data.get("result") if isinstance(data, dict) else None
    if result is None and isinstance(data, dict) and "results" in data:
        result = data
    return result if isinstance(result, dict) else None


def attach_topic_meta(response, meta: dict):
    """Puts ``meta["topic_filter"]`` into ``result.metadata`` of a 200 list
    response (into ``metadata`` of a page sent without a ``result``, as the
    voice call list sends its page); any other response is left as it
    is."""
    if not meta or getattr(response, "status_code", None) != 200:
        return response
    result = _page_result(response)
    if result is None:
        return response
    metadata = result.setdefault("metadata", {})
    if isinstance(metadata, dict):
        metadata["topic_filter"] = meta.get("topic_filter")
    return response


TOPIC_NOT_APPLIED_MESSAGE = (
    "The topic filter could not be applied to this export. "
    "Clear the topic or try again."
)


def topic_not_applied(param: str | None, response) -> bool:
    """True when ``param`` names a topic and the 200 list ``response`` was not
    narrowed to it (its page has no ``metadata.topic_filter``): an export
    then refuses instead of writing every row in the window."""
    if not _clean_topic(param) or getattr(response, "status_code", None) != 200:
        return False
    result = _page_result(response)
    metadata = result.get("metadata") if result is not None else None
    return not (isinstance(metadata, dict) and metadata.get("topic_filter"))


def project_of_version(request, data) -> str | None:
    """The project of the list's project version (the trace list)."""
    from tracer.models.project_version import ProjectVersion

    version_id = (data or {}).get("project_version_id")
    if not version_id:
        return None
    row = (
        ProjectVersion.no_workspace_objects.filter(id=version_id)
        .values_list("project_id", flat=True)
        .first()
    )
    return str(row) if row else None


def project_of_query(request, data) -> str | None:
    """The list query's own ``project_id`` (the session and observe lists)."""
    return (data or {}).get("project_id")


def _topic_of(request, data) -> str | None:
    """The request's topic parameter: taken out of the validated query (so
    the list never sees it), else read from the URL."""
    value = None
    if isinstance(data, dict) and TOPIC_PARAM in data:
        value = data.pop(TOPIC_PARAM)
    else:
        getter = getattr(getattr(request, "query_params", None), "get", None)
        if callable(getter):
            value = getter(TOPIC_PARAM)
    return _clean_topic(value)


def _clean_topic(value) -> str | None:
    """The topic parameter stripped; None when it is not a non-blank text."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _apply(request, project_from, limit: int | None = None) -> dict:
    """Appends the topic's id-list filter to the validated list query;
    returns the meta for the response ({} for none)."""
    data = getattr(request, "validated_query_data", None)
    param = _topic_of(request, data)
    if not param or not isinstance(data, dict):
        return {}
    from tracer.models.topics import TopicConfig
    from tracer.services.topics.gate import topics_enabled
    from tracer.views.topics._common import scoped_project

    if not topics_enabled(request):
        return {}
    project_id = project_from(request, data)
    if not project_id:
        return {}
    project = scoped_project(request, project_id)
    if project is None:
        return {}
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    unit = getattr(config, "unit", None) or SESSIONS
    filters = list(data.get("filters") or [])
    entries, meta = topic_filter_entries(
        str(project.pk), param, unit, window_from_filters(filters), limit
    )
    if entries:
        data["filters"] = [*filters, *entries]
    return meta


def apply_topic_filter(request, project_from, limit: int | None = None) -> dict:
    """Reads the ``topic`` parameter and narrows the validated list query to
    the topic's units (its newest ``limit``, MAX_IDS by default; the Trace
    lists pass TRACE_LIST_MAX_IDS); returns the meta for
    ``attach_topic_meta`` ({} for none). Without a topic the query is left
    untouched. A failure leaves the filters as they are: a topic never
    breaks the list."""
    try:
        return _apply(request, project_from, limit)
    except Exception:  # noqa: BLE001 - a topic never breaks the list
        logger.exception("topics_list_filter_failed")
        return {}
