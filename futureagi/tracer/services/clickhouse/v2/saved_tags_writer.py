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
the caller's projects.
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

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
# trace tags had no limit before; these caps bound the size of one saved row.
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
# Emoji tag characters spell a subdivision flag after a black flag and are
# kept only there, up to the cancel tag that closes the sequence.
_BLACK_FLAG = chr(0x1F3F4)
_TAG_CHARS = range(0xE0020, 0xE007F)
_CANCEL_TAG = chr(0xE007F)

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


def _has_hidden_char(name: str) -> bool:
    """Whether ``name`` holds a control, format or lone surrogate character
    other than a joiner, or a tag character outside a closed flag sequence."""
    after_flag = False  # just after a black flag, or inside its tag characters
    open_tags = False  # tag characters seen and not yet closed by a cancel tag
    for char in name:
        if char == _BLACK_FLAG and not open_tags:
            after_flag = True
            continue
        if ord(char) in _TAG_CHARS:
            if not after_flag:
                return True
            open_tags = True
            continue
        if char == _CANCEL_TAG:
            if not open_tags:
                return True
            after_flag = open_tags = False
            continue
        if open_tags:
            return True
        after_flag = False
        if char not in _JOINERS and unicodedata.category(char) in _REFUSED_CATEGORIES:
            return True
    return open_tags


def _tag_name(value: Any) -> str:
    """``value`` stripped, when it is a usable tag name."""
    if not isinstance(value, str):
        raise InvalidTagsError("a tag name must be a string")
    name = value.strip()
    # Joiners and whitespace alone show nothing, so such a name is empty too.
    if all(char in _JOINERS or char.isspace() for char in name):
        raise InvalidTagsError("a tag name must not be empty")
    if len(name) > MAX_TAG_NAME:
        raise InvalidTagsError(f"a tag name can be at most {MAX_TAG_NAME} characters")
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


def normalize_tag_items(tags: Any) -> list[str | dict[str, str]]:
    """The tag list both tag endpoints store; ``InvalidTagsError`` when refused.

    ``tags`` must be a list of at most ``MAX_TAGS`` items. Each item is a tag
    name (a string) or an object with a ``name`` and an optional ``color`` and
    no other key. A name is stripped, must not be empty and has at most
    ``MAX_TAG_NAME`` characters. A color is ``#rgb``, ``#rrggbb`` or a
    ``TAG_PALETTE`` value.

    Items keep their shape: a string stays a string and an object keeps its
    name (stripped) and color as sent.
    """
    if not isinstance(tags, list):
        raise InvalidTagsError("tags must be a list")
    if len(tags) > MAX_TAGS:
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
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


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
        tags_to_text(tags),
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
    try:
        _get_client().insert("saved_tags", [row], column_names=list(SAVED_TAGS_COLUMNS))
    except Exception as exc:
        _reset_client()
        log.warning(
            "saved_tags_write_failed",
            err=str(exc),
            entity_type=entity_type,
            entity_id=str(entity_id),
        )
        raise SavedTagsError("saved tags could not be written") from exc


def _first_project(sql: str, params: dict[str, Any]) -> str | None:
    try:
        rows = _get_client().query(sql, parameters=params).result_rows
    except Exception as exc:
        _reset_client()
        log.warning("saved_tags_lookup_failed", err=str(exc))
        raise SavedTagsError("span or trace lookup failed") from exc
    return str(rows[0][0]) if rows else None


def span_project_in_scope(span_id: str, project_ids: Iterable[Any]) -> str | None:
    """The project, among ``project_ids``, that holds the newest live copy of the
    span in ClickHouse; ``None`` when none does (or ``project_ids`` is empty).

    Reads the key columns only, grouped per physical row, with the latest
    tombstone state per row (the rule ``CHSpanReader.newest_span_projects``
    applies)."""
    pids = tuple(dict.fromkeys(str(pid) for pid in project_ids))
    if not pids:
        return None
    return _first_project(
        "SELECT toString(project_id) FROM ("
        " SELECT project_id, trace_id, id, start_time,"
        " argMax(is_deleted, _version) AS latest_is_deleted,"
        " max(_version) AS latest_version"
        " FROM spans"
        " PREWHERE project_id IN %(pids)s AND id = %(span_id)s"
        " GROUP BY project_id, trace_id, id, start_time"
        ") WHERE latest_is_deleted = 0"
        " ORDER BY latest_version DESC, toString(project_id) DESC LIMIT 1",
        {"pids": pids, "span_id": str(span_id)},
    )


def trace_project_in_scope(trace_id: str, project_ids: Iterable[Any]) -> str | None:
    """The project, among ``project_ids``, that holds the live trace row in
    ClickHouse ``traces``; ``None`` when none does (or ``project_ids`` is
    empty). ``trace_id`` must be a UUID string."""
    pids = tuple(dict.fromkeys(str(pid) for pid in project_ids))
    if not pids:
        return None
    return _first_project(
        "SELECT toString(project_id) FROM ("
        " SELECT project_id, id,"
        " argMax(is_deleted, _version) AS latest_is_deleted,"
        " max(_version) AS latest_version"
        " FROM traces"
        " PREWHERE project_id IN %(pids)s AND id = %(trace_id)s"
        " GROUP BY project_id, id"
        ") WHERE latest_is_deleted = 0"
        " ORDER BY latest_version DESC, toString(project_id) DESC LIMIT 1",
        {"pids": pids, "trace_id": str(trace_id)},
    )
