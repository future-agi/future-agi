"""Read-only cursor-paginated live view events selector."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, TypedDict
from uuid import UUID

from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform

from simulate.constants.live_view import (
    SENSITIVE_LISTEN_FIELD_KEYS,
    LiveViewEventType,
)
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessJob,
    TestExecution,
)
from simulate.services.hosted_harness_read_scrub import (
    ReadScrubContext,
    redact_structured_text,
    resolve_job_read_scrub_context,
    scrub_value_for_read,
)

DEFAULT_LIVE_EVENTS_LIMIT = 200
MAX_LIVE_EVENTS_LIMIT = 500
_MAX_CURSOR_SEQUENCE = 2**63 - 1
_MAX_SCENARIO_KEY_LENGTH = 255
_CURSOR_PATTERN = re.compile(r"^(?:0|[1-9][0-9]*)$")
_LIVE_VIEW_EVENT_TYPES: frozenset[str] = frozenset(LiveViewEventType.values)
_CALL_MONITOR_EVENT_TYPE: str = str(LiveViewEventType.CALL_MONITOR)
_FORBIDDEN_LISTEN_KEYS: frozenset[str] = SENSITIVE_LISTEN_FIELD_KEYS


class InvalidLiveEventsCursorError(ValueError):
    """Raised when a live events cursor is malformed or out of range."""


class LiveRunEventItem(TypedDict):
    seq: int
    type: str
    at: str
    scenario_key: str | None
    payload: dict[str, Any]


class LiveRunEventsPage(TypedDict):
    events: list[LiveRunEventItem]
    cursor: str
    has_more: bool


def parse_live_events_cursor(raw_cursor: str | None) -> int:
    """Parse an opaque live events cursor into a non-negative PostgreSQL bigint sequence."""
    if raw_cursor is None or raw_cursor == "":
        return 0
    if not isinstance(raw_cursor, str) or not _CURSOR_PATTERN.fullmatch(raw_cursor):
        raise InvalidLiveEventsCursorError(
            "Cursor must be a non-negative integer string."
        )
    parsed = int(raw_cursor)
    if parsed > _MAX_CURSOR_SEQUENCE:
        raise InvalidLiveEventsCursorError(
            "Cursor exceeds the maximum supported sequence value."
        )
    return parsed


def _workspace_scope_filter(workspace: Any, relation_prefix: str) -> Q:
    prefix = f"{relation_prefix}__" if relation_prefix else ""
    if workspace is None:
        # Missing workspace must fail closed to un-scoped rows only, never org-wide.
        return Q(**{f"{prefix}workspace__isnull": True})
    if getattr(workspace, "is_default", False):
        return (
            Q(**{f"{prefix}workspace": workspace})
            | Q(
                **{
                    f"{prefix}workspace__is_default": True,
                    f"{prefix}workspace__organization_id": workspace.organization_id,
                }
            )
            | Q(**{f"{prefix}workspace__isnull": True})
        )
    return Q(**{f"{prefix}workspace": workspace})


def scoped_live_events_execution(
    *,
    test_execution_id: UUID | str,
    organization: Any,
    workspace: Any,
) -> TestExecution | None:
    """Load one TestExecution scoped to the caller's organization and workspace."""
    if organization is None:
        return None
    if (
        workspace is not None
        and getattr(workspace, "organization_id", None) != organization.id
    ):
        return None
    hosted_job_scope = Q(hosted_harness_job__isnull=True) | (
        Q(
            hosted_harness_job__organization=organization,
            hosted_harness_job__deleted=False,
            hosted_harness_job__verify_of__isnull=True,
        )
        & _workspace_scope_filter(workspace, "hosted_harness_job")
    )
    execution: TestExecution | None = (
        TestExecution.no_workspace_objects.select_related(
            "run_test",
            "hosted_harness_job",
        )
        .filter(
            _workspace_scope_filter(workspace, "run_test"),
            hosted_job_scope,
            id=test_execution_id,
            run_test__organization=organization,
            run_test__deleted=False,
        )
        .first()
    )
    return execution


def _execution_hosted_job(execution: TestExecution) -> HostedHarnessJob | None:
    if "hosted_harness_job" in execution._state.fields_cache:
        cached: HostedHarnessJob | None = execution._state.fields_cache[
            "hosted_harness_job"
        ]
        return cached
    job: HostedHarnessJob | None = HostedHarnessJob.no_workspace_objects.filter(
        test_execution_id=execution.id
    ).first()
    return job


def _empty_page_cursor(after_sequence: int) -> str:
    return str(after_sequence) if after_sequence > 0 else ""


def _format_timestamp(timestamp: datetime) -> str:
    aware = (
        timestamp.astimezone(UTC)
        if timestamp.tzinfo is not None
        else timestamp.replace(tzinfo=UTC)
    )
    return aware.isoformat().replace("+00:00", "Z")


_JSON_SCALAR_TYPES = (str, int, float, bool)


@lru_cache(maxsize=512)
def _is_forbidden_listen_key_str(key: str) -> bool:
    return key.lower().replace("_", "").replace("-", "") in _FORBIDDEN_LISTEN_KEYS


def _is_forbidden_listen_key(key: object) -> bool:
    if type(key) is str:
        return _is_forbidden_listen_key_str(key)
    if not isinstance(key, str):
        return False
    return _is_forbidden_listen_key_str(str(key))


def _strip_listen_keys(value: Any) -> Any:
    value_type = type(value)
    if value is None or value_type in _JSON_SCALAR_TYPES:
        return value
    if value_type is dict or isinstance(value, Mapping):
        changed = False
        cleaned: dict[Any, Any] = {}
        for key, nested in value.items():
            if _is_forbidden_listen_key(key):
                changed = True
                continue
            cleaned_nested = _strip_listen_keys(nested)
            if cleaned_nested is not nested:
                changed = True
            cleaned[key] = cleaned_nested
        return cleaned if changed else value
    if value_type is list or isinstance(value, list):
        changed = False
        cleaned_list = []
        for item in value:
            cleaned_item = _strip_listen_keys(item)
            if cleaned_item is not item:
                changed = True
            cleaned_list.append(cleaned_item)
        return cleaned_list if changed else value
    if isinstance(value, tuple):
        return [_strip_listen_keys(item) for item in value]
    return value


def _sanitize_event_payload(
    event_type: str,
    raw_payload: Any,
    *,
    scrub_ctx: ReadScrubContext | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_payload, dict):
        return {}
    if event_type == _CALL_MONITOR_EVENT_TYPE:
        scenario_key = raw_payload.get("scenario_key")
        provider = raw_payload.get("provider")
        secret_values = scrub_ctx.secret_values if scrub_ctx is not None else ()
        return {
            "scenario_key": (
                redact_structured_text(
                    scenario_key[:_MAX_SCENARIO_KEY_LENGTH], secret_values
                )
                if isinstance(scenario_key, str) and scenario_key
                else None
            ),
            "provider": (
                redact_structured_text(provider, secret_values)
                if isinstance(provider, str)
                else provider
            ),
            "expires_at": raw_payload.get("expires_at"),
            "redacted": True,
        }
    sanitized = _strip_listen_keys(raw_payload)
    if not isinstance(sanitized, dict):
        return {}
    scrubbed = scrub_value_for_read(sanitized, scrub_ctx)
    return scrubbed if isinstance(scrubbed, dict) else {}


def _extract_scenario_key(payload: Mapping[str, Any]) -> str | None:
    raw_key = payload.get("scenario_key")
    if isinstance(raw_key, str) and raw_key:
        return raw_key[:_MAX_SCENARIO_KEY_LENGTH]
    return None


def _project_event_row(
    row: Mapping[str, Any],
    *,
    scrub_ctx: ReadScrubContext | None = None,
) -> LiveRunEventItem:
    event_type = str(row["event_type"])
    payload = _sanitize_event_payload(event_type, row["payload"], scrub_ctx=scrub_ctx)
    return {
        "seq": int(row["live_seq"]),
        "type": event_type,
        "at": _format_timestamp(row["emitted_at"]),
        "scenario_key": _extract_scenario_key(payload),
        "payload": payload,
    }


def list_live_run_events(
    execution: TestExecution,
    *,
    after: str | None = None,
    limit: int = DEFAULT_LIVE_EVENTS_LIMIT,
    scenario_key: str | None = None,
) -> LiveRunEventsPage:
    """Return cursor-paginated live-view events for a run in ascending live_seq order."""
    after_sequence = parse_live_events_cursor(after)
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > MAX_LIVE_EVENTS_LIMIT
    ):
        raise ValueError(
            f"limit must be an integer between 1 and {MAX_LIVE_EVENTS_LIMIT}."
        )
    if scenario_key is not None and (
        not isinstance(scenario_key, str)
        or not scenario_key
        or len(scenario_key) > _MAX_SCENARIO_KEY_LENGTH
    ):
        raise ValueError(
            f"scenario_key must be a non-empty string of at most {_MAX_SCENARIO_KEY_LENGTH} characters."
        )

    job = _execution_hosted_job(execution)
    if job is None:
        return {
            "events": [],
            "cursor": _empty_page_cursor(after_sequence),
            "has_more": False,
        }

    attempt_ids = list(
        HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id)
        .order_by("attempt_number")
        .values_list("id", flat=True)
    )
    if not attempt_ids:
        return {
            "events": [],
            "cursor": _empty_page_cursor(after_sequence),
            "has_more": False,
        }

    attempt_filter: dict[str, Any] = (
        {"attempt_id": attempt_ids[0]}
        if len(attempt_ids) == 1
        else {"attempt_id__in": attempt_ids}
    )
    queryset = HostedHarnessEvent.no_workspace_objects.filter(
        **attempt_filter,
        live_seq__isnull=False,
        live_seq__gt=after_sequence,
        accepted=True,
        event_type__in=_LIVE_VIEW_EVENT_TYPES,
    )
    if scenario_key is not None:
        queryset = queryset.annotate(
            _payload_scenario_key=KeyTextTransform("scenario_key", "payload")
        ).filter(_payload_scenario_key=scenario_key)

    rows = list(
        queryset.order_by("live_seq").values(
            "live_seq",
            "event_type",
            "emitted_at",
            "payload",
        )[: limit + 1]
    )
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    scrub_ctx = resolve_job_read_scrub_context(
        job,
        attempt_id=attempt_ids[-1] if attempt_ids else None,
        has_attempt=bool(attempt_ids),
    )
    events = [_project_event_row(row, scrub_ctx=scrub_ctx) for row in page_rows]
    cursor = str(events[-1]["seq"]) if events else _empty_page_cursor(after_sequence)
    return {
        "events": events,
        "cursor": cursor,
        "has_more": has_more,
    }
