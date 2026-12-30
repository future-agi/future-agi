"""Focused contracts for bounded CH25 attribute discovery/value reads."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import call as mock_call

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from tracer.serializers.observation_span import (
    ObservationAttributeListQuerySerializer,
    ObservationAttributeListResponseSerializer,
)
from tracer.serializers.span_attributes import (
    SpanAttributeDetailResponseSerializer,
    SpanAttributeKeysResponseSerializer,
    SpanAttributeProjectQuerySerializer,
)
from tracer.services.read_deadlines.attribute_cursor_state import (
    ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS,
)
from tracer.services.trajectdb.attribute_reads import (
    ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS,
    ATTRIBUTE_READ_EXPLICIT_SEGMENT,
    ATTRIBUTE_READ_MAX_QUERY_COUNT,
    ATTRIBUTE_READ_MAX_VALUES,
    AttributeCardinalityRead,
    AttributeKeyCursorPageRead,
    AttributeKeyRead,
    AttributeKeyRow,
    AttributeQueryPage,
    AttributeReadMetadata,
    AttributeReadSelector,
    AttributeValueCursorPageRead,
    AttributeValueRead,
    AttributeValueRow,
    IncompleteLatestStateReplay,
    InvalidAttributeKey,
    ReservedAttributeKey,
    V2AttributeQueryExecutor,
    attribute_key_cursor_digest,
    attribute_key_type_cursor_digest,
    attribute_value_cursor_digest,
    merge_read_metadata,
    validate_attribute_key,
)
from tracer.services.read_deadlines.list_cursor import (
    cursor_scope_for_request,
    decode_list_cursor,
)
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.utils.attribute_suggestion_contract import (
    TYPED_STRING_SUGGESTION_MAX_UTF8_BYTES,
)
from tracer.utils.filter_operators import (
    JSON_ARRAY_FILTER_MAX_STRING_UTF8_BYTES,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
PROJECT_A = "c4de3065-12b5-488c-a814-aa1c8e3f856f"
PROJECT_B = "790063cd-bc6a-4ad0-866b-35f11b5bc29b"


@dataclass(frozen=True)
class QueryCall:
    sql: str
    params: dict[str, Any]
    timeout_ms: int
    settings: dict[str, Any]


class RecordingExecutor:
    def __init__(self, responder=None, *, distinct_responder=None):
        self.calls: list[QueryCall] = []
        self.responder = responder or (lambda *_: [])
        self.distinct_responder = distinct_responder

    def execute(self, query, params, *, timeout_ms, settings):
        call = QueryCall(query, dict(params), timeout_ms, dict(settings))
        self.calls.append(call)
        if "distinct_limit" in call.params:
            # Existing physical-cursor fixtures predate the optional temporal
            # proof. Default to its exact overflow sentinel so those tests keep
            # exercising the physical fallback; accelerator-specific tests
            # provide an explicit responder below.
            result = (
                self.distinct_responder(call, len(self.calls))
                if self.distinct_responder is not None
                else [{} for _ in range(call.params["distinct_limit"])]
            )
        else:
            result = self.responder(call, len(self.calls))
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, AttributeQueryPage):
            return result
        return AttributeQueryPage(data=list(result), query_time_ms=1.0)


def _metadata(
    *,
    complete: bool = True,
    error_code: str | None = None,
    sampled: bool = False,
):
    return AttributeReadMetadata(
        query_complete=complete,
        query_status="complete" if complete else "sampled" if sampled else "degraded",
        query_error_code=error_code,
        query_window_start=NOW - timedelta(days=365),
        query_window_end=NOW,
        query_count=2,
    )


def test_attribute_metadata_distinguishes_samples_from_incomplete_reads():
    sampled = _metadata(
        complete=False,
        error_code="sample_limit",
        sampled=True,
    )
    degraded = _metadata(
        complete=False,
        error_code="read_budget_exceeded",
    )

    assert sampled.public_payload()["query_status"] == "sampled"
    assert degraded.public_payload()["query_status"] == "degraded"


def test_retained_attribute_window_start_normalizes_only_datetime_or_none():
    from tracer.views.span_attributes import retained_attribute_window_start

    naive_start = datetime(2025, 8, 1)
    assert retained_attribute_window_start(naive_start, window_end=NOW) == (
        naive_start.replace(tzinfo=UTC)
    )
    assert retained_attribute_window_start(None, window_end=NOW) == (
        NOW - timedelta(microseconds=1)
    )
    with pytest.raises(TypeError, match="must be a datetime or None"):
        retained_attribute_window_start(MagicMock(), window_end=NOW)


def test_merged_attribute_metadata_never_hides_a_degraded_phase():
    exact = _metadata()
    sampled = _metadata(
        complete=False,
        error_code="sample_limit",
        sampled=True,
    )
    degraded = _metadata(
        complete=False,
        error_code="read_budget_exceeded",
    )

    sampled_merge = merge_read_metadata(exact, sampled)
    degraded_merge = merge_read_metadata(sampled, degraded)

    assert sampled_merge.query_status == "sampled"
    assert sampled_merge.query_error_code == "sample_limit"
    assert degraded_merge.query_status == "degraded"
    assert degraded_merge.query_error_code == "read_budget_exceeded"


def test_metadata_merge_never_infers_sampled_from_incomplete_complete_status():
    inconsistent = replace(
        _metadata(complete=False, error_code="query_failed"),
        query_status="complete",
    )

    merged = merge_read_metadata(_metadata(), inconsistent)

    assert merged.query_complete is False
    assert merged.query_status == "degraded"
    assert merged.query_error_code == "query_failed"


def _target_row(
    project_id: str,
    span_id: str,
    *,
    trace_id: str | None = None,
    start_time: datetime | None = None,
    is_deleted: int = 0,
    string: Any = None,
    number: Any = None,
    boolean: Any = None,
    legacy_raw: Any = None,
    latest_version: int = 1,
):
    legacy_text = (
        legacy_raw
        if isinstance(legacy_raw, str)
        else json.dumps(legacy_raw, ensure_ascii=False, separators=(",", ":"))
        if legacy_raw is not None
        else ""
    )
    return {
        "project_id": project_id,
        "id": span_id,
        "start_time": start_time or NOW - timedelta(days=1),
        "is_deleted": is_deleted,
        "trace_id": (
            trace_id if trace_id is not None else f"trace-{project_id}-{span_id}"
        ),
        "trace_session_id": "",
        "parent_span_id": "",
        "string_present": string is not None,
        "string_value": string or "",
        "number_present": number is not None,
        "number_value": number or 0,
        "boolean_present": boolean is not None,
        "boolean_value": boolean or 0,
        "legacy_present": legacy_raw is not None,
        "legacy_value_raw": legacy_text,
        "legacy_value_fingerprint": hashlib.sha256(
            legacy_text.encode("utf-8")
        ).hexdigest(),
        "latest_version": latest_version,
    }


def _distinct_value_group(
    value_type: str,
    value: Any,
    *,
    count: int = 1,
) -> dict[str, Any]:
    return {
        "value_type": value_type,
        "value_string": value if value_type == "string" else "",
        "value_number": value if value_type == "number" else 0,
        "value_boolean": value if value_type == "boolean" else 0,
        "value_json_raw": value if value_type == "json" else "",
        "value_count": count,
    }


def _candidate(
    project_id: str,
    span_id: str,
    *,
    trace_id: str | None = None,
    start_time: datetime | None = None,
    candidate_version: int = 1,
):
    return {
        "project_id": project_id,
        "trace_id": (
            trace_id if trace_id is not None else f"trace-{project_id}-{span_id}"
        ),
        "id": span_id,
        "start_time": start_time or NOW - timedelta(days=1),
        "candidate_version": candidate_version,
    }


def _candidate_key(row: dict[str, Any]) -> tuple[datetime, str, str, str]:
    return (
        row["start_time"],
        str(row["id"]),
        str(row["trace_id"]),
        str(row["project_id"]),
    )


def _keyset_candidate_page(
    rows: list[dict[str, Any]], call: QueryCall
) -> list[dict[str, Any]]:
    """Apply the candidate SQL's physical-identity order to fixture rows."""

    unique = {
        (
            str(row["project_id"]),
            str(row["trace_id"]),
            str(row["id"]),
            row["start_time"],
        ): row
        for row in rows
    }
    ordered = sorted(unique.values(), key=_candidate_key, reverse=True)
    if "candidate_before_start_us" in call.params:
        before = (
            datetime.fromtimestamp(
                call.params["candidate_before_start_us"] / 1_000_000,
                tz=UTC,
            ),
            call.params["candidate_before_id"],
            call.params["candidate_before_trace_id"],
            call.params["candidate_before_project_id"],
        )
        ordered = [row for row in ordered if _candidate_key(row) < before]
    return ordered[: call.params["candidate_limit"]]


def _geometric_slice_widths(
    horizon: timedelta,
    *,
    initial: timedelta,
    maximum: timedelta,
) -> tuple[timedelta, ...]:
    """Return the adjacent widths an empty adaptive cursor should certify."""

    remaining = horizon
    width = initial
    slices = []
    while remaining > timedelta():
        proven = min(width, remaining)
        slices.append(proven)
        remaining -= proven
        width = min(width * 2, maximum)
    return tuple(slices)


def _value_cursor_executor(
    candidates: list[dict[str, Any]],
    value_by_id: dict[str, str],
    *,
    fail_candidate_limit: int | None = None,
    fail_replay_limit: int | None = None,
) -> RecordingExecutor:
    by_id = {str(row["id"]): row for row in candidates}

    def respond(call, _):
        if "segment_start" in call.params:
            candidate_limit = call.params["candidate_limit"] - 1
            if candidate_limit == fail_candidate_limit:
                return ReadDeadlineExceeded("expanded candidate exceeded its budget")
            in_segment = [
                row
                for row in candidates
                if call.params["segment_start"]
                <= row["start_time"]
                < call.params["segment_end"]
            ]
            return _keyset_candidate_page(in_segment, call)
        if len(call.params["candidate_ids_0"]) == fail_replay_limit:
            return ReadDeadlineExceeded("expanded replay exceeded its budget")
        return [
            _target_row(
                PROJECT_A,
                span_id,
                trace_id=by_id[span_id]["trace_id"],
                start_time=by_id[span_id]["start_time"],
                string=value_by_id[span_id],
            )
            for span_id in call.params["candidate_ids_0"]
        ]

    return RecordingExecutor(respond)


class _ProjectScope:
    def __init__(self, project_ids):
        self.project_ids = project_ids

    def values_list(self, *_args, **_kwargs):
        return self.project_ids


def _authenticated_get(path: str, data: dict[str, Any]):
    request = APIRequestFactory().get(path, data)
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    return request


def _direct_pg_read(_deadline, read):
    return read()


@pytest.mark.parametrize("operation", ["keys", "values"])
def test_explicit_temporal_sampling_accepts_value_in_oldest_six_hour_slice(
    operation: str,
):
    window_start = NOW - timedelta(days=7)
    oldest_value_time = window_start + timedelta(minutes=1)
    candidate = _candidate(
        PROJECT_A,
        "oldest-six-hour-value",
        start_time=oldest_value_time,
    )

    def respond(call, _):
        if "segment_start" in call.params:
            return (
                [candidate]
                if call.params["segment_start"]
                <= oldest_value_time
                < call.params["segment_end"]
                else []
            )
        return [
            _target_row(
                PROJECT_A,
                "oldest-six-hour-value",
                start_time=oldest_value_time,
                string="Rechazado",
            )
        ]

    selector = AttributeReadSelector(
        RecordingExecutor(respond),
        now=NOW,
        typed_only=True,
    )
    if operation == "keys":
        read = selector.discover_keys(
            [PROJECT_A],
            exact_key="final_status",
            window_start=window_start,
            window_end=NOW,
        )
        assert read.rows == (AttributeKeyRow("final_status", "string", 1),)
    else:
        read = selector.read_values(
            [PROJECT_A],
            "final_status",
            window_start=window_start,
            window_end=NOW,
        )
        assert read.rows == (AttributeValueRow("Rechazado", "string", 1),)

    assert read.metadata.query_window_start == window_start
    assert read.metadata.query_window_end == NOW


def test_v2_executor_adds_native_read_progress_when_client_supports_it():
    class ProgressClient:
        def execute_read_with_progress(self, query, params, *, timeout_ms, settings):
            return (
                [("ok",)],
                [("value", "String")],
                529.732,
                148_494,
                595_674_646,
            )

        def execute_read(self, *_args, **_kwargs):
            pytest.fail("progress-aware client must use the additive read method")

    page = V2AttributeQueryExecutor(client=ProgressClient()).execute(
        "SELECT 1",
        {},
        timeout_ms=2_500,
        settings={"max_threads": 1},
    )

    assert page == AttributeQueryPage(
        data=[{"value": "ok"}],
        query_time_ms=529.732,
        read_rows=148_494,
        read_bytes=595_674_646,
    )


def test_v2_executor_normalizes_builtin_driver_timeout_to_read_deadline():
    class TimeoutClient:
        def execute_read(self, query, params, *, timeout_ms, settings):
            raise TimeoutError("private driver timeout detail")

    executor = V2AttributeQueryExecutor(client=TimeoutClient())

    with pytest.raises(ReadDeadlineExceeded, match="ClickHouse query timed out"):
        executor.execute(
            "SELECT 1",
            {},
            timeout_ms=100,
            settings={"max_threads": 1},
        )


def test_typed_string_suggestion_cap_retains_key_and_exact_raw_value() -> None:
    at_limit = "é" * (TYPED_STRING_SUGGESTION_MAX_UTF8_BYTES // 2)
    oversized = "z" * (TYPED_STRING_SUGGESTION_MAX_UTF8_BYTES + 1)
    candidate_time = NOW - timedelta(minutes=30)
    candidates = [
        _candidate(PROJECT_A, "at-limit", start_time=candidate_time),
        _candidate(PROJECT_A, "oversized", start_time=candidate_time),
    ]
    latest = [
        _target_row(
            PROJECT_A,
            "at-limit",
            start_time=candidate_time,
            string=at_limit,
        ),
        _target_row(
            PROJECT_A,
            "oversized",
            start_time=candidate_time,
            string=oversized,
        ),
    ]

    def respond(call, _):
        if "segment_start" in call.params:
            return candidates
        return latest

    key_read = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, typed_only=True
    ).discover_keys(
        [PROJECT_A],
        exact_key="payload",
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
    )
    value_read = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, typed_only=True
    ).read_values(
        [PROJECT_A],
        "payload",
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
    )

    assert key_read.rows == (AttributeKeyRow("payload", "string", 2),)
    assert value_read.rows == (AttributeValueRow(at_limit, "string", 1),)
    # The raw typed-map value remains intact for exact user-entered filtering;
    # only the property suggestion consumer applies the size policy.
    assert AttributeReadSelector._decode_target_value(latest[1]) == (
        "string",
        oversized,
    )


def test_typed_only_picker_never_offers_unfilterable_attributes_extra_scalars():
    emitted = False

    def respond(call, _):
        nonlocal emitted
        if "segment_start" in call.params:
            if emitted:
                return []
            emitted = True
            return [_candidate(PROJECT_A, "typed-and-legacy")]
        return [
            {
                "project_id": PROJECT_A,
                "id": "typed-and-legacy",
                "start_time": NOW - timedelta(days=1),
                "is_deleted": 0,
                "trace_id": f"trace-{PROJECT_A}-typed-and-legacy",
                "trace_session_id": "",
                "parent_span_id": "",
                "string_keys": ["final_status"],
                "number_keys": [],
                "boolean_keys": [],
                "attributes_extra": json.dumps({"json_only": "hidden"}),
            }
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor,
        now=NOW,
        typed_only=True,
    ).discover_keys([PROJECT_A])

    assert {(row.key, row.type) for row in read.rows} == {("final_status", "string")}
    candidate_calls = [
        call for call in executor.calls if "segment_start" in call.params
    ]
    assert candidate_calls
    assert all("attributes_extra" not in call.sql for call in candidate_calls)
    assert all("JSONHas" not in call.sql for call in candidate_calls)
    replay = next(call for call in executor.calls if "segment_start" not in call.params)
    assert "attributes_extra" not in replay.sql
    assert "JSONHas" not in replay.sql
    assert "trace_session_id" not in replay.sql
    assert "parent_span_id" not in replay.sql


def test_typed_only_value_picker_ignores_legacy_scalar_and_avoids_json_seed():
    emitted = False

    def respond(call, _):
        nonlocal emitted
        if "segment_start" in call.params:
            if emitted:
                return []
            emitted = True
            return [_candidate(PROJECT_A, "legacy-only")]
        return [_target_row(PROJECT_A, "legacy-only", legacy_raw='"hidden"')]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor,
        now=NOW,
        typed_only=True,
    ).read_values([PROJECT_A], "json_only")

    assert read.rows == ()
    candidate_calls = [
        call for call in executor.calls if "segment_start" in call.params
    ]
    assert candidate_calls
    assert all("JSONHas" not in call.sql for call in candidate_calls)
    assert all("attributes_extra" not in call.sql for call in candidate_calls)
    replay = next(call for call in executor.calls if "segment_start" not in call.params)
    assert "JSONHas" not in replay.sql
    assert "JSONExtractRaw" not in replay.sql
    assert "attributes_extra" not in replay.sql
    assert "trace_session_id" not in replay.sql
    assert "parent_span_id" not in replay.sql


def test_value_search_treats_unicode_like_metacharacters_as_literals():
    emitted = False

    def respond(call, _):
        nonlocal emitted
        if "segment_start" in call.params:
            if emitted:
                return []
            emitted = True
            return [_candidate(PROJECT_A, "literal")]
        return [
            _target_row(
                PROJECT_A,
                "literal",
                string="prefix %_\\路径 suffix",
            )
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(executor, now=NOW).read_values(
        [PROJECT_A], "customer.quote'key", search="%_\\路径"
    )

    assert [row.value for row in read.rows] == ["prefix %_\\路径 suffix"]
    assert all("LIKE" not in call.sql.upper() for call in executor.calls)
    assert all("%_\\路径" not in call.sql for call in executor.calls)
    assert all("customer.quote'key" not in call.sql for call in executor.calls)
    assert all(
        call.params["attribute_key"] == "customer.quote'key"
        for call in executor.calls
        if "attribute_key" in call.params
    )
    certificate = next(
        call for call in executor.calls if "max(_version) AS latest_version" in call.sql
    )
    assert "attribute_key" not in certificate.params
    assert all(
        "attribute_search" not in call.params
        for call in executor.calls
        if "segment_start" in call.params
    )


def test_ascii_value_search_uses_key_only_typed_candidates_and_exact_replay():
    candidate_queries = 0

    def respond(call, _):
        nonlocal candidate_queries
        if "segment_start" in call.params:
            candidate_queries += 1
            return (
                [
                    _candidate(
                        PROJECT_A,
                        "rare-value",
                        start_time=NOW - timedelta(days=250),
                    )
                ]
                if candidate_queries == 5
                else []
            )
        return [
            _target_row(
                PROJECT_A,
                "rare-value",
                start_time=NOW - timedelta(days=250),
                string="prefix NeEdLe%_\\path suffix",
            )
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(executor, now=NOW, typed_only=True).read_values(
        [PROJECT_A],
        "rare.search.key",
        search="needle%_\\path",
    )

    assert [row.value for row in read.rows] == ["prefix NeEdLe%_\\path suffix"]
    candidates = [call for call in executor.calls if "segment_start" in call.params]
    assert len(candidates) == 5
    assert all("attribute_search" not in call.params for call in candidates)
    assert all("positionCaseInsensitiveUTF8" not in call.sql for call in candidates)
    assert all(
        "indexHint(has(mapKeys(attrs_string), %(attribute_key)s))" in call.sql
        and "has(attrs_string.keys, %(attribute_key)s)" in call.sql
        for call in candidates
    )
    assert all("LIKE" not in call.sql.upper() for call in candidates)
    assert all("needle%_\\path" not in call.sql for call in candidates)


def test_filter_value_cursor_page_is_newest_first_and_dedupes_across_pages():
    candidates = [
        _candidate(
            PROJECT_A,
            span_id,
            trace_id=f"trace-{span_id}",
            start_time=NOW - timedelta(minutes=index + 1),
        )
        for index, span_id in enumerate(("new-a", "new-a-2", "new-b", "old-c"))
    ]
    value_by_id = {
        "new-a": "completed",
        "new-a-2": "completed",
        "new-b": "failed",
        "old-c": "queued",
    }
    by_id = {str(row["id"]): row for row in candidates}

    def respond(call, _):
        if "segment_start" in call.params:
            in_segment = [
                row
                for row in candidates
                if call.params["segment_start"]
                <= row["start_time"]
                < call.params["segment_end"]
            ]
            return _keyset_candidate_page(in_segment, call)
        return [
            _target_row(
                PROJECT_A,
                span_id,
                trace_id=by_id[span_id]["trace_id"],
                start_time=by_id[span_id]["start_time"],
                string=value_by_id[span_id],
            )
            for span_id in call.params["candidate_ids_0"]
        ]

    first = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=2,
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
    )

    assert [row.value for row in first.rows] == ["completed", "failed"]
    assert first.metadata.query_complete is True
    assert first.metadata.query_status == "complete"
    assert first.metadata.query_error_code is None
    assert first.has_more is True
    assert first.next_before_identity == (
        PROJECT_A,
        "trace-new-b",
        "new-b",
        NOW - timedelta(minutes=3),
    )

    second_executor = RecordingExecutor(respond)
    second = AttributeReadSelector(
        second_executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=2,
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
        segment_end=first.next_segment_end,
        before_identity=first.next_before_identity,
        seen_value_digests=first.seen_value_digests,
    )

    assert [row.value for row in second.rows] == ["queued"]
    assert "attribute_version_ceiling" not in second_executor.calls[0].params
    assert all(row.value != "completed" for row in second.rows)


def test_filter_value_cursor_pushes_key_and_search_into_candidate_query():
    executor = RecordingExecutor()

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        search="Rechazado",
        # No type pin means a historically mixed key remains queryable across
        # every typed Map and structured JSON overflow representation.
        attribute_type=None,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
    )

    assert read.rows == ()
    assert read.has_more is False
    assert read.browse_status == "exhausted"
    assert 1 < len(executor.calls) < ATTRIBUTE_READ_MAX_QUERY_COUNT
    candidate = executor.calls[0]
    assert "AND (1)" not in candidate.sql
    assert "mapContains(attrs_string, %(attribute_key)s)" in candidate.sql
    assert "mapContains(attrs_number, %(attribute_key)s)" in candidate.sql
    assert "mapContains(attrs_bool, %(attribute_key)s)" in candidate.sql
    assert "JSONHas(attributes_extra, %(attribute_key)s)" in candidate.sql
    assert "positionCaseInsensitiveUTF8" in candidate.sql
    assert candidate.params["attribute_key"] == "final_status"
    assert candidate.params["attribute_search"] == "Rechazado"


def test_filter_value_cursor_search_yields_verified_prefix_without_filling_page():
    candidates = [
        _candidate(
            PROJECT_A,
            f"match-{index}",
            start_time=NOW - timedelta(seconds=index + 1),
        )
        for index in range(3)
    ]
    by_id = {str(row["id"]): row for row in candidates}

    def respond(call, _):
        if "segment_start" in call.params:
            return _keyset_candidate_page(
                [
                    row
                    for row in candidates
                    if call.params["segment_start"]
                    <= row["start_time"]
                    < call.params["segment_end"]
                ],
                call,
            )
        return [
            _target_row(
                PROJECT_A,
                span_id,
                trace_id=by_id[span_id]["trace_id"],
                start_time=by_id[span_id]["start_time"],
                string="Rechazado",
            )
            for span_id in call.params["candidate_ids_0"]
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        search="rechazado",
        attribute_type="string",
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
    )

    assert read.rows == (AttributeValueRow("Rechazado", "string", 3),)
    assert read.metadata.query_complete is True
    assert read.metadata.query_status == "complete"
    assert read.has_more is True
    assert read.browse_status == "continuation"
    assert NOW - timedelta(days=365) < read.next_segment_end < NOW
    assert read.next_segment_start is not None
    assert read.next_before_identity is None
    assert len(executor.calls) < ATTRIBUTE_READ_MAX_QUERY_COUNT
    candidate_call = next(
        call for call in executor.calls if "segment_start" in call.params
    )
    certificate_call = next(
        call for call in executor.calls if "max(_version) AS latest_version" in call.sql
    )
    assert "toUInt64(_version) AS candidate_version" in candidate_call.sql
    assert "attributes_extra" not in certificate_call.sql

    terminal = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        search="rechazado",
        attribute_type="string",
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
        segment_end=read.next_segment_end,
        segment_start=read.next_segment_start,
        seen_value_digests=read.seen_value_digests,
    )
    assert terminal.rows == ()
    assert terminal.has_more is False
    assert terminal.next_segment_end == NOW - timedelta(days=365)


def test_filter_value_cursor_unpinned_splits_mixed_typed_and_json_latest_state():
    candidates = [
        _candidate(
            PROJECT_A,
            span_id,
            trace_id=f"trace-{span_id}",
            start_time=NOW - timedelta(minutes=index + 1),
            candidate_version=version,
        )
        for index, (span_id, version) in enumerate(
            (
                ("typed-string", 7),
                ("json-array", 8),
                ("typed-priority", 9),
                ("cleared-later", 3),
                ("tombstoned", 4),
            )
        )
    ]
    by_id = {str(row["id"]): row for row in candidates}

    def row_for(span_id, **kwargs):
        candidate = by_id[span_id]
        return _target_row(
            PROJECT_A,
            span_id,
            trace_id=candidate["trace_id"],
            start_time=candidate["start_time"],
            **kwargs,
        )

    def respond(call, _):
        if "segment_start" in call.params:
            in_segment = [
                candidate
                for candidate in candidates
                if call.params["segment_start"]
                <= candidate["start_time"]
                < call.params["segment_end"]
            ]
            return _keyset_candidate_page(in_segment, call)
        requested_ids = call.params["candidate_ids_0"]
        if "max(_version) AS latest_version" in call.sql:
            latest = {
                "typed-string": (7, 0),
                "json-array": (8, 0),
                "typed-priority": (9, 0),
                "cleared-later": (4, 0),
                "tombstoned": (4, 1),
            }
            return [
                row_for(
                    span_id,
                    latest_version=latest[span_id][0],
                    is_deleted=latest[span_id][1],
                )
                # GROUP BY result order is unspecified. Reverse it to prove
                # candidate/cursor order is restored before dedupe.
                for span_id in reversed(requested_ids)
            ]
        if "legacy_value_raw" in call.sql:
            return [
                row_for(
                    "json-array",
                    legacy_raw=json.dumps(["assistant", "user"]),
                )
                for span_id in requested_ids
                if span_id == "json-array"
            ]
        rows = {
            # A typed key has priority over a duplicate JSON representation,
            # so this identity must not enter the JSON hydration lane.
            "typed-priority": row_for("typed-priority", number=42),
            "json-array": row_for("json-array"),
            "typed-string": row_for("typed-string", string="completed"),
        }
        return [rows[span_id] for span_id in requested_ids if span_id in rows]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "mixed.attribute",
        page_size=10,
        attribute_type=None,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
    )

    assert read.rows == (
        AttributeValueRow("completed", "string", 1),
        AttributeValueRow("assistant", "array", 1),
        AttributeValueRow("user", "array", 1),
        AttributeValueRow(42.0, "number", 1),
    )
    assert read.metadata.query_complete is True
    assert read.browse_status == "exhausted"
    assert len(executor.calls) > 4
    json_hydration_call = next(
        call
        for call in executor.calls
        if "tupleElement(latest_state, 3) AS legacy_value_raw" in call.sql
    )
    assert "AS legacy_value_fingerprint" in json_hydration_call.sql
    assert all(
        "tupleElement(latest_state, 13) AS legacy_value_raw" not in call.sql
        for call in executor.calls
    )


def test_filter_value_cursor_empty_retained_window_terminates_without_loop():
    executor = RecordingExecutor()
    retained_start = NOW - timedelta(days=365)

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "missing.attribute",
        page_size=10,
        window_start=retained_start,
        window_end=NOW,
    )

    candidate_calls = [
        call for call in executor.calls if "segment_start" in call.params
    ]
    assert read.rows == ()
    assert read.has_more is False
    assert read.browse_status == "exhausted"
    assert read.next_segment_end == retained_start
    assert read.next_before_identity is None
    assert read.next_resume_identity is None
    assert len(candidate_calls) < ATTRIBUTE_READ_MAX_QUERY_COUNT
    assert all(
        newer.params["segment_start"] == older.params["segment_end"]
        for newer, older in zip(candidate_calls, candidate_calls[1:], strict=False)
    )


def test_filter_value_cursor_wide_probe_failure_returns_prior_exact_progress():
    failed_wide_end = None

    def respond(call, _):
        nonlocal failed_wide_end
        if "segment_start" not in call.params:
            raise AssertionError("empty candidate pages must not hydrate")
        width = call.params["segment_end"] - call.params["segment_start"]
        if failed_wide_end is None and width > ATTRIBUTE_READ_EXPLICIT_SEGMENT:
            failed_wide_end = call.params["segment_end"]
            return ReadDeadlineExceeded("speculative wide probe exceeded budget")
        return []

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "sparse.attribute",
        page_size=10,
        window_start=NOW - timedelta(days=3),
        window_end=NOW,
    )

    failed_call = executor.calls[-1]
    assert failed_call.params["segment_end"] == failed_wide_end
    assert (
        failed_call.params["segment_end"] - failed_call.params["segment_start"]
        > ATTRIBUTE_READ_EXPLICIT_SEGMENT
    )
    assert read.next_segment_end == failed_wide_end
    assert read.has_more is True
    assert read.browse_status == "continuation"


def test_filter_value_cursor_widened_checkpoint_is_monotonic_and_unique():
    old_time = NOW - timedelta(days=40)
    candidates = [
        _candidate(
            PROJECT_A,
            span_id,
            trace_id=f"trace-{span_id}",
            start_time=old_time,
        )
        for span_id in ("z-newest", "y-older")
    ]
    value_by_id = {"z-newest": "newest", "y-older": "older"}

    def respond(call, _):
        if "segment_start" in call.params:
            in_segment = [
                row
                for row in candidates
                if call.params["segment_start"]
                <= row["start_time"]
                < call.params["segment_end"]
            ]
            return _keyset_candidate_page(in_segment, call)
        return [
            _target_row(
                PROJECT_A,
                span_id,
                trace_id=f"trace-{span_id}",
                start_time=old_time,
                string=value_by_id[span_id],
            )
            for span_id in call.params["candidate_ids_0"]
        ]

    first = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "sparse.attribute",
        page_size=1,
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
    )
    second = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "sparse.attribute",
        page_size=1,
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
        segment_end=first.next_segment_end,
        before_identity=first.next_before_identity,
        seen_value_digests=first.seen_value_digests,
    )

    assert [row.value for row in first.rows] == ["newest"]
    assert [row.value for row in second.rows] == ["older"]
    assert first.next_segment_end == old_time + ATTRIBUTE_READ_EXPLICIT_SEGMENT
    assert second.next_segment_end == first.next_segment_end
    assert first.next_before_identity is not None
    assert second.next_before_identity is not None
    assert second.next_before_identity < first.next_before_identity
    assert set(first.seen_value_digests).isdisjoint(
        set(second.seen_value_digests[len(first.seen_value_digests) :])
    )


def test_filter_value_cursor_keeps_microsecond_rows_in_adjacent_segments():
    """A driver-coerced second boundary must not poison the next keyset page."""

    old_second = NOW - timedelta(days=40)
    candidates = [
        _candidate(
            PROJECT_A,
            span_id,
            trace_id=f"trace-{span_id}",
            start_time=old_second.replace(microsecond=microsecond),
        )
        for span_id, microsecond in (
            ("newest", 566_461),
            ("middle", 539_436),
            ("oldest", 500_000),
        )
    ]
    values = {str(row["id"]): str(row["id"]) for row in candidates}
    by_id = {str(row["id"]): row for row in candidates}

    def respond(call, _):
        if "segment_start" in call.params:
            # Model the production failure mode: an untyped datetime bound is
            # coerced to whole seconds, while an integer DateTime64 bound keeps
            # the selector's exact half-open segment.
            exact_bounds = "fromUnixTimestamp64Micro" in call.sql
            if exact_bounds:
                segment_start = datetime.fromtimestamp(
                    call.params["segment_start_us"] / 1_000_000,
                    tz=UTC,
                )
                segment_end = datetime.fromtimestamp(
                    call.params["segment_end_us"] / 1_000_000,
                    tz=UTC,
                )
            else:
                segment_start = call.params["segment_start"].replace(microsecond=0)
                segment_end = call.params["segment_end"].replace(microsecond=0)
            in_segment = [
                row
                for row in candidates
                if segment_start <= row["start_time"] < segment_end
            ]
            return _keyset_candidate_page(in_segment, call)
        return [
            _target_row(
                PROJECT_A,
                span_id,
                trace_id=by_id[span_id]["trace_id"],
                start_time=by_id[span_id]["start_time"],
                string=values[span_id],
            )
            for span_id in call.params["candidate_ids_0"]
        ]

    reads = []
    cursor: dict[str, Any] = {}
    for _ in range(3):
        executor = RecordingExecutor(respond)
        read = AttributeReadSelector(
            executor, now=NOW, json_attribute_mode="arrays"
        ).read_value_cursor_page(
            [PROJECT_A],
            "fi.span.kind",
            page_size=1,
            window_start=NOW - timedelta(days=365),
            window_end=NOW,
            **cursor,
        )
        candidate_calls = [
            call for call in executor.calls if "segment_start" in call.params
        ]
        assert candidate_calls
        assert all(
            "fromUnixTimestamp64Micro(%(segment_start_us)s)" in call.sql
            and "fromUnixTimestamp64Micro(%(segment_end_us)s)" in call.sql
            for call in candidate_calls
        )
        reads.append(read)
        cursor = {
            "segment_end": read.next_segment_end,
            "before_identity": read.next_before_identity,
            "resume_identity": read.next_resume_identity,
            "resume_member_offset": read.next_resume_member_offset,
            "seen_value_digests": read.seen_value_digests,
        }

    assert [[row.value for row in read.rows] for read in reads] == [
        ["newest"],
        ["middle"],
        ["oldest"],
    ]
    assert len({read.next_before_identity for read in reads}) == 3


def test_filter_value_cursor_recovers_poisoned_before_boundary_without_skip():
    checkpoint_time = (NOW - timedelta(days=40)).replace(microsecond=566_461)
    checkpoint = _candidate(
        PROJECT_A,
        "z-checkpoint",
        trace_id="trace-checkpoint",
        start_time=checkpoint_time,
    )
    same_time_lower_id = _candidate(
        PROJECT_A,
        "a-same-time",
        trace_id="trace-same-time",
        start_time=checkpoint_time,
    )
    adjacent_older = _candidate(
        PROJECT_A,
        "older-by-one-microsecond",
        trace_id="trace-adjacent-older",
        start_time=checkpoint_time - timedelta(microseconds=1),
    )
    candidates = [checkpoint, same_time_lower_id, adjacent_older]
    values = {str(row["id"]): str(row["id"]) for row in candidates}
    poisoned_segment_end = (
        checkpoint_time + ATTRIBUTE_READ_EXPLICIT_SEGMENT + timedelta(microseconds=27)
    )
    cursor = {
        "segment_end": poisoned_segment_end,
        "before_identity": (
            PROJECT_A,
            str(checkpoint["trace_id"]),
            str(checkpoint["id"]),
            checkpoint_time,
        ),
        "seen_value_digests": (
            attribute_value_cursor_digest("string", values["z-checkpoint"]),
        ),
    }

    reads = []
    for _ in range(2):
        executor = _value_cursor_executor(candidates, values)
        read = AttributeReadSelector(
            executor, now=NOW, json_attribute_mode="arrays"
        ).read_value_cursor_page(
            [PROJECT_A],
            "fi.span.kind",
            page_size=1,
            window_start=NOW - timedelta(days=365),
            window_end=NOW,
            **cursor,
        )
        reads.append(read)
        cursor = {
            "segment_end": read.next_segment_end,
            "before_identity": read.next_before_identity,
            "resume_identity": read.next_resume_identity,
            "resume_member_offset": read.next_resume_member_offset,
            "seen_value_digests": read.seen_value_digests,
        }

    assert [[row.value for row in read.rows] for read in reads] == [
        ["a-same-time"],
        ["older-by-one-microsecond"],
    ]
    assert reads[0].next_segment_end == (
        checkpoint_time + ATTRIBUTE_READ_EXPLICIT_SEGMENT
    )
    assert reads[0].next_before_identity is not None
    assert reads[0].next_before_identity[3] == checkpoint_time
    assert reads[1].next_before_identity is not None
    assert reads[1].next_before_identity[3] == (
        checkpoint_time - timedelta(microseconds=1)
    )


def test_filter_value_cursor_recovers_poisoned_resume_array_boundary():
    checkpoint_time = (NOW - timedelta(days=40)).replace(microsecond=566_461)
    resume_identity = (
        PROJECT_A,
        "trace-resume",
        "z-resume-array",
        checkpoint_time,
    )
    same_time_lower_id = _candidate(
        PROJECT_A,
        "a-same-time-after-array",
        trace_id="trace-same-time-after-array",
        start_time=checkpoint_time,
    )
    by_id = {str(same_time_lower_id["id"]): same_time_lower_id}

    def respond(call, _):
        if "segment_start" in call.params:
            in_segment = (
                [same_time_lower_id]
                if call.params["segment_start"]
                <= same_time_lower_id["start_time"]
                < call.params["segment_end"]
                else []
            )
            return _keyset_candidate_page(in_segment, call)
        rows = []
        for span_id in call.params["candidate_ids_0"]:
            if span_id == resume_identity[2]:
                rows.append(
                    _target_row(
                        PROJECT_A,
                        span_id,
                        trace_id=resume_identity[1],
                        start_time=checkpoint_time,
                        legacy_raw=json.dumps(
                            ("prior", "remaining-first", "remaining-second")
                        ),
                    )
                )
            else:
                candidate = by_id[span_id]
                rows.append(
                    _target_row(
                        PROJECT_A,
                        span_id,
                        trace_id=str(candidate["trace_id"]),
                        start_time=candidate["start_time"],
                        string=span_id,
                    )
                )
        return rows

    poisoned_segment_end = (
        checkpoint_time + ATTRIBUTE_READ_EXPLICIT_SEGMENT + timedelta(microseconds=27)
    )
    first = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "fi.span.kind",
        page_size=1,
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
        segment_end=poisoned_segment_end,
        resume_identity=resume_identity,
        resume_member_offset=1,
        seen_value_digests=(attribute_value_cursor_digest("array", "prior"),),
    )
    second = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "fi.span.kind",
        page_size=1,
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
        segment_end=first.next_segment_end,
        before_identity=first.next_before_identity,
        resume_identity=first.next_resume_identity,
        resume_member_offset=first.next_resume_member_offset,
        seen_value_digests=first.seen_value_digests,
    )
    third = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "fi.span.kind",
        page_size=1,
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
        segment_end=second.next_segment_end,
        before_identity=second.next_before_identity,
        resume_identity=second.next_resume_identity,
        resume_member_offset=second.next_resume_member_offset,
        seen_value_digests=second.seen_value_digests,
    )

    assert [row.value for row in first.rows] == ["remaining-first"]
    assert first.next_segment_end == checkpoint_time + ATTRIBUTE_READ_EXPLICIT_SEGMENT
    assert first.next_resume_identity == resume_identity
    assert first.next_resume_member_offset > ATTRIBUTE_READ_MAX_VALUES + 1
    assert first.next_before_identity is None
    assert [row.value for row in second.rows] == ["remaining-second"]
    assert second.next_resume_identity is None
    assert second.next_before_identity == resume_identity
    assert [row.value for row in third.rows] == ["a-same-time-after-array"]
    assert third.next_before_identity is not None
    assert third.next_before_identity[3] == checkpoint_time


def test_filter_value_cursor_duplicate_only_page_reaches_older_unique_value():
    duplicate_value = "completed"
    unique_value = "older-unique"
    candidates = [
        _candidate(
            PROJECT_A,
            f"duplicate-{index:04d}",
            start_time=NOW - timedelta(seconds=index + 1),
        )
        for index in range(1_000)
    ]
    candidates.append(
        _candidate(
            PROJECT_A,
            "older-unique",
            start_time=NOW - timedelta(seconds=1_001),
        )
    )
    value_by_id = {
        str(row["id"]): (
            unique_value if row["id"] == "older-unique" else duplicate_value
        )
        for row in candidates
    }
    executor = _value_cursor_executor(candidates, value_by_id)
    duplicate_digest = attribute_value_cursor_digest("string", duplicate_value)

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=10,
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
        seen_value_digests=(duplicate_digest,),
    )

    candidate_limits = [
        call.params["candidate_limit"] - 1
        for call in executor.calls
        if "segment_start" in call.params
    ]
    assert read.rows == (AttributeValueRow(unique_value, "string", 1),)
    assert read.seen_value_digests == (
        duplicate_digest,
        attribute_value_cursor_digest("string", unique_value),
    )
    assert read.metadata.query_count == 16
    assert candidate_limits == [64, 128, 256, 512, 512]
    assert read.has_more is True
    assert read.browse_status == "continuation"


def test_filter_value_cursor_duplicate_only_page_reaches_terminal_exhaustion():
    duplicate_value = "completed"
    candidates = [
        _candidate(
            PROJECT_A,
            f"duplicate-{index:04d}",
            start_time=NOW - timedelta(seconds=index + 1),
        )
        for index in range(1_000)
    ]
    executor = _value_cursor_executor(
        candidates,
        {str(row["id"]): duplicate_value for row in candidates},
    )

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=10,
        window_start=NOW - ATTRIBUTE_READ_EXPLICIT_SEGMENT,
        window_end=NOW,
        seen_value_digests=(attribute_value_cursor_digest("string", duplicate_value),),
    )

    candidate_limits = [
        call.params["candidate_limit"] - 1
        for call in executor.calls
        if "segment_start" in call.params
    ]
    assert read.rows == ()
    assert read.has_more is False
    assert read.browse_status == "exhausted"
    assert read.next_segment_end == NOW - ATTRIBUTE_READ_EXPLICIT_SEGMENT
    assert read.next_before_identity is None
    assert read.metadata.query_count == 16
    assert candidate_limits == [64, 128, 256, 512, 512]


def test_filter_value_cursor_first_page_does_not_use_temporal_distinct_proof():
    executor = RecordingExecutor(
        distinct_responder=lambda *_args: pytest.fail(
            "page one must not issue a temporal distinct proof"
        )
    )

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
    )

    assert read.browse_status == "exhausted"
    assert all("distinct_limit" not in call.params for call in executor.calls)


def test_filter_value_cursor_typed_search_distinct_exhausts_seen_matches():
    seen_value = "Rechazado"
    seen_digest = attribute_value_cursor_digest("string", seen_value)
    executor = RecordingExecutor(
        lambda *_args: pytest.fail(
            "a complete typed searched proof must not re-enter the physical walk"
        ),
        distinct_responder=lambda *_args: [
            _distinct_value_group("string", seen_value, count=50_000)
        ],
    )

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        window_start=NOW - timedelta(minutes=2),
        window_end=NOW,
        seen_value_digests=(seen_digest,),
        search="rEcHaZ",
        attribute_type="string",
    )

    distinct_calls = [
        call for call in executor.calls if "distinct_limit" in call.params
    ]
    assert read.rows == ()
    assert read.has_more is False
    assert read.browse_status == "exhausted"
    assert read.next_segment_end == NOW - timedelta(minutes=2)
    assert distinct_calls
    assert all(
        call.params["distinct_attribute_type"] == "string"
        and call.params["distinct_attribute_search"] == "rEcHaZ"
        for call in distinct_calls
    )
    sql = distinct_calls[0].sql
    assert "SELECT DISTINCT" in sql
    assert sql.count("FROM spans AS raw_source") == 1
    assert "ARRAY JOIN" not in sql
    assert "positionCaseInsensitiveUTF8(" in sql
    assert "length(attrs_string[%(attribute_key)s]) !=" in sql
    assert "argMax(" not in sql
    assert sql.count("indexHint(has(mapKeys(attrs_string)") == 1


def test_filter_value_cursor_unpinned_search_distinct_exhausts_seen_typed_match():
    seen_value = "Rechazado"
    executor = RecordingExecutor(
        lambda *_args: pytest.fail(
            "a complete unpinned searched proof must not re-enter the physical walk"
        ),
        distinct_responder=lambda *_args: [
            _distinct_value_group("string", seen_value, count=50_000)
        ],
    )

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        window_start=NOW - timedelta(minutes=2),
        window_end=NOW,
        seen_value_digests=(attribute_value_cursor_digest("string", seen_value),),
        search="rechazado",
    )

    assert read.rows == ()
    assert read.browse_status == "exhausted"
    assert all(
        call.params["distinct_attribute_type"] == ""
        and call.params["distinct_attribute_search"] == "rechazado"
        for call in executor.calls
    )
    sql = executor.calls[0].sql
    assert "'string'" in sql
    assert "'number'" in sql
    assert "'boolean'" in sql
    assert "'json'" in sql


def test_filter_value_cursor_unpinned_search_proof_uses_array_member_semantics():
    raw_array = json.dumps(["Rechazado", "Approved"])
    executor = RecordingExecutor(
        lambda *_args: pytest.fail(
            "an unseen nonmatching array member must not force physical fallback"
        ),
        distinct_responder=lambda *_args: [
            _distinct_value_group("json", raw_array, count=10_000)
        ],
    )

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        window_start=NOW - timedelta(minutes=2),
        window_end=NOW,
        seen_value_digests=(attribute_value_cursor_digest("array", "Rechazado"),),
        search="rechazado",
    )

    call = executor.calls[0]
    assert read.rows == ()
    assert read.browse_status == "exhausted"
    assert "JSONExtractRaw(attributes_extra" in call.sql
    assert "JSONHas(attributes_extra" in call.sql


def test_filter_value_cursor_raw_stale_seen_match_is_safe_to_skip():
    """A stale raw value may over-admit, but a known digest remains skippable."""

    seen_value = "Rechazado"
    executor = RecordingExecutor(
        lambda *_args: pytest.fail(
            "a stale raw match already in the vocabulary must not fallback"
        ),
        distinct_responder=lambda *_args: [_distinct_value_group("string", seen_value)],
    )

    read = AttributeReadSelector(executor, now=NOW).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        window_start=NOW - timedelta(minutes=2),
        window_end=NOW,
        seen_value_digests=(attribute_value_cursor_digest("string", seen_value),),
        search="rechazado",
        attribute_type="string",
    )

    assert read.rows == ()
    assert read.has_more is False
    assert all("distinct_limit" in call.params for call in executor.calls)


def test_filter_value_cursor_unpinned_search_unseen_array_match_is_not_skipped():
    checkpoint_time = NOW - timedelta(minutes=1)
    before_identity = (
        PROJECT_A,
        "trace-z",
        "z-checkpoint",
        checkpoint_time,
    )
    candidate = _candidate(
        PROJECT_A,
        "a-lower-same-time",
        trace_id="trace-a",
        start_time=checkpoint_time,
    )
    raw_array = json.dumps(["Rechazado - manual review", "Approved"])

    def respond(call, _call_number):
        if "segment_start" in call.params:
            rows = (
                [candidate]
                if call.params["segment_start"]
                <= checkpoint_time
                < call.params["segment_end"]
                else []
            )
            return _keyset_candidate_page(rows, call)
        return [
            _target_row(
                PROJECT_A,
                str(candidate["id"]),
                trace_id=str(candidate["trace_id"]),
                start_time=checkpoint_time,
                legacy_raw=raw_array,
            )
        ]

    executor = RecordingExecutor(
        respond,
        distinct_responder=lambda *_args: [_distinct_value_group("json", raw_array)],
    )
    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
        before_identity=before_identity,
        seen_value_digests=(attribute_value_cursor_digest("array", "Rechazado"),),
        search="rechazado",
    )

    candidate_call = next(
        call for call in executor.calls if "segment_start" in call.params
    )
    assert candidate_call.params["candidate_before_id"] == before_identity[2]
    assert read.rows == (AttributeValueRow("Rechazado - manual review", "array", 1),)


def test_filter_value_cursor_temporal_distinct_minimum_failure_keeps_original_frontier():
    candidate = _candidate(
        PROJECT_A,
        "newest-unique",
        start_time=NOW - timedelta(minutes=1),
    )
    executor = _value_cursor_executor(
        [candidate],
        {str(candidate["id"]): "queued"},
    )
    executor.distinct_responder = lambda *_args: ReadDeadlineExceeded(
        "all speculative widths exceeded budget"
    )

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
        seen_value_digests=(attribute_value_cursor_digest("string", "completed"),),
    )

    candidate_call = next(
        call for call in executor.calls if "segment_start" in call.params
    )
    assert candidate_call.params["segment_end"] == NOW
    assert read.rows == (AttributeValueRow("queued", "string", 1),)


def test_filter_value_cursor_temporal_distinct_array_overflow_falls_back_without_skip():
    array_members = [f"member-{index}" for index in range(501)]
    candidate = _candidate(
        PROJECT_A,
        "typed-after-array-overflow",
        start_time=NOW - timedelta(minutes=1),
    )
    executor = _value_cursor_executor(
        [candidate],
        {str(candidate["id"]): "queued"},
    )
    executor.distinct_responder = lambda *_args: [
        _distinct_value_group("json", json.dumps(array_members))
    ]

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
        seen_value_digests=tuple(
            attribute_value_cursor_digest("array", member) for member in array_members
        ),
    )

    candidate_call = next(
        call for call in executor.calls if "segment_start" in call.params
    )
    assert candidate_call.params["segment_end"] == NOW
    assert read.rows == (AttributeValueRow("queued", "string", 1),)


def test_filter_value_cursor_temporal_distinct_string_budget_falls_back_without_skip():
    array_members = [
        f"{index:02d}" + "x" * (JSON_ARRAY_FILTER_MAX_STRING_UTF8_BYTES - 2)
        for index in range(17)
    ]
    candidate = _candidate(
        PROJECT_A,
        "typed-after-array-byte-boundary",
        start_time=NOW - timedelta(minutes=1),
    )
    executor = _value_cursor_executor(
        [candidate],
        {str(candidate["id"]): "queued"},
    )
    executor.distinct_responder = lambda *_args: [
        _distinct_value_group("json", json.dumps(array_members))
    ]

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
        seen_value_digests=tuple(
            attribute_value_cursor_digest("array", member)
            for member in array_members[:16]
        ),
    )

    candidate_call = next(
        call for call in executor.calls if "segment_start" in call.params
    )
    assert candidate_call.params["segment_end"] == NOW
    assert read.rows == (AttributeValueRow("queued", "string", 1),)


def test_filter_value_cursor_temporal_distinct_huge_array_never_materializes_proof():
    candidate = _candidate(
        PROJECT_A,
        "typed-after-huge-array-proof",
        start_time=NOW - timedelta(minutes=1),
    )
    executor = _value_cursor_executor(
        [candidate],
        {str(candidate["id"]): "queued"},
    )
    huge_raw_array = '["' + ("x" * (300 * 1024)) + '"]'
    executor.distinct_responder = lambda *_args: [
        _distinct_value_group("json", huge_raw_array)
    ]

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "call.status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
        seen_value_digests=(attribute_value_cursor_digest("string", "completed"),),
    )

    assert any("segment_start" in call.params for call in executor.calls)
    assert read.rows == (AttributeValueRow("queued", "string", 1),)


def test_filter_value_cursor_temporal_distinct_programming_error_is_not_degraded():
    executor = RecordingExecutor(
        distinct_responder=lambda *_args: RuntimeError("invalid distinct SQL")
    )

    with pytest.raises(RuntimeError, match="invalid distinct SQL"):
        AttributeReadSelector(
            executor, now=NOW, json_attribute_mode="arrays"
        ).read_value_cursor_page(
            [PROJECT_A],
            "call.status",
            page_size=10,
            window_start=NOW - timedelta(hours=1),
            window_end=NOW,
            seen_value_digests=(attribute_value_cursor_digest("string", "completed"),),
        )

    assert len(executor.calls) == 1


def test_filter_value_cursor_exhausts_frozen_window_after_tracking_prefix_is_full():
    seen = tuple(
        attribute_value_cursor_digest("string", f"prior-{index}")
        for index in range(ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS)
    )
    executor = RecordingExecutor()

    read = AttributeReadSelector(
        executor, now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
        seen_value_digests=seen,
    )

    assert read.rows == ()
    assert read.has_more is False
    assert read.browse_status == "exhausted"
    assert read.seen_value_digests == seen
    assert read.metadata.query_complete is True
    assert len(executor.calls) == 2


def test_filter_value_cursor_tracks_and_continues_post_threshold_page():
    candidates = [
        _candidate(
            PROJECT_A,
            f"post-cap-{index}",
            trace_id=f"trace-post-cap-{index}",
            start_time=NOW - timedelta(minutes=index + 1),
        )
        for index in range(2)
    ]
    by_id = {str(row["id"]): row for row in candidates}

    def respond(call, _):
        if "segment_start" in call.params:
            in_segment = [
                row
                for row in candidates
                if call.params["segment_start"]
                <= row["start_time"]
                < call.params["segment_end"]
            ]
            return _keyset_candidate_page(in_segment, call)
        return [
            _target_row(
                PROJECT_A,
                span_id,
                trace_id=by_id[span_id]["trace_id"],
                start_time=by_id[span_id]["start_time"],
                string="repeated-after-cap",
            )
            for span_id in call.params["candidate_ids_0"]
        ]

    seen = tuple(
        attribute_value_cursor_digest("string", f"prior-{index}")
        for index in range(ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS)
    )
    first = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=1,
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
        seen_value_digests=seen,
    )
    assert [row.value for row in first.rows] == ["repeated-after-cap"]
    emitted_digest = attribute_value_cursor_digest("string", "repeated-after-cap")
    assert first.seen_value_digests == (*seen, emitted_digest)
    assert first.appended_value_digests == (emitted_digest,)
    assert first.seen_value_count == ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS + 1
    assert first.next_before_identity == (
        PROJECT_A,
        "trace-post-cap-0",
        "post-cap-0",
        NOW - timedelta(minutes=1),
    )
    assert first.has_more is True
    assert first.browse_status == "continuation"


def test_filter_value_cursor_adaptive_segment_must_contain_checkpoint():
    checkpoint = (
        PROJECT_A,
        "trace-before-adaptive-segment",
        "span-before-adaptive-segment",
        NOW - timedelta(minutes=10),
    )

    with pytest.raises(ValueError, match="invalid filter-value physical cursor"):
        AttributeReadSelector(RecordingExecutor(), now=NOW).read_value_cursor_page(
            [PROJECT_A],
            "final_status",
            page_size=10,
            window_start=NOW - timedelta(days=1),
            window_end=NOW,
            segment_start=NOW - timedelta(minutes=5),
            before_identity=checkpoint,
        )


def test_filter_value_cursor_four_second_wall_never_skips_unproven_frontier():
    class ManualClock:
        value = 100.0

        def __call__(self):
            return self.value

    clock = ManualClock()

    def respond(_call, _):
        clock.value += 4.1
        return ReadDeadlineExceeded("minimum slice exceeded the picker wall")

    with pytest.raises(
        ReadDeadlineExceeded,
        match="minimum slice exceeded the picker wall",
    ):
        AttributeReadSelector(
            RecordingExecutor(respond),
            now=NOW,
            wall_timeout_ms=4_000,
            clock=clock,
        ).read_value_cursor_page(
            [PROJECT_A],
            "final_status",
            page_size=10,
            attribute_type="string",
            window_start=NOW - timedelta(days=1),
            window_end=NOW,
        )


def test_filter_value_cursor_resume_budget_failure_never_advances_cursor():
    resume_identity = (
        PROJECT_A,
        "trace-resume-budget",
        "resume-budget",
        NOW - timedelta(minutes=1),
    )
    executor = RecordingExecutor(lambda *_: ReadDeadlineExceeded("resume deadline"))

    with pytest.raises(ReadDeadlineExceeded, match="resume deadline"):
        AttributeReadSelector(executor, now=NOW).read_value_cursor_page(
            [PROJECT_A],
            "final_status",
            page_size=10,
            window_start=NOW - timedelta(days=1),
            window_end=NOW,
            resume_identity=resume_identity,
            resume_member_offset=1,
        )

    assert len(executor.calls) == 1
    assert "segment_start" not in executor.calls[0].params


def test_filter_value_cursor_resumes_mid_array_without_skipping_members():
    candidate = _candidate(
        PROJECT_A,
        "array-row",
        trace_id="trace-array-row",
        start_time=NOW - timedelta(minutes=1),
    )
    members = ("one", "two", "three", "four", "five")

    def respond(call, _):
        if "segment_start" in call.params:
            rows = (
                [candidate]
                if call.params["segment_start"]
                <= candidate["start_time"]
                < call.params["segment_end"]
                else []
            )
            return _keyset_candidate_page(rows, call)
        return [
            _target_row(
                PROJECT_A,
                "array-row",
                trace_id="trace-array-row",
                start_time=candidate["start_time"],
                legacy_raw=json.dumps(members),
            )
        ]

    first = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=2,
        window_start=NOW - timedelta(hours=6),
        window_end=NOW,
    )
    assert [row.value for row in first.rows] == ["one", "two"]
    assert first.next_resume_identity == (
        PROJECT_A,
        "trace-array-row",
        "array-row",
        candidate["start_time"],
    )
    assert first.next_resume_member_offset > ATTRIBUTE_READ_MAX_VALUES + 1

    second = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=2,
        window_start=NOW - timedelta(hours=6),
        window_end=NOW,
        segment_end=first.next_segment_end,
        before_identity=first.next_before_identity,
        resume_identity=first.next_resume_identity,
        resume_member_offset=first.next_resume_member_offset,
        seen_value_digests=first.seen_value_digests,
    )
    assert [row.value for row in second.rows] == ["three", "four"]
    assert second.next_resume_member_offset > ATTRIBUTE_READ_MAX_VALUES + 1
    assert second.next_resume_member_offset != first.next_resume_member_offset

    third = AttributeReadSelector(
        RecordingExecutor(respond), now=NOW, json_attribute_mode="arrays"
    ).read_value_cursor_page(
        [PROJECT_A],
        "final_status",
        page_size=2,
        window_start=NOW - timedelta(hours=6),
        window_end=NOW,
        segment_end=second.next_segment_end,
        before_identity=second.next_before_identity,
        resume_identity=second.next_resume_identity,
        resume_member_offset=second.next_resume_member_offset,
        seen_value_digests=second.seen_value_digests,
    )
    assert [row.value for row in third.rows] == ["five"]
    assert third.next_resume_identity is None
    assert third.has_more is False
    assert [row.value for page in (first, second, third) for row in page.rows] == list(
        members
    )


def _json_array_cursor_executor(candidate, raw_value):
    def respond(call, _call_number):
        if "segment_start" in call.params:
            rows = (
                [candidate]
                if call.params["segment_start"]
                <= candidate["start_time"]
                < call.params["segment_end"]
                else []
            )
            return _keyset_candidate_page(rows, call)
        resolved_raw = raw_value() if callable(raw_value) else raw_value
        return [
            _target_row(
                PROJECT_A,
                str(candidate["id"]),
                trace_id=str(candidate["trace_id"]),
                start_time=candidate["start_time"],
                legacy_raw=resolved_raw,
            )
        ]

    return RecordingExecutor(respond)


def test_typed_value_candidate_deduplicates_to_highest_raw_version():
    older = _candidate(
        PROJECT_A,
        "duplicate-version",
        trace_id="trace-duplicate-version",
        start_time=NOW - timedelta(hours=1),
        candidate_version=2,
    )
    newer = {**older, "candidate_version": 7}

    def respond(call, _):
        if "segment_start" in call.params:
            return [older, newer]
        if "max(_version) AS latest_version" in call.sql:
            assert call.params["candidate_ids_0"] == ("duplicate-version",)
            return [
                _target_row(
                    PROJECT_A,
                    "duplicate-version",
                    trace_id="trace-duplicate-version",
                    start_time=older["start_time"],
                    latest_version=7,
                )
            ]
        return [
            _target_row(
                PROJECT_A,
                "duplicate-version",
                trace_id="trace-duplicate-version",
                start_time=older["start_time"],
                string="Rejected",
                latest_version=7,
            )
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor,
        now=NOW,
        typed_only=True,
    ).read_values(
        [PROJECT_A],
        "final_status",
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
    )

    assert read.rows == (AttributeValueRow("Rejected", "string", 1),)
    assert read.metadata.query_complete is False
    assert read.metadata.query_status == "sampled"
    assert read.metadata.query_error_code == "sample_limit"
    assert read.metadata.query_count == 3
    assert len(executor.calls) == 3


def test_typed_value_all_stale_versions_skip_value_hydration():
    candidates = [
        _candidate(
            PROJECT_A,
            span_id,
            trace_id=f"trace-{span_id}",
            start_time=NOW - timedelta(hours=1, seconds=index),
        )
        for index, span_id in enumerate(("cleared", "tombstoned"))
    ]
    by_id = {str(row["id"]): row for row in candidates}

    def respond(call, _):
        if "segment_start" in call.params:
            if not (
                call.params["segment_start"]
                <= candidates[0]["start_time"]
                < call.params["segment_end"]
            ):
                return []
            return candidates
        return [
            {
                "project_id": PROJECT_A,
                "trace_id": by_id[span_id]["trace_id"],
                "id": span_id,
                "start_time": by_id[span_id]["start_time"],
                "is_deleted": int(span_id == "tombstoned"),
                "latest_version": 2,
            }
            for span_id in call.params["candidate_ids_0"]
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor,
        now=NOW,
        typed_only=True,
    ).read_values(
        [PROJECT_A],
        "final_status",
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
    )

    assert read.rows == ()
    assert read.metadata.query_status == "complete"
    assert read.metadata.query_count == 5
    assert len(executor.calls) == 5
    certificate_call = executor.calls[1]
    assert "max(_version) AS latest_version" in certificate_call.sql
    assert "attrs_" not in certificate_call.sql
    assert "attributes_extra" not in certificate_call.sql


def test_incomplete_global_latest_replay_fails_closed_without_retry():
    def respond(call, _):
        if "segment_start" in call.params:
            return [
                _candidate(PROJECT_A, "one"),
                _candidate(PROJECT_A, "two"),
            ]
        return [_target_row(PROJECT_A, "one", string="partial-must-be-discarded")]

    executor = RecordingExecutor(respond)
    selector = AttributeReadSelector(executor, now=NOW)

    with pytest.raises(IncompleteLatestStateReplay):
        selector.read_values([PROJECT_A], "final_status")

    assert len(executor.calls) == 2


def test_timeout_on_first_segment_has_no_retry():
    executor = RecordingExecutor(
        lambda *_: ReadDeadlineExceeded("private deadline detail")
    )
    selector = AttributeReadSelector(executor, now=NOW)

    with pytest.raises(ReadDeadlineExceeded):
        selector.discover_keys([PROJECT_A])

    assert len(executor.calls) == 1


def test_later_budget_timeout_keeps_replayed_inventory_and_marks_it_degraded(
    monkeypatch,
):
    warning = MagicMock()
    monkeypatch.setattr(
        "tracer.services.trajectdb.attribute_reads.logger",
        SimpleNamespace(warning=warning),
    )

    def respond(call, call_number):
        if call_number == 1:
            return [_candidate(PROJECT_A, "recent")]
        if call_number == 2:
            return [
                {
                    "project_id": PROJECT_A,
                    "id": "recent",
                    "start_time": NOW - timedelta(days=1),
                    "is_deleted": 0,
                    "trace_id": f"trace-{PROJECT_A}-recent",
                    "trace_session_id": "",
                    "parent_span_id": "",
                    "string_keys": ["final_status"],
                    "number_keys": [],
                    "boolean_keys": [],
                    "attributes_extra": "{}",
                }
            ]
        return ReadDeadlineExceeded("private deadline detail")

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(
        executor,
        now=NOW,
        typed_only=True,
    ).discover_keys([PROJECT_A])

    assert read.rows == (AttributeKeyRow("final_status", "string", 1),)
    assert read.metadata.query_complete is False
    assert read.metadata.query_status == "degraded"
    assert read.metadata.query_error_code == "read_budget_exceeded"
    assert read.metadata.query_window_start == NOW - timedelta(days=7)
    assert read.metadata.query_count == 3
    warning.assert_called_once_with(
        "attribute_read_partial_budget_exceeded",
        operation="discover_keys",
        query_count=3,
    )


def test_each_public_operation_starts_fresh_wall_budget_at_call_boundary():
    class ManualClock:
        value = 0.0

        def __call__(self):
            return self.value

    clock = ManualClock()
    executor = RecordingExecutor()
    selector = AttributeReadSelector(
        executor,
        now=NOW,
        clock=clock,
        typed_only=True,
    )

    # Object construction can precede request dispatch without consuming the
    # operation's four-second wall budget.
    clock.value = 100.0
    selector.discover_keys([PROJECT_A], exact_key="first")
    assert selector.query_count == 5

    # A second public operation on the same selector gets a fresh budget and
    # query counter; its own adaptive queries still share that one deadline.
    clock.value = 200.0
    selector.read_values([PROJECT_A], "second")
    assert selector.query_count == 5
    assert len(executor.calls) == 10


def test_query_ceiling_retains_values_but_never_claims_complete(monkeypatch):
    monkeypatch.setattr(
        "tracer.services.trajectdb.attribute_reads.ATTRIBUTE_READ_MAX_QUERY_COUNT",
        4,
    )
    candidate = _candidate(PROJECT_A, "retained-before-cap")

    def respond(call, call_number):
        if "segment_start" in call.params:
            return [candidate] if call_number == 1 else []
        if "max(_version) AS latest_version" in call.sql:
            return [
                _target_row(
                    PROJECT_A,
                    "retained-before-cap",
                    start_time=candidate["start_time"],
                    latest_version=1,
                )
            ]
        return [
            _target_row(
                PROJECT_A,
                "retained-before-cap",
                start_time=candidate["start_time"],
                string="Rejected",
            )
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(executor, now=NOW).read_values(
        [PROJECT_A], "final_status"
    )

    assert read.rows == (AttributeValueRow("Rejected", "string", 1),)
    assert read.metadata.query_complete is False
    assert read.metadata.query_status == "sampled"
    assert read.metadata.query_error_code == "sample_limit"
    assert read.metadata.query_count == 4
    assert len(executor.calls) == 4


def test_query_ceiling_without_decoded_values_returns_degraded(monkeypatch):
    monkeypatch.setattr(
        "tracer.services.trajectdb.attribute_reads.ATTRIBUTE_READ_MAX_QUERY_COUNT",
        4,
    )
    candidate = _candidate(PROJECT_A, "empty-before-cap")

    def respond(call, call_number):
        if "segment_start" in call.params:
            return [candidate] if call_number == 1 else []
        return [
            _target_row(
                PROJECT_A,
                "empty-before-cap",
                start_time=candidate["start_time"],
                latest_version=1,
            )
        ]

    executor = RecordingExecutor(respond)
    read = AttributeReadSelector(executor, now=NOW).read_values(
        [PROJECT_A], "final_status"
    )

    assert read.rows == ()
    assert read.metadata.query_complete is False
    assert read.metadata.query_status == "degraded"
    assert read.metadata.query_error_code == "sample_limit"
    assert read.metadata.query_count == 4
    assert len(executor.calls) == 4


def test_value_reads_refuse_skill_file_evidence_keys_before_ch():
    # The values stored under the evidence names are never served, by any of
    # the three value readers; the names stay valid keys for a key lookup.
    from tracer.services.trajectdb.exact_attribute_detail import (
        read_exact_attribute_detail,
    )

    executor = RecordingExecutor()
    selector = AttributeReadSelector(executor, now=NOW)

    for key in (
        "fi.skill.files_read",
        "fi.skill.files_read.name",
        "fi.skill.files_read.ordinal.0",
        # The containers hold the evidence as a nested object or JSON text.
        "fi.skill",
        "fi",
    ):
        with pytest.raises(ReservedAttributeKey) as refused:
            selector.read_values([PROJECT_A], key)
        assert str(refused.value) == RESERVED_KEY_MESSAGE
        assert isinstance(refused.value, InvalidAttributeKey)
        with pytest.raises(ReservedAttributeKey):
            selector.read_value_cursor_page(
                [PROJECT_A],
                key,
                page_size=2,
                window_start=NOW - timedelta(days=1),
                window_end=NOW,
            )
        with pytest.raises(ReservedAttributeKey):
            read_exact_attribute_detail(
                project_id=PROJECT_A, attribute_key=key, executor=executor
            )
        assert validate_attribute_key(key) == key
    assert executor.calls == []


def test_span_attribute_keys_contract_accepts_exact_probe_and_read_state():
    project_id = uuid.uuid4()
    query = SpanAttributeProjectQuerySerializer(
        data={"project_id": project_id, "q": "final_status", "page_size": 10}
    )

    assert query.is_valid(), query.errors
    assert query.validated_data["q"] == "final_status"
    assert query.validated_data["page_size"] == 10
    assert query.validated_data["discovery_mode"] == "filter"
    eval_query = SpanAttributeProjectQuerySerializer(
        data={
            "project_id": project_id,
            "page_size": 10,
            "discovery_mode": "eval_mapping",
        }
    )
    assert eval_query.is_valid(), eval_query.errors
    assert eval_query.validated_data["discovery_mode"] == "eval_mapping"
    workspace_query = SpanAttributeProjectQuerySerializer(
        data={"workspace_scope": True, "page_size": 50}
    )
    assert workspace_query.is_valid(), workspace_query.errors
    assert workspace_query.validated_data["workspace_scope"] is True
    for invalid_scope in (
        {},
        {"workspace_scope": True},
        {
            "project_id": project_id,
            "workspace_scope": True,
            "page_size": 50,
        },
    ):
        invalid_query = SpanAttributeProjectQuerySerializer(data=invalid_scope)
        assert not invalid_query.is_valid()
    assert {
        "query_complete",
        "query_status",
        "query_error_code",
        "query_window_start",
        "query_window_end",
        "total_count",
        "has_more",
        "next_cursor",
        "browse_mode",
        "browse_status",
        "browse_limit",
        "lookup_mode",
        "exact_match",
    } <= set(SpanAttributeKeysResponseSerializer().fields)


def test_span_attribute_key_cursor_exact_json_binds_key_in_ordered_sql():
    executor = RecordingExecutor()
    selector = AttributeReadSelector(
        executor,
        now=NOW,
        typed_only=True,
        json_attribute_mode="structured",
    )

    page = selector.read_key_cursor_page(
        [PROJECT_A],
        page_size=10,
        window_start=NOW - timedelta(minutes=1),
        window_end=NOW,
        exact_key="llm.invocation_parameters",
    )

    assert page.rows == ()
    assert page.has_more is False
    assert len(executor.calls) == 2
    typed_probe, ordered_fallback = executor.calls
    assert "indexHint(has(mapKeys(attrs_string)" in typed_probe.sql
    assert "ORDER BY\n        start_time DESC" in ordered_fallback.sql
    assert "mapContains(attrs_string, %(attribute_key)s)" in ordered_fallback.sql
    assert "JSONHas(attributes_extra, %(attribute_key)s)" in ordered_fallback.sql
    assert "attributes_extra NOT IN" not in ordered_fallback.sql
    assert ordered_fallback.params["attribute_key"] == "llm.invocation_parameters"
    assert ordered_fallback.settings["use_skip_indexes"] == 0


def test_span_attribute_key_cursor_rejects_dual_physical_checkpoints():
    identity = (PROJECT_A, "trace-a", "span-a", NOW - timedelta(hours=1))

    with pytest.raises(ValueError, match="mutually exclusive"):
        AttributeReadSelector(RecordingExecutor(), now=NOW).read_key_cursor_page(
            [PROJECT_A],
            page_size=10,
            window_start=NOW - timedelta(days=365),
            window_end=NOW,
            before_identity=identity,
            resume_identity=identity,
        )


def test_attribute_retained_window_start_returns_none_for_empty_scope():
    executor = RecordingExecutor(lambda _call, _call_number: [{"retained_start": None}])

    result = AttributeReadSelector(executor, now=NOW).retained_window_start(
        [PROJECT_A],
        window_end=NOW,
    )

    assert result is None
    assert len(executor.calls) == 1


def test_attribute_cursor_continues_retained_bound_operation_budget():
    retained_start = NOW - timedelta(microseconds=1)

    def respond(call, _call_number):
        if "FROM system.parts" in call.sql:
            return [{"retained_start": retained_start}]
        return []

    executor = RecordingExecutor(respond)
    selector = AttributeReadSelector(executor, now=NOW)

    assert selector.retained_window_start([PROJECT_A], window_end=NOW) == retained_start
    page = selector.read_key_cursor_page(
        [PROJECT_A],
        page_size=10,
        window_start=retained_start,
        window_end=NOW,
        continue_operation=True,
    )

    assert page.has_more is False
    assert page.metadata.query_count == len(executor.calls)
    assert page.metadata.query_count >= 2


def test_value_cursor_continue_without_prior_metadata_starts_operation_budget():
    executor = RecordingExecutor()

    page = AttributeReadSelector(executor, now=NOW).read_value_cursor_page(
        [PROJECT_A],
        "model",
        page_size=10,
        window_start=NOW - timedelta(microseconds=1),
        window_end=NOW,
        continue_operation=True,
    )

    assert page.has_more is False
    assert page.metadata.query_complete is True
    assert page.metadata.query_count == len(executor.calls)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"retained_start": "not-a-datetime"}],
        [{"retained_start": NOW}],
    ],
)
def test_attribute_retained_window_start_rejects_invalid_exact_envelope(rows):
    executor = RecordingExecutor(lambda _call, _call_number: rows)

    with pytest.raises(IncompleteLatestStateReplay):
        AttributeReadSelector(executor, now=NOW).retained_window_start(
            [PROJECT_A],
            window_end=NOW,
        )


def test_span_attribute_key_cursor_empty_retained_window_terminates_in_one_request():
    retained_start = datetime(1970, 1, 1, tzinfo=UTC)
    selector = AttributeReadSelector(
        RecordingExecutor(),
        now=NOW,
        typed_only=True,
        json_attribute_mode="structured",
    )

    page = selector.read_key_cursor_page(
        [PROJECT_A],
        page_size=10,
        window_start=retained_start,
        window_end=NOW,
    )

    assert page.rows == ()
    assert page.has_more is False
    assert page.browse_status == "exhausted"
    assert page.next_segment_end == retained_start
    assert 1 < page.metadata.query_count < ATTRIBUTE_READ_MAX_QUERY_COUNT


def test_span_attribute_key_api_cursor_is_scoped_and_restores_progress(monkeypatch):
    from tracer.views.span_attributes import (
        SPAN_ATTRIBUTE_RETAINED_DATA_START,
        SpanAttributeKeysView,
    )

    identity = (PROJECT_A, "trace-1", "span-1", NOW - timedelta(hours=1))
    retained_start = SPAN_ATTRIBUTE_RETAINED_DATA_START
    seen = (attribute_key_cursor_digest("alpha"),)
    calls = []

    def read_page(self, project_ids, **kwargs):
        assert (
            0
            < self._wall_timeout_seconds
            <= (ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS / 1000)
        )
        calls.append((project_ids, kwargs))
        if len(calls) == 1:
            return AttributeKeyCursorPageRead(
                (AttributeKeyRow("alpha", "string", 1),),
                _metadata(),
                True,
                "continuation",
                kwargs["window_end"],
                identity,
                None,
                0,
                seen,
                kwargs["window_end"] - timedelta(hours=12),
            )
        return AttributeKeyCursorPageRead(
            (AttributeKeyRow("beta", "number", 1),),
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            (*seen, attribute_key_cursor_digest("beta")),
        )

    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)
    monkeypatch.setattr(
        AttributeReadSelector,
        "retained_window_start",
        lambda *_args, **_kwargs: pytest.fail(
            "page one must not spend a ClickHouse read on retained metadata"
        ),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "page_size": 10},
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)

    assert first_response.status_code == 200
    assert first_response.data["result"][0]["key"] == "alpha"
    assert first_response.data["has_more"] is True
    assert first_response.data["query_status"] == "complete"
    assert "query_error_code" not in first_response.data
    assert first_response.data["browse_mode"] == "recent_suggestions"
    assert first_response.data["browse_status"] == "continuation"
    assert "browse_limit" not in first_response.data
    assert calls[0][1]["window_start"] == retained_start
    assert "continue_operation" not in calls[0][1]
    contract = SpanAttributeKeysResponseSerializer(data=first_response.data)
    assert contract.is_valid(), contract.errors
    cursor = first_response.data["next_cursor"]
    assert cursor
    legacy_scope_request = SimpleNamespace(
        user=SimpleNamespace(),
        auth=None,
        organization=None,
        workspace=None,
    )
    legacy_state = decode_list_cursor(
        cursor,
        resource="span_attribute_keys",
        scope=cursor_scope_for_request(
            legacy_scope_request,
            project_ids=[PROJECT_A],
        ),
        query={"project_id": PROJECT_A, "mode": "recent_attribute_keys"},
        page_size=10,
    )
    assert len(legacy_state.order) == 6
    assert legacy_state.order[0] == calls[0][1]["window_end"]
    assert legacy_state.order[1] == identity

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "page_size": 10, "cursor": cursor},
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)

    assert second_response.status_code == 200
    assert second_response.data["result"][0]["key"] == "beta"
    assert calls[1][1]["window_start"] == retained_start
    assert "continue_operation" not in calls[1][1]
    assert calls[1][1]["window_end"] == calls[0][1]["window_end"]
    assert calls[1][1]["segment_start"] == (
        calls[0][1]["window_end"] - timedelta(hours=12)
    )
    assert calls[1][1]["before_identity"] == identity
    assert calls[1][1]["seen_key_digests"] == seen

    mismatched_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_B, "page_size": 10, "cursor": cursor},
    )
    mismatched_response = SpanAttributeKeysView.as_view()(mismatched_request)
    assert mismatched_response.status_code == 400
    assert len(calls) == 2


def test_span_attribute_key_workspace_cursor_advances_one_bounded_project_batch(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    batch_calls = []
    read_calls = []

    def project_batch(_request, *, after_project_id=None):
        batch_calls.append(after_project_id)
        if after_project_id is None:
            return (PROJECT_A,), True
        assert after_project_id == PROJECT_A
        return (PROJECT_B,), False

    def read_page(_self, project_ids, **kwargs):
        read_calls.append((tuple(project_ids), kwargs))
        assert kwargs["dedupe_by_type"] is True
        assert kwargs["exhaustive_exact_types"] is False
        if tuple(project_ids) == (PROJECT_A,):
            return AttributeKeyCursorPageRead(
                (AttributeKeyRow("workspace.alpha", "string", 1),),
                _metadata(),
                False,
                "exhausted",
                kwargs["window_start"],
                None,
                None,
                0,
                (attribute_key_type_cursor_digest("workspace.alpha", "string"),),
            )
        assert tuple(project_ids) == (PROJECT_B,)
        assert kwargs["seen_key_contains"](
            attribute_key_type_cursor_digest("workspace.alpha", "string")
        )
        return AttributeKeyCursorPageRead(
            (AttributeKeyRow("workspace.beta", "number", 1),),
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            (
                attribute_key_type_cursor_digest("workspace.alpha", "string"),
                attribute_key_type_cursor_digest("workspace.beta", "number"),
            ),
        )

    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch", project_batch
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )
    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)

    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"workspace_scope": True, "page_size": 10},
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)

    assert first_response.status_code == 200
    assert [row["key"] for row in first_response.data["result"]] == ["workspace.alpha"]
    assert first_response.data["has_more"] is True
    assert first_response.data["browse_status"] == "continuation"
    assert len(read_calls) == 1
    workspace_scope_request = SimpleNamespace(
        user=SimpleNamespace(),
        auth=None,
        organization=None,
        workspace=None,
    )
    workspace_state = decode_list_cursor(
        first_response.data["next_cursor"],
        resource="span_attribute_keys",
        scope=cursor_scope_for_request(workspace_scope_request, project_ids=[]),
        query={"workspace_scope": True, "mode": "recent_attribute_keys"},
        page_size=10,
    )
    assert workspace_state.order[0] == PROJECT_A
    assert isinstance(workspace_state.order[1], tuple)
    assert workspace_state.order[1] == ()
    assert workspace_state.order[2] is True

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "cursor": first_response.data["next_cursor"],
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)

    assert second_response.status_code == 200
    assert [row["key"] for row in second_response.data["result"]] == ["workspace.beta"]
    assert second_response.data["has_more"] is False
    assert batch_calls == [None, PROJECT_A]
    assert len(read_calls) == 2
    assert read_calls[1][1]["seen_key_digests"] == (
        attribute_key_type_cursor_digest("workspace.alpha", "string"),
    )


def test_workspace_key_cursor_reaches_new_type_for_same_key_in_later_batch(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    def project_batch(_request, *, after_project_id=None):
        return (
            ((PROJECT_A,), True) if after_project_id is None else ((PROJECT_B,), False)
        )

    def read_page(_self, project_ids, **kwargs):
        assert kwargs["dedupe_by_type"] is True
        assert kwargs["exhaustive_exact_types"] is False
        attr_type = "string" if tuple(project_ids) == (PROJECT_A,) else "number"
        digest = attribute_key_type_cursor_digest(
            "migrated.workspace.attribute", attr_type
        )
        if attr_type == "number":
            assert kwargs["seen_key_contains"](
                attribute_key_type_cursor_digest(
                    "migrated.workspace.attribute", "string"
                )
            )
            assert not kwargs["seen_key_contains"](digest)
        seen_after = (*kwargs["seen_key_digests"], digest)
        return AttributeKeyCursorPageRead(
            (
                AttributeKeyRow(
                    "migrated.workspace.attribute",
                    attr_type,
                    1,
                    (attr_type,),
                ),
            ),
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            seen_after,
            appended_key_digests=(digest,),
            seen_key_count=kwargs["seen_key_count"] + 1,
        )

    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch", project_batch
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )
    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)

    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"workspace_scope": True, "page_size": 10},
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)
    assert first_response.status_code == 200
    assert first_response.data["result"][0]["key"] == ("migrated.workspace.attribute")
    assert first_response.data["result"][0]["type"] == "string"
    assert tuple(first_response.data["result"][0]["types"]) == ("string",)
    assert first_response.data["has_more"] is True

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "cursor": first_response.data["next_cursor"],
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)
    assert second_response.status_code == 200
    assert second_response.data["result"][0]["key"] == ("migrated.workspace.attribute")
    assert second_response.data["result"][0]["type"] == "number"
    assert tuple(second_response.data["result"][0]["types"]) == ("number",)
    assert second_response.data["has_more"] is False


def test_workspace_exact_key_cursor_continues_after_match_for_later_batch_type(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    def project_batch(_request, *, after_project_id=None):
        return (
            ((PROJECT_A,), True) if after_project_id is None else ((PROJECT_B,), False)
        )

    read_calls = []

    def read_page(_self, project_ids, **kwargs):
        read_calls.append((tuple(project_ids), kwargs))
        assert kwargs["dedupe_by_type"] is True
        assert kwargs["exhaustive_exact_types"] is True
        assert kwargs["exact_key"] == "migrated.workspace.attribute"
        attr_type = "string" if tuple(project_ids) == (PROJECT_A,) else "number"
        digest = attribute_key_type_cursor_digest(
            "migrated.workspace.attribute", attr_type
        )
        seen_after = (*kwargs["seen_key_digests"], digest)
        return AttributeKeyCursorPageRead(
            (
                AttributeKeyRow(
                    "migrated.workspace.attribute",
                    attr_type,
                    1,
                    (attr_type,),
                ),
            ),
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            seen_after,
            appended_key_digests=(digest,),
            seen_key_count=kwargs["seen_key_count"] + 1,
        )

    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch", project_batch
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )
    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)

    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "q": "migrated.workspace.attribute",
        },
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)
    assert first_response.status_code == 200
    assert first_response.data["exact_match"] is True
    assert tuple(first_response.data["result"][0]["types"]) == ("string",)
    assert first_response.data["has_more"] is True

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "q": "migrated.workspace.attribute",
            "cursor": first_response.data["next_cursor"],
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)
    assert second_response.status_code == 200
    assert second_response.data["exact_match"] is True
    assert tuple(second_response.data["result"][0]["types"]) == ("number",)
    assert second_response.data["has_more"] is False
    assert read_calls[1][1]["seen_key_contains"](
        attribute_key_type_cursor_digest("migrated.workspace.attribute", "string")
    )


def test_span_attribute_key_workspace_cursor_reauthorizes_active_project_batch(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    calls = []

    def read_page(_self, project_ids, **kwargs):
        calls.append(tuple(project_ids))
        return AttributeKeyCursorPageRead(
            (),
            _metadata(),
            True,
            "continuation",
            kwargs["window_end"] - timedelta(hours=6),
            None,
            None,
            0,
            (),
        )

    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch",
        lambda _request, *, after_project_id=None: ((PROJECT_A,), False),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )
    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)
    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_projects_are_in_request_scope",
        lambda _request, _project_ids: False,
    )
    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"workspace_scope": True, "page_size": 10},
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)
    assert first_response.status_code == 200

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "cursor": first_response.data["next_cursor"],
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)

    assert second_response.status_code == 400
    assert second_response.data["code"] == "cursor_mismatch"
    assert calls == [(PROJECT_A,)]


def test_span_attribute_key_workspace_exact_search_continues_across_batches(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    batch_calls = []
    read_calls = []

    def project_batch(_request, *, after_project_id=None):
        batch_calls.append(after_project_id)
        return (
            ((PROJECT_A,), True) if after_project_id is None else ((PROJECT_B,), False)
        )

    def read_page(_self, project_ids, **kwargs):
        read_calls.append((tuple(project_ids), kwargs["exact_key"]))
        rows = (
            ()
            if tuple(project_ids) == (PROJECT_A,)
            else (AttributeKeyRow("historical.exact", "string", 1),)
        )
        return AttributeKeyCursorPageRead(
            rows,
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            tuple(attribute_key_cursor_digest(row.key) for row in rows),
        )

    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch", project_batch
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )
    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)
    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "q": "historical.exact",
        },
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)

    assert first_response.status_code == 200
    assert first_response.data["exact_match"] is False
    assert first_response.data["has_more"] is True
    assert len(read_calls) == 1

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "q": "historical.exact",
            "cursor": first_response.data["next_cursor"],
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)

    assert second_response.status_code == 200
    assert second_response.data["exact_match"] is True
    assert second_response.data["has_more"] is False
    assert batch_calls == [None, PROJECT_A]
    assert read_calls == [
        ((PROJECT_A,), "historical.exact"),
        ((PROJECT_B,), "historical.exact"),
    ]


def test_span_attribute_key_workspace_cursor_handles_an_empty_workspace(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeKeysView

    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch",
        lambda _request, *, after_project_id=None: ((), False),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "read_key_cursor_page",
        lambda *_args, **_kwargs: pytest.fail(
            "an empty workspace must not issue a ClickHouse attribute read"
        ),
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"workspace_scope": True, "page_size": 10},
    )

    response = SpanAttributeKeysView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"] == []
    assert response.data["has_more"] is False
    assert response.data["next_cursor"] is None


def test_span_attribute_key_workspace_cursor_terminates_if_next_batch_was_deleted(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    batch_calls = []
    read_calls = []

    def project_batch(_request, *, after_project_id=None):
        batch_calls.append(after_project_id)
        return ((PROJECT_A,), True) if after_project_id is None else ((), False)

    def read_page(_self, project_ids, **kwargs):
        read_calls.append(tuple(project_ids))
        return AttributeKeyCursorPageRead(
            (AttributeKeyRow("surviving.attribute", "string", 1),),
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            (attribute_key_cursor_digest("surviving.attribute"),),
        )

    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch", project_batch
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )
    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)
    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"workspace_scope": True, "page_size": 10},
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)
    assert first_response.status_code == 200
    assert first_response.data["has_more"] is True

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "cursor": first_response.data["next_cursor"],
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)

    assert second_response.status_code == 200
    assert second_response.data["result"] == []
    assert second_response.data["has_more"] is False
    assert second_response.data["next_cursor"] is None
    assert batch_calls == [None, PROJECT_A]
    assert read_calls == [(PROJECT_A,)]


def test_span_attribute_key_workspace_cursor_is_signed_to_workspace(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeKeysView

    calls = []
    monkeypatch.setattr(
        "tracer.views.span_attributes._workspace_project_batch",
        lambda _request, *, after_project_id=None: ((PROJECT_A,), False),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._run_span_attribute_pg_read",
        _direct_pg_read,
    )

    def read_page(_self, project_ids, **kwargs):
        calls.append(tuple(project_ids))
        return AttributeKeyCursorPageRead(
            (),
            _metadata(),
            True,
            "continuation",
            kwargs["window_end"] - timedelta(hours=6),
            None,
            None,
            0,
            (),
        )

    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)
    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"workspace_scope": True, "page_size": 10},
    )
    first_request.workspace = SimpleNamespace(pk="workspace-a")
    first_response = SpanAttributeKeysView.as_view()(first_request)
    assert first_response.status_code == 200

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "workspace_scope": True,
            "page_size": 10,
            "cursor": first_response.data["next_cursor"],
        },
    )
    second_request.workspace = SimpleNamespace(pk="workspace-b")
    second_response = SpanAttributeKeysView.as_view()(second_request)

    assert second_response.status_code == 400
    assert second_response.data["code"] == "cursor_mismatch"
    assert calls == [(PROJECT_A,)]


def test_span_attribute_workspace_project_read_is_uncapped_and_restored(
    monkeypatch,
):
    from tracer.tests.test_postgres_application_read_policy import FakePostgres
    from tracer.views import span_attributes as span_attribute_view

    connection = FakePostgres(outer=True)
    deadline = MagicMock()
    deadline.remaining_ms.return_value = 1_234
    monkeypatch.setattr(span_attribute_view, "connection", connection)
    monkeypatch.setattr(
        span_attribute_view,
        "transaction",
        SimpleNamespace(atomic=connection.atomic),
    )

    result = span_attribute_view._run_span_attribute_pg_read(
        deadline,
        lambda: connection.execute("SELECT owned_project") and (PROJECT_A,),
    )

    assert result == (PROJECT_A,)
    assert deadline.remaining_ms.call_args_list
    assert all(
        call == mock_call(ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS)
        for call in deadline.remaining_ms.call_args_list
    )
    assert connection.query_timeouts == ["0"] and connection.timeout == "750ms"


def test_span_attribute_key_api_tracking_limit_is_terminal(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeKeysView

    seen = tuple(
        attribute_key_cursor_digest(f"prior-{index}")
        for index in range(ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS)
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "read_key_cursor_page",
        lambda _self, _project_ids, **kwargs: AttributeKeyCursorPageRead(
            (AttributeKeyRow("final_verified_key", "string", 1),),
            _metadata(),
            False,
            "limit_reached",
            kwargs["window_start"],
            None,
            None,
            0,
            seen,
        ),
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "retained_window_start",
        lambda _self, _projects, *, window_end: window_end - timedelta(days=400),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "page_size": 10},
    )

    response = SpanAttributeKeysView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"][0]["key"] == "final_verified_key"
    assert response.data["result"][0]["type"] == "string"
    assert response.data["result"][0]["count"] == 1
    assert response.data["result"][0]["count_exact"] is False
    assert response.data["has_more"] is False
    assert response.data["next_cursor"] is None
    assert response.data["browse_status"] == "limit_reached"
    contract = SpanAttributeKeysResponseSerializer(data=response.data)
    assert contract.is_valid(), contract.errors


def test_span_attribute_key_api_cursor_binds_and_continues_exact_search(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeKeysView

    calls = []

    def read_page(self, project_ids, **kwargs):
        calls.append((project_ids, kwargs))
        if len(calls) == 1:
            return AttributeKeyCursorPageRead(
                (),
                _metadata(),
                True,
                "continuation",
                kwargs["window_end"] - timedelta(hours=6),
                None,
                None,
                0,
                (),
                kwargs["window_end"] - timedelta(hours=12),
            )
        return AttributeKeyCursorPageRead(
            (AttributeKeyRow("final_status", "string", 1),),
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            (attribute_key_cursor_digest("final_status"),),
        )

    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)
    monkeypatch.setattr(
        AttributeReadSelector,
        "retained_window_start",
        lambda _self, _projects, *, window_end: NOW - timedelta(days=400),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "page_size": 10, "q": "final_status"},
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)

    assert first_response.status_code == 200
    assert first_response.data["result"] == []
    assert first_response.data["lookup_mode"] == "exact"
    assert first_response.data["exact_match"] is False
    assert first_response.data["has_more"] is True
    assert calls[0][1]["exact_key"] == "final_status"
    cursor = first_response.data["next_cursor"]
    assert cursor

    replay_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "project_id": PROJECT_A,
            "page_size": 10,
            "q": "another_key",
            "cursor": cursor,
        },
    )
    replay_response = SpanAttributeKeysView.as_view()(replay_request)
    assert replay_response.status_code == 400
    assert len(calls) == 1

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "project_id": PROJECT_A,
            "page_size": 10,
            "q": "final_status",
            "cursor": cursor,
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)

    assert second_response.status_code == 200
    assert second_response.data["result"][0]["key"] == "final_status"
    assert second_response.data["lookup_mode"] == "exact"
    assert second_response.data["exact_match"] is True
    assert second_response.data["has_more"] is False
    assert calls[1][1]["exact_key"] == "final_status"
    assert calls[1][1]["segment_start"] == (
        calls[0][1]["window_end"] - timedelta(hours=12)
    )


def test_span_attribute_key_api_eval_mapping_mode_is_signed_and_reads_all_json(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    calls = []

    def read_page(self, project_ids, **kwargs):
        calls.append((self._json_attribute_mode, project_ids, kwargs))
        if len(calls) == 1:
            return AttributeKeyCursorPageRead(
                (AttributeKeyRow("json_only", "json", 1),),
                _metadata(),
                True,
                "continuation",
                kwargs["window_end"] - timedelta(hours=6),
                None,
                None,
                0,
                (attribute_key_cursor_digest("json_only"),),
            )
        return AttributeKeyCursorPageRead(
            (),
            _metadata(),
            False,
            "exhausted",
            kwargs["window_start"],
            None,
            None,
            0,
            (attribute_key_cursor_digest("json_only"),),
        )

    monkeypatch.setattr(AttributeReadSelector, "read_key_cursor_page", read_page)
    monkeypatch.setattr(
        AttributeReadSelector,
        "retained_window_start",
        lambda _self, _projects, *, window_end: NOW - timedelta(days=400),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    first_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "project_id": PROJECT_A,
            "page_size": 10,
            "discovery_mode": "eval_mapping",
        },
    )
    first_response = SpanAttributeKeysView.as_view()(first_request)

    assert first_response.status_code == 200
    assert first_response.data["result"][0]["key"] == "json_only"
    assert first_response.data["result"][0]["type"] == "json"
    assert calls[0][0] == "all"
    cursor = first_response.data["next_cursor"]
    assert cursor

    replay_as_filter = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "page_size": 10, "cursor": cursor},
    )
    replay_response = SpanAttributeKeysView.as_view()(replay_as_filter)
    assert replay_response.status_code == 400
    assert len(calls) == 1

    second_request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {
            "project_id": PROJECT_A,
            "page_size": 10,
            "discovery_mode": "eval_mapping",
            "cursor": cursor,
        },
    )
    second_response = SpanAttributeKeysView.as_view()(second_request)
    assert second_response.status_code == 200
    assert second_response.data["has_more"] is False
    assert calls[1][0] == "all"


def test_span_attribute_key_cursor_incomplete_metadata_is_a_sanitized_503(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    monkeypatch.setattr(
        AttributeReadSelector,
        "retained_window_start",
        lambda _self, _projects, *, window_end: NOW - timedelta(days=400),
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "read_key_cursor_page",
        lambda _self, _project_ids, **kwargs: AttributeKeyCursorPageRead(
            (AttributeKeyRow("final_status", "string", 1),),
            _metadata(complete=False, error_code="read_budget_exceeded"),
            True,
            "continuation",
            kwargs["window_end"],
            None,
            None,
            0,
            (attribute_key_cursor_digest("final_status"),),
        ),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "page_size": 10},
    )

    response = SpanAttributeKeysView.as_view()(request)

    assert response.status_code == 503
    payload = json.dumps(response.data)
    assert "temporarily unavailable" in payload
    assert "final_status" not in payload
    assert "read_budget_exceeded" not in payload
    assert "next_cursor" not in payload


def _max_entropy_physical_id(label: str, length: int = 255) -> str:
    encoded = ""
    index = 0
    while len(encoded) < length:
        encoded += base64.urlsafe_b64encode(
            hashlib.sha512(f"{label}-{index}".encode()).digest()
        ).decode()
        index += 1
    return encoded[:length]


def test_span_attribute_key_api_does_not_turn_cursor_size_into_vocabulary_cap(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeKeysView

    oversized_identity = (
        PROJECT_A,
        _max_entropy_physical_id("oversized-trace", 8_000),
        _max_entropy_physical_id("oversized-span", 8_000),
        NOW - timedelta(microseconds=1),
    )

    monkeypatch.setattr(
        AttributeReadSelector,
        "read_key_cursor_page",
        lambda _self, _project_ids, **kwargs: AttributeKeyCursorPageRead(
            (AttributeKeyRow("recent_key", "string", 1),),
            _metadata(),
            True,
            "continuation",
            kwargs["window_end"],
            oversized_identity,
            None,
            0,
            (attribute_key_cursor_digest("recent_key"),),
        ),
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "retained_window_start",
        lambda _self, _projects, *, window_end: NOW - timedelta(days=400),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "page_size": 10},
    )

    response = SpanAttributeKeysView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"][0]["key"] == "recent_key"
    assert response.data["has_more"] is True
    assert response.data["next_cursor"]
    assert response.data["browse_status"] == "continuation"
    assert response.data["query_status"] == "complete"
    assert "query_error_code" not in response.data


def test_eval_attribute_picker_contract_accepts_general_exact_key_probe():
    project_id = uuid.uuid4()
    query = ObservationAttributeListQuerySerializer(
        data={
            "filters": {"project_id": str(project_id)},
            "row_type": "spans",
            "q": "customer.%_status\\path",
        }
    )

    assert query.is_valid(), query.errors
    assert query.validated_data["q"] == "customer.%_status\\path"
    assert {
        "query_complete",
        "query_status",
        "query_error_code",
        "query_window_start",
        "query_window_end",
    } <= set(ObservationAttributeListResponseSerializer().fields)


def _bypass_dashboard_filter_value_pg_read(monkeypatch):
    """Keep selector/view contract tests isolated from PostgreSQL plumbing."""

    monkeypatch.setattr(
        "tracer.views.dashboard._run_filter_value_pg_read",
        lambda _deadline, read: read(),
    )
    monkeypatch.setattr(
        "tracer.views.dashboard._bounded_authorized_filter_value_projects",
        lambda _request, project_ids, *, deadline: tuple(project_ids),
    )


def test_dashboard_cursor_incomplete_metadata_is_a_sanitized_503(monkeypatch):
    from tracer.views.dashboard import DashboardViewSet

    _bypass_dashboard_filter_value_pg_read(monkeypatch)

    monkeypatch.setattr(
        AttributeReadSelector,
        "read_value_cursor_page",
        lambda _self, _project_ids, _key, **kwargs: AttributeValueCursorPageRead(
            (AttributeValueRow("Rechazado", "string", 1),),
            _metadata(complete=False, error_code="read_budget_exceeded"),
            True,
            kwargs["window_end"],
            None,
            None,
            0,
            (attribute_value_cursor_digest("string", "Rechazado"),),
            "continuation",
        ),
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "retained_window_start",
        lambda _self, _projects, *, window_end: NOW - timedelta(days=400),
    )
    monkeypatch.setattr(
        "tracer.views.dashboard.project_queryset_for_request",
        lambda _request: _ProjectScope([PROJECT_A]),
    )
    request = _authenticated_get(
        "/tracer/dashboard/filter_values/",
        {
            "metric_name": "final_status",
            "metric_type": "custom_attribute",
            "project_ids": PROJECT_A,
            "source": "traces",
            "page_size": 10,
        },
    )

    response = DashboardViewSet.as_view({"get": "filter_values"})(request)

    assert response.status_code == 503
    payload = json.dumps(response.data)
    assert "temporarily unavailable" in payload
    assert "Rechazado" not in payload
    assert "read_budget_exceeded" not in payload
    assert "next_cursor" not in payload


def test_eval_picker_uses_selector_for_keys_and_cardinality_without_pg_fallback(
    monkeypatch,
):
    from tracer.views.observation_span import ObservationSpanView

    captured: dict[str, Any] = {}

    def discover_keys(self, project_ids, exact_key=None):
        captured.update(
            typed_only=self._typed_only,
            json_attribute_mode=self._json_attribute_mode,
            exact_key=exact_key,
        )
        return AttributeKeyRead(
            (AttributeKeyRow(exact_key or "fallback", "json", 1),),
            _metadata(),
        )

    monkeypatch.setattr(
        AttributeReadSelector,
        "discover_keys",
        discover_keys,
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "sample_cardinality",
        lambda self, project_ids, **kwargs: AttributeCardinalityRead(1, 1, _metadata()),
    )
    monkeypatch.setattr(
        "tracer.views.observation_span.ObservationSpanView._get_span_attribute_keys",
        lambda *_args, **_kwargs: pytest.fail("PG/legacy inventory fallback used"),
    )
    monkeypatch.setattr(
        "tracer.views.observation_span.ObservationSpanView._max_spans_per_trace",
        lambda *_args, **_kwargs: pytest.fail("PG/legacy cardinality fallback used"),
    )
    monkeypatch.setattr(
        "tracer.views.observation_span.ObservationSpanView._max_traces_per_session",
        lambda *_args, **_kwargs: pytest.fail("PG cardinality fallback used"),
    )
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )

    request = _authenticated_get(
        "/tracer/observation-span/get_eval_attributes_list/",
        {
            "filters": json.dumps({"project_id": PROJECT_A}),
            "row_type": "traces",
            "q": "rare.customer.key",
        },
    )
    response = ObservationSpanView.as_view({"get": "get_eval_attributes_list"})(request)

    assert response.status_code == 200
    payload = response.data
    assert "spans.0.rare.customer.key" in payload["result"]
    assert payload["query_complete"] is True
    assert captured == {
        "typed_only": True,
        "json_attribute_mode": "all",
        "exact_key": "rare.customer.key",
    }


def test_eval_picker_generic_inventory_prefers_one_recent_dense_segment(monkeypatch):
    """A dense active project must not begin with the legacy seven-day scan."""

    from tracer.views.observation_span import ObservationSpanView

    calls: list[dict[str, Any]] = []

    def discover_keys(self, project_ids, exact_key=None, **kwargs):
        calls.append(
            {
                "project_ids": project_ids,
                "exact_key": exact_key,
                **kwargs,
            }
        )
        window_start = kwargs["window_start"]
        window_end = kwargs["window_end"]
        return AttributeKeyRead(
            (AttributeKeyRow("final_status", "string", 1),),
            AttributeReadMetadata(
                query_complete=True,
                query_status="complete",
                query_error_code=None,
                query_window_start=window_start,
                query_window_end=window_end,
                query_count=2,
            ),
        )

    monkeypatch.setattr(AttributeReadSelector, "discover_keys", discover_keys)
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        "/tracer/observation-span/get_eval_attributes_list/",
        {"filters": json.dumps({"project_id": PROJECT_A})},
    )

    response = ObservationSpanView.as_view({"get": "get_eval_attributes_list"})(request)

    assert response.status_code == 200
    assert response.data["result"] == ["final_status"]
    assert response.data["query_complete"] is False
    assert response.data["query_status"] == "sampled"
    assert response.data["query_error_code"] == "sample_limit"
    assert len(calls) == 1
    assert calls[0]["project_ids"] == [PROJECT_A]
    assert calls[0]["exact_key"] is None
    assert (
        calls[0]["window_end"] - calls[0]["window_start"]
        == ATTRIBUTE_READ_EXPLICIT_SEGMENT
    )


def test_eval_picker_empty_recent_segment_preserves_historical_fallback(monkeypatch):
    """Sparse projects still search the existing adaptive historical bands."""

    from tracer.views.observation_span import ObservationSpanView

    calls: list[dict[str, Any]] = []

    def discover_keys(self, project_ids, exact_key=None, **kwargs):
        calls.append(
            {
                "project_ids": project_ids,
                "exact_key": exact_key,
                **kwargs,
            }
        )
        if kwargs:
            return AttributeKeyRead(
                (),
                AttributeReadMetadata(
                    query_complete=True,
                    query_status="complete",
                    query_error_code=None,
                    query_window_start=kwargs["window_start"],
                    query_window_end=kwargs["window_end"],
                    query_count=2,
                ),
            )
        return AttributeKeyRead(
            (AttributeKeyRow("historical_status", "string", 1),),
            _metadata(),
        )

    monkeypatch.setattr(AttributeReadSelector, "discover_keys", discover_keys)
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        "/tracer/observation-span/get_eval_attributes_list/",
        {"filters": json.dumps({"project_id": PROJECT_A})},
    )

    response = ObservationSpanView.as_view({"get": "get_eval_attributes_list"})(request)

    assert response.status_code == 200
    assert response.data["result"] == ["historical_status"]
    assert response.data["query_complete"] is True
    assert len(calls) == 2
    assert calls[0]["window_end"] - calls[0]["window_start"] == timedelta(hours=6)
    assert calls[1] == {
        "project_ids": [PROJECT_A],
        "exact_key": None,
    }


def test_session_eval_picker_without_verified_sessions_returns_static_sample(
    monkeypatch,
):
    """No recent session rows must not turn valid static fields into a 503."""

    from tracer.views.observation_span import ObservationSpanView

    monkeypatch.setattr(
        AttributeReadSelector,
        "discover_keys",
        lambda *_args, **_kwargs: AttributeKeyRead(
            (AttributeKeyRow("call.participant_phone_number", "string", 1),),
            _metadata(),
        ),
    )

    def sample_cardinality(self, project_ids, **kwargs):
        assert project_ids == [PROJECT_A]
        assert kwargs == {"ensure_session_sample": True}
        return AttributeCardinalityRead(
            max_spans_per_trace=64,
            max_traces_per_session=0,
            metadata=_metadata(
                complete=False,
                error_code="sample_limit",
                sampled=True,
            ),
        )

    monkeypatch.setattr(
        AttributeReadSelector,
        "sample_cardinality",
        sample_cardinality,
    )
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        "/tracer/observation-span/get_eval_attributes_list/",
        {
            "filters": json.dumps({"project_id": PROJECT_A}),
            "row_type": "sessions",
            "q": "call.participant_phone_number",
        },
    )

    response = ObservationSpanView.as_view({"get": "get_eval_attributes_list"})(request)

    assert response.status_code == 200
    # The session's own fields, and its whole conversation for an evaluator.
    assert response.data["result"] == [
        "name",
        "bookmarked",
        "transcript",
        "transcript_full",
    ]
    assert response.data["query_complete"] is False
    assert response.data["query_status"] == "sampled"
    assert response.data["query_error_code"] == "sample_limit"
    assert not any(path.startswith("traces.") for path in response.data["result"])


@pytest.mark.parametrize(
    ("action_name", "path"),
    [
        (
            "get_span_attributes_list",
            "/tracer/observation-span/get_span_attributes_list/",
        ),
        (
            "get_eval_attributes_list",
            "/tracer/observation-span/get_eval_attributes_list/",
        ),
    ],
)
def test_observation_attribute_pickers_return_sanitized_500_for_programming_defects(
    monkeypatch, action_name, path
):
    from tracer.views.observation_span import ObservationSpanView

    def fail(*_args, **_kwargs):
        raise RuntimeError("private attribute compiler invariant")

    monkeypatch.setattr(AttributeReadSelector, "discover_keys", fail)
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        path,
        {"filters": json.dumps({"project_id": PROJECT_A})},
    )

    response = ObservationSpanView.as_view({"get": action_name})(request)

    assert response.status_code == 500
    payload = json.dumps(response.data)
    assert "could not be loaded" in payload
    assert "compiler invariant" not in payload


@pytest.mark.parametrize(
    ("action_name", "path"),
    [
        (
            "get_span_attributes_list",
            "/tracer/observation-span/get_span_attributes_list/",
        ),
        (
            "get_eval_attributes_list",
            "/tracer/observation-span/get_eval_attributes_list/",
        ),
    ],
)
@pytest.mark.parametrize(
    ("error_code", "sampled", "expected_status"),
    [
        ("read_budget_exceeded", False, 503),
        ("sample_limit", False, 503),
        ("sample_limit", True, 200),
    ],
)
def test_observation_attribute_pickers_only_publish_labelled_samples(
    monkeypatch, action_name, path, error_code, sampled, expected_status
):
    from tracer.views.observation_span import ObservationSpanView

    monkeypatch.setattr(
        AttributeReadSelector,
        "discover_keys",
        lambda *_args, **_kwargs: AttributeKeyRead(
            (AttributeKeyRow("final_status", "string", 1),),
            _metadata(complete=False, error_code=error_code, sampled=sampled),
        ),
    )
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        path,
        {"filters": json.dumps({"project_id": PROJECT_A})},
    )

    response = ObservationSpanView.as_view({"get": action_name})(request)

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.data["result"] == ["final_status"]
        assert response.data["query_complete"] is False
        assert response.data["query_status"] == "sampled"
        assert response.data["query_error_code"] == "sample_limit"
        assert "query_window_start" in response.data
        assert "query_window_end" in response.data
    else:
        assert "temporarily unavailable" in json.dumps(response.data)


@pytest.mark.parametrize(
    ("action_name", "path"),
    [
        (
            "get_span_attributes_list",
            "/tracer/observation-span/get_span_attributes_list/",
        ),
        (
            "get_eval_attributes_list",
            "/tracer/observation-span/get_eval_attributes_list/",
        ),
    ],
)
def test_observation_attribute_pickers_publish_empty_labelled_exact_sample_results(
    monkeypatch, action_name, path
):
    from tracer.views.observation_span import ObservationSpanView

    monkeypatch.setattr(
        AttributeReadSelector,
        "discover_keys",
        lambda *_args, **_kwargs: AttributeKeyRead(
            (),
            _metadata(complete=False, error_code="sample_limit", sampled=True),
        ),
    )
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        path,
        {
            "filters": json.dumps({"project_id": PROJECT_A}),
            "q": "rare_json_key",
        },
    )

    response = ObservationSpanView.as_view({"get": action_name})(request)

    assert response.status_code == 200
    assert response.data["result"] == []
    assert response.data["query_complete"] is False
    assert response.data["query_status"] == "sampled"
    assert response.data["query_error_code"] == "sample_limit"


@pytest.mark.parametrize(
    ("action_name", "path"),
    [
        (
            "get_span_attributes_list",
            "/tracer/observation-span/get_span_attributes_list/",
        ),
        (
            "get_eval_attributes_list",
            "/tracer/observation-span/get_eval_attributes_list/",
        ),
    ],
)
def test_observation_attribute_pickers_reject_empty_generic_sample_results(
    monkeypatch, action_name, path
):
    from tracer.views.observation_span import ObservationSpanView

    monkeypatch.setattr(
        AttributeReadSelector,
        "discover_keys",
        lambda *_args, **_kwargs: AttributeKeyRead(
            (),
            _metadata(complete=False, error_code="sample_limit", sampled=True),
        ),
    )
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        path,
        {"filters": json.dumps({"project_id": PROJECT_A})},
    )

    response = ObservationSpanView.as_view({"get": action_name})(request)

    assert response.status_code == 503
    assert "temporarily unavailable" in json.dumps(response.data)


@pytest.mark.parametrize(
    ("action_name", "path"),
    [
        (
            "get_span_attributes_list",
            "/tracer/observation-span/get_span_attributes_list/",
        ),
        (
            "get_eval_attributes_list",
            "/tracer/observation-span/get_eval_attributes_list/",
        ),
    ],
)
def test_observation_attribute_pickers_reject_empty_read_budget_results(
    monkeypatch, action_name, path
):
    from tracer.views.observation_span import ObservationSpanView

    monkeypatch.setattr(
        AttributeReadSelector,
        "discover_keys",
        lambda *_args, **_kwargs: AttributeKeyRead(
            (),
            _metadata(complete=False, error_code="read_budget_exceeded"),
        ),
    )
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )
    request = _authenticated_get(
        path,
        {"filters": json.dumps({"project_id": PROJECT_A})},
    )

    response = ObservationSpanView.as_view({"get": action_name})(request)

    assert response.status_code == 503
    payload = json.dumps(response.data)
    assert "temporarily unavailable" in payload
    assert "read_budget_exceeded" not in payload


def test_span_attribute_ownership_gate_precedes_any_ch_read(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeKeysView

    calls = 0

    def fail(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        pytest.fail("ClickHouse read crossed the project ownership gate")

    monkeypatch.setattr(V2AttributeQueryExecutor, "execute", fail)
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: False,
    )
    unknown_project = uuid.uuid4()

    request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": str(unknown_project), "q": "final_status"},
    )
    response = SpanAttributeKeysView.as_view()(request)

    assert response.status_code == 404
    assert calls == 0


def test_span_attribute_detail_ownership_gate_precedes_any_ch_read(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeDetailView

    calls = 0

    def fail(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        pytest.fail("ClickHouse read crossed the project ownership gate")

    monkeypatch.setattr(V2AttributeQueryExecutor, "execute", fail)
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: False,
    )

    request = _authenticated_get(
        "/api/traces/span-attribute-detail/",
        {"project_id": PROJECT_A, "key": "final_status"},
    )
    response = SpanAttributeDetailView.as_view()(request)

    assert response.status_code == 404
    assert calls == 0


def test_span_attribute_detail_missing_tenant_context_fails_closed(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeDetailView

    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda *_args, **_kwargs: pytest.fail(
            "tenant-less request queried project scope"
        ),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes.read_or_schedule_exact_snapshot",
        lambda *_args, **_kwargs: pytest.fail("tenant-less request scheduled a worker"),
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-detail/",
        {"project_id": PROJECT_A, "key": "final_status"},
    )
    request.workspace = SimpleNamespace(id="workspace-a")

    response = SpanAttributeDetailView.as_view()(request)

    assert response.status_code == 404
    assert response.data["result"] == "Project not found"


def test_span_attribute_detail_serves_or_schedules_exact_snapshot(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeDetailView

    captured: dict[str, Any] = {}

    def read_or_schedule(namespace, identity, **kwargs):
        captured.update(namespace=namespace, identity=identity, kwargs=kwargs)
        return {
            "key": "final_status",
            "type": "string",
            "count": 3,
            "unique_values": 2,
            "top_values": [
                {"value": "Rejected", "count": 2, "percentage": 66.7},
                {"value": "Accepted", "count": 1, "percentage": 33.3},
            ],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
            "query_refreshing": False,
            "query_refresh_failed": False,
        }

    monkeypatch.setattr(
        "tracer.views.span_attributes.read_or_schedule_exact_snapshot",
        read_or_schedule,
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-detail/",
        {"project_id": PROJECT_A, "key": "final_status", "refresh": "true"},
    )
    request.organization = SimpleNamespace(id="organization-a")
    request.workspace = SimpleNamespace(id="workspace-a")

    response = SpanAttributeDetailView.as_view()(request)

    assert response.status_code == 200
    assert response.data["key"] == "final_status"
    assert response.data["type"] == "string"
    assert response.data["count"] == 3
    assert response.data["unique_values"] == 2
    assert response.data["top_values"] == [
        {"value": "Rejected", "count": 2, "percentage": 66.7},
        {"value": "Accepted", "count": 1, "percentage": 33.3},
    ]
    assert response.data["query_complete"] is True
    assert response.data["query_sampled"] is False
    contract = SpanAttributeDetailResponseSerializer(data=response.data)
    assert contract.is_valid(), contract.errors
    assert captured == {
        "namespace": "attribute-detail",
        "identity": {
            "organization_id": "organization-a",
            "workspace_id": "workspace-a",
            "project_id": PROJECT_A,
            "attribute_key": "final_status",
            "horizon_days": 365,
        },
        "kwargs": {
            "refresh": True,
            "pending_payload": {
                "key": "final_status",
                "type": None,
                "count": 0,
                "unique_values": 0,
                "top_values": [],
                "query_complete": False,
                "query_status": "pending",
                "query_sampled": False,
            },
        },
    }


def test_span_attribute_numeric_detail_contract_accepts_exact_statistics():
    payload = {
        "key": "latency.score",
        "type": "number",
        "count": 4,
        "unique_values": 3,
        "top_values": [
            {"value": 10.0, "count": 2, "percentage": 50.0},
        ],
        "min": 1.0,
        "max": 100.0,
        "avg": 30.25,
        "p50": 10.0,
        "p95": 100.0,
        "stats": {
            "min": 1.0,
            "max": 100.0,
            "avg": 30.25,
            "p50": 10.0,
            "p95": 100.0,
        },
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    contract = SpanAttributeDetailResponseSerializer(data=payload)
    assert contract.is_valid(), contract.errors


@pytest.mark.parametrize(
    ("view_name", "selector_method", "read_result", "path", "params"),
    [
        (
            "SpanAttributeKeysView",
            "discover_keys",
            AttributeKeyRead(
                (AttributeKeyRow("final_status", "string", 1),),
                _metadata(complete=False, error_code="read_budget_exceeded"),
            ),
            "/api/traces/span-attribute-keys/",
            {"project_id": PROJECT_A},
        ),
        (
            "SpanAttributeValuesView",
            "read_values",
            AttributeValueRead(
                (AttributeValueRow("Rechazado", "string", 1),),
                _metadata(complete=False, error_code="read_budget_exceeded"),
            ),
            "/api/traces/span-attribute-values/",
            {"project_id": PROJECT_A, "key": "final_status"},
        ),
    ],
)
def test_span_attribute_views_reject_incomplete_selector_metadata(
    monkeypatch,
    view_name,
    selector_method,
    read_result,
    path,
    params,
):
    from tracer.views import span_attributes

    monkeypatch.setattr(
        AttributeReadSelector,
        selector_method,
        lambda *_args, **_kwargs: read_result,
    )
    monkeypatch.setattr(
        span_attributes,
        "_project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(path, params)

    response = getattr(span_attributes, view_name).as_view()(request)

    assert response.status_code == 503
    payload = json.dumps(response.data)
    assert "temporarily unavailable" in payload
    assert "read_budget_exceeded" not in payload
    assert "final_status" not in payload
    assert "Rechazado" not in payload


def test_legacy_span_attribute_values_publish_honest_empty_bounded_sample(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeValuesView

    monkeypatch.setattr(
        AttributeReadSelector,
        "read_values",
        lambda *_args, **_kwargs: AttributeValueRead(
            (),
            _metadata(complete=False, error_code="sample_limit"),
        ),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-values/",
        {"project_id": PROJECT_A, "key": "ended_reason"},
    )

    response = SpanAttributeValuesView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"] == []
    assert response.data["query_complete"] is False
    assert response.data["query_status"] == "sampled"
    assert response.data["query_error_code"] == "sample_limit"


def test_legacy_span_attribute_values_use_one_bounded_compatibility_slice(
    monkeypatch,
):
    from tracer.views.span_attributes import SpanAttributeValuesView

    captured: dict[str, Any] = {}

    def read_values(self, project_ids, key, **kwargs):
        captured.update(project_ids=project_ids, key=key, **kwargs)
        return AttributeValueRead(
            (AttributeValueRow("assistant-ended-call", "string", 1),),
            AttributeReadMetadata(
                query_complete=True,
                query_status="complete",
                query_error_code=None,
                query_window_start=kwargs["window_start"],
                query_window_end=kwargs["window_end"],
                query_count=2,
            ),
        )

    monkeypatch.setattr(AttributeReadSelector, "read_values", read_values)
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(
        "/api/traces/span-attribute-values/",
        {"project_id": PROJECT_A, "key": "ended_reason", "limit": 50},
    )

    response = SpanAttributeValuesView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"][0]["value"] == "assistant-ended-call"
    assert response.data["query_complete"] is False
    assert response.data["query_status"] == "sampled"
    assert response.data["query_error_code"] == "sample_limit"
    assert captured["project_ids"] == [PROJECT_A]
    assert captured["key"] == "ended_reason"
    assert captured["window_end"] - captured["window_start"] == timedelta(hours=6)


@pytest.mark.parametrize(
    ("view_name", "selector_method", "path", "params"),
    [
        (
            "SpanAttributeKeysView",
            "discover_keys",
            "/api/traces/span-attribute-keys/",
            {"project_id": PROJECT_A},
        ),
        (
            "SpanAttributeValuesView",
            "read_values",
            "/api/traces/span-attribute-values/",
            {"project_id": PROJECT_A, "key": "final_status"},
        ),
    ],
)
def test_span_attribute_views_return_sanitized_500_for_programming_defects(
    monkeypatch,
    view_name,
    selector_method,
    path,
    params,
):
    from tracer.views import span_attributes

    def fail(*_args, **_kwargs):
        raise RuntimeError("attribute compiler invariant failed")

    monkeypatch.setattr(AttributeReadSelector, selector_method, fail)
    monkeypatch.setattr(
        span_attributes,
        "_project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(path, params)

    response = getattr(span_attributes, view_name).as_view()(request)

    assert response.status_code == 500
    serialized = json.dumps(response.data)
    assert "could not be loaded" in serialized
    assert "compiler invariant" not in serialized


@pytest.mark.parametrize(
    ("view_name", "path", "params"),
    [
        (
            "SpanAttributeKeysView",
            "/api/traces/span-attribute-keys/",
            {"project_id": PROJECT_A},
        ),
        (
            "SpanAttributeValuesView",
            "/api/traces/span-attribute-values/",
            {"project_id": PROJECT_A, "key": "final_status"},
        ),
    ],
)
def test_span_attribute_views_sanitize_unexpected_scope_failures(
    monkeypatch,
    view_name,
    path,
    params,
):
    from tracer.views import span_attributes

    def fail_scope(*_args, **_kwargs):
        raise RuntimeError("private ownership database detail")

    monkeypatch.setattr(
        span_attributes,
        "_project_is_in_request_scope",
        fail_scope,
    )
    request = _authenticated_get(path, params)

    response = getattr(span_attributes, view_name).as_view()(request)

    assert response.status_code == 500
    serialized = json.dumps(response.data)
    assert "could not be loaded" in serialized
    assert "ownership database detail" not in serialized


@pytest.mark.parametrize(
    ("view_name", "path", "params"),
    [
        (
            "SpanAttributeKeysView",
            "/api/traces/span-attribute-keys/",
            {"project_id": PROJECT_A},
        ),
        (
            "SpanAttributeValuesView",
            "/api/traces/span-attribute-values/",
            {"project_id": PROJECT_A, "key": "final_status"},
        ),
    ],
)
@pytest.mark.parametrize(
    ("failure", "expected_status", "public_message"),
    [
        (RuntimeError("private selector configuration"), 500, "could not be loaded"),
        (
            ReadDeadlineExceeded("private selector connection timeout"),
            503,
            "temporarily unavailable",
        ),
    ],
)
def test_span_attribute_views_sanitize_selector_construction_failures(
    monkeypatch,
    view_name,
    path,
    params,
    failure,
    expected_status,
    public_message,
):
    from tracer.views import span_attributes

    def fail_selector(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(span_attributes, "AttributeReadSelector", fail_selector)
    monkeypatch.setattr(
        span_attributes,
        "_project_is_in_request_scope",
        lambda _request, _project_id: True,
    )
    request = _authenticated_get(path, params)

    response = getattr(span_attributes, view_name).as_view()(request)

    assert response.status_code == expected_status
    serialized = json.dumps(response.data)
    assert public_message in serialized
    assert "private selector" not in serialized


def test_span_attribute_keys_use_v2_when_legacy_clickhouse_is_disabled(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeKeysView

    captured: dict[str, Any] = {}

    def discover_keys(self, project_ids, exact_key=None, **kwargs):
        captured.update(
            project_ids=project_ids,
            exact_key=exact_key,
            typed_only=self._typed_only,
            json_attribute_mode=self._json_attribute_mode,
            **kwargs,
        )
        return AttributeKeyRead(
            (AttributeKeyRow("json_choices", "array", 1),),
            _metadata(),
        )

    monkeypatch.setattr(AttributeReadSelector, "discover_keys", discover_keys)
    monkeypatch.setattr(
        "tracer.views.span_attributes._project_is_in_request_scope",
        lambda _request, _project_id: True,
    )

    request = _authenticated_get(
        "/api/traces/span-attribute-keys/",
        {"project_id": PROJECT_A, "q": "json_choices"},
    )
    response = SpanAttributeKeysView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"] == [
        {
            "key": "json_choices",
            "type": "array",
            "count": 1,
            "count_exact": False,
        }
    ]
    assert response.data["lookup_mode"] == "exact"
    assert response.data["exact_match"] is True
    assert "browse_status" not in response.data
    contract = SpanAttributeKeysResponseSerializer(data=response.data)
    assert contract.is_valid(), contract.errors
    assert captured == {
        "project_ids": [PROJECT_A],
        "exact_key": "json_choices",
        "typed_only": True,
        "json_attribute_mode": "structured",
    }
