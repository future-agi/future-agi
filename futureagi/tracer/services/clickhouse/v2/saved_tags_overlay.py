"""saved_tags_overlay — the one rule readers share for saved span/trace tags.

A span or trace shows its SAVED tags when a live ``saved_tags`` row exists for
it, and otherwise the tags it was ingested with. An explicit empty list in the
saved row is a real value (the tags were cleared), so it wins over ingested
tags like any other list.

This module holds the two halves of the rule so every reader applies it the
same way: the SQL that fetches the latest saved row per entity, and the Python
merge. The row is picked by ``argMax(tags, version)`` and is dropped when the
latest row is a tombstone, which keeps the result right before background
merges have collapsed duplicates and without ``FINAL``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_TYPES,
    TAG_OBJECT_KEYS,
)


def saved_tags_select_sql(
    *, project_predicate: str, entity_type_sql: str, entity_filter: str = ""
) -> str:
    """The latest-live-row SELECT shared by every reader.

    Returns ``entity_id, latest_tags, latest_is_deleted, project_id`` for each
    entity with a live saved row. ``project_predicate`` is the caller's project
    scope on ``project_id``, ``entity_type_sql`` a SQL literal or parameter for
    the entity type and ``entity_filter`` an optional ``" AND ..."`` fragment
    that bounds ``entity_id``."""
    return (
        "SELECT entity_id, argMax(tags, version) AS latest_tags,"
        " argMax(is_deleted, version) AS latest_is_deleted, project_id"
        " FROM saved_tags"
        f" WHERE {project_predicate}"
        f" AND entity_type = {entity_type_sql}"
        f"{entity_filter}"
        " GROUP BY project_id, entity_id"
        " HAVING latest_is_deleted = 0"
    )


def build_saved_tags_query(
    *, project_id: Any, entity_type: str, entity_ids: Iterable[Any]
) -> tuple[str, dict[str, Any]]:
    """SQL and parameters returning ``(entity_id, tags_json)`` for each of
    ``entity_ids`` that has a live saved row in the project.

    Entities with no saved row, or whose latest row is a tombstone, are absent.
    The parameter names are prefixed ``saved_`` so the statement can be
    embedded in a reader query."""
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"unknown entity_type {entity_type!r}")
    ids = tuple(dict.fromkeys(str(entity_id) for entity_id in entity_ids))
    sql = saved_tags_select_sql(
        project_predicate="project_id = %(saved_project_id)s",
        entity_type_sql="%(saved_entity_type)s",
        entity_filter=" AND entity_id IN %(saved_entity_ids)s",
    )
    params = {
        "saved_project_id": str(project_id),
        "saved_entity_type": entity_type,
        "saved_entity_ids": ids,
    }
    return sql, params


def _is_tag_item(item: Any) -> bool:
    """A structural check of one stored tag: a non-empty string, or a dict with
    a non-empty string ``name``, an optional string ``color`` and no other key.

    The writer's ``normalize_tag_items`` already enforced the full rules (name
    length, colour format, count) when the row was stored, so a reader only
    guards against a value it cannot show, and does not repeat that validation."""
    if isinstance(item, str):
        return bool(item)
    if not isinstance(item, dict) or not set(item) <= TAG_OBJECT_KEYS:
        return False
    name = item.get("name")
    return (
        isinstance(name, str)
        and bool(name)
        and isinstance(item.get("color", ""), str)
    )


def parse_tags(value: Any) -> list[str | dict[str, str]] | None:
    """A tag list from a stored JSON array or an already-parsed list, with the
    items as stored: a string stays a string and an object stays an object.

    ``None`` when the value is not a list, or any item is neither a non-empty
    string nor an object with a string ``name`` and an optional string
    ``color`` and no other key."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, list) and all(_is_tag_item(item) for item in value):
        return [dict(item) if isinstance(item, dict) else item for item in value]
    return None


def tag_names(tags: Iterable[str | Mapping[str, str]]) -> list[str]:
    """The names of ``tags``: a string item as is, an object item's ``name``.
    Exports write these, never an object."""
    return [tag if isinstance(tag, str) else tag["name"] for tag in tags]


def saved_tags_from_rows(
    rows: Iterable[Iterable[Any]],
) -> dict[str, list[str | dict[str, str]]]:
    """``{entity_id: tags}`` from the first two columns of the query's rows. A
    row whose tags are not a JSON list of tag items (see ``parse_tags``) is
    skipped, so the ingested tags show instead of a broken value."""
    saved: dict[str, list[str | dict[str, str]]] = {}
    for row in rows:
        entity_id, raw_tags, *_ = row
        tags = parse_tags(raw_tags)
        if tags is not None:
            saved[str(entity_id)] = tags
    return saved


def overlay_tags(
    ingested: Mapping[str, Any], saved: Mapping[str, list[str | dict[str, str]]]
) -> dict[str, list[str | dict[str, str]]]:
    """Tags to show per entity: the saved list when one exists (including an
    explicit empty list), otherwise the ingested tags.

    ``ingested`` maps entity id to its ingested tags (a list or a stored JSON
    array; anything else reads as no tags). Ids that only appear in ``saved``
    are included too. Items keep their stored shape (string or object)."""
    merged: dict[str, list[str | dict[str, str]]] = {}
    for entity_id, raw in ingested.items():
        merged[str(entity_id)] = parse_tags(raw) or []
    for entity_id, tags in saved.items():
        merged[str(entity_id)] = list(tags)
    return merged
