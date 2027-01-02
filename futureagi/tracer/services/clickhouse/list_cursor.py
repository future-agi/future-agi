"""Opaque, signed continuation cursors for ClickHouse list endpoints.

The cursor is transport state, not a client-readable contract.  It freezes the
request window and carries the complete last-row ordering tuple.  Every token
is bound to the authenticated tenant scope and the normalized query shape, so
it cannot be replayed for a different project, filter, sort, or page size.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from django.conf import settings
from django.core import signing

# Version 3 deliberately removed ReplacingMergeTree version ceilings.  A
# ceiling is not an MVCC snapshot: after a background merge the older version
# may no longer exist, so a continuation could silently lose a row.  Cursors
# freeze only immutable request bounds and keyset progress. Version 4 also
# invalidates progress computed before explicit custom-source precedence and
# session/user independent-witness fixes: resuming that prefix could skip rows
# that now qualify. This is not a database/projection revision change.
CURSOR_VERSION = 4
CURSOR_SALT = "tracer.clickhouse-list-cursor.v4"
DEFAULT_CURSOR_MAX_AGE_SECONDS = 24 * 60 * 60

# Hours of witness slack a running pagination may carry. The ceiling matches
# FILTER_SELECTOR_TEXT_SEED_WITNESS_SLACK_HOURS's own range; a token outside it
# was not minted by this codec.
MAX_CURSOR_WITNESS_SLACK_HOURS = 168


class ListCursorError(ValueError):
    """A sanitized cursor validation error safe to expose at the API edge."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class ListCursor:
    window_start: datetime
    window_end: datetime
    order: tuple[Any, ...]
    total_rows: int | None = None
    seen_rows: int = 0
    scan_slice_start: datetime | None = None
    scan_slice_end: datetime | None = None
    scan_before_start_time: datetime | None = None
    scan_before_id: Any = None
    # The witness slack the pagination STARTED with, when the read that minted
    # this token had one. ``None`` is the legacy shape - a token minted before
    # this field, or by a lane that has no witness envelope - and resolves to
    # the current runtime setting, which is exactly what those tokens got
    # before. Deliberately NOT a CURSOR_VERSION bump: rejecting live tokens
    # would 400 the grid down to the numbered lane for a field whose absence
    # is already well defined.
    witness_slack_hours: int | None = None


def _utc_datetime(value: datetime, field_name: str) -> datetime:
    """Normalize driver-produced naive UTC values before cursor validation."""

    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _optional_utc_datetime(
    value: datetime | None,
    field_name: str,
) -> datetime | None:
    return None if value is None else _utc_datetime(value, field_name)


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        return {"$datetime": normalized.astimezone(UTC).isoformat()}
    if hasattr(value, "hex") and value.__class__.__name__ == "UUID":
        return str(value)
    if isinstance(value, dict):
        return {
            str(key): _json_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _restore_json_value(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"$datetime"}:
        try:
            return datetime.fromisoformat(str(value["$datetime"]))
        except ValueError as exc:
            raise ListCursorError(
                "invalid_cursor", "The continuation cursor is invalid."
            ) from exc
    if isinstance(value, list):
        return tuple(_restore_json_value(item) for item in value)
    if isinstance(value, dict):
        return {key: _restore_json_value(item) for key, item in value.items()}
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


_FILTER_PRESENTATION_KEYS = frozenset(
    {
        "display_name",
        "displayName",
    }
)


def _deduplicated_sorted_json_values(values: list[Any]) -> list[Any]:
    by_json = {_canonical_json(value): value for value in values}
    return [by_json[key] for key in sorted(by_json)]


def _normalized_filter(item: Any) -> Any:
    if not isinstance(item, dict):
        return _json_value(item)
    normalized = _json_value(item)
    for key in _FILTER_PRESENTATION_KEYS:
        normalized.pop(key, None)
    column_id = normalized.get("column_id", normalized.get("columnId"))
    raw_config = normalized.get("filter_config") or normalized.get("filterConfig") or {}
    canonical_config: dict[str, Any] = {}
    for snake_key, camel_key in (
        ("filter_type", "filterType"),
        ("filter_op", "filterOp"),
        ("filter_value", "filterValue"),
        ("col_type", "colType"),
        ("attribute_value_types", "attributeValueTypes"),
    ):
        if snake_key in raw_config:
            canonical_config[snake_key] = raw_config[snake_key]
        elif camel_key in raw_config:
            canonical_config[snake_key] = raw_config[camel_key]
    config = canonical_config
    # The authenticated principal is semantic for the user-relative filter:
    # it must reach the cache key and the exact worker payload.
    if column_id == "my_annotations":
        user_id = raw_config.get("user_id") or raw_config.get("userId")
        if user_id is not None:
            normalized_user_id = str(user_id).strip()
            if normalized_user_id:
                config["user_id"] = normalized_user_id
    operator = config.get("filter_op") or config.get("filterOp")
    value_key = "filter_value"
    if operator in {"in", "not_in"} and isinstance(config.get(value_key), list):
        values = config[value_key]
        types_key = "attribute_value_types"
        value_types = config.get(types_key)
        if isinstance(value_types, list) and len(value_types) == len(values):
            # Storage provenance is positional. Sort and deduplicate pairs, not
            # values alone, or a mixed typed attribute filter changes meaning.
            pairs = _deduplicated_sorted_json_values(
                [
                    [value, value_type]
                    for value, value_type in zip(values, value_types, strict=True)
                ]
            )
            config[value_key] = [pair[0] for pair in pairs]
            config[types_key] = [pair[1] for pair in pairs]
        else:
            config[value_key] = _deduplicated_sorted_json_values(values)
    canonical_item = {"column_id": column_id, "filter_config": config}
    # These fields affect routing/type interpretation in dashboard and eval
    # query builders, so they are semantic even though they are outside
    # filter_config. Only the human-facing display label is discarded.
    if "source" in normalized:
        canonical_item["source"] = normalized["source"]
    if "output_type" in normalized:
        canonical_item["output_type"] = normalized["output_type"]
    elif "outputType" in normalized:
        canonical_item["output_type"] = normalized["outputType"]
    # The private canonical-root marker (voice calls, eval-task trace
    # selection) turns an observation_type leaf into a root predicate, so an
    # exact worker handed this leaf must see it. Requests cannot carry it:
    # FilterItemField rejects the key.
    if normalized.get("_eval_task_trace_root") is True:
        canonical_item["_eval_task_trace_root"] = True
    return canonical_item


def canonical_filter_leaf(item: Any) -> str:
    """One filter leaf as a cursor binds it: the key ``normalize_filter_conjunction``
    sorts and deduplicates the conjunction by.

    Two leaves a cursor cannot tell apart (the same leaf in another position,
    with another display label, or with its ``in`` values in another order)
    have the same key, so a choice ranked on it is the same for every request
    a cursor admits.
    """

    return _canonical_json(_normalized_filter(item))


def normalize_filter_conjunction(filters: list[Any] | tuple[Any, ...]) -> list[Any]:
    """Canonicalize one AND-conjunction without presentation-only metadata."""

    # Repeated identical leaves are idempotent under conjunction. Removing them
    # keeps cursor/cache identities stable and bounds redundant query predicates.
    by_leaf = {
        canonical_filter_leaf(item): _normalized_filter(item)
        for item in (filters or [])
    }
    return [by_leaf[key] for key in sorted(by_leaf)]


def normalize_cursor_query(query: dict[str, Any]) -> dict[str, Any]:
    """Canonicalize semantically equivalent list query payloads."""

    normalized: dict[str, Any] = {}
    for key, value in query.items():
        if key in {
            "allow_sampled",
            "cursor",
            "cursor_mode",
            # Asks for a hint beside the rows and changes none of them. The
            # trace list asks for it with the first read only.
            "include_skill_links",
            "page",
            "page_number",
        }:
            continue
        if key == "filters":
            normalized[key] = normalize_filter_conjunction(value or [])
        elif key in {"project_ids"} and isinstance(value, (list, tuple)):
            normalized[key] = sorted(str(item) for item in value)
        elif key == "search" and isinstance(value, str):
            normalized[key] = value.strip()
        else:
            normalized[key] = _json_value(value)
    return normalized


def exact_total_explicitly_required(
    request: Any,
    validated_data: dict[str, Any],
    *,
    allow_exact_cursor_lower_bound: bool = False,
) -> bool:
    """Return whether the client explicitly rejected a bounded total.

    ``allow_sampled`` was added after the list APIs were already deployed, so
    older clients omit it.  A complete bounded page is safe to return to those
    clients as long as its lower-bound total is labelled truthfully.  Clients
    that explicitly send ``allow_sampled=false`` retain the strict exact-total
    contract. Trace cursor reads may opt into a lower-bound total because every
    returned row is still exact and ordered and the signed continuation proves
    where the unscanned suffix begins. Other resources may opt in only after
    implementing and exposing the same signed exact-continuation contract.
    """

    query_params = getattr(
        getattr(request, "validated_query_serializer", None),
        "initial_data",
        getattr(request, "query_params", None),
    )
    return (
        query_params is not None
        and "allow_sampled" in query_params
        and validated_data.get("allow_sampled") is False
        and not (
            allow_exact_cursor_lower_bound
            and (validated_data.get("cursor_mode") or validated_data.get("cursor"))
        )
    )


def cursor_scope_for_request(
    request: Any,
    *,
    project_ids: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    """Return stable authentication + tenant identifiers without token secrets."""

    user = getattr(request, "user", None)
    organization = getattr(request, "organization", None) or getattr(
        user, "organization", None
    )
    workspace = getattr(request, "workspace", None)
    auth = getattr(request, "auth", None)
    auth_id = None
    for attr in ("pk", "id", "key_prefix"):
        candidate = getattr(auth, attr, None)
        if candidate not in (None, ""):
            auth_id = str(candidate)
            break
    return {
        "principal_id": str(getattr(user, "pk", None) or getattr(user, "id", "")),
        "auth_type": auth.__class__.__name__ if auth is not None else "session",
        "auth_id": auth_id,
        "organization_id": str(getattr(organization, "pk", "") or ""),
        "workspace_id": str(
            getattr(workspace, "pk", None)
            or getattr(request, "workspace_id", None)
            or getattr(user, "default_workspace_id", None)
            or ""
        ),
        "project_ids": sorted(str(project_id) for project_id in project_ids),
    }


def _max_age_seconds() -> int:
    value = int(
        getattr(
            settings,
            "TRACER_LIST_CURSOR_MAX_AGE_SECONDS",
            DEFAULT_CURSOR_MAX_AGE_SECONDS,
        )
    )
    return max(1, value)


def encode_list_cursor(
    *,
    resource: str,
    scope: dict[str, Any],
    query: dict[str, Any],
    page_size: int,
    window_start: datetime,
    window_end: datetime,
    order: tuple[Any, ...] | list[Any],
    seen_rows: int,
    total_rows: int | None = None,
    scan_slice_start: datetime | None = None,
    scan_slice_end: datetime | None = None,
    scan_before_start_time: datetime | None = None,
    scan_before_id: Any = None,
    witness_slack_hours: int | None = None,
) -> str:
    window_start = _utc_datetime(window_start, "window_start")
    window_end = _utc_datetime(window_end, "window_end")
    scan_slice_start = _optional_utc_datetime(scan_slice_start, "scan_slice_start")
    scan_slice_end = _optional_utc_datetime(scan_slice_end, "scan_slice_end")
    scan_before_start_time = _optional_utc_datetime(
        scan_before_start_time,
        "scan_before_start_time",
    )
    if (
        not resource
        or page_size <= 0
        or window_start >= window_end
        or not order
        or seen_rows < 0
    ):
        raise ValueError("invalid list cursor state")
    if (scan_before_start_time is None) != (scan_before_id is None):
        raise ValueError("invalid list scan checkpoint")
    if scan_slice_end is not None and not (window_start < scan_slice_end <= window_end):
        raise ValueError("invalid list scan checkpoint")
    if scan_slice_start is not None and (
        scan_slice_end is None or not window_start <= scan_slice_start < scan_slice_end
    ):
        raise ValueError("invalid list scan checkpoint")
    if scan_before_start_time is not None and not (
        (scan_slice_start or window_start)
        <= scan_before_start_time
        < (scan_slice_end or window_end)
    ):
        raise ValueError("invalid list scan checkpoint")
    if witness_slack_hours is not None and (
        not isinstance(witness_slack_hours, int)
        or isinstance(witness_slack_hours, bool)
        or not 0 <= witness_slack_hours <= MAX_CURSOR_WITNESS_SLACK_HOURS
    ):
        raise ValueError("invalid list cursor witness slack")
    payload = {
        "v": CURSOR_VERSION,
        "resource": resource,
        "scope": _digest(scope),
        "query": _digest(normalize_cursor_query(query)),
        "page_size": int(page_size),
        "window_start": _json_value(window_start),
        "window_end": _json_value(window_end),
        "order": _json_value(list(order)),
        "total_rows": int(total_rows) if total_rows is not None else None,
        "seen_rows": int(seen_rows),
        "scan_slice_start": _json_value(scan_slice_start),
        "scan_slice_end": _json_value(scan_slice_end),
        "scan_before_start_time": _json_value(scan_before_start_time),
        "scan_before_id": _json_value(scan_before_id),
    }
    if witness_slack_hours is not None:
        # Absent, not null: a caller with no slack to carry must mint the same
        # payload - and therefore the same boundary fingerprint - as before
        # this field existed.
        payload["witness_slack_hours"] = int(witness_slack_hours)
    return signing.dumps(
        payload, key=settings.SECRET_KEY, salt=CURSOR_SALT, compress=True
    )


def list_cursor_boundary_fingerprint(token: str | None) -> str | None:
    """Return a stable, explicit identity for one opaque cursor boundary.

    ``TimestampSigner`` deliberately changes the transport token when the same
    cursor payload is signed at a different time.  Clients must never parse that
    private wire format to decide whether an evicted page replay is consistent,
    so list responses publish this digest of the verified payload separately.
    """

    if token is None:
        return None
    try:
        payload = signing.loads(
            token,
            key=settings.SECRET_KEY,
            salt=CURSOR_SALT,
        )
    except (signing.BadSignature, TypeError, ValueError) as exc:
        raise RuntimeError("generated list cursor could not be verified") from exc
    if not isinstance(payload, dict) or payload.get("v") != CURSOR_VERSION:
        raise RuntimeError("generated list cursor payload is invalid")
    return _digest(payload)


def decode_list_cursor(
    token: str,
    *,
    resource: str,
    scope: dict[str, Any],
    query: dict[str, Any],
    page_size: int,
) -> ListCursor:
    try:
        payload = signing.loads(
            token,
            key=settings.SECRET_KEY,
            salt=CURSOR_SALT,
            max_age=_max_age_seconds(),
        )
    except signing.SignatureExpired as exc:
        raise ListCursorError(
            "cursor_expired", "The continuation cursor has expired."
        ) from exc
    except (signing.BadSignature, TypeError, ValueError) as exc:
        raise ListCursorError(
            "invalid_cursor", "The continuation cursor is invalid."
        ) from exc

    if not isinstance(payload, dict) or payload.get("v") != CURSOR_VERSION:
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    expected = (
        payload.get("resource") == resource
        and payload.get("scope") == _digest(scope)
        and payload.get("query") == _digest(normalize_cursor_query(query))
        and payload.get("page_size") == int(page_size)
    )
    if not expected:
        raise ListCursorError(
            "cursor_mismatch",
            "The continuation cursor does not match this request.",
        )
    try:
        window_start = _restore_json_value(payload["window_start"])
        window_end = _restore_json_value(payload["window_end"])
        order = _restore_json_value(payload["order"])
    except (KeyError, TypeError) as exc:
        raise ListCursorError(
            "invalid_cursor", "The continuation cursor is invalid."
        ) from exc
    if (
        not isinstance(window_start, datetime)
        or not isinstance(window_end, datetime)
        or window_start >= window_end
        or not isinstance(order, tuple)
        or not order
        or not isinstance(payload.get("seen_rows"), int)
        or payload["seen_rows"] < 0
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    # A missing optional lower boundary falls back to the frozen request start
    # when the selector resumes an in-slice keyset. It may rescan but cannot skip.
    scan_slice_start = _restore_json_value(payload.get("scan_slice_start"))
    scan_slice_end = _restore_json_value(payload.get("scan_slice_end"))
    scan_before_start_time = _restore_json_value(payload.get("scan_before_start_time"))
    scan_before_id = _restore_json_value(payload.get("scan_before_id"))
    if scan_slice_end is not None and (
        not isinstance(scan_slice_end, datetime)
        or not window_start < scan_slice_end <= window_end
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    if scan_slice_start is not None and (
        not isinstance(scan_slice_start, datetime)
        or scan_slice_end is None
        or not window_start <= scan_slice_start < scan_slice_end
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    if (scan_before_start_time is None) != (scan_before_id is None):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    witness_slack_hours = payload.get("witness_slack_hours")
    if witness_slack_hours is not None and (
        not isinstance(witness_slack_hours, int)
        or isinstance(witness_slack_hours, bool)
        or not 0 <= witness_slack_hours <= MAX_CURSOR_WITNESS_SLACK_HOURS
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    if scan_before_start_time is not None and (
        not isinstance(scan_before_start_time, datetime)
        or not (scan_slice_start or window_start)
        <= scan_before_start_time
        < (scan_slice_end or window_end)
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    return ListCursor(
        window_start=window_start,
        window_end=window_end,
        order=order,
        total_rows=(
            int(payload["total_rows"])
            if payload.get("total_rows") is not None
            else None
        ),
        seen_rows=payload["seen_rows"],
        scan_slice_start=scan_slice_start,
        scan_slice_end=scan_slice_end,
        scan_before_start_time=scan_before_start_time,
        scan_before_id=scan_before_id,
        witness_slack_hours=witness_slack_hours,
    )


def snapshot_cursor_supported(
    filters: list[dict[str, Any]], *, resource: str, project_ids: Any = None
) -> bool:
    """Whether the bounded compiler supports keyset continuation for filters.

    ``project_ids`` is the request's project scope (one id or several); the
    compiler uses it to decide whether a JSON filter on a promoted content
    key must refuse."""

    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        partition_span_filter_plans,
        partition_trace_filter_plans,
    )
    from tracer.services.trace_bookmarks import is_span_bookmark_filter

    if resource == "observe_spans":
        # The span builder binds this scope after cursor validation. The
        # original filter still participates in the signed query identity.
        filters = [item for item in filters if not is_span_bookmark_filter(item)]

    partition = {
        "observe_traces": partition_trace_filter_plans,
        "observe_spans": partition_span_filter_plans,
    }.get(resource)
    if partition is None:
        raise ValueError("unsupported cursor resource")
    try:
        partition(filters, project_ids=project_ids)
    except (TypeError, ValueError):
        return False
    return True


def bounded_chunk_complete(
    *,
    read_complete: bool,
    cursor_has_more: bool,
    published_rows: int,
) -> bool:
    """Whether a bounded page may be published as a complete public answer.

    A bounded read that exhausted the requested window is complete by
    construction.  An unfinished read is still a complete *chunk* when it
    publishes latest-state classified rows in canonical order beside a signed
    continuation token: the caller receives real results and resumes exactly
    where the scan stopped, so reporting it as degraded would show a query
    failure for a page that exposed no unproven row.

    An unfinished read that proved no row at all is not an answer.  It is a
    scan that ran out of its query or time budget over a prefix of the
    requested window, and calling it complete presents a still-unsearched
    population as an empty one.  Such a chunk keeps the selector's own status
    and error code while still carrying its continuation token.
    """

    if read_complete:
        return True
    return cursor_has_more and published_rows > 0


def cursor_page_metadata(
    *,
    enabled: bool,
    has_more: bool,
    seen_rows: int,
    next_cursor: str | None,
    unseen_row_proven: bool = False,
) -> dict[str, Any]:
    """Build cursor totals, or no cursor contract for a legacy fallback page."""

    if not enabled:
        return {}
    if seen_rows < 0:
        raise ValueError("seen_rows must be non-negative")
    if has_more and not next_cursor:
        raise RuntimeError("cursor page with more rows requires a continuation token")
    return {
        # A scan checkpoint means more search space, not necessarily another
        # matching row. Add the sentinel only when the selector has already
        # classified an extra match beyond the published page.
        "total_rows": seen_rows + (1 if has_more and unseen_row_proven else 0),
        "total_rows_exact": None if has_more else seen_rows,
        "total_rows_is_lower_bound": has_more,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "next_cursor_fingerprint": list_cursor_boundary_fingerprint(next_cursor),
    }


class WitnessSlackBuilder(Protocol):
    """The list builders whose filter-seed witness slack a cursor carries."""

    def filter_seed_witness_slack_hours(self) -> int | None: ...

    def pin_filter_seed_witness_slack_hours(self, hours: int | None) -> None: ...


def read_filter_seed_witness_slack(builder: WitnessSlackBuilder) -> int | None:
    """The witness slack this read used, for its continuation to carry.

    ``None`` for every builder and every request shape that has no witness
    envelope, which keeps their cursors byte-identical to the ones minted
    before the field existed.
    """

    read = getattr(builder, "filter_seed_witness_slack_hours", None)
    return read() if callable(read) else None


def pin_filter_seed_witness_slack(
    builder: WitnessSlackBuilder, cursor_state: ListCursor | None
) -> None:
    """Finish a pagination under the slack its first hop was minted with.

    The slack decides candidacy, so an operator turning the runtime knob
    between two hops of one cursor would move the boundary under a
    half-published page - duplicating rows that stop being candidates and
    losing rows that start being them. A token that carries no slack field is
    passed on as ``None`` and each lane resolves it by what such a token can
    mean there: the short exact-string lane writes its own slack into every
    cursor, so an absent field is a pre-field token and returns to the
    setting; the wide lanes emit no field until the setting is on, so an
    absent field means that chain ran unbounded and finishes unbounded.
    """

    if cursor_state is None:
        return
    pin = getattr(builder, "pin_filter_seed_witness_slack_hours", None)
    if callable(pin):
        pin(cursor_state.witness_slack_hours)


def frozen_window_filter(cursor: ListCursor) -> dict[str, Any]:
    """Return the immutable time bound carried by a live keyset cursor."""

    return {
        "column_id": "start_time",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [cursor.window_start, cursor.window_end],
        },
    }


__all__ = [
    "ListCursor",
    "ListCursorError",
    "bounded_chunk_complete",
    "cursor_page_metadata",
    "cursor_scope_for_request",
    "decode_list_cursor",
    "encode_list_cursor",
    "list_cursor_boundary_fingerprint",
    "frozen_window_filter",
    "normalize_filter_conjunction",
    "normalize_cursor_query",
    "pin_filter_seed_witness_slack",
    "read_filter_seed_witness_slack",
    "snapshot_cursor_supported",
]
