"""current_tags — the tag names one span or trace carries now.

The tag endpoints exempt these names from the tag count and name length caps,
so an entity ingested over the caps stays editable. The names follow the rule
every reader applies: a live saved row replaces the ingested tags. With no
saved row they are the union of the ingested sources, since different screens
seed their edit list from different ones.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog

from tracer.services.trace_tags import _saved_trace_tags
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.writers.adapter import trace_key
from tracer.services.trajectdb.writers.tags import ENTITY_TRACE, parse_ingested_tags
from tracer.services.trajectdb.writers.traces import live_trace_rows

logger = structlog.get_logger(__name__)

_READ_TIMEOUT_SECONDS = 5.0


def _names(value: Any) -> set[str]:
    """The string names of a stored or ingested tag value, stripped."""
    names: set[str] = set()
    for item in parse_ingested_tags(value):
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str):
            names.add(name.strip())
    return names


def _span_names(project_id: str, where: str, value: str) -> set[str]:
    """The ingested tag names of the project's spans that match ``where``,
    without the saved tags."""
    rows = (
        get_trajectdb_client()
        .query(
            "SELECT tags FROM spans WHERE project_id = {project_id:String}"
            f" AND notEmpty(tags) AND {where}",
            {"project_id": project_id, "value": value},
            timeout_seconds=_READ_TIMEOUT_SECONDS,
        )
        .rows
    )
    return {name for (tags,) in rows for name in _names(tags)}


def _traces_row_names(project_id: str, trace_id: str) -> set[str]:
    rows = live_trace_rows(
        [project_id],
        [trace_id],
        columns=("tags",),
        timeout_seconds=_READ_TIMEOUT_SECONDS,
    )
    return {name for row in rows for name in _names(row["tags"])}


def _root_span_names(project_id: str, trace_id: str) -> set[str]:
    return _span_names(
        project_id,
        "trace_id = {value:String} AND ifNull(parent_span_id, '') = ''",
        trace_key(trace_id),
    )


def _own_span_names(project_id: str, span_id: str) -> set[str]:
    return _span_names(project_id, "span_id = {value:String}", span_id)


def current_tag_names(
    *, entity_type: str, project_id: Any, entity_id: Any, postgres_tags: Any
) -> set[str]:
    """The names of the entity's effective tags in one project.

    The saved row's names when one exists. Otherwise the union of
    ``postgres_tags`` (the Postgres row the caller holds) and the ingested tags
    in TrajectDB: the ``curated_traces`` row and the root spans for a trace, the
    span itself for a span. A failed saved-row read gives the empty set; a failed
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
