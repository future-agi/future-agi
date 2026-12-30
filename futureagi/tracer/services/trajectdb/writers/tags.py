"""Tags edited in the app: the ``saved_tags`` table.

A span or trace shows its saved tags when it has a live row here, and the tags
it was ingested with when it has none. An empty saved list is a real value (the
tags were cleared). Ingestion never writes this table.

A tag is a string or a ``{"name", "color"}`` object, as the UI sends it.
``normalize_tag_items`` is the one rule every tag endpoint applies.

``version`` is the Postgres primary's clock in epoch nanoseconds, read at write
time, never this process's clock: two workers whose clocks differ still order
their edits as the primary saw them, so an earlier save cannot undo a later
clear. Two edits in the same microsecond are concurrent; either may win.

A failed write raises ``SavedTagsError``: nothing else holds the edit, so the
caller has to answer with an error.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.writers.adapter import epoch_ns, trace_key

if TYPE_CHECKING:
    from tracer.services.trajectdb.client import TrajectDbClient

logger = structlog.get_logger(__name__)

ENTITY_SPAN = "span"
ENTITY_TRACE = "trace"
ENTITY_TYPES = (ENTITY_SPAN, ENTITY_TRACE)

REQUEST_TIMEOUT_SECONDS = 15.0

# The most tags one span or trace can carry, and the longest tag name. The caps
# bound only the names an edit adds: ingestion has none, so what is stored
# already stays editable.
MAX_TAGS = 50
MAX_TAG_NAME = 100
TAG_OBJECT_KEYS = frozenset({"name", "color"})
# Mirrors TAG_COLORS in frontend/src/components/traceDetail/tagUtils.js.
TAG_PALETTE: tuple[str, ...] = (
    "#7857FC",  # purple
    "#3B82F6",  # blue
    "#06B6D4",  # cyan
    "#22C55E",  # green
    "#F59E0B",  # amber
    "#EF4444",  # red
    "#EC4899",  # pink
    "#94A3B8",  # slate
)
_HEX_COLOR = re.compile(r"#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})")
# Unicode categories a tag name may not contain: control, format, surrogate.
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
# The zero width joiner and non-joiner are format characters that emoji
# sequences and Persian or Indic spelling need, so they are kept.
_JOINERS = frozenset({chr(0x200D), chr(0x200C)})
# Emoji tag characters (the U+E0000 block) are invisible copies of ASCII, so
# they are kept only as the three standard subdivision flags: a black flag,
# the tag spelling of the region code, then the cancel tag. One per name.
_TAG_BLOCK = range(0xE0000, 0xE0080)


def _subdivision_flag(region: str) -> str:
    return chr(0x1F3F4) + "".join(chr(0xE0000 + ord(c)) for c in region) + chr(0xE007F)


_SUBDIVISION_FLAG = re.compile(
    "|".join(re.escape(_subdivision_flag(r)) for r in ("gbeng", "gbsct", "gbwls"))
)


class SavedTagsError(RuntimeError):
    """The saved tags could not be stored, or the lookup could not be made."""


class InvalidTagsError(ValueError):
    """A tag list the tag endpoints refuse; the message says why."""


# -- validation ---------------------------------------------------------------


def _has_hidden_char(name: str) -> bool:
    """Whether ``name`` holds a control, format or lone surrogate character
    other than a joiner, or a tag character outside the one subdivision flag a
    name may carry."""
    # One left-to-right pass over the name as sent, so removing a flag cannot
    # join its neighbours into another one.
    rest, flags = _SUBDIVISION_FLAG.subn("", name)
    if flags > 1:
        return True
    return any(
        ord(char) in _TAG_BLOCK
        or (char not in _JOINERS and unicodedata.category(char) in _REFUSED_CATEGORIES)
        for char in rest
    )


def _tag_name(value: Any) -> str:
    """``value`` stripped, when it is a usable tag name."""
    if not isinstance(value, str):
        raise InvalidTagsError("a tag name must be a string")
    name = value.strip()
    # Joiners and whitespace alone show nothing, so such a name is empty too.
    if all(char in _JOINERS or char.isspace() for char in name):
        raise InvalidTagsError("a tag name must not be empty")
    # Postgres cannot store a NUL, and the others hide or reorder text.
    if _has_hidden_char(name):
        raise InvalidTagsError(
            "a tag name must not contain control or invisible characters"
        )
    return name


def _check_tag_color(value: Any) -> None:
    if not isinstance(value, str) or (
        value not in TAG_PALETTE and not _HEX_COLOR.fullmatch(value)
    ):
        raise InvalidTagsError(
            "a tag color must be #rgb, #rrggbb or one of the tag palette colors"
        )


def normalize_tag_items(
    tags: Any, existing_names: Callable[[], Collection[str]] | None = None
) -> list[str | dict[str, str]]:
    """The tag list the tag endpoints store; ``InvalidTagsError`` when refused.

    Each item is a name, or an object with a ``name``, an optional ``color``
    and no other key. Items keep their shape; a name is stripped.

    The caps bound only names ``existing_names`` does not return: such a name
    has at most ``MAX_TAG_NAME`` characters, and a list over ``MAX_TAGS`` items
    passes only when its names are distinct and all returned.
    ``existing_names`` gives the names the entity already carries; it is
    called at most once, and only when a cap would refuse the list.
    """
    if not isinstance(tags, list):
        raise InvalidTagsError("tags must be a list")
    stored_once: list[frozenset[str]] = []

    def stored() -> frozenset[str]:
        if not stored_once:
            given = existing_names() if existing_names is not None else ()
            stored_once.append(
                frozenset(name.strip() for name in given if isinstance(name, str))
            )
        return stored_once[0]

    too_many = len(tags) > MAX_TAGS
    # A list longer than the stored set cannot be all stored names: refuse it
    # before any item is parsed.
    if too_many and len(tags) > len(stored()):
        raise InvalidTagsError(f"at most {MAX_TAGS} tags can be saved")
    items: list[str | dict[str, str]] = []
    for item in tags:
        if isinstance(item, str):
            items.append(_tag_name(item))
        elif isinstance(item, dict):
            if not set(item) <= TAG_OBJECT_KEYS:
                raise InvalidTagsError("a tag object may only have a name and a color")
            if "name" not in item:
                raise InvalidTagsError("a tag object needs a name")
            if "color" in item:
                _check_tag_color(item["color"])
            items.append({**item, "name": _tag_name(item["name"])})
        else:
            raise InvalidTagsError(
                "each tag must be a string or a {name, color} object"
            )
    names = [item if isinstance(item, str) else item["name"] for item in items]
    if too_many and (len(set(names)) != len(names) or not set(names) <= stored()):
        raise InvalidTagsError(f"at most {MAX_TAGS} tags can be saved")
    if any(len(name) > MAX_TAG_NAME and name not in stored() for name in names):
        raise InvalidTagsError(f"a tag name can be at most {MAX_TAG_NAME} characters")
    return items


def _clamp_tag_name(name: str) -> str:
    if len(name) <= MAX_TAG_NAME:
        return name
    clamped = name[:MAX_TAG_NAME].rstrip()
    return clamped or name[:MAX_TAG_NAME]


def clamp_redacted_tag_items(
    tags: Sequence[str | Mapping[str, str]],
) -> list[str | dict[str, str]]:
    """Clamp names to ``MAX_TAG_NAME`` after redaction, so stored tags are still
    accepted by ``normalize_tag_items`` on a later edit."""
    clamped: list[str | dict[str, str]] = []
    for item in tags:
        if isinstance(item, str):
            clamped.append(_clamp_tag_name(item))
        else:
            entry = dict(item)
            if isinstance(entry.get("name"), str):
                entry["name"] = _clamp_tag_name(entry["name"])
            clamped.append(entry)
    return clamped


def tags_to_text(tags: Sequence[str | Mapping[str, str]]) -> str:
    """The JSON array stored in ``saved_tags.tags``, items unchanged."""
    return json.dumps(list(tags), ensure_ascii=False)


# -- writes --------------------------------------------------------------------


def database_clock_ns() -> int:
    """The Postgres primary's ``clock_timestamp()`` as epoch nanoseconds; raise
    ``SavedTagsError`` when it cannot be read."""
    from django.db import connections
    from django.db.utils import Error as DjangoDbError

    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            (stamp,) = cursor.fetchone()
    except DjangoDbError as exc:
        logger.warning("saved_tags_clock_read_failed", error_type=type(exc).__name__)
        raise SavedTagsError("the database clock could not be read") from exc
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return epoch_ns(stamp.astimezone(UTC))


def saved_tags_row(
    *,
    project_id: Any,
    entity_type: str,
    entity_id: Any,
    tags: Sequence[str | Mapping[str, str]],
    organization_id: Any,
    version_ns: int,
    workspace_id: Any = None,
    updated_by: Any = None,
) -> dict[str, Any]:
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"unknown entity_type {entity_type!r}")
    return {
        "project_id": str(project_id),
        "entity_type": entity_type,
        "entity_id": str(entity_id),
        "tags": tags_to_text(clamp_redacted_tag_items(tags)),
        "organization_id": str(organization_id),
        "workspace_id": str(workspace_id) if workspace_id else None,
        "updated_by": str(updated_by) if updated_by else None,
        "version": int(version_ns),
        "is_deleted": 0,
    }


def write_saved_tags_batch(
    *,
    project_id: Any,
    entity_type: str,
    tags_by_entity: Mapping[str, Sequence[str | Mapping[str, str]]],
    organization_id: Any,
    workspace_id: Any = None,
    updated_by: Any = None,
    version_ns: int | None = None,
    client: TrajectDbClient | None = None,
) -> None:
    """Store the tags of many spans or traces of one project, at one version.
    Raises ``SavedTagsError``; nothing is sent for an empty mapping."""
    if not tags_by_entity:
        return
    version = database_clock_ns() if version_ns is None else version_ns
    rows = [
        saved_tags_row(
            project_id=project_id,
            entity_type=entity_type,
            entity_id=entity_id,
            tags=tags,
            organization_id=organization_id,
            version_ns=version,
            workspace_id=workspace_id,
            updated_by=updated_by,
        )
        for entity_id, tags in tags_by_entity.items()
    ]
    try:
        (client or get_trajectdb_client()).insert_rows(
            "saved_tags", rows, timeout_seconds=REQUEST_TIMEOUT_SECONDS
        )
    except TrajectDbError as exc:
        logger.warning(
            "saved_tags_write_failed",
            entity_type=entity_type,
            n_entities=len(rows),
            error_type=type(exc).__name__,
        )
        raise SavedTagsError("saved tags could not be written") from exc


def write_saved_tags(
    *,
    project_id: Any,
    entity_type: str,
    entity_id: Any,
    tags: Sequence[str | Mapping[str, str]],
    organization_id: Any,
    workspace_id: Any = None,
    updated_by: Any = None,
    version_ns: int | None = None,
    client: TrajectDbClient | None = None,
) -> None:
    """Store the tags of one span or trace, as ``normalize_tag_items`` returned
    them; an empty list is stored as cleared. Raises ``SavedTagsError``."""
    write_saved_tags_batch(
        project_id=project_id,
        entity_type=entity_type,
        tags_by_entity={str(entity_id): tags},
        organization_id=organization_id,
        workspace_id=workspace_id,
        updated_by=updated_by,
        version_ns=version_ns,
        client=client,
    )


# -- reads -----------------------------------------------------------------------


def latest_saved_tags_select(where: str) -> str:
    """SQL returning the latest live saved row per entity matching ``where``.

    Columns: ``entity_id``, ``latest_tags``, ``latest_is_deleted``,
    ``project_id``, ``latest_version``. ``where`` is code-owned SQL over
    ``saved_tags`` columns; values stay parameters."""
    return (
        "SELECT entity_id, argMax(tags, version) AS latest_tags,"
        " argMax(is_deleted, version) AS latest_is_deleted,"
        " project_id, max(version) AS latest_version"
        " FROM saved_tags"
        f" WHERE {where}"
        " GROUP BY project_id, entity_type, entity_id"
        " HAVING latest_is_deleted = 0"
    )


def saved_tags_select_sql(
    *, project_predicate: str, entity_type_sql: str, entity_filter: str = ""
) -> str:
    """``latest_saved_tags_select`` for one entity type, for readers that scope
    by a project predicate. ``entity_type_sql`` is a literal or parameter and
    ``entity_filter`` an optional ``" AND ..."`` that bounds ``entity_id``."""
    return latest_saved_tags_select(
        f"{project_predicate} AND entity_type = {entity_type_sql}{entity_filter}"
    )


def build_saved_tags_query(
    *, project_id: Any, entity_type: str, entity_ids: Iterable[Any]
) -> tuple[str, dict[str, Any]]:
    """SQL and parameters returning ``(entity_id, tags_json)`` for each of
    ``entity_ids`` that has a live saved row. The parameter names start with
    ``saved_`` so a reader can embed the statement."""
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


def read_saved_tags(
    *,
    project_id: Any,
    entity_type: str,
    entity_ids: Iterable[Any],
    timeout_seconds: float = 5.0,
    client: TrajectDbClient | None = None,
) -> dict[str, list[str | dict[str, str]]]:
    """``{entity id: saved tags}``; an entity without a live row is absent.

    Raises ``SavedTagsError``: an edit that started from any other list would
    drop the saved tags.
    """
    ids = [str(entity_id) for entity_id in entity_ids]
    if not ids:
        return {}
    sql, params = build_saved_tags_query(
        project_id=project_id, entity_type=entity_type, entity_ids=ids
    )
    try:
        result = (client or get_trajectdb_client()).query(
            sql, params, timeout_seconds=timeout_seconds
        )
    except TrajectDbError as exc:
        raise SavedTagsError("saved tags could not be read") from exc
    return saved_tags_from_rows(result.rows)


def _newest_project(
    column: str,
    value: str,
    project_ids: Iterable[Any],
    client: TrajectDbClient | None,
) -> str | None:
    projects = list(dict.fromkeys(str(project_id) for project_id in project_ids))
    if not projects:
        return None
    try:
        rows = (
            (client or get_trajectdb_client())
            .query(
                f"""
                SELECT project_id
                FROM spans
                WHERE project_id IN {{project_ids:Array(String)}}
                  AND {column} = {{value:String}}
                ORDER BY _version DESC, project_id DESC
                LIMIT 1
                """,
                {"project_ids": projects, "value": value},
                timeout_seconds=REQUEST_TIMEOUT_SECONDS,
            )
            .rows
        )
    except TrajectDbError as exc:
        logger.warning("saved_tags_lookup_failed", error_type=type(exc).__name__)
        raise SavedTagsError("span or trace lookup failed") from exc
    return str(rows[0][0]) if rows else None


def span_project_in_scope(
    span_id: str,
    project_ids: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
) -> str | None:
    """The project, among ``project_ids``, that holds the newest live copy of
    the span; ``None`` when none does."""
    return _newest_project("span_id", str(span_id), project_ids, client)


def trace_project_in_scope(
    trace_id: str,
    project_ids: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
) -> str | None:
    """The project, among ``project_ids``, that holds a live span of the trace;
    ``None`` when none does."""
    return _newest_project("trace_id", trace_key(trace_id), project_ids, client)


def _is_tag_item(item: Any) -> bool:
    """A structural check of one stored tag. The caps are not checked: a stored
    row can hold more than ``MAX_TAGS`` items (see ``normalize_tag_items``)."""
    if isinstance(item, str):
        return bool(item)
    if not isinstance(item, dict) or not set(item) <= TAG_OBJECT_KEYS:
        return False
    name = item.get("name")
    return (
        isinstance(name, str) and bool(name) and isinstance(item.get("color", ""), str)
    )


def parse_tags(value: Any) -> list[str | dict[str, str]] | None:
    """A tag list from stored JSON or a list, items as stored; ``None`` when it
    is not a list of tag items."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, list) and all(_is_tag_item(item) for item in value):
        return [dict(item) if isinstance(item, dict) else item for item in value]
    return None


def parse_ingested_tags(value: Any) -> list[Any]:
    """Ingested tags as a list. Ingestion never checked them, so a list with
    other items (a blank name, a number) is kept as it is. Anything that is not
    a list reads as no tags."""
    tags = parse_tags(value)
    if tags is not None:
        return tags
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return list(value) if isinstance(value, list) else []


def tag_names(tags: Iterable[str | Mapping[str, str]]) -> list[str]:
    """The names of ``tags``. Exports write these, never an object."""
    return [tag if isinstance(tag, str) else tag["name"] for tag in tags]


def saved_tags_from_rows(
    rows: Iterable[Iterable[Any]],
) -> dict[str, list[str | dict[str, str]]]:
    """``{entity id: tags}`` from the first two columns of the query's rows. A
    row whose tags cannot be read is skipped, so the ingested tags show."""
    saved: dict[str, list[str | dict[str, str]]] = {}
    for entity_id, raw_tags, *_ in rows:
        tags = parse_tags(raw_tags)
        if tags is not None:
            saved[str(entity_id)] = tags
    return saved


def overlay_tags(
    ingested: Mapping[str, Any], saved: Mapping[str, list[str | dict[str, str]]]
) -> dict[str, list[str | dict[str, str]]]:
    """Tags to show per entity: the saved list when there is one, an empty one
    included, otherwise the ingested tags. Ids only in ``saved`` are included."""
    merged: dict[str, list[str | dict[str, str]]] = {
        str(entity_id): parse_tags(raw) or [] for entity_id, raw in ingested.items()
    }
    merged.update({str(entity_id): list(tags) for entity_id, tags in saved.items()})
    return merged


__all__ = [
    "ENTITY_SPAN",
    "ENTITY_TRACE",
    "ENTITY_TYPES",
    "InvalidTagsError",
    "SavedTagsError",
    "build_saved_tags_query",
    "clamp_redacted_tag_items",
    "database_clock_ns",
    "latest_saved_tags_select",
    "normalize_tag_items",
    "overlay_tags",
    "parse_ingested_tags",
    "parse_tags",
    "read_saved_tags",
    "saved_tags_from_rows",
    "saved_tags_select_sql",
    "span_project_in_scope",
    "tag_names",
    "tags_to_text",
    "trace_project_in_scope",
    "write_saved_tags",
    "write_saved_tags_batch",
]
