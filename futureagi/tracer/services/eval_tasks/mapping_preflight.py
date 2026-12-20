"""Create-time check that each evaluator's mapping reads a value on the spans
a new task targets.

The project attribute list is a union over every span, so a mapping path that
only appears on one span type passes evaluator creation and then reads empty
on the type a task is scoped to. That task errors or skips every row it runs.
Before a historical span task is saved, a few of the spans it would read are
sampled from ClickHouse (where the run reads them) and each evaluator's
mapping is resolved on them with the run's own resolver. An evaluator whose
mapping reads nothing on any sampled span refuses the create.

The check is advisory in every other case: it gives no opinion when the
sample cannot be scoped like the task (filters it cannot apply, a sampling
policy, trace or session rows, a continuous task), when there is nothing to
sample, or when the sample cannot be read.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import structlog

from tracer.models.eval_task import RowType, RunType

logger = structlog.get_logger(__name__)

SAMPLE_SIZE = 5

# Top-level filter keys the sample applies exactly as the run does.
_SAMPLED_FILTER_KEYS = frozenset(
    {"project_id", "observation_type", "date_range", "created_at"}
)
# Filter lists the sample cannot apply; they only pass when empty.
_LIST_FILTER_KEYS = frozenset({"filters", "span_attributes_filters"})


def _sample_matches_task(filters: Any) -> bool:
    if filters is None:
        return True
    if not isinstance(filters, dict):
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
    with get_reader() as reader:
        ids = reader.recent_ids_with_filters(
            project_id=project_id,
            limit=SAMPLE_SIZE,
            observation_type=ch_filters.get("observation_type"),
            created_at_gte=ch_filters.get("created_at_gte"),
            created_at_range=ch_filters.get("created_at_range"),
        )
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
