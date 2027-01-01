"""saved_tags_writer — the write side of the UI-owned ``saved_tags`` table.

Every tag edit on a span or a trace inserts ONE row into ``saved_tags`` (schema
041). The table is a ReplacingMergeTree keyed by (project, entity type, entity
id), so the row with the greatest ``version`` is the saved state, and ingestion
never writes it.

A tag is a string or a ``{"name", "color"}`` object, the shapes the UI sends.
``normalize_tag_items`` is the one rule both tag endpoints apply, and the
``tags`` column stores the validated list as a JSON array, items as sent.

``version`` comes from ONE clock for every writer: the Postgres primary's
``clock_timestamp()``, read on the ``default`` connection at write time, never
the local clock of the process. Two web workers whose clocks differ therefore
still order their edits as the primary saw them, so a later clear cannot lose to
an earlier save. ReplacingMergeTree keeps the greatest version whichever
ClickHouse replica took the insert, so replica clock skew does not matter. Two
edits stamped in the same microsecond tie: readers' ``argMax`` may return
either row and a merge keeps the last inserted. Such edits are concurrent, so
either result is accepted.

Unlike ``curated_writer`` this module RAISES. A curated dimension can be
rebuilt from Postgres, but a tag edit that is not stored is lost, so a failed
insert must reach the caller, which turns it into an error response. It is also
not gated by the dual-write flag: the table is the canonical store for tag
edits.

The same module answers the two tenancy questions a tag endpoint asks when no
Postgres row exists: does this span (trace) exist in ClickHouse, and in which of
the caller's projects. An id that several of those projects hold has no single
answer, so the lookup raises ``TagProjectError`` and the caller must name one.
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from clickhouse_connect.driver.exceptions import DatabaseError
from django.db import connections
from django.db.utils import Error as DjangoDbError

from tracer.services.clickhouse.v2 import get_v2_config

log = structlog.get_logger("ch25.saved_tags_writer")

ENTITY_SPAN = "span"
ENTITY_TRACE = "trace"
ENTITY_TYPES = (ENTITY_SPAN, ENTITY_TRACE)

# The most tags one span or trace can carry, and the longest tag name. Span and
# trace tags had no limit before, and ingestion still has none, so the caps
# bound only the names an edit adds; names already stored stay editable.
MAX_TAGS = 50
MAX_TAG_NAME = 100
# The keys a tag object may have; "name" is required.
TAG_OBJECT_KEYS = frozenset({"name", "color"})
# The colours the UI offers, mirrored from TAG_COLORS in
# frontend/src/components/traceDetail/tagUtils.js. Keep the two lists equal.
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

# Column order of the INSERT; must match schema 041.
SAVED_TAGS_COLUMNS: tuple[str, ...] = (
    "project_id",
    "entity_type",
    "entity_id",
    "tags",
    "organization_id",
    "workspace_id",
    "updated_by",
    "version",
    "is_deleted",
)


class SavedTagsError(RuntimeError):
    """The saved-tags row could not be stored or the lookup could not be made."""


class InvalidTagsError(ValueError):
    """A tag list the tag endpoints refuse; the message says why."""


class TagProjectError(ValueError):
    """A tag edit that does not say which project it is for; the message says
    why. Producer ids are not unique across projects."""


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
    # Control, format (zero-width, bidi) and lone surrogate characters are
    # refused: Postgres cannot store a NUL, and the others hide or reorder text.
    if _has_hidden_char(name):
        raise InvalidTagsError(
            "a tag name must not contain control or invisible characters"
        )
    return name


def _check_tag_color(value: Any) -> None:
    """Refuse ``value`` unless it is ``#rgb``, ``#rrggbb`` or a palette color."""
    if not isinstance(value, str) or (
        value not in TAG_PALETTE and not _HEX_COLOR.fullmatch(value)
    ):
        raise InvalidTagsError(
            "a tag color must be #rgb, #rrggbb or one of the tag palette colors"
        )


def normalize_tag_items(
    tags: Any, existing_names: Callable[[], Collection[str]] | None = None
) -> list[str | dict[str, str]]:
    """The tag list both tag endpoints store; ``InvalidTagsError`` when refused.

    ``tags`` must be a list. Each item is a tag name (a string) or an object
    with a ``name`` and an optional ``color`` and no other key. A name is
    stripped and must not be empty. A color is ``#rgb``, ``#rrggbb`` or a
    ``TAG_PALETTE`` value.

    The caps bound only names ``existing_names`` does not return: such a name
    has at most ``MAX_TAG_NAME`` characters, and a list over ``MAX_TAGS`` items
    passes only when its names are distinct and all returned.
    ``existing_names`` gives the names the entity already carries; it is
    called at most once, and only when a cap would refuse the list.

    Items keep their shape: a string stays a string and an object keeps its
    name (stripped) and color as sent.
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


def database_clock_now() -> datetime:
    """The Postgres primary's ``clock_timestamp()`` in UTC, the one clock every
    saved-tags version is read from (see the module docstring); raise
    ``SavedTagsError`` when it cannot be read."""
    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            (value,) = cursor.fetchone()
    except DjangoDbError as exc:
        log.warning("saved_tags_clock_read_failed", err=str(exc))
        raise SavedTagsError("the database clock could not be read") from exc
    stamp: datetime = value
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC)


# The cached clickhouse-connect client, built on first use and dropped after a
# failed call so the next call connects again.
_client_cache: dict[str, Any] = {}
_client_lock = threading.Lock()


def _get_client() -> Any:
    """Lazily build a cached clickhouse-connect client (reset on error)."""
    client = _client_cache.get("client")
    if client is not None:
        return client
    with _client_lock:
        if "client" not in _client_cache:
            import clickhouse_connect

            cfg = get_v2_config()
            _client_cache["client"] = clickhouse_connect.get_client(
                host=cfg["host"],
                port=cfg["http_port"],
                username=cfg["user"],
                password=cfg["password"] or "",
                database=cfg["database"],
                send_receive_timeout=15,
                # Shared by request threads: a session id would make
                # clickhouse-connect refuse a second in-flight call.
                autogenerate_session_id=False,
            )
        return _client_cache["client"]


def _reset_client() -> None:
    with _client_lock:
        client = _client_cache.pop("client", None)
    if client is None:
        return
    try:
        client.close()
    except (DatabaseError, OSError) as exc:
        log.warning("saved_tags_client_close_failed", err=str(exc))


def _clamp_tag_name(name: str) -> str:
    """Clamp a post-redaction tag name to ``MAX_TAG_NAME`` characters."""
    if len(name) <= MAX_TAG_NAME:
        return name
    clamped = name[:MAX_TAG_NAME].rstrip()
    return clamped or name[:MAX_TAG_NAME]


def clamp_redacted_tag_items(
    tags: Sequence[str | Mapping[str, str]],
) -> list[str | dict[str, str]]:
    """Clamp tag names to ``MAX_TAG_NAME`` after redaction so stored tags remain
    accepted by ``normalize_tag_items`` on later edits."""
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
    """The JSON array stored in the ``tags`` column ('[]' for an empty list).
    String and object items are written unchanged."""
    return json.dumps(list(tags), ensure_ascii=False)


def build_saved_tags_row(
    *,
    project_id: Any,
    entity_type: str,
    entity_id: Any,
    tags: Sequence[str | Mapping[str, str]],
    organization_id: Any,
    version: datetime,
    workspace_id: Any = None,
    updated_by: Any = None,
) -> list[Any]:
    """One ``saved_tags`` row in ``SAVED_TAGS_COLUMNS`` order.

    ``version`` is required: the writer passes ``database_clock_now()``, so
    every edit is versioned by the same clock."""
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"unknown entity_type {entity_type!r}")
    return [
        str(project_id),
        entity_type,
        str(entity_id),
        tags_to_text(clamp_redacted_tag_items(tags)),
        str(organization_id),
        str(workspace_id) if workspace_id else None,
        str(updated_by) if updated_by else None,
        version,
        0,
    ]


def write_saved_tags(
    *,
    project_id: Any,
    entity_type: str,
    entity_id: Any,
    tags: Sequence[str | Mapping[str, str]],
    organization_id: Any,
    workspace_id: Any = None,
    updated_by: Any = None,
) -> None:
    """Store the saved tags of one span or trace; raise ``SavedTagsError`` on
    any failure. An empty list is stored as an explicit '[]' (cleared).

    ``tags`` is the list ``normalize_tag_items`` returned. The row's version is
    the Postgres primary's clock at the time of the call."""
    row = build_saved_tags_row(
        project_id=project_id,
        entity_type=entity_type,
        entity_id=entity_id,
        tags=tags,
        organization_id=organization_id,
        version=database_clock_now(),
        workspace_id=workspace_id,
        updated_by=updated_by,
    )
    _insert_rows([row], entity_type=entity_type, entity_id=str(entity_id))


def write_saved_tags_batch(
    *,
    project_id: Any,
    entity_type: str,
    tags_by_entity: Mapping[str, Sequence[str | Mapping[str, str]]],
    organization_id: Any,
    workspace_id: Any = None,
    updated_by: Any = None,
) -> None:
    """``write_saved_tags`` for many spans or traces of one project: one insert,
    all rows at one version. Nothing is sent for an empty mapping."""
    if not tags_by_entity:
        return
    version = database_clock_now()
    rows = [
        build_saved_tags_row(
            project_id=project_id,
            entity_type=entity_type,
            entity_id=entity_id,
            tags=tags,
            organization_id=organization_id,
            version=version,
            workspace_id=workspace_id,
            updated_by=updated_by,
        )
        for entity_id, tags in tags_by_entity.items()
    ]
    _insert_rows(rows, entity_type=entity_type, n_entities=len(rows))


def _insert_rows(rows: list[list[Any]], **context: Any) -> None:
    """Insert whole ``saved_tags`` rows; ``context`` names them in the log."""
    try:
        _get_client().insert("saved_tags", rows, column_names=list(SAVED_TAGS_COLUMNS))
    except Exception as exc:
        _reset_client()
        log.warning("saved_tags_write_failed", err=str(exc), **context)
        raise SavedTagsError("saved tags could not be written") from exc


def parse_tag_project_id(value: Any) -> UUID | None:
    """The project a tag edit names in ``project_id``; ``None`` when it names
    none. Raises ``TagProjectError`` for a value that is not a UUID."""
    if value is None:
        return None
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise TagProjectError("Must be a valid UUID.") from exc


def _only_project(sql: str, params: dict[str, Any]) -> str | None:
    """The one project ``sql`` returns; ``None`` for no row. ``sql`` returns each
    project once, so a second row is an id that several projects hold."""
    try:
        rows = _get_client().query(sql, parameters=params).result_rows
    except Exception as exc:
        _reset_client()
        log.warning("saved_tags_lookup_failed", err=str(exc))
        raise SavedTagsError("span or trace lookup failed") from exc
    if len(rows) > 1:
        raise TagProjectError(
            "This id exists in more than one project. Send project_id to choose one."
        )
    return str(rows[0][0]) if rows else None


def span_project_in_scope(span_id: str, project_ids: Iterable[Any]) -> str | None:
    """The project, among ``project_ids``, that holds a live copy of the span in
    ClickHouse; ``None`` when none does (or ``project_ids`` is empty). Raises
    ``TagProjectError`` when more than one does.

    Reads the key columns only, grouped per physical row, with the latest
    tombstone state per row (the rule ``CHSpanReader.newest_span_projects``
    applies)."""
    pids = tuple(dict.fromkeys(str(pid) for pid in project_ids))
    if not pids:
        return None
    return _only_project(
        "SELECT DISTINCT toString(project_id) FROM ("
        " SELECT project_id, trace_id, id, start_time,"
        " argMax(is_deleted, _version) AS latest_is_deleted"
        " FROM spans"
        " PREWHERE project_id IN %(pids)s AND id = %(span_id)s"
        " GROUP BY project_id, trace_id, id, start_time"
        ") WHERE latest_is_deleted = 0"
        " LIMIT 2",
        {"pids": pids, "span_id": str(span_id)},
    )


def trace_project_in_scope(trace_id: str, project_ids: Iterable[Any]) -> str | None:
    """The project, among ``project_ids``, that holds the live trace row in
    ClickHouse ``traces``; ``None`` when none does (or ``project_ids`` is
    empty). Raises ``TagProjectError`` when more than one does. ``trace_id``
    must be a UUID string."""
    pids = tuple(dict.fromkeys(str(pid) for pid in project_ids))
    if not pids:
        return None
    return _only_project(
        "SELECT DISTINCT toString(project_id) FROM ("
        " SELECT project_id, id,"
        " argMax(is_deleted, _version) AS latest_is_deleted"
        " FROM traces"
        " PREWHERE project_id IN %(pids)s AND id = %(trace_id)s"
        " GROUP BY project_id, id"
        ") WHERE latest_is_deleted = 0"
        " LIMIT 2",
        {"pids": pids, "trace_id": str(trace_id)},
    )
