"""Regression tests for trace-wide recording gating on value surfaces.

Covers:
1. Exact attribute-detail snapshots (``exact_attribute_detail`` +
   ``tasks.exact_aggregation._attribute_detail_payload``).
2. System-metric filter value pickers (``filter_value_reads`` +
   ``DashboardViewSet.filter_values`` + ``ai_filter``).
3. Dashboard breakdown series labels on both spans (``system_metric`` /
   ``custom_attribute``) and eval usage (``eval_metric``) builders, plus
   ``DashboardWidgetViewSet._execute_ch_query_config``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException

from tracer.services.clickhouse.application_read_policy import (
    application_read_settings,
)
from tracer.services.clickhouse.exact_attribute_detail import (
    read_exact_attribute_detail,
)
from tracer.services.clickhouse.filter_value_reads import (
    FilterValueRead,
    gate_session_filter_options,
    read_end_user_filter_value_cursor_page,
    read_session_message_filter_values,
    read_span_system_filter_value_cursor_page,
    read_span_system_filter_values,
)
from tracer.services.clickhouse.query_builders.dataset_dashboard import (
    DatasetQueryBuilder,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.value_recording_gate import (
    decide_url_values,
    link_placeholders,
)
from tracer.services.exact_aggregation_cache import exact_payload_is_complete
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    TraceEvidenceLaneDeclined,
    TraceEvidenceUnavailable,
    strict_mode_value,
)

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
ORG_ID = "00000000-0000-4000-8000-000000000010"
WORKSPACE_ID = "00000000-0000-4000-8000-000000000020"

WITHHELD_CALL_ID = "11111111-1111-4111-8111-111111111111"
KEPT_CALL_ID = "22222222-2222-4222-8222-222222222222"

WITHHELD_TRACE = "trace-withheld-01"
WITHHELD_RESOURCE_TRACE = "trace-withheld-resource-02"
KEPT_TRACE = "trace-kept-03"

RECORDING_URL_WITHHELD = "https://recordings.example.test/calls/secret-audio.mp3"
GENERIC_URL_WITHHELD = "https://cdn.example.test/attachments/other-asset.png"
RECORDING_URL_KEPT = "https://recordings.example.test/calls/kept-audio.mp3"

END_USER_WITHHELD_ID = "33333333-3333-4333-8333-333333333331"
END_USER_GENERIC_ID = "33333333-3333-4333-8333-333333333332"
END_USER_KEPT_ID = "33333333-3333-4333-8333-333333333333"

SESSION_WITHHELD_ID = "44444444-4444-4444-8444-444444444441"
SESSION_KEPT_ID = "44444444-4444-4444-8444-444444444442"


def _evidence_element(
    *,
    links: list[str] | None = None,
    origin: int = 0,
) -> tuple[Any, ...]:
    return (
        list(links or []),
        "",
        origin,
        [],
        0,
        [],
        [],
        [],
        "",
    )


def _stub_recording_visibility(
    monkeypatch: pytest.MonkeyPatch,
    *,
    has_calls: bool = True,
    withheld_calls: frozenset[str] = frozenset({WITHHELD_CALL_ID}),
) -> None:
    from simulate.utils import recording_visibility

    monkeypatch.setattr(
        recording_visibility,
        "organization_has_calls",
        lambda org, _memo=None: True if org is None else has_calls,
    )
    monkeypatch.setattr(
        recording_visibility,
        "resolve_provider_call_ids",
        lambda _provider_ids, _org, _memo=None: {},
    )
    monkeypatch.setattr(
        recording_visibility,
        "withheld_linked_call_ids",
        lambda call_ids, org, _memo=None: (
            set(call_ids)
            if org is None
            else {cid for cid in call_ids if cid in withheld_calls}
        ),
    )


class _FakeTraceStore:
    """In-memory ``EvidenceExecute`` backing source, probe, and evidence SQL."""

    def __init__(
        self,
        *,
        value_sources: dict[str, list[dict[str, Any]]],
        trace_evidence: dict[tuple[str, str], list[tuple[Any, ...]]],
        resource_marked_traces: set[tuple[str, str]] | None = None,
        fail_evidence: bool = False,
        only_when_unbounded: set[str] | None = None,
    ) -> None:
        self.value_sources = value_sources
        self.trace_evidence = trace_evidence
        self.resource_marked_traces = set(resource_marked_traces or ())
        self.fail_evidence = fail_evidence
        self.only_when_unbounded = set(only_when_unbounded or ())
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(
        self,
        statement: str,
        params: dict[str, Any],
        _settings: dict[str, Any],
        _timeout_ms: int,
    ) -> list[dict[str, Any]]:
        self.calls.append((statement, dict(params)))
        if "sv_values" in params:
            bounded = "sv_from" in params or "sv_to" in params
            projects = set(params.get("sv_projects") or ())
            rows: list[dict[str, Any]] = []
            for value in params["sv_values"]:
                if bounded and value in self.only_when_unbounded:
                    continue
                for entry in self.value_sources.get(value, []):
                    if entry["project_id"] not in projects:
                        continue
                    rows.append(
                        {
                            "sv_value": value,
                            "sv_project_id": entry["project_id"],
                            "sv_trace_id": entry["trace_id"],
                            "sv_last": entry.get(
                                "last", datetime(2026, 4, 1, tzinfo=UTC)
                            ),
                            "sv_resource_mark": entry.get("resource_mark", 0),
                        }
                    )
            return rows

        pairs = [
            (pid, tid) for pid, tid in (params.get("ev_pairs") or ()) if pid and tid
        ]
        if "ev_resource_mark" in statement:
            return [
                {
                    "ev_project_id": pid,
                    "ev_trace_id": tid,
                    "ev_resource_mark": (
                        1 if (pid, tid) in self.resource_marked_traces else 0
                    ),
                }
                for pid, tid in pairs
            ]
        if "ev_rows" in statement:
            if self.fail_evidence:
                raise TraceEvidenceUnavailable("probe failed")
            return [
                {"ev_project_id": pid, "ev_trace_id": tid, "ev_rows": 1}
                for pid, tid in pairs
            ]
        if "evidence_rows" in statement:
            if self.fail_evidence:
                raise TraceEvidenceUnavailable("evidence failed")
            out: list[dict[str, Any]] = []
            for pid, tid in pairs:
                elems = self.trace_evidence.get((pid, tid), [])
                out.append(
                    {
                        "ev_project_id": pid,
                        "ev_trace_id": tid,
                        "evidence_rows": len(elems),
                        "evidence": elems,
                    }
                )
            return out
        raise AssertionError(f"Unexpected SQL in fake trace store: {statement[:120]}")


def _detail_row(
    *,
    attribute_type: str,
    value_json: str,
    value_count: int,
    type_count: int,
    unique_values: int,
    span_count: int,
) -> dict[str, Any]:
    return {
        "attribute_type": attribute_type,
        "value_json": value_json,
        "value_count": value_count,
        "type_count": type_count,
        "unique_values": unique_values,
        "numeric_min": None,
        "numeric_max": None,
        "numeric_avg": None,
        "numeric_p50": None,
        "numeric_p95": None,
        "span_count": span_count,
    }


def _standard_store(
    *,
    extra_sources: dict[str, list[dict[str, Any]]] | None = None,
    fail_evidence: bool = False,
    only_when_unbounded: set[str] | None = None,
) -> _FakeTraceStore:
    value_sources: dict[str, list[dict[str, Any]]] = {
        RECORDING_URL_WITHHELD: [
            {"project_id": PROJECT_ID, "trace_id": WITHHELD_TRACE}
        ],
        GENERIC_URL_WITHHELD: [{"project_id": PROJECT_ID, "trace_id": WITHHELD_TRACE}],
        RECORDING_URL_KEPT: [{"project_id": PROJECT_ID, "trace_id": KEPT_TRACE}],
    }
    if extra_sources:
        value_sources.update(extra_sources)
    return _FakeTraceStore(
        value_sources=value_sources,
        trace_evidence={
            (PROJECT_ID, WITHHELD_TRACE): [_evidence_element(links=[WITHHELD_CALL_ID])],
            (PROJECT_ID, WITHHELD_RESOURCE_TRACE): [_evidence_element(origin=1)],
            (PROJECT_ID, KEPT_TRACE): [_evidence_element(links=[KEPT_CALL_ID])],
        },
        resource_marked_traces={(PROJECT_ID, WITHHELD_RESOURCE_TRACE)},
        fail_evidence=fail_evidence,
        only_when_unbounded=only_when_unbounded,
    )


# ---------------------------------------------------------------------------
# Surface 1: Attribute-detail exact snapshot
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_exact_attribute_detail_gates_string_urls_by_source_trace(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    rows = [
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(RECORDING_URL_WITHHELD),
            value_count=5,
            type_count=12,
            unique_values=4,
            span_count=12,
        ),
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(GENERIC_URL_WITHHELD),
            value_count=3,
            type_count=12,
            unique_values=4,
            span_count=12,
        ),
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(RECORDING_URL_KEPT),
            value_count=2,
            type_count=12,
            unique_values=4,
            span_count=12,
        ),
        _detail_row(
            attribute_type="string",
            value_json=json.dumps("plain-label"),
            value_count=2,
            type_count=12,
            unique_values=4,
            span_count=12,
        ),
    ]
    executor = SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(data=rows))
    org = SimpleNamespace(id=ORG_ID)

    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="recording_url",
        executor=executor,
        organization=org,
        trace_execute=store,
    )

    served_values = [item["value"] for item in payload["top_values"]]
    assert RECORDING_URL_WITHHELD not in served_values
    assert GENERIC_URL_WITHHELD not in served_values
    assert served_values == [
        "[link not shown 2]",
        "[link not shown 1]",
        RECORDING_URL_KEPT,
        "plain-label",
    ]
    # An entry without its link keeps its numbers.
    assert [item["count"] for item in payload["top_values"]] == [5, 3, 2, 2]
    assert payload["query_complete"] is True
    assert payload["query_status"] == "complete"
    assert exact_payload_is_complete(payload) is True


@pytest.mark.unit
def test_exact_attribute_detail_gates_attributes_extra_json_urls(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    withheld_raw = json.dumps({"audio": RECORDING_URL_WITHHELD})
    kept_raw = json.dumps([RECORDING_URL_KEPT])
    store = _standard_store(
        extra_sources={
            withheld_raw: [{"project_id": PROJECT_ID, "trace_id": WITHHELD_TRACE}],
            kept_raw: [{"project_id": PROJECT_ID, "trace_id": KEPT_TRACE}],
        }
    )
    rows = [
        _detail_row(
            attribute_type="map",
            value_json=withheld_raw,
            value_count=3,
            type_count=3,
            unique_values=1,
            span_count=5,
        ),
        _detail_row(
            attribute_type="array",
            value_json=kept_raw,
            value_count=2,
            type_count=2,
            unique_values=1,
            span_count=5,
        ),
    ]
    executor = SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(data=rows))

    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="media_payload",
        executor=executor,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    rendered = json.dumps(payload)
    assert RECORDING_URL_WITHHELD not in rendered
    # A map or list is shown as strict mode serves it, with its numbers.
    [withheld_entry, kept_entry] = payload["top_values"]
    assert withheld_entry["value"] == strict_mode_value(
        {"audio": RECORDING_URL_WITHHELD}
    )
    assert (withheld_entry["type"], withheld_entry["count"]) == ("map", 3)
    assert kept_entry["value"] == [RECORDING_URL_KEPT]
    assert payload["query_complete"] is True
    assert any(
        "JSONExtractRaw(attributes_extra, %(sv_key)s)" in sql
        for sql, _params in store.calls
    )


@pytest.mark.unit
@pytest.mark.parametrize("has_calls", [True, False])
def test_exact_attribute_detail_of_a_resource_only_marked_trace(monkeypatch, has_calls):
    # The value-bearing span has sv_resource_mark=0 while a sibling span of the
    # same trace carries a resource-only mark. The mark is looked up where the
    # organization has simulation runs; without any run there is none to name.
    _stub_recording_visibility(monkeypatch, has_calls=has_calls)
    store = _standard_store(
        extra_sources={
            RECORDING_URL_WITHHELD: [
                {
                    "project_id": PROJECT_ID,
                    "trace_id": WITHHELD_RESOURCE_TRACE,
                    "resource_mark": 0,
                }
            ]
        }
    )
    rows = [
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(RECORDING_URL_WITHHELD),
            value_count=4,
            type_count=4,
            unique_values=1,
            span_count=4,
        )
    ]
    executor = SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(data=rows))

    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="audio_ref",
        executor=executor,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    [entry] = payload["top_values"]
    assert entry["value"] == (
        "[link not shown 1]" if has_calls else RECORDING_URL_WITHHELD
    )
    assert entry["count"] == 4
    assert bool(store.calls) is has_calls
    assert payload["query_complete"] is True


@pytest.mark.unit
def test_exact_attribute_detail_evidence_read_error_hides_urls_and_degrades(
    monkeypatch,
):
    # An evidence read that fails leaves the links out and marks the detail
    # degraded, so the worker does not publish it as a complete snapshot and
    # the refresh is retried.
    _stub_recording_visibility(monkeypatch)
    store = _standard_store(fail_evidence=True)
    rows = [
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(RECORDING_URL_KEPT),
            value_count=2,
            type_count=4,
            unique_values=2,
            span_count=4,
        ),
        _detail_row(
            attribute_type="string",
            value_json=json.dumps("safe-plain"),
            value_count=2,
            type_count=4,
            unique_values=2,
            span_count=4,
        ),
    ]
    executor = SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(data=rows))

    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="recording_url",
        executor=executor,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert {item["value"] for item in payload["top_values"]} == {
        "[link not shown 1]",
        "safe-plain",
    }
    assert "://" not in json.dumps(payload["top_values"])
    assert payload["count"] == 4
    assert payload["unique_values"] == 2
    assert payload["query_complete"] is False
    assert payload["query_status"] == "degraded"
    assert payload["query_error_code"] == "query_failed"
    assert exact_payload_is_complete(payload) is False


@pytest.mark.unit
def test_exact_attribute_detail_read_only_lane_hides_urls_and_stays_complete(
    monkeypatch,
):
    # A server-enforced read-only lane refuses every evidence read. That is a
    # standing setting, not a transient error: the value is shown without its
    # link and the detail stays publishable.
    from tracer.services.clickhouse.v2 import query_service

    def never_read(*_args, **_kwargs):
        raise AssertionError("a read-only lane must not send evidence reads")

    monkeypatch.setattr(
        query_service,
        "get_v2_query_client",
        lambda: SimpleNamespace(server_enforced_readonly=True, execute_read=never_read),
    )
    _stub_recording_visibility(monkeypatch)
    rows = [
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(RECORDING_URL_KEPT),
            value_count=2,
            type_count=4,
            unique_values=2,
            span_count=4,
        ),
        _detail_row(
            attribute_type="string",
            value_json=json.dumps("safe-plain"),
            value_count=2,
            type_count=4,
            unique_values=2,
            span_count=4,
        ),
    ]
    executor = SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(data=rows))

    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="recording_url",
        executor=executor,
        organization=SimpleNamespace(id=ORG_ID),
    )

    assert {item["value"] for item in payload["top_values"]} == {
        "[link not shown 1]",
        "safe-plain",
    }
    assert payload["query_complete"] is True
    assert payload["query_status"] == "complete"
    assert "query_error_code" not in payload
    assert exact_payload_is_complete(payload) is True


@pytest.mark.unit
def test_decide_url_values_flags_errored_only_for_failed_lookups():
    def failing_execute(*_args, **_kwargs):
        raise RuntimeError("clickhouse timeout")

    failed = decide_url_values(
        [RECORDING_URL_KEPT],
        project_ids=[PROJECT_ID],
        value_sql="attrs_string[%(sv_key)s]",
        held_sql="mapContains(attrs_string, %(sv_key)s)",
        attribute_key="recording_url",
        trace_execute=failing_execute,
    )
    assert failed.served == frozenset()
    assert failed.omitted == frozenset({RECORDING_URL_KEPT})
    assert failed.errored is True

    def declined_execute(*_args, **_kwargs):
        raise TraceEvidenceLaneDeclined("read-only lane")

    declined = decide_url_values(
        [RECORDING_URL_KEPT],
        project_ids=[PROJECT_ID],
        value_sql="attrs_string[%(sv_key)s]",
        held_sql="mapContains(attrs_string, %(sv_key)s)",
        attribute_key="recording_url",
        trace_execute=declined_execute,
    )
    assert declined.omitted == frozenset({RECORDING_URL_KEPT})
    assert declined.errored is False

    no_source = decide_url_values(
        ["https://docs.example.test/no-source"],
        project_ids=[PROJECT_ID],
        value_sql="attrs_string[%(sv_key)s]",
        held_sql="mapContains(attrs_string, %(sv_key)s)",
        attribute_key="recording_url",
        trace_execute=_standard_store(),
    )
    assert no_source.omitted == frozenset({"https://docs.example.test/no-source"})
    assert no_source.errored is False


@pytest.mark.unit
def test_exact_attribute_detail_hides_url_without_source_trace(monkeypatch):
    # A URL value whose source trace is not found (outside the lookup) is
    # shown without its link; the snapshot stays publishable.
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    orphan_url = "https://docs.example.test/no-source"
    rows = [
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(orphan_url),
            value_count=3,
            type_count=5,
            unique_values=3,
            span_count=5,
        ),
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(RECORDING_URL_KEPT),
            value_count=1,
            type_count=5,
            unique_values=3,
            span_count=5,
        ),
        _detail_row(
            attribute_type="string",
            value_json=json.dumps("safe-plain"),
            value_count=1,
            type_count=5,
            unique_values=3,
            span_count=5,
        ),
    ]
    executor = SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(data=rows))

    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="recording_url",
        executor=executor,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert [item["value"] for item in payload["top_values"]] == [
        "[link not shown 1]",
        RECORDING_URL_KEPT,
        "safe-plain",
    ]
    assert orphan_url not in json.dumps(payload)
    assert payload["query_complete"] is True
    assert exact_payload_is_complete(payload) is True


@pytest.mark.unit
def test_attribute_detail_worker_passes_organization_to_reader(monkeypatch):
    from accounts.models import Workspace
    from tracer.tasks import exact_aggregation
    from tracer.utils import workspace_scope

    org = SimpleNamespace(id=ORG_ID)
    ws = SimpleNamespace(id=WORKSPACE_ID, organization=org)
    captured: dict[str, Any] = {}

    def fake_read(**kwargs):
        captured.update(kwargs)
        return {"query_complete": True, "query_status": "complete"}

    ws_qs = MagicMock()
    ws_qs.get.return_value = ws
    proj_qs = MagicMock()
    proj_qs.filter.return_value.exists.return_value = True

    monkeypatch.setattr(Workspace.objects, "select_related", lambda *_a, **_kw: ws_qs)
    monkeypatch.setattr(
        workspace_scope, "project_queryset_for_stored_workspace", lambda _ws: proj_qs
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.exact_attribute_detail.read_exact_attribute_detail",
        fake_read,
    )

    exact_aggregation._attribute_detail_payload(
        {
            "organization_id": ORG_ID,
            "workspace_id": WORKSPACE_ID,
            "project_id": PROJECT_ID,
            "attribute_key": "recording_url",
            "horizon_days": 30,
        }
    )

    assert captured["organization"] is org
    assert captured["project_id"] == PROJECT_ID
    assert captured["attribute_key"] == "recording_url"


# ---------------------------------------------------------------------------
# Surface 2: System-metric filter values
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("metric_name", ["name", "model", "tag", "ended_reason"])
def test_system_filter_values_gate_urls_across_metrics(monkeypatch, metric_name):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(
            data=[
                {"val": "plain-value"},
                {"val": RECORDING_URL_WITHHELD},
                {"val": GENERIC_URL_WITHHELD},
                {"val": RECORDING_URL_KEPT},
            ]
        )
    )

    read = read_span_system_filter_values(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name=metric_name,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert read.query_complete is True
    assert RECORDING_URL_WITHHELD not in read.values
    assert GENERIC_URL_WITHHELD not in read.values
    assert read.values == ("plain-value", RECORDING_URL_KEPT)
    if metric_name == "tag":
        source_sql = store.calls[0][0]
        assert "arrayJoin(" in source_sql
        assert "arrayFilter(" in source_sql
        assert "has(sv_wanted, sv_value)" not in source_sql


@pytest.mark.unit
def test_system_filter_values_drop_unverified_urls_on_evidence_error(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store(fail_evidence=True)
    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(
            data=[
                {"val": "plain-value"},
                {"val": RECORDING_URL_KEPT},
            ]
        )
    )

    read = read_span_system_filter_values(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="name",
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert read.query_complete is True
    assert read.query_error_code is None
    assert read.values == ("plain-value",)
    assert all("://" not in value for value in read.values)


SAVED_ONLY_TAG_URL = "https://github.com/acme/app/issues/42"


@pytest.mark.unit
def test_tag_filter_values_drop_saved_only_url_tag_and_keep_page(monkeypatch):
    # FI_SAVED_TAGS_ENABLED on: the picker lists a URL tag saved in the UI that
    # no span carries. It has no span source, so it is dropped, and every other
    # tag (including a verified URL tag) is still served.
    from tracer.services.clickhouse import filter_value_reads

    monkeypatch.setattr(filter_value_reads, "saved_tags_joinable", lambda: True)
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(
            data=[
                {"val": "prod"},
                {"val": SAVED_ONLY_TAG_URL},
                {"val": RECORDING_URL_KEPT},
            ]
        )
    )

    read = read_span_system_filter_values(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="tag",
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert read.query_complete is True
    assert read.query_error_code is None
    assert read.values == ("prod", RECORDING_URL_KEPT)

    now = datetime(2026, 4, 2, tzinfo=UTC)
    page = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="tag",
        page_size=2,
        window_start=now - timedelta(days=7),
        window_end=now,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert page.complete is True
    assert page.values == ("prod", RECORDING_URL_KEPT)
    assert page.metadata()["query_complete"] is True


@pytest.mark.unit
def test_system_filter_values_read_only_lane_keeps_picker(monkeypatch):
    # A server-enforced read-only ClickHouse lane refuses every evidence read
    # (``TraceEvidenceUnavailable`` from ``evidence_execute``). URL values are
    # dropped; the picker still answers instead of a 503.
    from tracer.services.clickhouse.v2 import query_service

    def never_read(*_args, **_kwargs):
        raise AssertionError("a read-only lane must not send evidence reads")

    monkeypatch.setattr(
        query_service,
        "get_v2_query_client",
        lambda: SimpleNamespace(server_enforced_readonly=True, execute_read=never_read),
    )
    _stub_recording_visibility(monkeypatch)
    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(
            data=[{"val": "plain-value"}, {"val": RECORDING_URL_KEPT}]
        )
    )

    read = read_span_system_filter_values(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="name",
        organization=SimpleNamespace(id=ORG_ID),
    )

    assert read.query_complete is True
    assert read.query_error_code is None
    assert read.values == ("plain-value",)


@pytest.mark.unit
def test_system_filter_value_cursor_page_gates_urls_and_keeps_cursor_clean(
    monkeypatch,
):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    now = datetime(2026, 4, 2, tzinfo=UTC)
    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(
            data=[
                {"val": "alpha"},
                {"val": GENERIC_URL_WITHHELD},
                {"val": RECORDING_URL_KEPT},
                {"val": RECORDING_URL_WITHHELD},
            ]
        )
    )

    page = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="model",
        page_size=2,
        window_start=now - timedelta(days=7),
        window_end=now,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert page.complete is True
    assert page.values == ("alpha", RECORDING_URL_KEPT)
    assert RECORDING_URL_WITHHELD not in page.values
    assert GENERIC_URL_WITHHELD not in page.values
    assert page.next_value_after not in {RECORDING_URL_WITHHELD, GENERIC_URL_WITHHELD}

    failing_store = _standard_store(fail_evidence=True)
    failed_page = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="model",
        page_size=2,
        window_start=now - timedelta(days=7),
        window_end=now,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=failing_store,
    )
    assert failed_page.complete is True
    assert "alpha" in failed_page.values
    assert all("://" not in value for value in failed_page.values)
    assert failed_page.metadata()["query_complete"] is True


@pytest.mark.unit
def test_end_user_filter_value_cursor_page_gates_urls_and_drops_unverified(
    monkeypatch,
):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store(
        extra_sources={
            END_USER_WITHHELD_ID: [
                {"project_id": PROJECT_ID, "trace_id": WITHHELD_TRACE}
            ],
            END_USER_GENERIC_ID: [
                {"project_id": PROJECT_ID, "trace_id": WITHHELD_TRACE}
            ],
            END_USER_KEPT_ID: [{"project_id": PROJECT_ID, "trace_id": KEPT_TRACE}],
        }
    )

    all_users = sorted(
        [
            "alice",
            GENERIC_URL_WITHHELD,
            RECORDING_URL_KEPT,
            RECORDING_URL_WITHHELD,
            "zoe",
        ]
    )
    uid_map = {
        RECORDING_URL_WITHHELD: END_USER_WITHHELD_ID,
        GENERIC_URL_WITHHELD: END_USER_GENERIC_ID,
        RECORDING_URL_KEPT: END_USER_KEPT_ID,
    }

    def fake_ch_query(sql: str, params: dict[str, Any], **_kwargs):
        if "url_values" in params:
            return SimpleNamespace(
                data=[
                    {"val": val, "end_user_id": uid_map[val]}
                    for val in params["url_values"]
                    if val in uid_map
                ]
            )
        after = params.get("value_after")
        filtered = [v for v in all_users if after is None or v > after]
        return SimpleNamespace(
            data=[{"val": v} for v in filtered[: int(params["result_limit"])]]
        )

    analytics = SimpleNamespace(execute_ch_query=fake_ch_query)

    page = read_end_user_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        source_column="user_id",
        page_size=2,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert page.complete is True
    assert page.values == ("alice", RECORDING_URL_KEPT)
    assert RECORDING_URL_WITHHELD not in page.values
    assert GENERIC_URL_WITHHELD not in page.values
    assert page.next_value_after == RECORDING_URL_KEPT
    assert page.has_more is True

    failed_page = read_end_user_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        source_column="user_id",
        page_size=2,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=_standard_store(
            extra_sources=store.value_sources, fail_evidence=True
        ),
    )
    assert failed_page.complete is True
    assert failed_page.values == ("alice", "zoe")


@pytest.mark.unit
def test_session_message_filter_values_gate_urls_and_drop_unverified(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(
            data=[
                {"val": "hello"},
                {"val": RECORDING_URL_WITHHELD},
                {"val": GENERIC_URL_WITHHELD},
                {"val": RECORDING_URL_KEPT},
            ]
        )
    )

    read = read_session_message_filter_values(
        analytics,
        project_id=PROJECT_ID,
        message_position="first",
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert read.query_complete is True
    assert read.values == ("hello", RECORDING_URL_KEPT)
    assert RECORDING_URL_WITHHELD not in read.values
    assert GENERIC_URL_WITHHELD not in read.values

    failed = read_session_message_filter_values(
        analytics,
        project_id=PROJECT_ID,
        message_position="first",
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=_standard_store(fail_evidence=True),
    )
    assert failed.query_complete is True
    assert failed.query_error_code is None
    assert failed.values == ("hello",)


@pytest.mark.unit
def test_dashboard_filter_values_http_passes_org_gates_sessions_and_returns_503(
    monkeypatch,
):
    from tracer.services import simulation_recordings
    from tracer.services.clickhouse.v2 import trace_session_dict_reader
    from tracer.views import dashboard as dashboard_view

    _stub_recording_visibility(monkeypatch)
    org = SimpleNamespace(id=ORG_ID)
    ws = SimpleNamespace(id=WORKSPACE_ID, organization=org)

    class _ScopeStub:
        def values_list(self, *_args, **_kwargs):
            return [PROJECT_ID]

        def filter(self, **_kwargs):
            return self

        def order_by(self, *_args):
            return self

    monkeypatch.setattr(
        dashboard_view,
        "project_queryset_for_request",
        lambda _req: _ScopeStub(),
    )
    monkeypatch.setattr(
        dashboard_view,
        "_run_filter_value_pg_read",
        lambda _deadline, read: read(),
    )
    monkeypatch.setattr(
        dashboard_view,
        "V2AnalyticsQueryService",
        lambda: SimpleNamespace(
            execute_ch_query=lambda *_a, **_kw: SimpleNamespace(data=[])
        ),
    )

    # 1. Legacy system_metric passes organization and maps gate failure to 503.
    captured_kwargs: dict[str, Any] = {}

    def fake_legacy_read(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        now = datetime(2026, 4, 2, tzinfo=UTC)
        return FilterValueRead(
            (), False, "recording_gate_unavailable", now - timedelta(days=7), now
        )

    monkeypatch.setattr(
        dashboard_view, "read_span_system_filter_values", fake_legacy_read
    )
    request = SimpleNamespace(
        validated_query_data={
            "metric_name": "name",
            "metric_type": "system_metric",
            "source": "traces",
            "project_ids": [PROJECT_ID],
            "search": "",
        },
        organization=org,
        workspace=ws,
    )
    response = dashboard_view.DashboardViewSet.filter_values.__wrapped__(
        dashboard_view.DashboardViewSet(), request
    )
    assert captured_kwargs["organization"] is org
    assert response.status_code == 503

    # 2. Hydrated session options with URLs: the withheld session stays in the
    # list without its link, the kept one is served as read.
    session_store = _standard_store(
        extra_sources={
            SESSION_WITHHELD_ID: [
                {"project_id": PROJECT_ID, "trace_id": WITHHELD_TRACE}
            ],
            SESSION_KEPT_ID: [{"project_id": PROJECT_ID, "trace_id": KEPT_TRACE}],
        }
    )
    monkeypatch.setattr(simulation_recordings, "evidence_execute", session_store)
    monkeypatch.setattr(
        dashboard_view,
        "read_span_system_filter_values",
        lambda *_a, **_kw: FilterValueRead(
            (SESSION_WITHHELD_ID, SESSION_KEPT_ID),
            True,
            None,
            datetime(2026, 4, 1, tzinfo=UTC),
            datetime(2026, 4, 2, tzinfo=UTC),
        ),
    )
    monkeypatch.setattr(
        trace_session_dict_reader,
        "resolve_session_fields",
        lambda *_a, **_kw: {
            SESSION_WITHHELD_ID: {
                "display_name": "Call Session",
                "external_session_id": RECORDING_URL_WITHHELD,
            },
            SESSION_KEPT_ID: {
                "display_name": "Kept Session",
                "external_session_id": RECORDING_URL_KEPT,
            },
        },
    )
    session_request = SimpleNamespace(
        validated_query_data={
            "metric_name": "session",
            "metric_type": "system_metric",
            "source": "traces",
            "project_ids": [PROJECT_ID],
            "search": "",
        },
        organization=org,
        workspace=ws,
    )
    session_response = dashboard_view.DashboardViewSet.filter_values.__wrapped__(
        dashboard_view.DashboardViewSet(), session_request
    )
    assert session_response.status_code == 200
    assert RECORDING_URL_WITHHELD not in json.dumps(session_response.data)
    assert session_response.data["result"]["values"] == [
        {"value": SESSION_WITHHELD_ID, "label": "Call Session"},
        {
            "value": SESSION_KEPT_ID,
            "label": "Kept Session",
            "description": RECORDING_URL_KEPT,
        },
    ]


@pytest.mark.unit
def test_ai_filter_passes_organization_to_system_filter_value_reader(monkeypatch):
    from model_hub.views import ai_filter
    from tracer.services.clickhouse import filter_value_reads
    from tracer.services.clickhouse.v2 import query_service

    org = SimpleNamespace(id=ORG_ID)
    captured: dict[str, Any] = {}

    def fake_read(_analytics, **kwargs):
        captured.update(kwargs)
        now = datetime(2026, 4, 2, tzinfo=UTC)
        return FilterValueRead(("gpt-4o",), True, None, now - timedelta(days=7), now)

    monkeypatch.setattr(
        query_service, "V2AnalyticsQueryService", lambda: SimpleNamespace()
    )
    monkeypatch.setattr(filter_value_reads, "read_span_system_filter_values", fake_read)

    values = ai_filter._fetch_trace_field_values(
        [PROJECT_ID],
        "model",
        "system_metric",
        search_query="gpt",
        organization=org,
    )

    assert values == ["gpt-4o"]
    assert captured["organization"] is org


# ---------------------------------------------------------------------------
# Surface 3: Dashboard breakdowns (spans & eval usage builders)
# ---------------------------------------------------------------------------


def _dashboard_config(
    *,
    metric: dict[str, Any],
    breakdowns: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "project_ids": [PROJECT_ID],
        "organization_id": ORG_ID,
        "workspace_id": WORKSPACE_ID,
        "granularity": "day",
        "time_range": {
            "preset": "custom",
            "custom_start": "2026-04-01T00:00:00Z",
            "custom_end": "2026-04-02T00:00:00Z",
        },
        "metrics": [metric],
        "filters": [],
        "breakdowns": breakdowns,
    }


@pytest.mark.unit
def test_dashboard_spans_breakdown_gates_custom_string_attribute_urls(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_spans",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = DashboardQueryBuilderV2(
        _dashboard_config(
            metric=metric,
            breakdowns=[
                {
                    "type": "custom_attribute",
                    "name": "recording_url",
                    "attribute_type": "string",
                }
            ],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_WITHHELD, "value": 5},
        {"time_bucket": bucket, "breakdown_value": GENERIC_URL_WITHHELD, "value": 4},
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 3},
        {"time_bucket": bucket, "breakdown_value": "plain-bucket", "value": 2},
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    series_names = [s["name"] for s in formatted["metrics"][0]["series"]]
    assert RECORDING_URL_WITHHELD not in series_names
    assert GENERIC_URL_WITHHELD not in series_names
    # A group whose link is not shown keeps its place and its numbers.
    assert series_names == [
        "[link not shown 2]",
        "[link not shown 1]",
        RECORDING_URL_KEPT,
        "plain-bucket",
    ]
    assert formatted["metrics"][0]["series"][0]["data"][0]["value"] == 5
    assert formatted["metrics"][0]["query_complete"] is True
    assert formatted["metrics"][0]["query_status"] == "complete"


@pytest.mark.unit
def test_dashboard_eval_metric_breakdown_gates_custom_attr_urls_with_widening(
    monkeypatch,
):
    _stub_recording_visibility(monkeypatch)
    # Eval created in [2026-04-01, 2026-04-02] may join an older root span:
    # Pass 1 (bounded) returns empty for RECORDING_URL_KEPT; Pass 2 (widened)
    # finds the older keeping trace.
    store = _standard_store(only_when_unbounded={RECORDING_URL_KEPT})
    metric = {
        "id": "m_eval",
        "name": "tone_eval",
        "type": "eval_metric",
        "aggregation": "avg",
    }
    builder = DashboardQueryBuilderV2(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "custom_attribute", "name": "recording_url"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": RECORDING_URL_WITHHELD,
            "value": 0.9,
        },
        {"time_bucket": bucket, "breakdown_value": GENERIC_URL_WITHHELD, "value": 0.8},
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 0.7},
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    series_names = [s["name"] for s in formatted["metrics"][0]["series"]]
    assert RECORDING_URL_WITHHELD not in series_names
    assert GENERIC_URL_WITHHELD not in series_names
    assert series_names == [
        "[link not shown 2]",
        "[link not shown 1]",
        RECORDING_URL_KEPT,
    ]
    assert formatted["metrics"][0]["query_complete"] is True
    source_calls = [params for _sql, params in store.calls if "sv_values" in params]
    assert any("sv_from" in params for params in source_calls)
    assert any(
        "sv_from" not in params and RECORDING_URL_KEPT in params["sv_values"]
        for params in source_calls
    )


@pytest.mark.unit
def test_dashboard_multi_breakdown_gates_custom_attribute_segments_and_ambiguous(
    monkeypatch,
):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_multi",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = DashboardQueryBuilderV2(
        _dashboard_config(
            metric=metric,
            breakdowns=[
                {"type": "system_metric", "name": "model"},
                {
                    "type": "custom_attribute",
                    "name": "recording_url",
                    "attribute_type": "string",
                },
            ],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / {RECORDING_URL_WITHHELD}",
            "value": 5,
        },
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / {RECORDING_URL_KEPT}",
            "value": 3,
        },
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )
    assert [s["name"] for s in formatted["metrics"][0]["series"]] == [
        "gpt-4o / [link not shown 1]",
        f"gpt-4o / {RECORDING_URL_KEPT}",
    ]
    assert formatted["metrics"][0]["query_complete"] is True

    # With an ambiguous " / " separator alongside a URL the whole label is
    # replaced; the row keeps its numbers and the metric stays complete.
    ambiguous_rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / extra / {RECORDING_URL_KEPT}",
            "value": 1,
        },
        {
            "time_bucket": bucket,
            "breakdown_value": "gpt-4o / plain-bucket",
            "value": 2,
        },
    ]
    ambiguous = builder.format_results(
        [(metric_info, ambiguous_rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )
    assert "://" not in json.dumps(ambiguous["metrics"][0]["series"])
    assert [s["name"] for s in ambiguous["metrics"][0]["series"]] == [
        "gpt-4o / plain-bucket",
        "[link not shown 1]",
    ]
    assert ambiguous["metrics"][0]["query_complete"] is True
    assert ambiguous["metrics"][0]["query_status"] == "complete"


@pytest.mark.unit
def test_dashboard_annotation_label_breakdown_with_url_text_still_renders(
    monkeypatch,
):
    # A text-annotation metric grouped by its own label: one annotation text
    # holds a link. Annotation slots have no span source, so the text is
    # replaced; the row keeps its count and the metric its completeness.
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_ann",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = DashboardQueryBuilderV2(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "annotation", "name": "reviewer_note"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        "id": "m_ann",
        "name": "reviewer_note",
        "type": "annotation_metric",
        "aggregation": "count",
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    url_text = "hallucinated source https://docs.example.test/x"
    plain_row = {"time_bucket": bucket, "breakdown_value": "looks right", "value": 4}
    rows = [
        {"time_bucket": bucket, "breakdown_value": url_text, "value": 1},
        plain_row,
    ]

    [(gated_info, gated_rows)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert gated_rows == [
        {**rows[0], "breakdown_value": "[link not shown 1]"},
        plain_row,
    ]
    assert gated_info["query_complete"] is True
    assert gated_info["query_status"] == "complete"
    assert "query_error_code" not in gated_info
    assert not [params for _sql, params in store.calls if "sv_values" in params]


@pytest.mark.unit
def test_dashboard_breakdown_read_only_lane_hides_links_only(monkeypatch):
    # A server-enforced read-only ClickHouse lane refuses every evidence read.
    # The row keeps its numbers without its link; the metric stays complete (no
    # 400), even in the snapshot worker: the refusal is a standing lane setting.
    from tracer.services.clickhouse.v2 import query_service

    def never_read(*_args, **_kwargs):
        raise AssertionError("a read-only lane must not send evidence reads")

    monkeypatch.setattr(
        query_service,
        "get_v2_query_client",
        lambda: SimpleNamespace(server_enforced_readonly=True, execute_read=never_read),
    )
    _stub_recording_visibility(monkeypatch)
    metric = {
        "id": "m_spans",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = DashboardQueryBuilderV2(
        _dashboard_config(
            metric=metric,
            breakdowns=[
                {
                    "type": "custom_attribute",
                    "name": "recording_url",
                    "attribute_type": "string",
                }
            ],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    plain_row = {"time_bucket": bucket, "breakdown_value": "plain-bucket", "value": 2}
    rows = [
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 3},
        plain_row,
    ]

    [(gated_info, gated_rows)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        degrade_on_lookup_error=True,
    )

    assert gated_rows == [
        {**rows[0], "breakdown_value": "[link not shown 1]"},
        plain_row,
    ]
    assert gated_info["query_complete"] is True
    assert gated_info["query_status"] == "complete"
    assert "query_error_code" not in gated_info


@pytest.mark.unit
@pytest.mark.parametrize(
    "metric",
    [
        {
            "id": "m_spans",
            "name": "trace_count",
            "type": "system_metric",
            "aggregation": "count",
        },
        {
            "id": "m_eval",
            "name": "tone_eval",
            "type": "eval_metric",
            "aggregation": "avg",
        },
    ],
)
def test_dashboard_breakdown_evidence_failure_hides_links_only(monkeypatch, metric):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store(fail_evidence=True)
    builder = DashboardQueryBuilderV2(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "custom_attribute", "name": "recording_url"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 3},
        {"time_bucket": bucket, "breakdown_value": "plain-bucket", "value": 1},
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )
    result_metric = formatted["metrics"][0]
    assert [s["name"] for s in result_metric["series"]] == [
        "[link not shown 1]",
        "plain-bucket",
    ]
    assert "://" not in json.dumps(result_metric["series"])
    assert result_metric["query_complete"] is True
    assert result_metric["query_status"] == "complete"
    assert result_metric.get("query_error_code") is None

    # The snapshot worker marks the metric degraded on the same failure, so
    # the exact snapshot is not published and the refresh is retried.
    [(worker_info, worker_rows)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=_standard_store(fail_evidence=True),
        degrade_on_lookup_error=True,
    )
    assert [row["breakdown_value"] for row in worker_rows] == [
        "[link not shown 1]",
        "plain-bucket",
    ]
    assert worker_info["query_complete"] is False
    assert worker_info["query_status"] == "degraded"
    assert worker_info["query_error_code"] == "query_failed"
    assert metric_info["query_complete"] is True


@pytest.mark.unit
def test_dashboard_breakdown_no_source_trace_stays_complete_in_worker(monkeypatch):
    # A URL label with no source trace is shown without its link, and the metric
    # stays complete even when the snapshot worker degrades on lookup errors.
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_spans",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = DashboardQueryBuilderV2(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "custom_attribute", "name": "recording_url"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    plain_row = {"time_bucket": bucket, "breakdown_value": "plain-bucket", "value": 1}
    rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": "https://docs.example.test/no-source",
            "value": 3,
        },
        plain_row,
    ]

    [(gated_info, gated_rows)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
        degrade_on_lookup_error=True,
    )

    assert gated_rows == [
        {**rows[0], "breakdown_value": "[link not shown 1]"},
        plain_row,
    ]
    assert gated_info["query_complete"] is True
    assert gated_info["query_status"] == "complete"
    assert "query_error_code" not in gated_info


@pytest.mark.unit
def test_dashboard_widget_execute_gates_breakdowns_before_completeness(monkeypatch):
    from tracer.services import simulation_recordings
    from tracer.views.dashboard import DashboardExactReadError, DashboardWidgetViewSet

    _stub_recording_visibility(monkeypatch)
    org = SimpleNamespace(id=ORG_ID)
    workspace = SimpleNamespace(
        id=WORKSPACE_ID,
        organization_id=ORG_ID,
        organization=org,
    )
    query_config = {
        "project_ids": [PROJECT_ID],
        "granularity": "day",
        "time_range": {
            "custom_start": "2026-04-01T00:00:00+00:00",
            "custom_end": "2026-04-02T00:00:00+00:00",
        },
        "metrics": [
            {
                "id": "traffic",
                "name": "traffic",
                "type": "system_metric",
                "aggregation": "count",
                "source": "traces",
            }
        ],
        "filters": [],
        "breakdowns": [
            {
                "type": "custom_attribute",
                "name": "recording_url",
                "attribute_type": "string",
            }
        ],
    }
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    ch_rows = [
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_WITHHELD, "value": 5},
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 3},
    ]
    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(data=ch_rows)
    )
    project_qs = MagicMock()
    project_qs.filter.return_value = project_qs
    project_qs.count.return_value = 1
    project_qs.values_list.return_value = []

    store = _standard_store()
    monkeypatch.setattr(simulation_recordings, "evidence_execute", store)

    with (
        patch(
            "tracer.views.dashboard._materialize_dashboard_query_scope",
            side_effect=lambda config, *_a, **_kw: config,
        ),
        patch(
            "tracer.views.dashboard._project_queryset_for_dashboard_scope",
            return_value=project_qs,
        ),
        patch(
            "tracer.views.dashboard.Project.objects.filter",
            return_value=project_qs,
        ),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ),
        patch(
            "tracer.views.dashboard.probe_candidate_estimates",
            return_value={},
        ),
        patch(
            "tracer.views.dashboard.observe_completed_read",
            return_value=None,
        ),
        patch(
            "tracer.views.dashboard.ReadDeadline.start",
            return_value=ReadDeadline.start(60_000),
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": WORKSPACE_ID,
                "query_config": query_config,
            },
        )
        assert response.status_code == 200
        series_names = [
            s["name"] for s in response.data["result"]["metrics"][0]["series"]
        ]
        assert RECORDING_URL_WITHHELD not in series_names
        assert series_names == ["[link not shown 1]", RECORDING_URL_KEPT]
        # Only one source lookup ran (no second re-gate inside format_results).
        source_calls = [p for _sql, p in store.calls if "sv_values" in p]
        assert len(source_calls) == 1

        # In the snapshot worker an evidence failure fails the refresh instead
        # of publishing a snapshot with the unverified links left out, so the
        # failed-state retry applies.
        monkeypatch.setattr(
            simulation_recordings,
            "evidence_execute",
            _standard_store(fail_evidence=True),
        )
        with pytest.raises(DashboardExactReadError) as failed:
            DashboardWidgetViewSet()._execute_ch_query_config(
                query_config,
                workspace,
                _exact_worker=True,
                cache_identity_override={
                    "workspace_id": WORKSPACE_ID,
                    "query_config": query_config,
                },
            )
        assert failed.value.error_code == "query_failed"

        # A lookup stopped at its own read limit would stop there again: the
        # worker publishes the chart, with every group and its numbers.
        too_dense = _DenseTraceStore([], max_hours=0)
        monkeypatch.setattr(simulation_recordings, "evidence_execute", too_dense)
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": WORKSPACE_ID,
                "query_config": query_config,
            },
        )
        assert response.status_code == 200
        [published] = response.data["result"]["metrics"]
        assert [
            (series["name"], series["data"][0]["value"])
            for series in published["series"]
        ] == [("[link not shown 2]", 5), ("[link not shown 1]", 3)]
        assert published["query_complete"] is True
        assert "breakdown_lookup_over_budget" not in published
        assert "://" not in json.dumps(published)

        # The request hands the same lookup to the worker, which has more time.
        with (
            patch("tracer.views.dashboard._read_dashboard_snapshot", return_value=None),
            patch(
                "tracer.views.dashboard.exceeds_remaining_deadline",
                return_value=False,
            ),
            patch(
                "tracer.views.dashboard._read_public_dashboard_query",
                return_value={"query_status": "pending", "metrics": []},
            ) as handed_over,
        ):
            response = DashboardWidgetViewSet()._execute_ch_query_config(
                query_config, workspace
            )
        assert response.data["result"]["query_status"] == "pending"
        assert handed_over.call_args.kwargs["refresh"] is True


# ---------------------------------------------------------------------------
# A window one statement cannot read whole
# ---------------------------------------------------------------------------

WINDOW_END = datetime(2026, 4, 30, 12, 30, tzinfo=UTC)
WINDOW_START = WINDOW_END - timedelta(days=30)


class _DenseTraceStore(_FakeTraceStore):
    """A project whose spans break the read limit over ``max_hours`` hours.

    ``spans`` are ``(value, trace_id, hours before the window's end)``; a trace
    whose id starts with ``kept`` keeps its recordings, any other does not.
    """

    def __init__(
        self, spans: list[tuple[str, str, float]], *, max_hours: float | None
    ) -> None:
        super().__init__(
            value_sources={},
            trace_evidence={
                (PROJECT_ID, trace): [
                    _evidence_element(
                        links=[
                            KEPT_CALL_ID
                            if trace.startswith("kept")
                            else WITHHELD_CALL_ID
                        ]
                    )
                ]
                for _value, trace, _hours in spans
            },
        )
        self.spans = sorted(spans, key=lambda span: span[2])
        self.max_hours = max_hours
        self.windows: list[tuple[datetime, datetime]] = []
        self.timeouts: list[int] = []

    def __call__(self, statement, params, settings, timeout_ms):
        if "sv_values" not in params:
            return super().__call__(statement, params, settings, timeout_ms)
        self.timeouts.append(timeout_ms)
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        start = epoch + timedelta(microseconds=params.get("sv_from", 0))
        end = epoch + timedelta(microseconds=params.get("sv_to", 4_000_000_000_000_000))
        if self.max_hours is not None and end - start > timedelta(hours=self.max_hours):
            raise ServerException("limit for bytes", code=ErrorCodes.TOO_MANY_BYTES)
        self.windows.append((start, end))
        rows: list[dict[str, Any]] = []
        for value in params["sv_values"]:
            found = [
                (trace, WINDOW_END - timedelta(hours=hours))
                for spelled, trace, hours in self.spans
                if spelled == value
                and start <= WINDOW_END - timedelta(hours=hours) <= end
            ]
            rows.extend(
                {
                    "sv_value": value,
                    "sv_project_id": PROJECT_ID,
                    "sv_trace_id": trace,
                    "sv_last": at,
                    "sv_resource_mark": 0,
                }
                for trace, at in list(dict(found).items())[:16]
            )
        return rows


def _decide_over_the_window(store, values, **options):
    return decide_url_values(
        values,
        project_ids=[PROJECT_ID],
        value_sql="attrs_string[%(sv_key)s]",
        held_sql="mapContains(attrs_string, %(sv_key)s)",
        attribute_key="http.url",
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        organization=SimpleNamespace(id=ORG_ID),
        deadline=ReadDeadline.start(60_000),
        trace_execute=store,
        **options,
    )


@pytest.mark.unit
def test_window_over_the_read_limit_is_decided_in_slices(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    recent, old, private, gone = (
        f"https://app.example.test/{name}"
        for name in ("recent", "old", "private", "gone")
    )
    spans = [
        (recent, "kept-recent", 0.2),
        (old, "withheld-new", 3),
        (old, "kept-old", 400),
        (private, "withheld-a", 0.1),
        (private, "withheld-b", 90),
    ]
    values = [recent, old, private, gone]

    whole = _decide_over_the_window(_DenseTraceStore(spans, max_hours=None), values)
    store = _DenseTraceStore(spans, max_hours=5)
    sliced = _decide_over_the_window(store, values, slice_over_budget=True)

    # The same verdicts as one statement over the whole window gives.
    assert sliced == whole
    assert sliced.served == {recent, old}
    assert sliced.withheld == {private}
    assert sliced.omitted == {gone}
    assert (sliced.errored, sliced.over_budget) == (False, False)
    # Newest first, with no hole between two slices, down to the window's start.
    assert store.windows[0][1] == WINDOW_END
    assert store.windows[-1][0] == WINDOW_START
    for newer, older in zip(store.windows, store.windows[1:], strict=False):
        assert newer[0] == older[1]

    # A picker asks one statement only, as before.
    picker = _decide_over_the_window(_DenseTraceStore(spans, max_hours=5), values)
    assert picker.omitted == set(values)
    assert (picker.errored, picker.over_budget) == (False, True)


@pytest.mark.unit
def test_slices_never_look_past_the_most_recent_traces_of_a_value(monkeypatch):
    # Sixteen withheld traces decide the value, over however many slices they
    # are spread: an older trace that keeps its recordings does not serve it.
    _stub_recording_visibility(monkeypatch)
    withheld = [
        (RECORDING_URL_WITHHELD, f"withheld-{index}", 0.5 + index * 3)
        for index in range(16)
    ]
    spans = [*withheld, (RECORDING_URL_WITHHELD, "kept-older", 60)]

    for max_hours in (None, 2, 5):
        verdicts = _decide_over_the_window(
            _DenseTraceStore(spans, max_hours=max_hours),
            [RECORDING_URL_WITHHELD],
            slice_over_budget=True,
        )
        assert verdicts.withheld == {RECORDING_URL_WITHHELD}, max_hours
        assert not verdicts.served

    # One withheld trace fewer, and the older trace is among the sixteen.
    verdicts = _decide_over_the_window(
        _DenseTraceStore(spans[1:], max_hours=5),
        [RECORDING_URL_WITHHELD],
        slice_over_budget=True,
    )
    assert verdicts.served == {RECORDING_URL_WITHHELD}


@pytest.mark.unit
def test_an_hour_over_the_read_limit_leaves_the_open_values_unchecked(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    verdicts = _decide_over_the_window(
        _DenseTraceStore([(RECORDING_URL_KEPT, "kept-1", 0.1)], max_hours=0),
        [RECORDING_URL_KEPT],
        slice_over_budget=True,
    )
    assert verdicts.omitted == {RECORDING_URL_KEPT}
    assert not verdicts.served
    assert (verdicts.errored, verdicts.over_budget) == (False, True)


@pytest.mark.unit
def test_a_window_over_the_read_limit_is_asked_whole_once_a_request(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    spans = [(RECORDING_URL_KEPT, "kept-1", 0.1)]
    memo: dict[Any, Any] = {}

    statements = []
    for _lookup in range(2):
        store = _DenseTraceStore(spans, max_hours=5)
        verdicts = _decide_over_the_window(
            store, [RECORDING_URL_KEPT], slice_over_budget=True, memo=memo
        )
        assert verdicts.served == {RECORDING_URL_KEPT}
        statements.append(len(store.timeouts))

    # The whole window and its newest hour, then the newest hour alone.
    assert statements == [2, 1]


@pytest.mark.unit
def test_an_all_time_read_over_the_limit_keeps_what_the_window_decided(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    gone = "https://app.example.test/gone"
    verdicts = _decide_over_the_window(
        _DenseTraceStore([(RECORDING_URL_WITHHELD, "withheld-1", 3)], max_hours=5),
        [RECORDING_URL_WITHHELD, gone],
        slice_over_budget=True,
        widen_on_miss=True,
    )
    assert verdicts.withheld == {RECORDING_URL_WITHHELD}
    assert verdicts.omitted == {gone}
    assert (verdicts.errored, verdicts.over_budget) == (False, True)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("error", "over_budget"),
    [
        (ServerException("timeout", code=ErrorCodes.TIMEOUT_EXCEEDED), True),
        (TimeoutError("ClickHouse read deadline exhausted"), True),
        # A busy server or a lost connection may answer a retry.
        (
            ServerException("busy", code=ErrorCodes.TOO_MANY_SIMULTANEOUS_QUERIES),
            False,
        ),
        (ConnectionError("lost"), False),
    ],
)
def test_only_a_limit_of_the_read_itself_is_over_budget(
    monkeypatch, error, over_budget
):
    _stub_recording_visibility(monkeypatch)

    def failing_evidence(statement, params, settings, timeout_ms):
        if "sv_values" in params:
            return _standard_store()(statement, params, settings, timeout_ms)
        raise error

    for execute in (MagicMock(side_effect=error), failing_evidence):
        verdicts = _decide_over_the_window(
            execute, [RECORDING_URL_KEPT], slice_over_budget=True
        )
        assert verdicts.omitted == {RECORDING_URL_KEPT}
        assert verdicts.over_budget is over_budget
        assert verdicts.errored is not over_budget


@pytest.mark.unit
def test_attribute_detail_over_the_read_limit_is_still_published(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    rows = [
        _detail_row(
            attribute_type="string",
            value_json=json.dumps(value),
            value_count=count,
            type_count=4,
            unique_values=2,
            span_count=4,
        )
        for value, count in ((RECORDING_URL_KEPT, 3), ("plain", 1))
    ]
    spans = [(RECORDING_URL_KEPT, "kept-1", 1)]

    def detail(max_hours):
        return read_exact_attribute_detail(
            project_id=PROJECT_ID,
            attribute_key="http.url",
            executor=SimpleNamespace(
                execute=lambda *_a, **_kw: SimpleNamespace(data=rows)
            ),
            window_end=WINDOW_END,
            organization=SimpleNamespace(id=ORG_ID),
            trace_execute=_DenseTraceStore(spans, max_hours=max_hours),
        )

    sliced, unchecked = detail(5), detail(0)
    assert [item["value"] for item in sliced["top_values"]] == [
        RECORDING_URL_KEPT,
        "plain",
    ]
    assert [item["value"] for item in unchecked["top_values"]] == [
        "[link not shown 1]",
        "plain",
    ]
    for payload in (sliced, unchecked):
        assert payload["count"] == 4
        assert [item["count"] for item in payload["top_values"]] == [3, 1]
        assert exact_payload_is_complete(payload) is True


# ---------------------------------------------------------------------------
# Dashboard groups keep their numbers
# ---------------------------------------------------------------------------

BUCKET = datetime(2026, 4, 1, tzinfo=UTC)
NEXT_BUCKET = datetime(2026, 4, 2, tzinfo=UTC)
COUNT_METRIC = {
    "id": "m",
    "name": "trace_count",
    "type": "system_metric",
    "aggregation": "count",
}
URL_ATTRIBUTE = {"type": "custom_attribute", "name": "recording_url"}


def _builder(breakdowns, *, metric=None, **config):
    metric = metric or COUNT_METRIC
    return DashboardQueryBuilderV2(
        {**_dashboard_config(metric=metric, breakdowns=breakdowns), **config}
    )


def _gate(builder, results, store, **options):
    return builder.gate_breakdown_results(
        results,
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
        **options,
    )


def _complete_info(builder, metric=None):
    return {
        **builder.metric_info(metric or COUNT_METRIC),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }


@pytest.mark.unit
@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(
    ("metric_type", "breakdowns", "label"),
    [
        ("system_metric", [URL_ATTRIBUTE], "https://app.example.test/orders"),
        (
            "annotation_metric",
            [{"type": "annotation", "name": "reviewer_note"}],
            "hallucinated source https://docs.example.test/x",
        ),
        (
            "system_metric",
            [{"type": "system_metric", "name": "user"}],
            "https://people.example.test/alice",
        ),
        (
            "system_metric",
            [{"type": "system_metric", "name": "model"}, URL_ATTRIBUTE],
            "gpt / 4o / https://app.example.test/orders",
        ),
    ],
)
def test_link_groups_of_an_organization_without_simulations_are_served_as_read(
    monkeypatch, metric_type, breakdowns, label, read_only, worker
):
    from tracer.services.clickhouse.v2 import query_service

    _stub_recording_visibility(monkeypatch, has_calls=False)

    def never_read(*_args, **_kwargs):
        raise AssertionError("no evidence read is needed")

    store = never_read
    if read_only:
        monkeypatch.setattr(
            query_service,
            "get_v2_query_client",
            lambda: SimpleNamespace(
                server_enforced_readonly=True, execute_read=never_read
            ),
        )
        store = None
    builder = _builder(breakdowns)
    info = {**_complete_info(builder), "type": metric_type}
    rows = [
        {"time_bucket": BUCKET, "breakdown_value": label, "value": 3},
        {"time_bucket": BUCKET, "breakdown_value": "plain", "value": 2},
    ]

    results = _gate(builder, [(info, rows)], store, degrade_on_lookup_error=worker)

    assert results == [(info, rows)]
    [published] = builder.format_results(results, gate_breakdowns=False)["metrics"]
    assert [series["name"] for series in published["series"]] == [label, "plain"]


@pytest.mark.unit
def test_pickers_and_detail_without_simulations_are_served_as_read(monkeypatch):
    _stub_recording_visibility(monkeypatch, has_calls=False)
    organization = SimpleNamespace(id=ORG_ID)
    link = "https://app.example.test/orders"

    def never_read(*_args, **_kwargs):
        raise AssertionError("no evidence read is needed")

    analytics = SimpleNamespace(
        execute_ch_query=MagicMock(
            return_value=SimpleNamespace(data=[{"val": "plain"}, {"val": link}])
        )
    )
    # A saved-only tag has no span source, and is served all the same.
    for metric_name in ("name", "tag"):
        read = read_span_system_filter_values(
            analytics,
            project_ids=[PROJECT_ID],
            metric_name=metric_name,
            organization=organization,
            trace_execute=never_read,
        )
        assert read.values == ("plain", link)
    users = read_end_user_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        source_column="user_id",
        page_size=2,
        organization=organization,
        trace_execute=never_read,
    )
    assert users.values == ("plain", link)
    messages = read_session_message_filter_values(
        analytics,
        project_id=PROJECT_ID,
        message_position="first",
        organization=organization,
        trace_execute=never_read,
    )
    assert messages.values == ("plain", link)
    # One read for each picker, none for a verdict.
    assert analytics.execute_ch_query.call_count == 4

    options = [{"value": SESSION_KEPT_ID, "label": link, "description": link}]
    assert gate_session_filter_options(
        options,
        project_ids=[PROJECT_ID],
        organization=organization,
        trace_execute=never_read,
    ) == (options, True)

    rows = [
        _detail_row(
            attribute_type=attribute_type,
            value_json=json.dumps(value),
            value_count=2,
            type_count=2,
            unique_values=1,
            span_count=4,
        )
        for attribute_type, value in (("string", link), ("array", [link]))
    ]
    detail = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="http.url",
        executor=SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(data=rows)),
        organization=organization,
        trace_execute=never_read,
    )
    assert [item["value"] for item in detail["top_values"]] == [link, [link]]
    assert exact_payload_is_complete(detail) is True


@pytest.mark.unit
def test_an_organization_that_cannot_be_looked_up_keeps_the_check(monkeypatch):
    from simulate.utils import recording_visibility

    _stub_recording_visibility(monkeypatch)
    monkeypatch.setattr(
        recording_visibility,
        "organization_has_calls",
        MagicMock(side_effect=RecordingLookupUnavailable("down")),
    )
    text = "see https://docs.example.test/x"
    builder = _builder([{"type": "annotation", "name": "reviewer_note"}])
    info = {**_complete_info(builder), "type": "annotation_metric"}
    rows = [{"time_bucket": BUCKET, "breakdown_value": text, "value": 1}]

    [(gated_info, gated_rows)] = _gate(builder, [(info, rows)], _standard_store())
    assert gated_rows == [{**rows[0], "breakdown_value": "[link not shown 1]"}]
    assert gated_info["query_complete"] is True

    # The snapshot worker asks again later instead of keeping such an answer.
    [(gated_info, _rows)] = _gate(
        builder, [(info, rows)], _standard_store(), degrade_on_lookup_error=True
    )
    assert gated_info["query_status"] == "degraded"

    analytics = SimpleNamespace(
        execute_ch_query=lambda *_a, **_kw: SimpleNamespace(
            data=[{"val": "plain"}, {"val": GENERIC_URL_WITHHELD}]
        )
    )
    read = read_span_system_filter_values(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="name",
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=_standard_store(),
    )
    assert read.values == ("plain",)


@pytest.mark.unit
def test_a_link_reads_the_same_in_every_metric_and_bucket(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metrics = [COUNT_METRIC, {**COUNT_METRIC, "id": "m2"}]
    # The end of the range is exclusive: two daily buckets need two whole days.
    builder = _builder(
        [URL_ATTRIBUTE],
        metrics=metrics,
        time_range={
            "preset": "custom",
            "custom_start": "2026-04-01T00:00:00Z",
            "custom_end": "2026-04-03T00:00:00Z",
        },
    )
    rows = [
        {"time_bucket": bucket, "breakdown_value": label, "value": value}
        for bucket in (BUCKET, NEXT_BUCKET)
        for label, value in (
            (RECORDING_URL_WITHHELD, 5),
            (GENERIC_URL_WITHHELD, 4),
            (RECORDING_URL_KEPT, 3),
        )
    ]
    before = json.dumps(rows, default=str)

    results = _gate(
        builder,
        [
            (_complete_info(builder), rows),
            (_complete_info(builder, metrics[1]), rows[1:]),
        ],
        store,
    )

    published = builder.format_results(results, gate_breakdowns=False)["metrics"]
    for metric in published:
        assert {
            series["name"]: series["data"][1]["value"] for series in metric["series"]
        } == {"[link not shown 2]": 5, "[link not shown 1]": 4, RECORDING_URL_KEPT: 3}
        assert metric["series_total"] == 3
    assert published[0]["series"][0]["data"][0]["value"] == 5
    assert RECORDING_URL_WITHHELD not in json.dumps(published)
    assert GENERIC_URL_WITHHELD not in json.dumps(published)
    # The rows that were read are left as they are, and one lookup served both.
    assert json.dumps(rows, default=str) == before
    assert len([p for _sql, p in store.calls if "sv_values" in p]) == 1


@pytest.mark.unit
def test_link_placeholders_never_read_alike():
    links = [f"https://app.example.test/{index}" for index in range(12)]
    names = link_placeholders([*links, *links])
    assert len(set(names.values())) == len(links) == len(names)
    assert not any(
        token in name for name in names.values() for token in ("://", " / ", "%", "\\")
    )


@pytest.mark.unit
def test_group_by_link_labels_are_looked_up_and_keep_their_prefix(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    builder = _builder(
        [URL_ATTRIBUTE],
        group_by={"type": "attribute", "key": "recording_url", "limit": 3},
    )
    spaced = "https://app.example.test/a / b"
    rows = [
        {"time_bucket": BUCKET, "breakdown_value": label, "value": value}
        for label, value in (
            (f"value:{RECORDING_URL_KEPT}", 5),
            (f"value:{RECORDING_URL_WITHHELD}", 4),
            (f"value:{spaced}", 3),
            ("other", 2),
        )
    ]

    results = _gate(builder, [(_complete_info(builder), rows)], store)

    [published] = builder.format_results(results, gate_breakdowns=False)["metrics"]
    assert {
        series["name"]: series["data"][0]["value"] for series in published["series"]
    } == {
        RECORDING_URL_KEPT: 5,
        "[link not shown 2]": 4,
        "[link not shown 1]": 3,
        "other": 2,
    }


@pytest.mark.unit
def test_skill_agent_labels_with_a_link_still_format(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    builder = _builder([{"type": "system_metric", "name": "skill_agent"}])
    label = json.dumps([PROJECT_ID, "https://svc.example.test", "planner"])
    rows = [{"time_bucket": BUCKET, "breakdown_value": label, "value": 4}]

    results = _gate(builder, [(_complete_info(builder), rows)], _standard_store())

    [published] = builder.format_results(
        results, project_name_map={PROJECT_ID: "Shop"}, gate_breakdowns=False
    )["metrics"]
    [series] = published["series"]
    assert series["name"] == "planner / [link not shown 1] / Shop"
    assert series["data"][0]["value"] == 4


@pytest.mark.unit
@pytest.mark.parametrize("worker", [False, True])
def test_a_stopped_lookup_keeps_the_groups_and_leaves_time_to_finish(
    monkeypatch, worker
):
    _stub_recording_visibility(monkeypatch)
    store = _DenseTraceStore([], max_hours=0)
    builder = _builder([URL_ATTRIBUTE])
    info = _complete_info(builder)
    rows = [
        {"time_bucket": BUCKET, "breakdown_value": RECORDING_URL_KEPT, "value": 3},
        {"time_bucket": BUCKET, "breakdown_value": "plain", "value": 1},
    ]

    [(gated_info, gated_rows)] = _gate(
        builder,
        [(info, rows)],
        store,
        deadline=ReadDeadline.start(60_000),
        degrade_on_lookup_error=worker,
    )

    assert gated_rows == [
        {**rows[0], "breakdown_value": "[link not shown 1]"},
        rows[1],
    ]
    assert gated_info == {**info, "breakdown_lookup_over_budget": True}
    # The first statement over the window leaves half of the lookup's own time
    # for the slices, and the lookup leaves a fifth of the wall to the widget.
    assert len(store.timeouts) > 1
    assert store.timeouts[0] <= (24_000 if worker else 5_000)


@pytest.mark.unit
def test_the_lookups_of_a_widget_share_its_time(monkeypatch):
    # The first of two link groups does not use up the time of the second.
    _stub_recording_visibility(monkeypatch)
    store = _DenseTraceStore([], max_hours=None)
    builder = _builder(
        [URL_ATTRIBUTE, {"type": "custom_attribute", "name": "page_url"}]
    )
    label = f"{RECORDING_URL_KEPT} / {RECORDING_URL_WITHHELD}"
    rows = [{"time_bucket": BUCKET, "breakdown_value": label, "value": 3}]

    _gate(
        builder,
        [(_complete_info(builder), rows)],
        store,
        deadline=ReadDeadline.start(10_000),
    )

    # Four fifths of the wall: half of it is the first lookup's, and all that
    # is left the second's. Each statement may take half of its lookup's time.
    first, second = store.timeouts
    assert first <= 2_000 < second <= 4_000


@pytest.mark.unit
@pytest.mark.parametrize("metric_type", ["system_metric", "eval_metric"])
def test_dashboard_user_breakdown_checks_user_ids_that_are_urls(
    monkeypatch, metric_type
):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store(
        extra_sources={
            END_USER_WITHHELD_ID: [
                {"project_id": PROJECT_ID, "trace_id": WITHHELD_TRACE}
            ],
            END_USER_KEPT_ID: [{"project_id": PROJECT_ID, "trace_id": KEPT_TRACE}],
        }
    )
    unknown_user = "https://people.example.test/unknown"
    user_ids = {
        RECORDING_URL_WITHHELD: END_USER_WITHHELD_ID,
        RECORDING_URL_KEPT: END_USER_KEPT_ID,
    }
    lookup_settings: list[dict[str, Any]] = []

    def fake_ch_query(_sql, params, *, settings, **_kwargs):
        lookup_settings.append(settings)
        return SimpleNamespace(
            data=[
                {"val": value, "end_user_id": user_ids[value]}
                for value in params["url_values"]
                if value in user_ids
            ]
        )

    analytics = SimpleNamespace(execute_ch_query=fake_ch_query)
    metric = {"id": "m", "name": "m", "type": metric_type, "aggregation": "count"}
    builder = _builder([{"type": "system_metric", "name": "user"}], metric=metric)
    rows = [
        {"breakdown_value": label, "value": 1}
        for label in (
            "alice",
            RECORDING_URL_WITHHELD,
            RECORDING_URL_KEPT,
            unknown_user,
        )
    ]
    info = _complete_info(builder, metric)

    def gated(**options):
        [(gated_info, kept)] = _gate(builder, [(info, rows)], store, **options)
        assert gated_info["query_complete"] is True
        return [row["breakdown_value"] for row in kept]

    assert gated(analytics=analytics) == [
        "alice",
        "[link not shown 2]",
        RECORDING_URL_KEPT,
        "[link not shown 1]",
    ]
    # The user ids are written into the statement, past the server's 256 KiB
    # default when a widget holds many long ones.
    [sent] = lookup_settings
    assert application_read_settings(sent)["max_query_size"] == 16 * 1024 * 1024

    # With nothing to look the users up in, none of the links is shown.
    labels = gated()
    assert labels[0] == "alice"
    assert "://" not in json.dumps(labels)
    assert len(set(labels)) == 4


@pytest.mark.unit
def test_dashboard_breakdown_looks_up_only_labels_that_can_be_published(
    monkeypatch, settings
):
    # Two hundred URL groups, at most ten published: the twenty largest are
    # looked up, and every group counts in the total.
    settings.DASHBOARD_BREAKDOWN_MAX_SERIES = 10
    _stub_recording_visibility(monkeypatch)
    labels = [f"https://app.example.test/{index}" for index in range(200)]
    kept = [{"project_id": PROJECT_ID, "trace_id": KEPT_TRACE}]
    store = _standard_store(extra_sources=dict.fromkeys(labels, kept))
    builder = _builder([URL_ATTRIBUTE])
    # Two buckets of each group: it is ranked by their sum.
    rows = [
        {"time_bucket": bucket, "breakdown_value": label, "value": index * weight}
        for bucket, weight in ((BUCKET, 1), (NEXT_BUCKET, 3))
        for index, label in enumerate(labels)
    ]

    results = _gate(builder, [(_complete_info(builder), rows)], store)

    asked = [p["sv_values"] for _sql, p in store.calls if "sv_values" in p]
    assert [set(values) for values in asked] == [set(labels[180:])]
    [published] = builder.format_results(results, gate_breakdowns=False)["metrics"]
    assert [series["name"] for series in published["series"]] == labels[199:189:-1]
    assert published["series_total"] == 200
    assert published["series_truncated"] is True
