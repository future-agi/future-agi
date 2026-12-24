"""Tests for marking simulated endpoint/phone calls and excluding them from Error Feed and default Tracing views."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.serializers.trace import (
    TraceGraphDataRequestSerializer,
    TraceObserveListQuerySerializer,
    TraceVoiceCallListQuerySerializer,
)
from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
    compile_exact_graph_row_predicates,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    TRACE_SIMULATION_EXCLUSION_FILTER,
    TRACE_SIMULATION_ONLY_FILTER,
    compile_exact_graph_filter_predicates,
    simulator_call_root_predicate,
)
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VOICE_CALL_SIMULATOR_EXCLUSION_FILTER,
    VOICE_CALL_SIMULATOR_ONLY_FILTER,
    VoiceCallListQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.observe_runtime import (
    RuntimeLatencyQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
    VoiceCallListQueryBuilderV2,
)
from tracer.services.simulation_mark import (
    SIMULATION_HEADER_SECRET_ENV,
    sign_simulation_header_value,
    simulation_provider_metadata,
    simulation_request_headers,
)
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_FILTER_EXCLUDE,
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_FILTER_ONLY,
    SIMULATION_HEADER,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
    SIMULATION_RUN_ID_HEADER,
    SIMULATION_RUN_ID_KEY,
    classify_provider_call_simulation,
    is_marked_span_attributes,
    marked_row_sql,
    resolve_simulation_filter,
    unmarked_row_sql,
)
from tracer.services.simulator_phones import (
    SIMULATOR_PHONE_NUMBERS,
    all_simulator_phone_numbers,
)

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
ORG_ID = "22222222-2222-4222-8222-222222222222"


# ---------------------------------------------------------------------------
# Layer 1: Shared helpers (headers, HMAC signing, metadata, phone union, classify)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_simulation_request_headers_unsigned_and_hmac_signed(monkeypatch):
    monkeypatch.delenv(SIMULATION_HEADER_SECRET_ENV, raising=False)
    unsigned = simulation_request_headers(run_id="run-123", signing_secret="")
    assert unsigned == {
        SIMULATION_HEADER: "true",
        SIMULATION_RUN_ID_HEADER: "run-123",
    }

    secret = "shared-collector-secret"
    signed = simulation_request_headers(run_id="run-123", signing_secret=secret)
    expected_digest = hmac.new(
        secret.encode("utf-8"),
        b"v1.run-123",
        hashlib.sha256,
    ).hexdigest()[:16]
    assert signed[SIMULATION_HEADER] == f"v1.run-123.{expected_digest}"
    assert signed[SIMULATION_RUN_ID_HEADER] == "run-123"

    # Without run_id, payload uses canonical origin sentinel.
    no_run = sign_simulation_header_value(None, secret)
    assert no_run.startswith(f"v1.{SIMULATION_ORIGIN_VALUE}.")
    assert len(no_run.rsplit(".", 1)[1]) == 16


@pytest.mark.unit
def test_simulation_provider_metadata_and_phone_union(monkeypatch):
    meta = simulation_provider_metadata(call_execution_id="exec-7", run_id="run-9")
    assert meta == {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        SIMULATION_MARK_KEY: "exec-7",
        SIMULATION_RUN_ID_KEY: "run-9",
    }

    monkeypatch.setenv("PSTN_CALLER_NUMBER", "+15550009999")
    monkeypatch.setenv("SIP_OUTBOUND_FROM_NUMBER", "+15550008888")
    combined = all_simulator_phone_numbers(("+15550001111",))
    assert combined == ("+15550001111", "+15550009999", "+15550008888")
    # Constant remains untouched for callers/tests that rely on it.
    assert "+15550009999" not in SIMULATOR_PHONE_NUMBERS


@pytest.mark.unit
def test_resolve_simulation_filter_precedence():
    assert resolve_simulation_filter("only", remove_simulation_calls=True) == "only"
    assert (
        resolve_simulation_filter("include", remove_simulation_calls=True) == "include"
    )
    assert (
        resolve_simulation_filter(None, remove_simulation_calls=True, default="include")
        == "exclude"
    )
    assert (
        resolve_simulation_filter(
            None, remove_simulation_calls=False, default="include"
        )
        == "include"
    )
    assert (
        resolve_simulation_filter(
            None, remove_simulation_calls="false", default="include"
        )
        == "include"
    )
    with pytest.raises(ValueError, match="Unsupported simulation_filter"):
        resolve_simulation_filter("invalid")


@pytest.mark.unit
def test_classify_provider_call_simulation_all_signals():
    # 1. Matched CallExecution ID wins immediately.
    assert classify_provider_call_simulation(
        {}, "vapi", matched_call_execution_id="exec-42"
    ) == (True, "exec-42")

    # 2. Canonical provider metadata (Vapi / Retell / Bland): marks simulated
    # without trusting customer-editable metadata as call_execution_id.
    assert classify_provider_call_simulation(
        {"metadata": {RESOURCE_MARK_KEY: "simulation", SIMULATION_MARK_KEY: "exec-9"}},
        "vapi",
    ) == (True, None)
    assert classify_provider_call_simulation(
        {"metadata": {"futureagi_call_id": "alk-marker-1"}},
        "retell",
    ) == (True, None)
    assert classify_provider_call_simulation(
        {"metadata": {"test_type": "outbound_simulation", "call_id": "exec-outbound"}},
        "bland",
    ) == (True, None)

    # 3. ALK Vapi call-name marker ("alk-" + 32 hex chars).
    alk_name = f"alk-{uuid.uuid4().hex}"
    assert classify_provider_call_simulation({"name": alk_name}, "vapi") == (True, None)
    assert classify_provider_call_simulation({"name": "alk-short"}, "vapi") == (
        False,
        None,
    )

    # 4. Simulator phone numbers across Vapi, Retell, Bland (including formatted E.164).
    sim_phone = "+15551234567"
    assert classify_provider_call_simulation(
        {"customer": {"number": "+1 (555) 123-4567"}},
        "vapi",
        simulator_phones=(sim_phone,),
    ) == (True, None)
    assert classify_provider_call_simulation(
        {"from_number": sim_phone}, "retell", simulator_phones=(sim_phone,)
    ) == (True, None)
    assert classify_provider_call_simulation(
        {"to_number": sim_phone}, "retell", simulator_phones=(sim_phone,)
    ) == (True, None)
    assert classify_provider_call_simulation(
        {"to": sim_phone}, "bland", simulator_phones=(sim_phone,)
    ) == (True, None)

    # 5. Ordinary production call stays unmarked.
    assert classify_provider_call_simulation(
        {"customer": {"number": "+15559990000"}, "metadata": {"env": "prod"}},
        "vapi",
        simulator_phones=(sim_phone,),
    ) == (False, None)


# ---------------------------------------------------------------------------
# Layer 2: Outbound tagging (hosted HTTP endpoint + Vapi/Retell connectors)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_hosted_runner_build_target_attaches_simulation_headers(monkeypatch):
    from simulate.services import hosted_runner

    monkeypatch.delenv(SIMULATION_HEADER_SECRET_ENV, raising=False)
    # No stored chat-endpoint source exists yet, so stand one in.
    creds = SimpleNamespace(server_url="https://agent.example/chat", api_key="")
    monkeypatch.setattr(
        hosted_runner, "_chat_target_credentials", lambda _a, **_kw: creds
    )
    target = hosted_runner._build_target(SimpleNamespace(), run_id="run-http-77")
    assert target["adapter"] == "http"
    assert target["config"]["url"] == "https://agent.example/chat"
    assert target["config"]["headers"] == {
        SIMULATION_HEADER: "true",
        SIMULATION_RUN_ID_HEADER: "run-http-77",
    }


@pytest.mark.unit
def test_vapi_and_retell_connectors_send_simulation_metadata(monkeypatch):
    from ee.voice.services.livekit.bridge.connector import ConnectorConfig
    from ee.voice.services.livekit.bridge.retell_connector import RetellConnector
    from ee.voice.services.livekit.bridge.vapi_connector import VapiConnector

    posted_bodies: list[dict] = []

    class _FakeResp:
        def __init__(self, payload: dict):
            self.status = 201
            self._payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self):
            return self._payload

        async def text(self):
            return ""

    class _FakeSession:
        def __init__(self, payload: dict):
            self._payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def post(self, _url, **kwargs):
            posted_bodies.append(kwargs["json"])
            return _FakeResp(self._payload)

        async def ws_connect(self, _url):
            return MagicMock(closed=False)

    # VapiConnector
    monkeypatch.setattr(
        "ee.voice.services.livekit.bridge.vapi_connector.aiohttp.ClientSession",
        lambda: _FakeSession(
            {"id": "vapi-call-1", "transport": {"websocketCallUrl": "wss://vapi/ws"}}
        ),
    )
    vapi_conn = VapiConnector(
        ConnectorConfig(api_key="k", assistant_id="asst-1", call_id="exec-vapi-1")
    )
    asyncio.run(vapi_conn.connect())
    assert "metadata" not in posted_bodies[-1]
    assert posted_bodies[-1]["assistantOverrides"]["metadata"] == {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        SIMULATION_MARK_KEY: "exec-vapi-1",
    }

    # RetellConnector (stop cleanly before LiveKit room connect by returning no token)
    monkeypatch.setattr(
        "ee.voice.services.livekit.bridge.retell_connector.aiohttp.ClientSession",
        lambda: _FakeSession({"call_id": "retell-call-1"}),
    )
    retell_conn = RetellConnector(
        ConnectorConfig(api_key="k", assistant_id="agent-1", call_id="exec-retell-1")
    )
    with pytest.raises(RuntimeError, match="No access_token"):
        asyncio.run(retell_conn.connect())
    assert posted_bodies[-1]["metadata"] == {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        SIMULATION_MARK_KEY: "exec-retell-1",
    }


# ---------------------------------------------------------------------------
# Layer 3: Provider poller marking (before PII scrub + resource_attributes)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_provider_poller_marks_simulated_call_even_with_pii_scrub_and_leaves_prod_clean(
    monkeypatch,
):
    from tracer.models.project import Project
    from tracer.utils import observability_provider as op

    emitted_calls: list[tuple[list[dict], dict]] = []

    def _fake_emit(spans, **kwargs):
        emitted_calls.append((copy.deepcopy(spans), dict(kwargs)))
        return len(spans)

    monkeypatch.setattr(
        "tracer.services.collector_ingest.emit_spans_to_collector",
        _fake_emit,
    )
    monkeypatch.setattr(
        op,
        "_lookup_simulated_call_executions",
        lambda _project, _logs: {"call-matched-db": "exec-db-123"},
    )
    monkeypatch.setattr(op, "_pii_redaction_enabled", lambda _project: False)
    monkeypatch.setattr(op, "SIMULATOR_PHONE_NUMBERS", ("+15550001111",))

    def _fake_normalize(log):
        return {
            "id": log["id"],
            "start_time": datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
            "end_time": datetime(2026, 11, 1, 10, 1, tzinfo=UTC),
            "status": "ended",
            "span_attributes": {"raw_log": copy.deepcopy(log)},
        }

    monkeypatch.setattr(
        op, "normalize_vapi_data", lambda log, **_kw: _fake_normalize(log)
    )

    project = Project(
        id=uuid.UUID(PROJECT_ID),
        name="voice-prod",
        trace_type="observe",
        organization_id=uuid.UUID(ORG_ID),
    )
    provider = SimpleNamespace(id=uuid.uuid4(), provider="vapi", project=project)

    logs = [
        {"id": "call-matched-db", "customer": {"number": "+15557770001"}},
        {
            "id": "call-meta",
            "metadata": {
                RESOURCE_MARK_KEY: "simulation",
                SIMULATION_MARK_KEY: "exec-m",
            },
            "customer": {"number": "+15557770002"},
        },
        {"id": "call-phone", "customer": {"number": "+15550001111"}},
        {"id": "call-prod", "customer": {"number": "+15558889999"}},
    ]
    outcome = op.process_and_store_logs(logs, provider, api_key="key")
    assert outcome == op.StoreOutcome(stored=4, malformed=0, export_failed=0)
    assert len(emitted_calls) == 4

    # 1. Matched CallExecution ID
    spans_0, kw_0 = emitted_calls[0]
    assert spans_0[0]["attributes"][RESOURCE_MARK_KEY] == SIMULATION_ORIGIN_VALUE
    assert spans_0[0]["attributes"][SIMULATION_MARK_KEY] == "exec-db-123"
    assert kw_0["resource_attributes"] == {RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}

    # 2. Provider metadata (marks simulated origin; never trusts unvalidated call_execution_id)
    spans_1, kw_1 = emitted_calls[1]
    assert spans_1[0]["attributes"][RESOURCE_MARK_KEY] == SIMULATION_ORIGIN_VALUE
    assert SIMULATION_MARK_KEY not in spans_1[0]["attributes"]
    assert kw_1["resource_attributes"] == {RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}

    # 3. Simulator phone
    spans_2, kw_2 = emitted_calls[2]
    assert spans_2[0]["attributes"][RESOURCE_MARK_KEY] == SIMULATION_ORIGIN_VALUE
    assert SIMULATION_MARK_KEY not in spans_2[0]["attributes"]
    assert kw_2["resource_attributes"] == {RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}

    # 4. Production call stays completely unmarked
    spans_3, kw_3 = emitted_calls[3]
    assert RESOURCE_MARK_KEY not in spans_3[0]["attributes"]
    assert SIMULATION_MARK_KEY not in spans_3[0]["attributes"]
    assert kw_3.get("resource_attributes") is None


# ---------------------------------------------------------------------------
# Layer 4: Error Feed exclusion (inline Omega, sweep candidates, scanner fetch)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_inline_omega_roots_skips_simulated_spans(monkeypatch):
    from tracer.utils.trace_ingestion import _record_inline_omega_roots

    recorded: list[dict] = []
    monkeypatch.setattr(
        "tracer.utils.trace_ingestion.record_trace_notifications",
        lambda *, deliveries: recorded.extend(deliveries),
    )

    project_id = uuid.uuid4()
    org_id = uuid.uuid4()
    fake_project = SimpleNamespace(
        id=project_id, organization_id=org_id, workspace_id=None
    )
    monkeypatch.setattr(
        "tracer.utils.trace_ingestion.Project.no_workspace_objects.filter",
        lambda **_kw: [fake_project],
    )

    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    sim_span_attr = SimpleNamespace(
        id="sim-span-1",
        trace_id=uuid.uuid4(),
        project_id=project_id,
        parent_span_id=None,
        end_time=now,
        span_attributes={RESOURCE_MARK_KEY: "simulation"},
        resource_attributes={},
    )
    sim_res_attr = SimpleNamespace(
        id="sim-span-2",
        trace_id=uuid.uuid4(),
        project_id=project_id,
        parent_span_id=None,
        end_time=now,
        span_attributes={},
        resource_attributes={RESOURCE_MARK_KEY: "simulation"},
    )
    prod_trace_id = uuid.uuid4()
    prod_span = SimpleNamespace(
        id="prod-span-1",
        trace_id=prod_trace_id,
        project_id=project_id,
        parent_span_id=None,
        end_time=now,
        span_attributes={"http.status_code": "500"},
        resource_attributes={"service.name": "api"},
    )

    _record_inline_omega_roots([sim_span_attr, sim_res_attr, prod_span], str(org_id))
    assert len(recorded) == 1
    assert recorded[0]["value"]["traces"][0]["trace_id"] == prod_trace_id


@pytest.mark.unit
def test_root_trace_candidates_sql_excludes_marked_rows():
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    captured_sql: list[str] = []

    class _FakeClient:
        def query(self, sql, **_kwargs):
            captured_sql.append(sql)
            return SimpleNamespace(result_rows=[])

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = _FakeClient()
    lower = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    upper = datetime(2026, 11, 1, 11, 0, tzinfo=UTC)
    reader.root_trace_candidates(PROJECT_ID, lower, upper)
    assert len(captured_sql) == 1
    assert unmarked_row_sql(map_column="attrs_string") in captured_sql[0]


@pytest.mark.unit
def test_fetch_trace_data_drops_simulated_traces(monkeypatch):
    from tracer.queries.trace_scanner import fetch_trace_data

    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    def _span(trace_id: str, span_id: str, *, attrs=None, resource_attrs=""):
        return SimpleNamespace(
            id=span_id,
            trace_id=trace_id,
            parent_span_id="",
            name="root",
            start_time=now,
            end_time=now + timedelta(seconds=1),
            input="hi",
            output="ok",
            metadata="{}",
            model="gpt-4o",
            observation_type="llm",
            status_message="",
            attrs_string=attrs or {},
            attributes_extra="",
            resource_attrs=resource_attrs,
        )

    fake_spans = [
        _span("trace-sim-attr", "s1", attrs={RESOURCE_MARK_KEY: "simulation"}),
        _span(
            "trace-sim-res",
            "s2",
            resource_attrs=json.dumps({RESOURCE_MARK_KEY: "simulation"}),
        ),
        _span("trace-prod", "s3", attrs={"env": "prod"}),
    ]

    class _FakeReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def list_by_trace_ids(self, *_args, **_kwargs):
            return fake_spans

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: _FakeReader()
    )
    traces = fetch_trace_data(
        ["trace-sim-attr", "trace-sim-res", "trace-prod"], PROJECT_ID
    )
    assert [t.trace_id for t in traces] == ["trace-prod"]


# ---------------------------------------------------------------------------
# Layer 5: Serializers, Query Builders (Trace/Voice/Usage/Runtime/Graphs)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_serializers_simulation_filter_defaults_and_choices():
    obs = TraceObserveListQuerySerializer(data={"project_id": PROJECT_ID})
    assert obs.is_valid(), obs.errors
    assert obs.validated_data["simulation_filter"] == SIMULATION_FILTER_EXCLUDE

    obs_only = TraceObserveListQuerySerializer(
        data={"project_id": PROJECT_ID, "simulation_filter": "only"}
    )
    assert obs_only.is_valid(), obs_only.errors
    assert obs_only.validated_data["simulation_filter"] == SIMULATION_FILTER_ONLY

    obs_bad = TraceObserveListQuerySerializer(
        data={"project_id": PROJECT_ID, "simulation_filter": "bogus"}
    )
    assert not obs_bad.is_valid()
    assert "simulation_filter" in obs_bad.errors

    voice = TraceVoiceCallListQuerySerializer(data={"project_id": PROJECT_ID})
    assert voice.is_valid(), voice.errors
    assert voice.validated_data["remove_simulation_calls"] is False
    assert "simulation_filter" not in voice.validated_data

    voice_only = TraceVoiceCallListQuerySerializer(
        data={"project_id": PROJECT_ID, "simulation_filter": "only"}
    )
    assert voice_only.is_valid(), voice_only.errors
    assert voice_only.validated_data["simulation_filter"] == SIMULATION_FILTER_ONLY

    graph = TraceGraphDataRequestSerializer(
        data={
            "project_id": PROJECT_ID,
            "interval": "day",
            "observe_type": "trace",
            "simulation_filter": "only",
            "req_data_config": {"id": "traffic", "type": "SYSTEM_METRIC"},
        }
    )
    assert graph.is_valid(), graph.errors
    assert graph.validated_data["simulation_filter"] == SIMULATION_FILTER_ONLY


@pytest.mark.unit
def test_trace_list_builder_v2_simulation_filter_modes():
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    end = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
    time_filter = [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start.isoformat(), end.isoformat()],
            },
        }
    ]

    # Default builder ("include") keeps trace_count_rollup fast path intact.
    b_inc = TraceListQueryBuilderV2(project_id=PROJECT_ID, filters=time_filter)
    cnt_inc, _ = b_inc.build_count_query()
    assert "trace_count_rollup" in cnt_inc

    # "exclude" bypasses rollup and applies unmarked CH25 predicate.
    b_exc = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=time_filter,
        simulation_filter=SIMULATION_FILTER_EXCLUDE,
    )
    cnt_exc, _ = b_exc.build_count_query()
    assert "trace_count_rollup" not in cnt_exc
    assert "mapContains(attrs_string, 'fi.simulation.origin')" in cnt_exc
    assert "NOT (" in cnt_exc

    match_exc, _ = b_exc.build_filter_match_query(["trace-1"])
    assert "countIf(_latest_sim_marked_value = 1) = 0" in match_exc
    assert "attrs_string" in match_exc
    assert "resource_attrs" in match_exc

    # "only" isolates marked simulated traces (trace-level across any live span).
    b_only = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=time_filter,
        simulation_filter=SIMULATION_FILTER_ONLY,
    )
    cnt_only, _ = b_only.build_count_query()
    assert "trace_count_rollup" not in cnt_only
    assert "mapContains(attrs_string, 'fi.simulation.origin')" in cnt_only
    assert "trace_id IN (SELECT DISTINCT trace_id" in cnt_only

    match_only, _ = b_only.build_filter_match_query(["trace-1"])
    assert "countIf(_latest_sim_marked_value = 1) > 0" in match_only

    # Usage-sorted Observe builder enforces trace-level simulation_filter in HAVING.
    usage_exc = ObserveTraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=time_filter,
        simulation_filter=SIMULATION_FILTER_EXCLUDE,
    )
    usage_sql, _ = usage_exc.build_usage_sorted_query(
        [{"column_id": "cost", "sort_order": "desc"}]
    )
    assert "is_sim_marked" in usage_sql
    assert "countIf(live.is_sim_marked = 1) = 0" in usage_sql


@pytest.mark.unit
def test_voice_list_and_graph_builders_simulation_filter_modes():
    seed = [
        {
            "project_id": PROJECT_ID,
            "trace_id": "trace-1",
            "root_span_id": "root-1",
            "start_time": datetime(2026, 11, 1, 12, 0),
        }
    ]
    b_exc = VoiceCallListQueryBuilderV2(
        project_id=PROJECT_ID,
        simulation_filter=SIMULATION_FILTER_EXCLUDE,
    )
    sql_exc, _ = b_exc.build_filter_identity_match_query_from_seed_rows(seed)
    assert "trace_id NOT IN" in sql_exc
    assert "fi.simulation.origin" in sql_exc
    assert "latest_resource_sim_marked = 1" in sql_exc

    b_only = VoiceCallListQueryBuilderV2(
        project_id=PROJECT_ID,
        simulation_filter=SIMULATION_FILTER_ONLY,
    )
    sql_only, _ = b_only.build_filter_identity_match_query_from_seed_rows(seed)
    assert "trace_id IN (" in sql_only
    assert "trace_id NOT IN" not in sql_only

    # Python parity helper recognizes canonical marks and simulator phones.
    assert VoiceCallListQueryBuilder.is_simulator_call(
        {}, "vapi", span_attributes={RESOURCE_MARK_KEY: "simulation"}
    )
    assert VoiceCallListQueryBuilder.is_simulator_call(
        {}, "vapi", resource_attributes={RESOURCE_MARK_KEY: "simulation"}
    )
    assert not VoiceCallListQueryBuilder.is_simulator_call(
        {"customer": {"number": "+15559990000"}}, "vapi", span_attributes={}
    )

    # Exact eval/annotation graph compiler handles exclude and only leaves.
    eval_exc_sql, _ = compile_exact_graph_filter_predicates(
        [TRACE_SIMULATION_EXCLUSION_FILTER],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert "trace_id NOT IN" in eval_exc_sql
    assert marked_row_sql(map_column="attrs_string") in eval_exc_sql

    eval_only_sql, _ = compile_exact_graph_filter_predicates(
        [TRACE_SIMULATION_ONLY_FILTER],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert "trace_id IN" in eval_only_sql
    assert "trace_id NOT IN" not in eval_only_sql

    voice_exc_sql, _ = compile_exact_graph_filter_predicates(
        [VOICE_CALL_SIMULATOR_EXCLUSION_FILTER],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert "trace_id NOT IN" in voice_exc_sql

    voice_only_sql, _ = compile_exact_graph_filter_predicates(
        [VOICE_CALL_SIMULATOR_ONLY_FILTER],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert "trace_id IN" in voice_only_sql
    assert "trace_id NOT IN" not in voice_only_sql

    # Exact system-metric graph compiler sets required_matches False/True accurately.
    sys_exc = compile_exact_graph_row_predicates(
        [TRACE_SIMULATION_EXCLUSION_FILTER],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert sys_exc.required_matches == (False,)
    sys_only = compile_exact_graph_row_predicates(
        [TRACE_SIMULATION_ONLY_FILTER],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert sys_only.required_matches == (True,)

    voice_sys_only = compile_exact_graph_row_predicates(
        [VOICE_CALL_SIMULATOR_ONLY_FILTER],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert voice_sys_only.required_matches == (True,)

    # Empty VAPI_PHONE_NUMBERS still emits mark check without parsing raw_log
    # when no PSTN/SIP env caller numbers are configured.
    with patch(
        "tracer.services.clickhouse.query_builders.voice_call_list.VAPI_PHONE_NUMBERS",
        (),
    ):
        pred, params = simulator_call_root_predicate()
        assert "fi.simulation.origin" in pred
        assert "raw_log" not in pred
        assert params == {}

    # When VAPI_PHONE_NUMBERS is empty but PSTN_CALLER_NUMBER is set, all voice
    # read paths and the graph raw-log cost gate honor the PSTN number.
    from tracer.services.clickhouse.graph_dispatch import _graph_parses_raw_log

    with (
        patch(
            "tracer.services.clickhouse.query_builders.voice_call_list.VAPI_PHONE_NUMBERS",
            (),
        ),
        patch.dict("os.environ", {"PSTN_CALLER_NUMBER": "+15550007777"}),
    ):
        pred_pstn, params_pstn = simulator_call_root_predicate()
        assert "raw_log" in pred_pstn
        assert "+15550007777" in params_pstn["simulator_phone_numbers"]
        assert VoiceCallListQueryBuilder.is_simulator_call(
            {"customer": {"number": "+1 (555) 000-7777"}},
            "vapi",
            span_attributes={},
        )
        assert _graph_parses_raw_log([VOICE_CALL_SIMULATOR_EXCLUSION_FILTER]) is True


@pytest.mark.unit
def test_runtime_latency_builder_respects_simulation_filter(monkeypatch):
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    end = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
    filters = [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start.isoformat(), end.isoformat()],
            },
        },
        {
            "column_id": "runtime_cohort",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "tok-1",
            },
        },
    ]
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_builders.observe_runtime.latency_cohort_token",
        lambda _sort, _filters: "tok-1",
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_builders.observe_runtime.resolve_cohort",
        lambda _tok, _projects, **_kw: (PROJECT_ID, ["trace-1"]),
    )
    b = RuntimeLatencyQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=filters,
        simulation_filter=SIMULATION_FILTER_EXCLUDE,
    )
    sql, _ = b.build_runtime_latency_page(
        [{"column_id": "latency", "sort_order": "desc"}]
    )
    assert "countIf(latest_is_deleted = 0 AND latest_is_simulated = 1) = 0" in sql
    assert "attrs_string" in sql


@pytest.mark.unit
def test_is_marked_span_attributes_variants():
    assert is_marked_span_attributes({RESOURCE_MARK_KEY: "simulation"}) is True
    assert is_marked_span_attributes({SIMULATION_MARK_KEY: "exec-1"}) is True
    assert is_marked_span_attributes({}, {RESOURCE_MARK_KEY: "simulation"}) is True
    assert is_marked_span_attributes({}, {RESOURCE_MARK_KEY: ""}) is False
    assert (
        is_marked_span_attributes({"service": "web"}, {"service.name": "web"}) is False
    )
    assert is_marked_span_attributes(None, None) is False


# ---------------------------------------------------------------------------
# End-to-end ClickHouse 25 integration (Observe Tracing, Voice, Graphs, Sweep)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db
def test_ch25_observe_list_graphs_and_error_feed_sweep_filter_simulated_traces(
    auth_client, observe_project
):
    from django.core.cache import cache
    from rest_framework import status

    from tracer.services.clickhouse.v2 import get_reader
    from tracer.tests._ch_seed import seed_ch_spans

    start = (datetime.now(UTC) - timedelta(hours=3)).replace(
        minute=0, second=0, microsecond=0
    )
    window = (start - timedelta(hours=1), start + timedelta(hours=2))
    time_filter = [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [window[0].isoformat(), window[1].isoformat()],
            },
        }
    ]

    trace_ids = {
        "prod": str(uuid.uuid4()),
        "sim_header": str(uuid.uuid4()),
        "sim_call": str(uuid.uuid4()),
        "sim_resource": str(uuid.uuid4()),
        "sim_child_only": str(uuid.uuid4()),
    }

    def _row(
        idx: int,
        tid: str,
        *,
        span_id: str | None = None,
        parent_span_id: str | None = None,
        span_attrs=None,
        resource_attrs=None,
    ):
        started = start + timedelta(minutes=idx)
        row = {
            "id": span_id or uuid.uuid4().hex[:16],
            "trace_id": tid,
            "project_id": str(observe_project.id),
            "org_id": str(observe_project.organization_id),
            "parent_span_id": parent_span_id,
            "name": f"span-{idx}",
            "observation_type": "llm",
            "status": "OK",
            "start_time": started,
            "end_time": started + timedelta(seconds=2),
            "latency_ms": 2000,
            "provider": "openai",
            "model": "gpt-4o",
            "cost": 0.01 * idx,
            "span_attributes": span_attrs or {},
            "created_at": started,
            "updated_at": started,
        }
        if resource_attrs is not None:
            row["resource_attributes"] = resource_attrs
        return row

    child_only_root_id = uuid.uuid4().hex[:16]
    seed_ch_spans(
        [
            _row(1, trace_ids["prod"], span_attrs={"env": "prod"}),
            _row(
                2,
                trace_ids["sim_header"],
                span_attrs={
                    RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
                    SIMULATION_RUN_ID_KEY: "run-e2e-1",
                },
            ),
            _row(
                3,
                trace_ids["sim_call"],
                span_attrs={SIMULATION_MARK_KEY: "exec-e2e-1"},
            ),
            _row(
                4,
                trace_ids["sim_resource"],
                resource_attrs={RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE},
            ),
            # Unmarked root + marked child span: must behave identically across
            # Observe list, usage sort, graphs, sweep candidates, and fetch_trace_data.
            _row(
                5,
                trace_ids["sim_child_only"],
                span_id=child_only_root_id,
                span_attrs={"gateway": "edge"},
            ),
            _row(
                6,
                trace_ids["sim_child_only"],
                parent_span_id=child_only_root_id,
                span_attrs={RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE},
            ),
        ]
    )
    cache.clear()

    def _list_traces_response(sim_mode: str | None, **extra):
        payload: dict = {
            "project_id": str(observe_project.id),
            "page_size": 25,
            "cursor_mode": True,
            "filters": time_filter,
            **extra,
        }
        if sim_mode is not None:
            payload["simulation_filter"] = sim_mode
        return auth_client.post(
            "/tracer/trace/list_traces_of_session/",
            payload,
            format="json",
        )

    def _list_traces(sim_mode: str | None, **extra) -> set[str]:
        resp = _list_traces_response(sim_mode, **extra)
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        result = body.get("result", body)
        return {str(row["trace_id"]) for row in result["table"]}

    all_sim_ids = {
        trace_ids["sim_header"],
        trace_ids["sim_call"],
        trace_ids["sim_resource"],
        trace_ids["sim_child_only"],
    }

    # Default Tracing view excludes all marked simulated traces (including child-marked).
    assert _list_traces(None) == {trace_ids["prod"]}
    assert _list_traces(SIMULATION_FILTER_EXCLUDE) == {trace_ids["prod"]}
    # Simulation view isolates all marked simulated traces (including child-marked).
    assert _list_traces(SIMULATION_FILTER_ONLY) == all_sim_ids
    # Explicit include returns both.
    assert _list_traces(SIMULATION_FILTER_INCLUDE) == set(trace_ids.values())

    # Usage-sorted Observe list agrees on trace-level membership.
    cost_sort = [{"column_id": "cost", "direction": "desc"}]
    assert _list_traces(
        SIMULATION_FILTER_EXCLUDE, cursor_mode=False, sort_params=cost_sort
    ) == {trace_ids["prod"]}
    assert (
        _list_traces(SIMULATION_FILTER_ONLY, cursor_mode=False, sort_params=cost_sort)
        == all_sim_ids
    )

    # Cursor from one simulation_filter mode cannot be replayed on another mode.
    page1 = _list_traces_response(SIMULATION_FILTER_ONLY, page_size=1)
    assert page1.status_code == status.HTTP_200_OK, page1.content
    page1_result = page1.json().get("result", page1.json())
    next_cursor = page1_result.get("metadata", {}).get(
        "next_cursor"
    ) or page1_result.get("next_cursor")
    assert next_cursor
    mismatch = _list_traces_response(
        SIMULATION_FILTER_EXCLUDE, page_size=1, cursor=next_cursor
    )
    assert mismatch.status_code == status.HTTP_400_BAD_REQUEST

    # Error Feed sweep candidates exclude all marked simulated traces (including child-marked).
    with get_reader() as reader:
        candidates = reader.root_trace_candidates(
            str(observe_project.id),
            start - timedelta(hours=1),
            datetime.now(UTC) + timedelta(minutes=5),
        )
    assert {tid for tid, _ in candidates} == {trace_ids["prod"]}

    # Real CHSpanReader lean fetch_trace_data drops resource-marked AND child-marked traces.
    from tracer.queries.trace_scanner import fetch_trace_data

    fetched = fetch_trace_data(list(trace_ids.values()), str(observe_project.id))
    assert [t.trace_id for t in fetched] == [trace_ids["prod"]]

    # Trace graphs default to exclude (matching Observe list) and honor explicit modes.
    def _graph_total(sim_mode: str | None) -> int:
        payload: dict = {
            "project_id": str(observe_project.id),
            "interval": "day",
            "observe_type": "trace",
            "req_data_config": {"id": "traffic", "type": "SYSTEM_METRIC"},
            "filters": time_filter,
        }
        if sim_mode is not None:
            payload["simulation_filter"] = sim_mode
        resp = auth_client.post(
            "/tracer/trace/get_graph_methods/",
            payload,
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        result = body.get("result", body)
        return int(sum(point["value"] for point in result["data"]))

    assert _graph_total(None) == 1
    assert _graph_total(SIMULATION_FILTER_EXCLUDE) == 1
    assert _graph_total(SIMULATION_FILTER_ONLY) == 4
    assert _graph_total(SIMULATION_FILTER_INCLUDE) == 5


@pytest.mark.integration
@pytest.mark.django_db
def test_ch25_voice_list_excludes_and_isolates_marked_simulated_calls(
    auth_client, observe_project
):
    from django.core.cache import cache
    from rest_framework import status

    from tracer.tests._ch_seed import seed_ch_spans

    start = (datetime.now(UTC) - timedelta(hours=3)).replace(
        minute=0, second=0, microsecond=0
    )
    window = (start - timedelta(hours=1), start + timedelta(hours=2))
    time_filter = [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [window[0].isoformat(), window[1].isoformat()],
            },
        }
    ]

    trace_ids = {
        "prod": str(uuid.uuid4()),
        "sim_span_marked": str(uuid.uuid4()),
        "sim_resource_marked": str(uuid.uuid4()),
    }

    def _voice_row(idx: int, tid: str, *, span_attrs=None, resource_attrs=None):
        started = start + timedelta(minutes=idx)
        attrs = {
            "raw_log": json.dumps({"customer": {"number": "+15559990001"}}),
            **(span_attrs or {}),
        }
        row = {
            "id": uuid.uuid4().hex[:16],
            "trace_id": tid,
            "project_id": str(observe_project.id),
            "org_id": str(observe_project.organization_id),
            "parent_span_id": None,
            "name": "Vapi Call Log",
            "observation_type": "conversation",
            "status": "OK",
            "start_time": started,
            "end_time": started + timedelta(seconds=30),
            "latency_ms": 30_000,
            "provider": "vapi",
            "cost": 0.02,
            "span_attributes": attrs,
            "created_at": started,
            "updated_at": started,
        }
        if resource_attrs is not None:
            row["resource_attributes"] = resource_attrs
        return row

    seed_ch_spans(
        [
            _voice_row(1, trace_ids["prod"]),
            _voice_row(
                2,
                trace_ids["sim_span_marked"],
                span_attrs={
                    RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
                    SIMULATION_MARK_KEY: "exec-voice-1",
                },
            ),
            _voice_row(
                3,
                trace_ids["sim_resource_marked"],
                resource_attrs={RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE},
            ),
        ]
    )
    cache.clear()

    def _list_voice(**extra) -> set[str]:
        resp = auth_client.post(
            "/tracer/trace/list_voice_calls/",
            {
                "project_id": str(observe_project.id),
                "page_size": 25,
                "cursor_mode": True,
                "filters": time_filter,
                **extra,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        result = body.get("result", body)
        return {str(row["trace_id"]) for row in result["results"]}

    assert _list_voice(remove_simulation_calls=True) == {trace_ids["prod"]}
    assert _list_voice(simulation_filter=SIMULATION_FILTER_EXCLUDE) == {
        trace_ids["prod"]
    }
    assert _list_voice(simulation_filter=SIMULATION_FILTER_ONLY) == {
        trace_ids["sim_span_marked"],
        trace_ids["sim_resource_marked"],
    }
    assert _list_voice(simulation_filter=SIMULATION_FILTER_INCLUDE) == set(
        trace_ids.values()
    )
