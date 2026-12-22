"""Unit and integration tests for RunPrompt OTel spans and experiment trace joins."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace.status import StatusCode

from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.otel_spans import (
    NATIVE_PROMPT_TRIAL_SPAN,
    RUN_PROMPT_SPAN,
    canonical_span_id,
    canonical_trace_id,
    extract_span_context_from_exception,
    record_run_prompt_result_on_span,
    run_prompt_span,
)
from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell
from model_hub.models.experiments import ExperimentRunItem
from model_hub.models.native_experiment_runs import NativeExampleBinding
from model_hub.services.experiment_run_traces import list_run_traces
from model_hub.tests import test_native_run_binding as binding_fixtures
from model_hub.tests.test_native_run_binding import bind
from model_hub.views.experiment_runner import ExperimentRunner, _process_row_impl
from tracer.services.clickhouse.v2.trace_root_reads import TraceRoot

# Expose shared PostgreSQL fixture by name so pytest discovers it here.
native_world = binding_fixtures.native_world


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


def test_run_prompt_span_emits_experiment_attributes_and_links_two_distinct_rows(
    monkeypatch,
):
    exporter, provider = _install_memory_tracer(monkeypatch)
    run_id = str(uuid.uuid4())
    exp_id = str(uuid.uuid4())
    row_results = []

    try:
        for idx in range(2):
            row_id = str(uuid.uuid4())
            cfg = {
                "trace_id": str(uuid.uuid4()),
                "run_id": run_id,
                "experiment_id": exp_id,
                "row_id": row_id,
                "example_id": f"ex-{idx}",
                "column_id": "col-1",
                "trial_number": 1,
            }
            with run_prompt_span(
                model="acme/test-chat-model",
                organization_id="org-1",
                workspace_id="ws-1",
                run_prompt_config=cfg,
                streaming=False,
                run_type="experiment",
            ) as span_ctx:
                value_info = {
                    "data": {"response": f"answer-{idx}"},
                    "metadata": {
                        "prompt_tokens": 12,
                        "completion_tokens": 8,
                        "total_tokens": 20,
                        "cost": 0.0001,
                    },
                }
                record_run_prompt_result_on_span(span_ctx, value_info)
                row_results.append(value_info)
    finally:
        provider.shutdown()

    spans = exporter.get_finished_spans()
    assert len(spans) == 2
    for idx, span in enumerate(spans):
        assert span.name == NATIVE_PROMPT_TRIAL_SPAN
        attrs = dict(span.attributes or {})
        assert attrs["fi.experiment.run_id"] == run_id
        assert attrs["fi.experiment.id"] == exp_id
        assert attrs["fi.experiment.example_id"] == f"ex-{idx}"
        assert attrs["fi.experiment.column_id"] == "col-1"
        assert attrs["fi.experiment.trial_number"] == 1
        assert attrs["fi.experiment.trial"] == 1
        assert attrs["gen_ai.request.model"] == "acme/test-chat-model"
        assert attrs["gen_ai.usage.total_tokens"] == 20
        assert attrs["fi.llm.cost_usd"] == 0.0001

        expected_tid = str(uuid.UUID(int=span.context.trace_id))
        expected_sid = f"{span.context.span_id:016x}"
        assert row_results[idx]["trace_id"] == expected_tid
        assert row_results[idx]["root_span_id"] == expected_sid
        assert row_results[idx]["metadata"]["trace_id"] == expected_tid
        assert row_results[idx]["metadata"]["root_span_id"] == expected_sid

    assert row_results[0]["trace_id"] != row_results[1]["trace_id"]
    assert row_results[0]["root_span_id"] != row_results[1]["root_span_id"]


def test_run_prompt_span_uses_generic_name_outside_experiments_and_records_errors(
    monkeypatch,
):
    exporter, provider = _install_memory_tracer(monkeypatch)
    try:
        with pytest.raises(RuntimeError, match="upstream boom"):
            with run_prompt_span(
                model="acme/test-chat-model",
                organization_id="org-2",
                run_prompt_config={},
                streaming=True,
            ):
                raise RuntimeError("upstream boom")
    finally:
        provider.shutdown()

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == RUN_PROMPT_SPAN
    assert spans[0].attributes["fi.run_prompt.streaming"] is True
    assert spans[0].status.status_code == StatusCode.ERROR
    assert any(ev.name == "exception" for ev in spans[0].events)


def test_run_prompt_span_attaches_actual_ids_to_exception_before_closing(monkeypatch):
    exporter, provider = _install_memory_tracer(monkeypatch)
    outer_tracer = provider.get_tracer("worker.test")
    captured_exc = None
    parent_span_id = None
    try:
        with outer_tracer.start_as_current_span("worker.activity") as parent_span:
            parent_span_id = f"{parent_span.get_span_context().span_id:016x}"
            try:
                with run_prompt_span(
                    model="acme/test-chat-model",
                    run_prompt_config={
                        "trace_id": str(uuid.uuid4()),
                        "run_id": str(uuid.uuid4()),
                        "experiment_id": str(uuid.uuid4()),
                    },
                ):
                    raise RuntimeError("provider 503")
            except RuntimeError as exc:
                captured_exc = exc
    finally:
        provider.shutdown()

    assert captured_exc is not None
    child_spans = [
        s for s in exporter.get_finished_spans() if s.name == NATIVE_PROMPT_TRIAL_SPAN
    ]
    assert len(child_spans) == 1
    child = child_spans[0]
    expected_tid = str(uuid.UUID(int=child.context.trace_id))
    expected_sid = f"{child.context.span_id:016x}"

    exc_tid, exc_sid = extract_span_context_from_exception(captured_exc)
    assert exc_tid == expected_tid
    assert exc_sid == expected_sid
    assert exc_sid != parent_span_id


def test_run_prompt_span_preserves_fallback_trace_id_when_otel_disabled(monkeypatch):
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.otel_spans._get_otel_tracer",
        lambda: otel_trace.NoOpTracer(),
    )
    fallback_tid = str(uuid.uuid4())
    with run_prompt_span(
        model="acme/test-chat-model",
        run_prompt_config={"trace_id": fallback_tid, "experiment_id": "exp-9"},
    ) as span_ctx:
        value_info = {"metadata": {}}
        record_run_prompt_result_on_span(span_ctx, value_info)

    assert span_ctx.trace_id == fallback_tid
    assert span_ctx.root_span_id is None
    assert value_info["trace_id"] == fallback_tid
    assert value_info["metadata"]["trace_id"] == fallback_tid


def test_run_prompt_span_works_across_async_await(monkeypatch):
    exporter, provider = _install_memory_tracer(monkeypatch)

    async def _execute():
        with run_prompt_span(
            model="acme/test-chat-model",
            run_prompt_config={"run_id": "run-async-1", "row_id": "row-1"},
        ) as span_ctx:
            await asyncio.sleep(0)
            value_info = {"metadata": {"total_tokens": 5}}
            record_run_prompt_result_on_span(span_ctx, value_info)
            return value_info

    try:
        out = asyncio.run(_execute())
    finally:
        provider.shutdown()

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["fi.experiment.run_id"] == "run-async-1"
    assert out["trace_id"] == str(uuid.UUID(int=spans[0].context.trace_id))
    assert out["root_span_id"] == f"{spans[0].context.span_id:016x}"


def test_canonical_trace_and_span_id_helpers():
    raw_hex = "a" * 32
    assert canonical_trace_id(raw_hex) == str(uuid.UUID(raw_hex))
    assert canonical_trace_id("  ") is None
    assert canonical_span_id(0x1234) == "0000000000001234"
    assert canonical_span_id(0) is None
    assert canonical_span_id("deadbeef00000001") == "deadbeef00000001"


@pytest.mark.django_db
def test_experiment_runner_and_process_row_impl_stamp_run_id_and_join_traces(
    native_world,
    monkeypatch,
):
    w = native_world
    run = bind(w)
    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    exporter, provider = _install_memory_tracer(monkeypatch)

    def _fake_llm(self, *args, **kwargs):
        return (
            "ok-response",
            {
                "data": {"response": "ok-response"},
                "metadata": {
                    "prompt_tokens": 4,
                    "completion_tokens": 6,
                    "total_tokens": 10,
                },
            },
        )

    monkeypatch.setattr(RunPrompt, "_litellm_response_new", _fake_llm)
    monkeypatch.setattr(RunPrompt, "_litellm_response_old", _fake_llm)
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
            messages=[{"role": "user", "content": "hello row 0"}],
            model="acme/test-chat-model",
            model_config={},
        )

        _process_row_impl(
            row_id=links[1].snapshot_row.id,
            column_id=w["output_column"].id,
            dataset_id=w["snapshot"].id,
            experiment_id=w["experiment"].id,
            messages=[{"role": "user", "content": "hello row 1"}],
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
        attrs = dict(span.attributes or {})
        assert attrs["fi.experiment.run_id"] == str(run.id)
        assert attrs["fi.experiment.example_id"] == str(link.version_item.example_id)
        assert attrs["fi.experiment.id"] == str(w["experiment"].id)

        expected_tid = str(uuid.UUID(int=span.context.trace_id))
        expected_sid = f"{span.context.span_id:016x}"

        cell = Cell.objects.get(
            dataset=w["snapshot"],
            column=w["output_column"],
            row=link.snapshot_row,
        )
        assert cell.status == CellStatus.PASS.value
        cell_info = json.loads(cell.value_infos)
        assert cell_info["trace_id"] == expected_tid
        assert cell_info["root_span_id"] == expected_sid

        item = ExperimentRunItem.no_workspace_objects.get(
            run=run,
            example_id=link.version_item.example_id,
            trial_number=1,
        )
        assert item.trace_id == expected_tid
        assert item.root_span_id == expected_sid

    page = list_run_traces(
        run,
        project_ids=["proj-1"],
        read_traces=lambda wanted: {
            tid: stored_roots[tid] for tid, _ in wanted if tid in stored_roots
        },
    )
    assert page.items_with_trace == 2
    assert page.not_joined == []
    assert len(page.traces) == 2
    assert {t["trace_run_id"] for t in page.traces} == {str(run.id)}
    assert {t["trace_id"] for t in page.traces} == set(stored_roots.keys())


@pytest.mark.django_db
def test_failed_rows_preserve_opened_span_identity_over_outer_worker_parent(
    native_world,
    monkeypatch,
):
    w = native_world
    run = bind(w)
    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    exporter, provider = _install_memory_tracer(monkeypatch)
    worker_tracer = provider.get_tracer("temporal.worker.test")

    def _boom(self, *args, **kwargs):
        raise RuntimeError("provider 503 rate limit")

    monkeypatch.setattr(RunPrompt, "_litellm_response_new", _boom)
    monkeypatch.setattr(RunPrompt, "_litellm_response_old", _boom)
    monkeypatch.setattr(
        "model_hub.views.experiment_runner.close_old_connections", lambda: None
    )

    parent_span_ids = []
    try:
        with worker_tracer.start_as_current_span("worker.process_row") as parent_0:
            parent_span_ids.append(f"{parent_0.get_span_context().span_id:016x}")
            runner = ExperimentRunner(experiment_id=w["experiment"].id)
            runner.load_experiment()
            runner.dataset = w["snapshot"]
            runner.process_row(
                row=links[0].snapshot_row,
                column=w["output_column"],
                messages=[{"role": "user", "content": "fail row 0"}],
                model="acme/test-chat-model",
                model_config={},
            )

        with worker_tracer.start_as_current_span("worker.process_row_impl") as parent_1:
            parent_span_ids.append(f"{parent_1.get_span_context().span_id:016x}")
            with pytest.raises(RuntimeError, match="provider 503 rate limit"):
                _process_row_impl(
                    row_id=links[1].snapshot_row.id,
                    column_id=w["output_column"].id,
                    dataset_id=w["snapshot"].id,
                    experiment_id=w["experiment"].id,
                    messages=[{"role": "user", "content": "fail row 1"}],
                    model="acme/test-chat-model",
                    model_config={},
                    skip_celery_evals=True,
                )
    finally:
        provider.shutdown()

    prompt_spans = [
        s for s in exporter.get_finished_spans() if s.name == NATIVE_PROMPT_TRIAL_SPAN
    ]
    assert len(prompt_spans) == 2

    stored_roots = dict(_span_to_trace_root(s) for s in prompt_spans)
    for link, span, parent_sid in zip(
        links, prompt_spans, parent_span_ids, strict=True
    ):
        assert span.attributes["fi.experiment.run_id"] == str(run.id)
        assert any(ev.name == "exception" for ev in span.events)
        expected_tid = str(uuid.UUID(int=span.context.trace_id))
        expected_sid = f"{span.context.span_id:016x}"
        assert expected_sid != parent_sid

        cell = Cell.objects.get(
            dataset=w["snapshot"],
            column=w["output_column"],
            row=link.snapshot_row,
        )
        assert cell.status == CellStatus.ERROR.value
        cell_info = json.loads(cell.value_infos)
        assert cell_info["trace_id"] == expected_tid
        assert cell_info["root_span_id"] == expected_sid
        assert cell_info["root_span_id"] != parent_sid

        item = ExperimentRunItem.no_workspace_objects.get(
            run=run,
            example_id=link.version_item.example_id,
            trial_number=1,
        )
        assert item.status == ExperimentRunItem.Status.FAILED
        assert item.trace_id == expected_tid
        assert item.root_span_id == expected_sid

    page = list_run_traces(
        run,
        project_ids=["proj-1"],
        read_traces=lambda wanted: {
            tid: stored_roots[tid] for tid, _ in wanted if tid in stored_roots
        },
    )
    assert page.items_with_trace == 2
    assert page.not_joined == []
    assert len(page.traces) == 2
    assert all(t["item_status"] == "failed" for t in page.traces)


@pytest.mark.django_db
def test_dual_bindings_same_column_isolate_older_execution_from_newer_run(
    native_world,
    monkeypatch,
):
    """Two NativeRunBindings on the same output column must never cross-contaminate.

    Older execution #1 (run_1) setup + row execution + _sync_native_run_item_trace
    must write strictly to run_1 and never overwrite or touch newer run_2, while
    unqualified/mismatched lookups fail safe instead of guessing the newest binding.
    """
    from model_hub.views.experiment_runner import _build_experiment_run_prompt_config
    from tfc.temporal.experiments.activities import _setup_prompt_v2_sync
    from tfc.temporal.experiments.workflows import _resolve_native_run_for_config

    w = native_world
    # Align output column name with EPC name so _setup_prompt_v2_sync reuses output_column.
    w["output_column"].name = w["config"].name
    w["output_column"].save(update_fields=["name"])

    exec_1 = uuid.uuid4()
    exec_2 = uuid.uuid4()
    run_1 = bind(w, execution_id=exec_1)
    run_2 = bind(w, execution_id=exec_2)
    assert run_1.id != run_2.id

    links = list(
        NativeExampleBinding.objects.select_related("snapshot_row", "version_item")
        .filter(snapshot__experiment=w["experiment"])
        .order_by("row_order")
    )
    assert len(links) == 2

    # Seed an existing item on newer run_2 to verify execution #1 never overwrites it.
    sentinel_trace_id = "22222222-2222-2222-2222-222222222222"
    sentinel_span_id = "2222222222222222"
    run2_seeded_item = ExperimentRunItem.no_workspace_objects.create(
        run=run_2,
        example_id=links[0].version_item.example_id,
        trial_number=1,
        status=ExperimentRunItem.Status.COMPLETED,
        output={"response": "run2-original"},
        trace_id=sentinel_trace_id,
        root_span_id=sentinel_span_id,
    )

    # Workflow helper extracts exact admitted run/execution for this EPC.
    native_runs = {
        str(w["config"].id): {
            "run_id": str(run_1.id),
            "execution_id": str(exec_1),
            "config_id": str(w["config"].id),
        }
    }
    assert _resolve_native_run_for_config(native_runs, str(w["config"].id)) == (
        str(run_1.id),
        str(exec_1),
    )

    monkeypatch.setattr(
        "tfc.temporal.experiments.activities.close_old_connections", lambda: None
    )
    monkeypatch.setattr(
        "model_hub.views.experiment_runner.close_old_connections", lambda: None
    )

    # 1. Explicit admitted identity for OLDER execution #1 resolves strictly to run_1.
    setup_exec_1 = _setup_prompt_v2_sync(
        experiment_id=str(w["experiment"].id),
        dataset_id=str(w["snapshot"].id),
        experiment_prompt_config_id=str(w["config"].id),
        native_run_id=str(run_1.id),
        native_execution_id=str(exec_1),
    )
    assert setup_exec_1["column_id"] == str(w["output_column"].id)
    assert setup_exec_1["run_prompt_config"]["run_id"] == str(run_1.id)
    assert setup_exec_1["run_prompt_config"]["execution_id"] == str(exec_1)

    # 2. Ambiguous call without admitted identity refuses to guess newer run_2.
    setup_ambiguous = _setup_prompt_v2_sync(
        experiment_id=str(w["experiment"].id),
        dataset_id=str(w["snapshot"].id),
        experiment_prompt_config_id=str(w["config"].id),
    )
    assert "run_id" not in setup_ambiguous["run_prompt_config"]
    assert "execution_id" not in setup_ambiguous["run_prompt_config"]

    # 3. Mismatched (run_1, exec_2) refuses to bind.
    setup_mismatched = _setup_prompt_v2_sync(
        experiment_id=str(w["experiment"].id),
        dataset_id=str(w["snapshot"].id),
        experiment_prompt_config_id=str(w["config"].id),
        native_run_id=str(run_1.id),
        native_execution_id=str(exec_2),
    )
    assert "run_id" not in setup_mismatched["run_prompt_config"]

    # 4. _build_experiment_run_prompt_config also refuses to guess when ambiguous.
    ambiguous_cfg = _build_experiment_run_prompt_config(
        run_prompt_config=None,
        row_trace_id=str(uuid.uuid4()),
        experiment_id=w["experiment"].id,
        row_id=links[0].snapshot_row.id,
        column_id=w["output_column"].id,
    )
    assert "run_id" not in ambiguous_cfg

    # 5. Execute both rows for execution #1 using setup_exec_1["run_prompt_config"].
    exporter, provider = _install_memory_tracer(monkeypatch)

    def _fake_llm(self, *args, **kwargs):
        return {
            "data": {"response": "exec1-answer"},
            "metadata": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
            "status": "Success",
        }

    monkeypatch.setattr(RunPrompt, "_litellm_response_new", _fake_llm)
    monkeypatch.setattr(RunPrompt, "_litellm_response_old", _fake_llm)

    try:
        runner = ExperimentRunner(experiment_id=w["experiment"].id)
        runner.load_experiment()
        runner.dataset = w["snapshot"]
        runner.process_row(
            row=links[0].snapshot_row,
            column=w["output_column"],
            messages=[{"role": "user", "content": "exec1 row 0"}],
            model="acme/test-chat-model",
            model_config={},
            run_prompt_config=dict(setup_exec_1["run_prompt_config"]),
        )
        _process_row_impl(
            row_id=links[1].snapshot_row.id,
            column_id=w["output_column"].id,
            dataset_id=w["snapshot"].id,
            experiment_id=w["experiment"].id,
            messages=[{"role": "user", "content": "exec1 row 1"}],
            model="acme/test-chat-model",
            model_config={},
            run_prompt_config=dict(setup_exec_1["run_prompt_config"]),
            skip_celery_evals=True,
        )
    finally:
        provider.shutdown()

    prompt_spans = [
        s for s in exporter.get_finished_spans() if s.name == NATIVE_PROMPT_TRIAL_SPAN
    ]
    assert len(prompt_spans) == 2
    assert {s.attributes["fi.experiment.run_id"] for s in prompt_spans} == {
        str(run_1.id)
    }

    stored_roots = dict(_span_to_trace_root(s) for s in prompt_spans)
    run1_items = list(
        ExperimentRunItem.no_workspace_objects.filter(run=run_1, deleted=False)
    )
    assert len(run1_items) == 2
    assert {item.trace_id for item in run1_items} == set(stored_roots.keys())

    page_1 = list_run_traces(
        run_1,
        project_ids=["proj-1"],
        read_traces=lambda wanted: {
            tid: stored_roots[tid] for tid, _ in wanted if tid in stored_roots
        },
    )
    assert page_1.items_with_trace == 2
    assert page_1.not_joined == []
    assert len(page_1.traces) == 2

    # Newer run_2 must remain 100% untouched!
    run2_items = list(
        ExperimentRunItem.no_workspace_objects.filter(run=run_2, deleted=False)
    )
    assert len(run2_items) == 1
    run2_seeded_item.refresh_from_db()
    assert run2_seeded_item.trace_id == sentinel_trace_id
    assert run2_seeded_item.root_span_id == sentinel_span_id
    assert run2_seeded_item.output == {"response": "run2-original"}


@pytest.mark.django_db
def test_experiment_run_traces_url_route_resolves_and_serves_run_traces(
    native_world,
    organization,
    workspace,
    user,
):
    from django.urls import resolve, reverse
    from rest_framework.test import APIRequestFactory, force_authenticate

    run = bind(native_world)
    url = reverse("experiment-run-traces", kwargs={"run_id": run.id})
    assert url == f"/model-hub/experiment-runs/{run.id}/traces/"
    match = resolve(url)

    request = APIRequestFactory().get(url, {"limit": 10, "offset": 0})
    force_authenticate(request, user=user)
    request.organization = organization
    request.workspace = workspace
    response = match.func(request, *match.args, **match.kwargs)
    assert response.status_code == 200, response.data
    body = response.data.get("result", response.data)
    assert str(body["run_id"]) == str(run.id)
    assert body["traces"] == []
    assert body["not_joined"] == []
    assert body["items_with_trace"] == 0


@pytest.mark.django_db
def test_bound_native_prompt_run_on_manual_dataset_serves_detail_runs_and_traces(
    auth_client,
    user,
):
    from model_hub.models.choices import SourceChoices, StatusType
    from model_hub.models.develop_dataset import Column, Dataset
    from model_hub.models.experiments import (
        ExperimentDatasetTable,
        ExperimentPromptConfig,
        ExperimentRun,
        ExperimentsTable,
    )
    from model_hub.models.run_prompt import PromptTemplate, PromptVersion
    from model_hub.services.dataset_snapshot import create_dataset_snapshot
    from model_hub.services.native_run_binding import bind_native_run
    from tfc.middleware.workspace_context import workspace_context

    created = auth_client.post(
        "/model-hub/develops/create-dataset-manually/",
        {
            "dataset_name": f"manual-traces-catalog-{uuid.uuid4().hex[:8]}",
            "number_of_rows": 1,
            "number_of_columns": 1,
        },
        format="json",
    )
    assert created.status_code == 200, created.content
    dataset_id = created.json()["result"]["dataset_id"]

    dataset = Dataset.no_workspace_objects.select_related(
        "organization", "workspace"
    ).get(id=dataset_id)
    with workspace_context(
        dataset.workspace, organization=dataset.organization, user=user
    ):
        prompt_template = PromptTemplate.no_workspace_objects.create(
            name=f"manual-traces-tpl-{uuid.uuid4().hex[:8]}",
            organization=dataset.organization,
            workspace=dataset.workspace,
        )
        prompt_version = PromptVersion.no_workspace_objects.create(
            original_template=prompt_template,
            template_version="v1",
            prompt_config_snapshot={
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
                ],
                "configuration": {},
            },
            variable_names={},
        )
        experiment = ExperimentsTable.no_workspace_objects.create(
            name=f"manual-traces-exp-{uuid.uuid4().hex[:8]}",
            dataset=dataset,
            user_id=dataset.user_id,
            status=StatusType.COMPLETED.value,
        )
        snapshot, _columns, _row_map = create_dataset_snapshot(
            dataset, experiment, native_identity=True
        )
        variant = ExperimentDatasetTable.no_workspace_objects.create(
            name="Traceable Run",
            experiment=experiment,
        )
        ExperimentPromptConfig.no_workspace_objects.create(
            experiment_dataset=variant,
            prompt_version=prompt_version,
            prompt_template=prompt_template,
            name="Traceable Run",
            model="gpt-4o-mini",
            model_params={"temperature": 0.2},
        )
        output_column = Column.no_workspace_objects.create(
            dataset=snapshot,
            name="output-traceable",
            data_type="text",
            source=SourceChoices.EXPERIMENT.value,
            source_id=str(variant.id),
        )
        variant.columns.add(output_column)
        run = bind_native_run(
            dataset=dataset,
            experiment=experiment,
            variant=variant,
            output_column=output_column,
            created_by=user,
            execution_id=uuid.uuid4(),
            effective_settings={"trials": 1, "concurrency": 1},
        )
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(
            status=ExperimentRun.Status.COMPLETED
        )

    detail_resp = auth_client.get(f"/model-hub/experiments/v2/{experiment.id}/")
    assert detail_resp.status_code == 200, detail_resp.content
    assert detail_resp.json()["result"]["dataset_id"] == str(dataset.id)

    runs_resp = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/runs/",
        {
            "limit": 500,
            "include": "config,lineage",
            "experiment_id": str(experiment.id),
            "offset": 0,
        },
    )
    assert runs_resp.status_code == 200, runs_resp.content
    runs_result = runs_resp.json()["result"]
    assert runs_result["count"] == 1
    assert runs_result["results"][0]["run_id"] == str(run.id)

    traces_resp = auth_client.get(
        f"/model-hub/experiment-runs/{run.id}/traces/",
        {"limit": 100, "offset": 0},
    )
    assert traces_resp.status_code == 200, traces_resp.content
    traces_result = traces_resp.json()["result"]
    assert traces_result["run_id"] == str(run.id)
    assert traces_result["traces"] == []
    assert traces_result["items_with_trace"] == 0
