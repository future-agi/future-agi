"""What the attribute pickers serve: scope, cursors, states and refusals.

Which keys and values the reader finds is tested on a real store, in
``trajectdb/tests/test_readers_public_feed_live.py``.
"""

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
    def __init__(self, responder=None):
        self.calls: list[QueryCall] = []
        self.responder = responder or (lambda *_: [])

    def execute(self, query, params, *, timeout_ms, settings):
        call = QueryCall(query, dict(params), timeout_ms, dict(settings))
        self.calls.append(call)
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


def test_timeout_on_first_segment_has_no_retry():
    executor = RecordingExecutor(
        lambda *_: ReadDeadlineExceeded("private deadline detail")
    )
    selector = AttributeReadSelector(executor, now=NOW)

    with pytest.raises(ReadDeadlineExceeded):
        selector.discover_keys([PROJECT_A])

    assert len(executor.calls) == 1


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
            < self._wall_seconds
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
        calls.append((self._mode, project_ids, kwargs))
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
            json_attribute_mode=self._mode,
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


def test_an_exact_key_lookup_offers_what_a_filter_can_use(monkeypatch):
    from tracer.views.span_attributes import SpanAttributeKeysView

    captured: dict[str, Any] = {}

    def discover_keys(self, project_ids, exact_key=None, **kwargs):
        captured.update(
            project_ids=project_ids,
            exact_key=exact_key,
            json_attribute_mode=self._mode,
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
        "json_attribute_mode": "structured",
    }
