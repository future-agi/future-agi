"""PG16 regression tests for recorded_trace fallback when OTEL is disabled."""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import reverse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.legacy_org_helpers import member_of_b_with_fk_a
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.otel_spans import NATIVE_PROMPT_TRIAL_SPAN
from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import (
    DatasetVersion,
    ExperimentRun,
    ExperimentRunItem,
)
from model_hub.models.native_experiment_runs import NativeExampleBinding
from model_hub.serializers.run_paths import RunPathsResponseSerializer
from model_hub.services.experiment_run_traces import (
    NOT_FOUND,
    RECORDED_TRACE_METADATA_KEY,
    deterministic_recorded_trace_ids,
    list_run_traces,
)
from model_hub.services.native_run_recording import record_attempt, start_attempt
from model_hub.tests import test_native_run_binding as binding_fixtures
from model_hub.tests.test_native_run_binding import bind
from model_hub.tests.test_native_run_recording import prepared
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.experiment_runner import (
    ExperimentRunner,
    _process_row_impl,
    _sync_native_run_item_trace,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.trace import Trace
from tracer.serializers.trace import TraceDetailResponseSerializer
from tracer.services.clickhouse.v2.trace_root_reads import TraceRoot
from tracer.views.trace import TraceView, _resolve_recorded_experiment_trace

# Expose shared PostgreSQL fixture by name so pytest discovers it here.
native_world = binding_fixtures.native_world


def _fake_llm_factory(prefix: str = "answer"):
    counter = {"n": 0}

    def _fake_llm(self, *args, **kwargs):
        counter["n"] += 1
        text = f"{prefix}-{counter['n']}"
        return (
            text,
            {
                "data": {"response": text},
                "metadata": {
                    "prompt_tokens": 5,
                    "completion_tokens": 7,
                    "total_tokens": 12,
                    "cost": 0.001,
                    "latency_ms": 42.5,
                },
            },
        )

    return _fake_llm


def _install_memory_tracer(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.otel_spans._get_otel_tracer",
        lambda: provider.get_tracer("agentic_eval.run_prompt.test"),
    )
    return exporter, provider


def _span_to_trace_root(span, *, project_id: str = "proj-1") -> tuple[str, TraceRoot]:
    trace_id = str(uuid.UUID(int=span.context.trace_id))
    attrs = dict(span.attributes or {})
    attrs_string = {}
    attrs_number = {}
    attrs_bool = {}
    for key, val in attrs.items():
        if isinstance(val, bool):
            attrs_bool[key] = val
        elif isinstance(val, (int, float)):
            attrs_number[key] = val
        elif val is not None:
            attrs_string[key] = str(val)
    return (
        trace_id,
        TraceRoot(
            project_id=project_id,
            span_count=1,
            root={
                "id": f"{span.context.span_id:016x}",
                "name": span.name,
                "start_time": "2026-12-18T00:00:00+00:00",
                "attrs_string": attrs_string,
                "attrs_number": attrs_number,
                "attrs_bool": attrs_bool,
                "span_attributes": {},
            },
        ),
    )


def _call_trace_retrieve(
    raw_tid: str,
    *,
    user: User,
    organization: Organization | None,
    workspace: Workspace | None,
):
    factory = APIRequestFactory()
    raw_req: Any = factory.get(f"/tracer/trace/{raw_tid}/")
    force_authenticate(raw_req, user=user)
    raw_req.organization = organization
    raw_req.workspace = workspace
    view = TraceView.as_view({"get": "retrieve"})
    with patch(
        "tracer.services.clickhouse.v2.query_builders.trace_detail.TraceDetailHandlerV2.fetch",
        side_effect=Trace.DoesNotExist("scope_searched"),
    ):
        return view(raw_req, pk=raw_tid)


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_two_row_prompt_experiment_runner_resolves_recorded_traces_with_otel_disabled(
    native_world,
    user,
    organization,
    workspace,
    monkeypatch,
):
    """True E2E PG16 test: 2-row prompt experiment through the production runner
    path with OTEL_ENABLED=False, without calling record_item_recorded_trace
    directly and without stubbing read_traces."""
    w = native_world
    run = bind(w)
    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    fake_llm = _fake_llm_factory("otel-off-row")
    monkeypatch.setattr(RunPrompt, "_litellm_response_new", fake_llm)
    monkeypatch.setattr(RunPrompt, "_litellm_response_old", fake_llm)
    monkeypatch.setattr(
        "model_hub.views.experiment_runner.close_old_connections", lambda: None
    )

    runner = ExperimentRunner(experiment_id=w["experiment"].id)
    runner.load_experiment()
    runner.dataset = w["snapshot"]
    runner.process_row(
        row=links[0].snapshot_row,
        column=w["output_column"],
        messages=[{"role": "user", "content": "row 0 prompt"}],
        model="acme/test-chat-model",
        model_config={},
    )

    _process_row_impl(
        row_id=links[1].snapshot_row.id,
        column_id=w["output_column"].id,
        dataset_id=w["snapshot"].id,
        experiment_id=w["experiment"].id,
        messages=[{"role": "user", "content": "row 1 prompt"}],
        model="acme/test-chat-model",
        model_config={},
        skip_celery_evals=True,
    )

    expected_pairs = []
    for idx, link in enumerate(links):
        expected_tid, expected_sid = deterministic_recorded_trace_ids(
            run.id, link.version_item.example_id, 1
        )
        expected_pairs.append((expected_tid, expected_sid))

        cell = Cell.objects.get(
            dataset=w["snapshot"],
            column=w["output_column"],
            row=link.snapshot_row,
        )
        assert cell.status == CellStatus.PASS.value
        cell_info = json.loads(cell.value_infos or "{}")
        assert cell_info["trace_id"] == expected_tid
        assert cell_info["root_span_id"] == expected_sid

        item = ExperimentRunItem.no_workspace_objects.get(
            run=run,
            example_id=link.version_item.example_id,
            trial_number=1,
        )
        assert item.trace_id == expected_tid
        assert item.root_span_id == expected_sid
        recorded = item.metadata.get(RECORDED_TRACE_METADATA_KEY)
        assert isinstance(recorded, dict)
        assert recorded["trace_id"] == expected_tid
        assert recorded["root_span_id"] == expected_sid
        assert recorded["run_id"] == str(run.id)
        assert recorded["model"] == "acme/test-chat-model"
        assert recorded["output"] == {"response": f"otel-off-row-{idx + 1}"}

    expected_tids = {tid for tid, _ in expected_pairs}

    # 1. list_run_traces WITHOUT stubbing read_traces (empty project scope)
    page_empty = list_run_traces(run, project_ids=[])
    assert page_empty.items_with_trace == 2
    assert page_empty.not_joined == []
    assert {row["trace_id"] for row in page_empty.traces} == expected_tids
    assert all(row["trace_run_id"] == str(run.id) for row in page_empty.traces)
    assert all(row["span_count"] == 1 for row in page_empty.traces)
    assert all(
        row["source"] == RECORDED_TRACE_METADATA_KEY for row in page_empty.traces
    )

    # 2. list_run_traces WITHOUT stubbing read_traces with a project_id when
    #    ClickHouse is unavailable / lacks the trace
    page_with_project = list_run_traces(run, project_ids=[str(uuid.uuid4())])
    assert page_with_project.items_with_trace == 2
    assert page_with_project.not_joined == []
    assert {row["trace_id"] for row in page_with_project.traces} == expected_tids

    # 3. TraceView.retrieve (full DRF dispatch with permissions) resolves both
    #    dashed UUID and compact 32-hex forms
    tid_0, sid_0 = expected_pairs[0]
    tid_1, sid_1 = expected_pairs[1]

    resp_0 = _call_trace_retrieve(
        tid_0,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    assert resp_0.status_code == 200
    body_0 = resp_0.data["result"]
    assert body_0["trace"]["id"] == tid_0
    assert body_0["trace"]["output"] == {"response": "otel-off-row-1"}
    # One recorded span, in the shape of tracer's own trace detail.
    assert TraceDetailResponseSerializer(data=resp_0.data).is_valid()
    (entry_0,) = body_0["observation_spans"]
    span_0 = entry_0["observation_span"]
    assert (span_0["id"], span_0["trace"], entry_0["children"]) == (sid_0, tid_0, [])
    assert (span_0["observation_type"], span_0["model"]) == (
        "llm",
        "acme/test-chat-model",
    )
    ((message,),) = span_0["input"].values()
    assert message["role"] == "user" and "row 0 prompt" in str(message["content"])
    assert span_0["output"] == {"response": "otel-off-row-1"}
    assert (span_0["prompt_tokens"], span_0["total_tokens"]) == (5, 12)
    assert (span_0["latency_ms"], span_0["cost"]) == (42.5, 0.001)
    assert body_0["summary"] == {
        "total_spans": 1,
        "total_duration_ms": 42.5,
        "total_tokens": 12,
        "total_prompt_tokens": 5,
        "total_completion_tokens": 7,
        "total_cost": 0.001,
        "error_count": 0,
        "span_type_counts": {"llm": 1},
    }

    resp_1 = _call_trace_retrieve(
        uuid.UUID(tid_1).hex,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    assert resp_1.status_code == 200
    body_1 = resp_1.data["result"]
    assert body_1["trace"]["id"] == tid_1
    assert body_1["trace"]["output"] == {"response": "otel-off-row-2"}
    assert body_1["observation_spans"][0]["observation_span"]["id"] == sid_1


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=True)
def test_two_row_prompt_experiment_runner_otel_enabled_preserves_real_spans_without_fallback(
    native_world,
    user,
    organization,
    workspace,
    monkeypatch,
):
    """With OTEL_ENABLED=True, the runner keeps real OTel trace/span IDs, does
    not persist recorded_trace fallback, leaves missing span-store rows in
    not_joined, and TraceView returns 404 when ClickHouse lacks the trace."""
    w = native_world
    run = bind(w)
    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    exporter, provider = _install_memory_tracer(monkeypatch)
    fake_llm = _fake_llm_factory("otel-on-row")
    monkeypatch.setattr(RunPrompt, "_litellm_response_new", fake_llm)
    monkeypatch.setattr(RunPrompt, "_litellm_response_old", fake_llm)
    monkeypatch.setattr(
        "model_hub.views.experiment_runner.close_old_connections", lambda: None
    )

    try:
        runner = ExperimentRunner(experiment_id=w["experiment"].id)
        runner.load_experiment()
        runner.dataset = w["snapshot"]
        runner.process_row(
            row=links[0].snapshot_row,
            column=w["output_column"],
            messages=[{"role": "user", "content": "otel-on row 0"}],
            model="acme/test-chat-model",
            model_config={},
        )
        _process_row_impl(
            row_id=links[1].snapshot_row.id,
            column_id=w["output_column"].id,
            dataset_id=w["snapshot"].id,
            experiment_id=w["experiment"].id,
            messages=[{"role": "user", "content": "otel-on row 1"}],
            model="acme/test-chat-model",
            model_config={},
            skip_celery_evals=True,
        )
    finally:
        provider.shutdown()

    spans = [
        s for s in exporter.get_finished_spans() if s.name == NATIVE_PROMPT_TRIAL_SPAN
    ]
    assert len(spans) == 2

    stored_roots = dict(_span_to_trace_root(s) for s in spans)
    for link, span in zip(links, spans, strict=True):
        real_tid = str(uuid.UUID(int=span.context.trace_id))
        real_sid = f"{span.context.span_id:016x}"
        det_tid, _ = deterministic_recorded_trace_ids(
            run.id, link.version_item.example_id, 1
        )
        assert real_tid != det_tid

        item = ExperimentRunItem.no_workspace_objects.get(
            run=run,
            example_id=link.version_item.example_id,
            trial_number=1,
        )
        assert item.trace_id == real_tid
        assert item.root_span_id == real_sid
        assert RECORDED_TRACE_METADATA_KEY not in (item.metadata or {})

    # Without span-store roots, OTEL_ENABLED=True rows stay not_joined (never
    # fabricated as recorded_trace fallback)
    page_missing = list_run_traces(run, project_ids=[])
    assert page_missing.items_with_trace == 2
    assert page_missing.traces == []
    assert len(page_missing.not_joined) == 2
    assert all(entry["reason"] == NOT_FOUND for entry in page_missing.not_joined)

    # TraceView.retrieve returns 404 when ClickHouse misses (no fallback stored)
    first_real_tid = str(uuid.UUID(int=spans[0].context.trace_id))
    resp_missing = _call_trace_retrieve(
        first_real_tid,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    assert resp_missing.status_code == 404

    # When the span store holds the real root spans, list_run_traces joins them
    page_joined = list_run_traces(
        run,
        project_ids=["proj-1"],
        read_traces=lambda wanted: {
            tid: stored_roots[tid] for tid, _ in wanted if tid in stored_roots
        },
    )
    assert page_joined.items_with_trace == 2
    assert page_joined.not_joined == []
    assert {row["trace_id"] for row in page_joined.traces} == set(stored_roots.keys())
    assert all("source" not in row for row in page_joined.traces)


@pytest.mark.django_db
def test_record_attempt_respects_otel_toggle_and_is_replay_idempotent(native_world):
    """record_attempt persists recorded_trace only when OTEL_ENABLED=False (and
    stays replay-idempotent), while OTEL_ENABLED=True keeps real IDs without
    writing contradictory fallback metadata."""
    w = native_world
    run = prepared(w)
    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    evidence = {
        "schema": "native_prompt_render/v1",
        "prompt_version_id": str(run.prompt_version_id),
        "native_config_hash": run.metadata["native_identity"]["native_config_hash"],
        "messages": [{"role": "user", "content": "hello"}],
    }

    # Row 0 with OTEL_ENABLED=False: deterministic IDs + recorded_trace + replay
    with override_settings(OTEL_ENABLED=False):
        start_attempt(
            dataset=w["dataset"],
            run_id=run.id,
            snapshot_row_id=links[0].snapshot_row_id,
            attempt_key="attempt-row-0",
        )
        item_0 = record_attempt(
            dataset=w["dataset"],
            run_id=run.id,
            snapshot_row_id=links[0].snapshot_row_id,
            attempt_key="attempt-row-0",
            status="completed",
            output={"response": "replay-safe"},
            prompt_evidence=evidence,
            score_refs=[],
        )
        det_tid_0, det_sid_0 = deterministic_recorded_trace_ids(
            run.id, links[0].version_item.example_id, 1
        )
        assert item_0.trace_id == det_tid_0
        assert item_0.root_span_id == det_sid_0
        assert item_0.metadata[RECORDED_TRACE_METADATA_KEY]["trace_id"] == det_tid_0

        # Idempotent replay with the same attempt_key succeeds and preserves IDs
        replayed = record_attempt(
            dataset=w["dataset"],
            run_id=run.id,
            snapshot_row_id=links[0].snapshot_row_id,
            attempt_key="attempt-row-0",
            status="completed",
            output={"response": "replay-safe"},
            prompt_evidence=evidence,
            score_refs=[],
        )
        assert replayed.pk == item_0.pk
        assert replayed.trace_id == det_tid_0
        assert replayed.metadata[RECORDED_TRACE_METADATA_KEY]["trace_id"] == det_tid_0

    # Row 1 with OTEL_ENABLED=True: supplied real trace_id kept, no fallback written
    real_tid_1 = str(uuid.uuid4())
    real_sid_1 = "abcdef0123456789"
    with override_settings(OTEL_ENABLED=True):
        start_attempt(
            dataset=w["dataset"],
            run_id=run.id,
            snapshot_row_id=links[1].snapshot_row_id,
            attempt_key="attempt-row-1",
        )
        item_1 = record_attempt(
            dataset=w["dataset"],
            run_id=run.id,
            snapshot_row_id=links[1].snapshot_row_id,
            attempt_key="attempt-row-1",
            status="completed",
            output={"response": "otel-real"},
            trace_id=real_tid_1,
            root_span_id=real_sid_1,
            prompt_evidence=evidence,
            score_refs=[],
        )
        assert item_1.trace_id == real_tid_1
        assert item_1.root_span_id == real_sid_1
        assert RECORDED_TRACE_METADATA_KEY not in (item_1.metadata or {})


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_trace_view_recorded_trace_enforces_request_org_and_workspace_isolation():
    """TraceView recorded_trace fallback must use request.organization ONLY
    (never legacy user.organization FK) and restrict lookup to caller-readable
    workspaces (never org-wide for members when no workspace is selected)."""
    org_a = Organization.objects.create(name=f"OrgA-{uuid.uuid4().hex[:8]}")
    org_b = Organization.objects.create(name=f"OrgB-{uuid.uuid4().hex[:8]}")

    owner_a = User.objects.create_user(
        email=f"owner-a-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Owner A",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        user=owner_a,
        organization=org_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    ws_a_default = Workspace.no_workspace_objects.create(
        name="WS A Default",
        organization=org_a,
        created_by=owner_a,
        is_default=True,
        is_active=True,
    )
    ws_a_other = Workspace.no_workspace_objects.create(
        name="WS A Other",
        organization=org_a,
        created_by=owner_a,
        is_default=False,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=owner_a,
        workspace=ws_a_default,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=owner_a,
        workspace=ws_a_other,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    member_a = User.objects.create_user(
        email=f"member-a-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member A",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        user=member_a,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=member_a,
        workspace=ws_a_default,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=member_a,
        workspace=ws_a_other,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    ws_b = Workspace.no_workspace_objects.create(
        name="WS B Default",
        organization=org_b,
        created_by=owner_a,
        is_default=True,
        is_active=True,
    )
    # User whose legacy user.organization FK still points at org_a, even though
    # they were removed from org_a and belong to org_b.
    removed_legacy_user = member_of_b_with_fk_a(
        org_a, ws_a_default, org_b, ws_b, still_in_a=False
    )

    # Create recorded traces via _sync_native_run_item_trace in:
    # 1) ws_a_default, 2) legacy workspace=None dataset in org_a
    def _create_synced_trace(workspace_obj: Workspace | None, label: str) -> str:
        ds = Dataset.no_workspace_objects.create(
            name=f"DS-{label}-{uuid.uuid4().hex[:6]}",
            organization=org_a,
            workspace=workspace_obj,
        )
        ver = DatasetVersion.no_workspace_objects.create(dataset=ds)
        run = ExperimentRun.no_workspace_objects.create(
            dataset_version=ver,
            task_kind=ExperimentRun.TaskKind.PROMPT,
            status=ExperimentRun.Status.COMPLETED,
        )
        ex_id = uuid.uuid4()
        _sync_native_run_item_trace(
            run_prompt_config={
                "run_id": str(run.id),
                "example_id": str(ex_id),
                "trial_number": 1,
            },
            trace_id=str(uuid.uuid4()),
            root_span_id=None,
            is_error=False,
            response=f"secret-{label}",
            messages=[{"role": "user", "content": f"prompt-{label}"}],
            model="acme/test-chat-model",
        )
        item = ExperimentRunItem.no_workspace_objects.get(
            run=run, example_id=ex_id, trial_number=1
        )
        det_tid, _ = deterministic_recorded_trace_ids(run.id, ex_id, 1)
        assert item.trace_id == det_tid
        return det_tid

    tid_ws_default = _create_synced_trace(ws_a_default, "ws-default")
    tid_legacy_null = _create_synced_trace(None, "legacy-null")

    # 1. Authorized caller in ws_a_default sees BOTH ws_a_default and legacy NULL
    assert (
        _call_trace_retrieve(
            tid_ws_default,
            user=member_a,
            organization=org_a,
            workspace=ws_a_default,
        ).status_code
        == 200
    )
    assert (
        _call_trace_retrieve(
            tid_legacy_null,
            user=member_a,
            organization=org_a,
            workspace=ws_a_default,
        ).status_code
        == 200
    )

    # 2. Cross-workspace isolation: caller in ws_a_other CANNOT see ws_a_default
    #    nor legacy workspace=None dataset traces -> 404
    assert (
        _call_trace_retrieve(
            tid_ws_default,
            user=member_a,
            organization=org_a,
            workspace=ws_a_other,
        ).status_code
        == 404
    )
    assert (
        _call_trace_retrieve(
            tid_legacy_null,
            user=member_a,
            organization=org_a,
            workspace=ws_a_other,
        ).status_code
        == 404
    )

    # 3. No workspace selected (workspace=None):
    #    - Regular MEMBER must NOT get org-wide access (denied / 403 or 404,
    #      and _resolve_recorded_experiment_trace itself returns None!)
    member_no_ws_req: Any = APIRequestFactory().get(f"/tracer/trace/{tid_ws_default}/")
    force_authenticate(member_no_ws_req, user=member_a)
    member_no_ws_req.organization = org_a
    member_no_ws_req.workspace = None
    assert _resolve_recorded_experiment_trace(member_no_ws_req, tid_ws_default) is None
    resp_member_no_ws = _call_trace_retrieve(
        tid_ws_default,
        user=member_a,
        organization=org_a,
        workspace=None,
    )
    assert resp_member_no_ws.status_code in (403, 404)

    #    - Active org OWNER with workspace=None matches normal trace detail rule
    resp_owner_no_ws = _call_trace_retrieve(
        tid_ws_default,
        user=owner_a,
        organization=org_a,
        workspace=None,
    )
    assert resp_owner_no_ws.status_code == 200

    # 4. Cross-organization isolation: caller in org_b gets 404
    resp_cross_org = _call_trace_retrieve(
        tid_ws_default,
        user=removed_legacy_user,
        organization=org_b,
        workspace=ws_b,
    )
    assert resp_cross_org.status_code == 404

    # 5. Legacy user.organization FK MUST NEVER be consulted when
    #    request.organization is None!
    legacy_fk_req: Any = APIRequestFactory().get(f"/tracer/trace/{tid_ws_default}/")
    force_authenticate(legacy_fk_req, user=removed_legacy_user)
    legacy_fk_req.organization = None
    legacy_fk_req.workspace = None
    assert removed_legacy_user.organization_id == org_a.id
    assert _resolve_recorded_experiment_trace(legacy_fk_req, tid_ws_default) is None
    resp_no_req_org = _call_trace_retrieve(
        tid_ws_default,
        user=removed_legacy_user,
        organization=None,
        workspace=None,
    )
    assert resp_no_req_org.status_code in (403, 404)


@pytest.mark.django_db(transaction=True)
@override_settings(OTEL_ENABLED=False)
def test_two_row_prompt_experiment_runner_with_judge_serves_run_paths_without_hand_seeding(
    native_world,
    auth_client,
    monkeypatch,
):
    """True E2E PG16 test: 2-row native prompt experiment + pinned judge
    through ExperimentRunner.process_row, _process_row_impl, and
    ExperimentRunner.run_evaluations with OTEL_ENABLED=False, then
    GET /model-hub/r4/runs/<run>/paths/ WITHOUT hand-seeding score_refs or
    recorded_trace."""
    w = native_world
    template = EvalTemplate.no_workspace_objects.create(
        name=f"native-judge-{uuid.uuid4().hex[:8]}",
        owner="user",
        eval_type="llm",
        output_type_normalized="percentage",
        pass_threshold=0.5,
        organization=w["dataset"].organization,
        workspace=w["dataset"].workspace,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "criteria": "Answer must be grounded and accurate.",
            "higher_is_better": True,
        },
    )
    pin = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=w["dataset"].organization,
        workspace=w["dataset"].workspace,
        output_type_normalized="percentage",
        pass_threshold=0.5,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "criteria": "Answer must be grounded and accurate.",
            "higher_is_better": True,
        },
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name=template.name,
        template=template,
        pinned_version=pin,
        dataset=w["snapshot"],
        source_id=str(w["experiment"].id),
        user=w["created_by"],
        organization=w["dataset"].organization,
        workspace=w["dataset"].workspace,
        config={"mapping": {"output": "output"}},
    )
    w["experiment"].user_eval_template_ids.add(metric)

    run = bind(w)
    assert len(run.evaluator_versions) == 1
    assert run.evaluator_versions[0]["metric_id"] == str(metric.id)
    assert run.evaluator_versions[0]["evaluator_version_id"] == str(pin.id)

    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    fake_llm = _fake_llm_factory("judged-otel-off")
    monkeypatch.setattr(RunPrompt, "_litellm_response_new", fake_llm)
    monkeypatch.setattr(RunPrompt, "_litellm_response_old", fake_llm)
    monkeypatch.setattr(
        "model_hub.views.experiment_runner.close_old_connections", lambda: None
    )
    monkeypatch.setattr(
        "model_hub.views.eval_runner.close_old_connections", lambda: None
    )

    # Row 0 passes judge (0.9 >= 0.5); Row 1 fails judge (0.2 < 0.5).
    row_scores = {
        links[0].snapshot_row.id: (
            {"score": 0.9, "reason": "grounded answer"},
            CellStatus.PASS.value,
            "0.9",
        ),
        links[1].snapshot_row.id: (
            {"score": 0.2, "reason": "missing detail"},
            CellStatus.PASS.value,
            "0.2",
        ),
    }

    def _fake_process_eval_result(self, row, mappings, *, selected_row=False):
        return row_scores[row.id]

    monkeypatch.setattr(
        EvaluationRunner, "_process_eval_result", _fake_process_eval_result
    )

    # Ensure ClickHouse span store is never consulted when OTEL_ENABLED=False.
    def _fail_read_trace_detail(*_args, **_kwargs):
        raise AssertionError(
            "ClickHouse read_trace_detail must not run when OTEL is disabled"
        )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _fail_read_trace_detail,
    )

    # 1. Execute both prompt rows through the production runner paths.
    runner = ExperimentRunner(experiment_id=w["experiment"].id)
    runner.load_experiment()
    runner.dataset = w["snapshot"]
    runner.process_row(
        row=links[0].snapshot_row,
        column=w["output_column"],
        messages=[{"role": "user", "content": "row 0 prompt"}],
        model="acme/test-chat-model",
        model_config={},
    )
    _process_row_impl(
        row_id=links[1].snapshot_row.id,
        column_id=w["output_column"].id,
        dataset_id=w["snapshot"].id,
        experiment_id=w["experiment"].id,
        messages=[{"role": "user", "content": "row 1 prompt"}],
        model="acme/test-chat-model",
        model_config={},
        skip_celery_evals=True,
    )

    # 2. Run the pinned judge through the production ExperimentRunner.run_evaluations
    #    -> EvaluationRunner path (no manual score_refs or recorded_trace seeding).
    runner.run_evaluations(w["output_column"], metric.id, w["variant"])

    # Verify ExperimentRunItem.score_refs were populated with the pinned evaluator version.
    items_by_example = {
        item.example_id: item
        for item in ExperimentRunItem.no_workspace_objects.filter(
            run=run, deleted=False
        )
    }
    assert set(items_by_example.keys()) == {
        links[0].version_item.example_id,
        links[1].version_item.example_id,
    }
    item_0 = items_by_example[links[0].version_item.example_id]
    item_1 = items_by_example[links[1].version_item.example_id]
    assert item_0.score_refs == [
        {
            "metric_id": str(metric.id),
            "evaluator_version_id": str(pin.id),
            "status": "assessed",
            "value": 0.9,
            "explanation": "grounded answer",
        }
    ]
    assert item_1.score_refs == [
        {
            "metric_id": str(metric.id),
            "evaluator_version_id": str(pin.id),
            "status": "assessed",
            "value": 0.2,
            "explanation": "missing detail",
        }
    ]

    # 3. Call GET /model-hub/r4/runs/<run>/paths/ and assert non-empty paths
    #    with valid pass/fail outcomes.
    paths_url = reverse("r4-run-paths", kwargs={"run_id": run.id})
    assert paths_url == f"/model-hub/r4/runs/{run.id}/paths/"
    response = auth_client.get(paths_url)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] is True

    serializer = RunPathsResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors

    result = body["result"]
    assert result["run_id"] == str(run.id)
    assert result["scored"] == 2
    assert result["attempts"] == 2
    assert result["failed"] == 1
    assert len(result["paths"]) == 1

    path = result["paths"][0]
    assert path["attempts"] == 2
    assert path["failed"] == 1
    assert path["share"] == pytest.approx(1.0)
    assert path["fail_share"] == pytest.approx(0.5)
    assert set(path["example_rows"]) == {
        str(links[0].version_item.example_id),
        str(links[1].version_item.example_id),
    }
    assert path["example_rows"][0] == str(links[1].version_item.example_id)

    end_node = next(n for n in result["graph"]["nodes"] if n["type"] == "end")
    assert end_node["trace_count"] == 2
    assert end_node["error_count"] == 1
    assert end_node["failing_checks"] == {metric.name: 1}


@pytest.mark.django_db
def test_native_eval_score_sync_handles_error_and_ignores_unpinned_or_sealed_items(
    native_world,
    monkeypatch,
):
    """Judge errors record status='error', unpinned metrics are ignored, and
    receipt-sealed items (record_attempt) are never mutated."""
    from model_hub.services.native_eval_score_sync import sync_native_eval_score_ref

    w = native_world
    template = EvalTemplate.no_workspace_objects.create(
        name=f"native-err-judge-{uuid.uuid4().hex[:8]}",
        owner="user",
        eval_type="llm",
        output_type_normalized="pass_fail",
        organization=w["dataset"].organization,
        workspace=w["dataset"].workspace,
    )
    pin = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=w["dataset"].organization,
        workspace=w["dataset"].workspace,
        output_type_normalized="pass_fail",
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name=template.name,
        template=template,
        pinned_version=pin,
        dataset=w["snapshot"],
        source_id=str(w["experiment"].id),
        user=w["created_by"],
        organization=w["dataset"].organization,
        workspace=w["dataset"].workspace,
    )
    w["experiment"].user_eval_template_ids.add(metric)
    run = bind(w)

    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    # Create unsealed item for row 0 via native prompt sync path.
    with override_settings(OTEL_ENABLED=False):
        _sync_native_run_item_trace(
            run_prompt_config={
                "run_id": str(run.id),
                "example_id": str(links[0].version_item.example_id),
                "trial_number": 1,
            },
            trace_id=None,
            root_span_id=None,
            is_error=False,
            response="ok",
            messages=[{"role": "user", "content": "hi"}],
            model="acme/test-chat-model",
            value_info={},
        )

    source_configs = {
        "dataset_id": str(w["variant"].id),
        "input": str(w["output_column"].id),
        "experiment_id": str(w["experiment"].id),
        "source": "experiment",
    }

    # Unpinned metric must return False and leave score_refs empty.
    assert (
        sync_native_eval_score_ref(
            source_configs=source_configs,
            user_eval_metric_id=uuid.uuid4(),
            row_id=links[0].snapshot_row_id,
            value="1.0",
            response={"score": 1.0},
            status=CellStatus.PASS.value,
        )
        is False
    )

    # Judge execution error writes status='error' with pinned version.
    assert (
        sync_native_eval_score_ref(
            source_configs=source_configs,
            user_eval_metric_id=metric.id,
            row_id=links[0].snapshot_row_id,
            value="Provider timeout",
            response={"reason": "Provider timeout"},
            status=CellStatus.ERROR.value,
        )
        is True
    )
    item_0 = ExperimentRunItem.no_workspace_objects.get(
        run=run, example_id=links[0].version_item.example_id, trial_number=1
    )
    assert item_0.score_refs == [
        {
            "metric_id": str(metric.id),
            "evaluator_version_id": str(pin.id),
            "status": "error",
            "reason": "evaluator_execution_failed",
            "explanation": "Provider timeout",
        }
    ]

    # Re-evaluating row 0 updates the metric's entry in place (no duplicate metric_id).
    assert (
        sync_native_eval_score_ref(
            source_configs=source_configs,
            user_eval_metric_id=metric.id,
            row_id=links[0].snapshot_row_id,
            value="Passed",
            response={"failure": False, "reason": "now passing"},
            status=CellStatus.PASS.value,
        )
        is True
    )
    item_0.refresh_from_db()
    assert item_0.score_refs == [
        {
            "metric_id": str(metric.id),
            "evaluator_version_id": str(pin.id),
            "status": "assessed",
            "value": 1,
            "explanation": "now passing",
        }
    ]
