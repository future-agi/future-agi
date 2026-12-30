"""Names and filters of sessions, from ``curated_trace_sessions``.

A span holds only the session's id. Ids are looked up through
``trace_session_id_remap`` first: a migrated session has old ids and a new one,
and one row. The bookmark and the name a user gave a session are in Postgres
(``TraceSessionOverlay``). A failed read raises; it never looks like an unknown
session.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.deterministic_id import (
    NS_SESSION,
    deterministic_trace_session_id,
)
from tracer.services.trajectdb.query_builders.filters import (
    FilterTranslationError,
    normalize_filter_op,
)
from tracer.services.trajectdb.span_reader import (
    SESSION_REMAP,
    TrajectDbSpanReader,
    batches,
    from_ns,
    get_reader,
)

_BATCH = 2000
_PROJECT_BATCH = 4096

_SESSION_COLUMNS = frozenset({"session", "session_id", "trace_session_id"})
_OTHER_COLUMN_TYPES = frozenset(
    {"SPAN_ATTRIBUTE", "ANNOTATION", "EVAL_METRIC", "SKILL", "CUSTOM_COLUMN"}
)
_EXACT = frozenset({"equals", "in", "not_equals", "not_in"})
_TEXT = frozenset({"contains", "not_contains", "starts_with", "ends_with"})
_NEGATED = frozenset({"not_equals", "not_in", "not_contains"})
_ONE_VALUE = frozenset({"equals", "not_equals"})
_MAX_RESOLVED_IDS = 2048
_MAX_COMPUTED_IDS = 256
_TOO_MANY = "Session filter matched too many sessions; narrow your filter value"
# An id no session has, for a filter that matched none.
_NO_SESSION = str(uuid.uuid5(NS_SESSION, "__unmatched_session_filter__"))


def _reader(
    deadline: ReadDeadline | None = None, timeout_ms: int | None = None
) -> TrajectDbSpanReader:
    if timeout_ms is not None and timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")
    reader = get_reader(deadline)
    reader.timeout_ms = timeout_ms
    return reader


def _session_rows(
    reader: TrajectDbSpanReader,
    session_ids: Sequence[str],
    project_ids: Iterable[object] | None,
) -> dict[str, tuple[str, Any, str]]:
    """``{session id: (name, first seen, project)}`` of the live rows with
    exactly these ids."""
    projects = {str(value) for value in project_ids or () if value}
    # A longer list would be most of the statement, so it is applied here.
    bound = sorted(projects) if 0 < len(projects) <= _PROJECT_BATCH else []
    found = {}
    for batch in batches(session_ids, _BATCH):
        params: dict[str, Any] = {"ids": batch}
        scope = ""
        if bound:
            scope = " AND project_id IN {projects:Array(String)}"
            params["projects"] = bound
        for session_id, name, first_seen, project_id in reader.query(
            "SELECT trace_session_id, external_session_id, first_seen, project_id "
            "FROM curated_trace_sessions "
            f"WHERE trace_session_id IN {{ids:Array(String)}}{scope} "
            "AND is_deleted = 0",
            params,
        ):
            if not projects or str(project_id) in projects:
                found[str(session_id)] = (
                    str(name or ""),
                    from_ns(first_seen),
                    str(project_id),
                )
    return found


def resolve_external_session_ids(
    trace_session_ids: Iterable[object],
    *,
    timeout_ms: int | None = None,
    project_ids: Iterable[object] | None = None,
) -> dict[str, str | None]:
    """``{trace_session_id: the sender's session id}``, None for an unknown
    session and for one without a name."""
    ids = sorted({str(value) for value in trace_session_ids if value})
    if not ids:
        return {}
    rows = _session_rows(_reader(timeout_ms=timeout_ms), ids, project_ids)
    return {key: (rows[key][0] or None) if key in rows else None for key in ids}


def session_exists(project_id: object, trace_session_id: object) -> bool:
    """Whether the project has this live session, by any of its ids."""
    if not trace_session_id or not project_id:
        return False
    reader = _reader()
    canonical = reader.resolve_session_ids_to_canonical([trace_session_id])
    return bool(_session_rows(reader, list(canonical.values()), [project_id]))


def resolve_session_fields(
    trace_session_ids: Iterable[object],
    *,
    project_id: str | None = None,
    project_ids: Iterable[object] | None = None,
    deadline: ReadDeadline | None = None,
    include_canonical_id: bool = False,
) -> dict[str, dict[str, object]]:
    """``{id asked for: {external_session_id, first_seen, project_id, bookmarked,
    display_name}}``. An unknown or deleted session is absent.

    A migrated session answers to each of its ids. Its bookmark and display name
    are kept under the surviving one, which ``include_canonical_id`` adds as
    ``canonical_session_id``.
    """
    if project_id and project_ids is not None:
        raise ValueError("project_id and project_ids are mutually exclusive")
    ids = {str(value) for value in trace_session_ids if value}
    if not ids:
        return {}
    scope = {str(value) for value in project_ids or () if value}
    if project_id:
        scope = {str(project_id)}
    reader = _reader(deadline)
    canonical = reader.resolve_session_ids_to_canonical(ids)
    rows = _session_rows(reader, sorted(set(canonical.values())), scope)
    found = {asked: kept for asked, kept in canonical.items() if kept in rows}
    if not found:
        return {}
    overlay = _overlays(
        set(found.values()),
        scope or {rows[kept][2] for kept in found.values()},
        deadline,
    )
    out: dict[str, dict[str, object]] = {}
    for asked, kept in found.items():
        name, first_seen, owner = rows[kept]
        bookmarked, display_name = overlay.get((kept, owner), (False, None))
        out[asked] = {
            "external_session_id": name or None,
            "first_seen": first_seen,
            "project_id": owner,
            "bookmarked": bookmarked,
            "display_name": display_name,
        }
        if include_canonical_id:
            out[asked]["canonical_session_id"] = kept
    return out


def _postgres_read(read: Callable[[], Any], deadline: ReadDeadline | None) -> Any:
    from django.db import DatabaseError, connection, transaction

    from tracer.services.postgres_read_policy import (
        ApplicationPostgresReadError,
        application_postgres_reads,
    )

    try:
        with application_postgres_reads(
            connection=connection,
            atomic=transaction.atomic,
            check_request=deadline.remaining_ms if deadline is not None else None,
            read_only=True,
        ):
            return read()
    except DatabaseError as exc:
        raise ApplicationPostgresReadError(
            "Session PostgreSQL read unavailable"
        ) from exc


def _overlays(
    session_ids: set[str], project_ids: set[str], deadline: ReadDeadline | None
) -> dict[tuple[str, str], tuple[bool, str | None]]:
    """``{(session, project): (bookmarked, display name)}``."""
    from tracer.models.trace_session import TraceSessionOverlay

    rows = _postgres_read(
        lambda: list(
            TraceSessionOverlay.objects.filter(
                trace_session_id__in=session_ids, project_id__in=project_ids
            ).values_list(
                "trace_session_id", "project_id", "bookmarked", "display_name"
            )
        ),
        deadline,
    )
    return {
        (str(session_id), str(project_id)): (bool(bookmarked), display_name)
        for session_id, project_id, bookmarked, display_name in rows
    }


# -- filters ---------------------------------------------------------------------


def _as_uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _session_filter(item: Any) -> tuple[str, dict[str, Any], str, list[str]] | None:
    """``(config key, config, operator, values)`` of a filter on the session
    column, None for any other filter."""
    if not isinstance(item, dict):
        return None
    if str(item.get("column_id") or item.get("columnId") or "") not in _SESSION_COLUMNS:
        return None
    key = "filter_config" if "filter_config" in item else "filterConfig"
    config = item.get(key)
    if not isinstance(config, dict):
        return None
    kind = str(config.get("col_type") or config.get("colType") or "").upper()
    property_id = str(item.get("property_id") or item.get("propertyId") or "")
    if kind in _OTHER_COLUMN_TYPES or property_id.startswith("custom_attribute:"):
        return None
    operator = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if operator not in _EXACT | _TEXT:
        return None
    raw = config.get("filter_value", config.get("filterValue"))
    values = [
        str(value).strip()
        for value in (raw if isinstance(raw, (list, tuple)) else [raw])
        if value is not None and str(value).strip()
    ]
    return (key, config, operator, values) if values else None


def _matches(operator: str, stored: str, value: str) -> bool:
    stored, value = stored.casefold(), value.casefold()
    if operator in _EXACT:
        return stored == value
    if operator == "starts_with":
        return stored.startswith(value)
    if operator == "ends_with":
        return stored.endswith(value)
    return value in stored


def _like(operator: str, value: str) -> str:
    """The ILIKE pattern of a value, whose own ``%`` and ``_`` are plain."""
    plain = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    before = "" if operator in _EXACT or operator == "starts_with" else "%"
    after = "" if operator in _EXACT or operator == "ends_with" else "%"
    return f"{before}{plain}{after}"


def _stored_sessions(
    reader: TrajectDbSpanReader,
    project_ids: Sequence[str],
    operator: str,
    values: Sequence[str],
    limit: int,
) -> set[str]:
    """The sessions whose name, or for a text operator whose id, matches."""
    columns = ["external_session_id"]
    if operator in _TEXT:
        columns.append("trace_session_id")
    params: dict[str, Any] = {}
    predicates = []
    for number, value in enumerate(values):
        params[f"like_{number}"] = _like(operator, value)
        predicates += [
            f"ifNull({column}, '') ILIKE {{like_{number}:String}}" for column in columns
        ]
    found: set[str] = set()
    for batch in batches(project_ids, _PROJECT_BATCH):
        rows = reader.query(
            "SELECT trace_session_id, external_session_id FROM curated_trace_sessions "
            "WHERE project_id IN {projects:Array(String)} AND is_deleted = 0 "
            f"AND ({' OR '.join(predicates)}) LIMIT {limit + 1}",  # noqa: S608
            {**params, "projects": batch},
        )
        found.update(
            str(session_id)
            for session_id, name in rows
            # Unicode case is folded here; the server folds ASCII at least.
            if any(
                _matches(operator, stored, value)
                for stored in (
                    str(name or ""),
                    *([str(session_id)] if operator in _TEXT else []),
                )
                for value in values
            )
        )
        if len(found) > limit:
            raise FilterTranslationError(_TOO_MANY)
    return found


def _renamed_sessions(
    project_ids: Sequence[str],
    operator: str,
    values: Sequence[str],
    limit: int,
    deadline: ReadDeadline | None,
) -> set[str]:
    """The sessions a user gave a matching name."""
    from django.db.models import Q

    from tracer.models.trace_session import TraceSessionOverlay

    lookup = "iexact" if operator in _EXACT else "icontains"
    lookup = {"starts_with": "istartswith", "ends_with": "iendswith"}.get(
        operator, lookup
    )
    named = Q()
    for value in values:
        named |= Q(**{f"display_name__{lookup}": value})

    def read() -> set[str]:
        found: set[str] = set()
        for batch in batches(project_ids, _PROJECT_BATCH):
            rows = TraceSessionOverlay.objects.filter(named, project_id__in=batch)
            ids = rows.values_list("trace_session_id", flat=True)[: limit + 1]
            found.update(str(session_id) for session_id in ids if session_id)
        return found

    found: set[str] = _postgres_read(read, deadline)
    return found


def _rewritten(
    item: dict[str, Any],
    key: str,
    config: dict[str, Any],
    operator: str,
    session_ids: set[str],
) -> dict[str, Any]:
    """The filter as an equality or a list of ids. With no session, a positive
    filter matches nothing and a negated one everything."""
    ids = sorted(session_ids) or [_NO_SESSION]
    negated = operator in _NEGATED
    single = operator in _ONE_VALUE and len(ids) == 1
    camel = "filterOp" in config and "filter_op" not in config
    camel_value = "filterValue" in config and "filter_value" not in config
    return {
        **item,
        key: {
            **config,
            "filterOp" if camel else "filter_op": (
                ("not_equals" if negated else "equals")
                if single
                else ("not_in" if negated else "in")
            ),
            "filterValue" if camel_value else "filter_value": ids[0] if single else ids,
        },
    }


def resolve_session_filter_values(
    filters: Iterable[dict[str, Any]],
    *,
    project_ids: Iterable[object],
    analytics: Any | None = None,
    deadline: ReadDeadline | None = None,
    timeout_ms: int | None = None,
    max_resolved_ids: int = _MAX_RESOLVED_IDS,
) -> list[dict[str, Any]]:
    """The filters with every filter on the session column turned into one on
    ``trace_session_id``.

    A value is a session id, the sender's name of a session, or the name a user
    gave it; upper and lower case are the same. A name without a stored session
    still names the id computed from it: its spans can arrive first. Every id of
    a migrated session is included. Other filters are returned as they are.
    ``analytics`` is a ``TrajectDbQueryService`` whose client is used.
    """
    filters = list(filters or ())
    projects = tuple(dict.fromkeys(str(value) for value in project_ids or () if value))
    targets = [_session_filter(item) for item in filters]
    if not projects or not any(targets):
        return filters
    if analytics is None:
        reader = _reader(deadline, timeout_ms)
    else:
        reader = TrajectDbSpanReader(
            analytics.client, deadline=deadline, timeout_ms=timeout_ms
        )
    out = []
    for item, target in zip(filters, targets, strict=True):
        if target is None:
            out.append(item)
            continue
        key, config, operator, values = target
        exact = operator in _EXACT
        names = [value for value in values if _as_uuid(value) is None]
        found = {parsed for value in values if exact and (parsed := _as_uuid(value))}
        if names or not exact:
            found |= _renamed_sessions(
                projects, operator, values, max_resolved_ids, deadline
            )
        found |= _stored_sessions(reader, projects, operator, values, max_resolved_ids)
        if exact and len(projects) * len(names) <= _MAX_COMPUTED_IDS:
            found |= {
                str(deterministic_trace_session_id(project_id, name))
                for project_id in projects
                for name in names
            }
        _, aliases = reader.resolve_ids(SESSION_REMAP, found)
        found |= set(aliases)
        if len(found) > max_resolved_ids:
            raise FilterTranslationError(_TOO_MANY)
        out.append(_rewritten(item, key, config, operator, found))
    return out


__all__ = [
    "resolve_external_session_ids",
    "resolve_session_fields",
    "resolve_session_filter_values",
    "session_exists",
]
