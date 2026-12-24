"""Create-time check that each evaluator's mapping reads a value on the spans
a new task targets.

The project attribute list is a union over every span, so a mapping path that
only appears on one span type passes evaluator creation and then reads empty
on the type a task is scoped to. That task errors or skips every row it runs.
Before a historical span task over a few spans is saved, those spans are read
from ClickHouse (where the run reads them) and each evaluator's mapping is
resolved on them with the run's own resolver. An evaluator whose mapping reads
nothing on any of them refuses the create.

The check is advisory in every other case: it gives no opinion when the
sample cannot be scoped like the task (filters it cannot apply, a sampling
policy, trace or session rows, a continuous task), when the task may target
more spans than the sample holds, when there is nothing to sample, or when
the sample cannot be read.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import structlog
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from tracer.models.eval_task import RowType, RunType

logger = structlog.get_logger(__name__)

SAMPLE_SIZE = 5

# Top-level filter keys the sample applies exactly as the run does.
_SAMPLED_FILTER_KEYS = frozenset(
    {"project_id", "observation_type", "date_range", "created_at"}
)
# Filter lists the sample cannot apply; they only pass when empty.
_LIST_FILTER_KEYS = frozenset({"filters", "span_attributes_filters"})


def _single_observation_type(filters: Any) -> str | None:
    """Return the pinned span type when ``filters`` targets exactly one type.

    A 5-span sample is only representative when every sampled span is of the
    same type. When the task has no ``observation_type`` filter or names more
    than one type, the 5 newest spans can all belong to a type that lacks the
    mapped path while older spans in the run's set carry it.
    """
    if not isinstance(filters, dict):
        return None
    otypes = filters.get("observation_type")
    if isinstance(otypes, str):
        return otypes.strip() or None
    if isinstance(otypes, list | tuple | set):
        if len(otypes) != 1:
            return None
        only = next(iter(otypes))
        if isinstance(only, str):
            return only.strip() or None
    return None


def _parse_ch_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or datetime into a UTC-aware datetime for CH."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if timezone.is_aware(value) else timezone.make_aware(value, UTC)
    if isinstance(value, str):
        parsed = parse_datetime(value)
        if parsed is None:
            raise ValueError(f"Invalid datetime filter: {value!r}")
        return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed, UTC)
    raise TypeError(f"Unsupported datetime filter type: {type(value).__name__}")


def _sample_matches_task(filters: Any) -> bool:
    if not isinstance(filters, dict):
        return False
    if not _single_observation_type(filters):
        return False
    for key, value in filters.items():
        if key in _LIST_FILTER_KEYS:
            if value:
                return False
        elif key not in _SAMPLED_FILTER_KEYS:
            return False
    return True


def _sample_spans(project_id: str, filters: dict | None) -> list:
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.eval_loader import (
        SpanContentUnavailable,
        _construct_from_chspan,
    )
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    ch_filters = CHSpanReader.parsing_evaltask_filters_for_ch(filters or {})
    # A historical run applies the task's dates to the time a span started.
    start_time_gte = _parse_ch_datetime(ch_filters.get("created_at_gte"))
    raw_range = ch_filters.get("created_at_range")
    start_time_range = (
        (_parse_ch_datetime(raw_range[0]), _parse_ch_datetime(raw_range[1]))
        if raw_range is not None
        else None
    )
    with get_reader() as reader:
        ids = reader.recent_ids_with_filters(
            project_id=project_id,
            limit=SAMPLE_SIZE,
            observation_type=ch_filters.get("observation_type"),
            start_time_gte=start_time_gte,
            start_time_range=start_time_range,
        )
        if len(ids) >= SAMPLE_SIZE:
            # Older target spans may exist, and the newest prove nothing about them.
            return []
        rows = reader.list_by_ids(ids, project_id=project_id) if ids else []
    spans = []
    for row in rows:
        try:
            spans.append(_construct_from_chspan(row))
        except SpanContentUnavailable:
            continue
    return spans


def _scope_label(filters: dict | None) -> str:
    otypes = (filters or {}).get("observation_type")
    if isinstance(otypes, str):
        otypes = [otypes]
    if not otypes:
        return "spans"
    return "`" + "`, `".join(str(t) for t in otypes) + "` spans"


def unresolved_mapping_refusal(
    *,
    project,
    evals: Iterable,
    filters: dict | None,
    run_type: str | None,
    row_type: str | None,
    sampling_policy: Any = None,
) -> str | None:
    """The message a create is refused with, or ``None`` to let it through."""
    from tracer.utils.eval import _mapping_template_for, mapping_resolution_coverage

    if run_type != RunType.HISTORICAL:
        return None
    if (row_type or RowType.SPANS) != RowType.SPANS:
        return None
    if sampling_policy or project is None:
        return None
    configs = [config for config in evals or [] if config.mapping]
    if not configs or not _sample_matches_task(filters):
        return None

    try:
        sample = _sample_spans(str(project.id), filters)
        if not sample:
            return None
        blocked = []
        for config in configs:
            hits = mapping_resolution_coverage(
                config.mapping, sample, _mapping_template_for(config)
            )
            if hits == 0:
                pairs = ", ".join(
                    f"`{key}` -> `{value}`" for key, value in config.mapping.items()
                )
                blocked.append(
                    f"- `{config.name}`: {pairs} resolves on 0 of {len(sample)} "
                    f"sampled {_scope_label(filters)}"
                )
    except Exception as exc:  # noqa: BLE001 - advisory read, never refuse on it
        logger.warning(
            "eval_task_mapping_sample_unavailable",
            project_id=str(project.id),
            error_type=type(exc).__name__,
        )
        return None

    if not blocked:
        return None
    return (
        "These evaluators map to attributes that carry no value on the spans "
        "this task targets, so every row would fail:\n"
        + "\n".join(blocked)
        + "\n\nOpen one of the target spans and map each input to an attribute "
        "that holds a value on it, or scope the task to the span type that "
        "carries these attributes."
    )
