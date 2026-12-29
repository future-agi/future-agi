"""current_tags — the tag names one span or trace carries now.

The tag endpoints exempt these names from the tag count and name length caps,
so an entity ingested over the caps stays editable. The names follow the rule
every reader applies: a live saved row replaces the ingested tags. With no
saved row they are the union of the ingested sources, since different screens
seed their edit list from different ones.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import structlog

from tracer.services.clickhouse.v2 import get_reader
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.saved_tags_overlay import parse_ingested_tags
from tracer.services.clickhouse.v2.saved_tags_writer import ENTITY_TRACE
from tracer.services.trace_tags import _saved_trace_tags, read_collector_trace_tags

logger = structlog.get_logger(__name__)


def _names(value: Any) -> set[str]:
    """The string names of a stored or ingested tag value, stripped."""
    names: set[str] = set()
    for item in parse_ingested_tags(value):
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str):
            names.add(name.strip())
    return names


def _span_names(reader: Any, project_id: str, span_ids: Iterable[str]) -> set[str]:
    """The ingested ClickHouse tag names of the project's spans, read raw (no
    saved-tags overlay)."""
    ids = list(span_ids)
    if not ids:
        return set()
    rows = reader.list_by_ids(
        ids,
        project_id=project_id,
        columns=["tags"],
        include_heavy=False,
        dedup_via_limit_by=True,
    )
    return {name for row in rows for name in _names(row.get("tags"))}


def _traces_row_names(project_id: str, trace_id: str) -> set[str]:
    tags = read_collector_trace_tags(
        V2AnalyticsQueryService(), trace_id=trace_id, project_id=project_id
    )
    return _names(tags)


def _root_span_names(project_id: str, trace_id: str) -> set[str]:
    with get_reader() as reader:
        roots = reader.all_root_ids_by_trace_ids([trace_id], project_id=project_id)
        return _span_names(reader, project_id, [span_id for span_id, _ in roots])


def _own_span_names(project_id: str, span_id: str) -> set[str]:
    with get_reader() as reader:
        return _span_names(reader, project_id, [span_id])


def current_tag_names(
    *, entity_type: str, project_id: Any, entity_id: Any, postgres_tags: Any
) -> set[str]:
    """The names of the entity's effective tags in one project.

    The saved row's names when one exists. Otherwise the union of
    ``postgres_tags`` (the Postgres row the caller holds) and the ClickHouse
    ingested tags: the ``traces`` row and the root spans for a trace, the span
    itself for a span. A failed saved-row read gives the empty set; a failed
    ingested source adds nothing. Never raises."""
    project_id, entity_id = str(project_id), str(entity_id)
    try:
        saved = _saved_trace_tags(project_id, [entity_id], entity_type=entity_type)
    except Exception as exc:  # noqa: BLE001 - no exemption on a failed read
        logger.warning(
            "current_tag_names_read_failed",
            source="saved_row",
            error_type=type(exc).__name__,
        )
        return set()
    if entity_id in saved:
        return _names(saved[entity_id])
    sources: list[tuple[str, Callable[[], set[str]]]] = [
        ("postgres_row", lambda: _names(postgres_tags)),
    ]
    if entity_type == ENTITY_TRACE:
        sources += [
            ("traces_row", lambda: _traces_row_names(project_id, entity_id)),
            ("root_span", lambda: _root_span_names(project_id, entity_id)),
        ]
    else:
        sources.append(("span", lambda: _own_span_names(project_id, entity_id)))
    names: set[str] = set()
    for source, read in sources:
        try:
            names |= read()
        except Exception as exc:  # noqa: BLE001 - a failed source adds nothing
            logger.warning(
                "current_tag_names_read_failed",
                source=source,
                error_type=type(exc).__name__,
            )
    return names
