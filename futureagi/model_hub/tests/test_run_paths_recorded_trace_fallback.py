"""PG16 regression tests for RunPathsView recorded_trace fallback and OTel toggle."""

from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest
from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.serializers.run_paths import RunPathsResponseSerializer
from model_hub.services.run_paths import (
    DEFAULT_RECORDED_SPAN_NAME,
    RECORDED_TRACE_METADATA_KEY,
)
from tfc.constants.levels import Level
from tracer.models.project import Project
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailNotFound,
    TraceDetailReadUnavailable,
)

_RECORDED_TRACE_NAMESPACE = uuid.UUID("7f3b5e1d-9c4a-4b82-9e6a-2b1c4d8e0f31")


def _digest(value) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _deterministic_ids(
    run_id: uuid.UUID, example_id: uuid.UUID, trial: int = 1
) -> tuple[str, str]:
    seed = f"{run_id}:{example_id}:{trial}"
    trace_id = str(uuid.uuid5(_RECORDED_TRACE_NAMESPACE, seed))
    root_span_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return trace_id, root_span_id


def _binding() -> dict:
    return {
        "metric_id": str(uuid.uuid4()),
        "evaluator_version_id": str(uuid.uuid4()),
        "template_id": str(uuid.uuid4()),
        "version_number": 1,
        "binding_config": {"threshold": 0.5},
        "binding_model": "test",
        "prompt_messages": [],
        "config_snapshot": {"temperature": 0},
        "criteria": "quality",
        "model": "test",
        "output_type_normalized": "float",
        "higher_is_better": True,
        "pass_threshold": 0.5,
        "choice_scores": {},
    }


def _recorded_trace_payload(
    *,
    run_id: uuid.UUID,
    example_id: uuid.UUID,
    trace_id: str,
    root_span_id: str,
    trial_number: int = 1,
    root_span_name: str = DEFAULT_RECORDED_SPAN_NAME,
    latency_ms: float = 120.0,
    model: str = "acme/test-chat-model",
    status_value: str = "completed",
    attributes: dict | None = None,
    spans: list[dict] | None = None,
) -> dict:
    merged_attrs = {
        "fi.experiment.run_id": str(run_id),
        "fi.experiment.example_id": str(example_id),
        "fi.experiment.trial": trial_number,
        "gen_ai.request.model": model,
    }
    if attributes:
        merged_attrs.update(attributes)
    payload: dict = {
        "trace_id": trace_id,
        "root_span_id": root_span_id,
        "run_id": str(run_id),
        "example_id": str(example_id),
        "trial_number": trial_number,
        "root_span_name": root_span_name,
        "start_time": "2026-12-19T00:00:00+00:00",
        "end_time": "2026-12-19T00:00:01+00:00",
        "latency_ms": latency_ms,
        "model": model,
        "input": {"prompt": "hello"},
        "output": {"text": "world"},
        "error": None,
        "status": status_value,
        "span_count": len(spans) if spans else 1,
        "project_id": None,
        "attributes": merged_attrs,
    }
    if spans is not None:
        payload["spans"] = spans
    return payload


def _create_dataset_and_examples(organization, workspace, user, *, name: str):
    dataset = Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version, input={"case": n}
        )
        for n in (1, 2)
    ]
    return dataset, version, examples


def _create_run(version, examples, binding, *, ordinal: int = 1) -> ExperimentRun:
    identities = sorted(
        [{"example_id": str(ex.example_id), "trial_number": 1} for ex in examples],
        key=lambda entry: (entry["example_id"], entry["trial_number"]),
    )
    plan = {"identities": identities, "plan_hash": _digest(identities)}
    return ExperimentRun.no_workspace_objects.create(
        dataset_version=version,
        task_kind="prompt",
        status=ExperimentRun.Status.COMPLETED,
        ordinal=ordinal,
        metadata={"_futureagi_run_write": {"plan": plan}},
        evaluator_versions=[binding],
    )


def _create_recorded_items(
    run: ExperimentRun,
    examples: list[DatasetVersionItem],
    binding: dict,
    *,
    root_span_name: str = DEFAULT_RECORDED_SPAN_NAME,
) -> list[ExperimentRunItem]:
    items = []
    specs = [
        (examples[0], 0.9, 100.0, 50, 0.001, False),
        (examples[1], 0.2, 200.0, 80, 0.002, True),
    ]
    for example, score_val, latency_ms, tokens, cost, link_span in specs:
        trace_id, root_span_id = _deterministic_ids(run.id, example.example_id, 1)
        score_ref = {
            "metric_id": binding["metric_id"],
            "evaluator_version_id": binding["evaluator_version_id"],
            "status": "assessed",
            "value": score_val,
        }
        if link_span:
            score_ref["trace_id"] = trace_id
            score_ref["span_id"] = root_span_id
        recorded = _recorded_trace_payload(
            run_id=run.id,
            example_id=example.example_id,
            trace_id=trace_id,
            root_span_id=root_span_id,
            root_span_name=root_span_name,
            latency_ms=latency_ms,
        )
        item = ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status=ExperimentRunItem.Status.COMPLETED,
            trace_id=trace_id,
            root_span_id=root_span_id,
            latency_ms=latency_ms,
            token_usage={"total_tokens": tokens},
            cost=cost,
            score_refs=[score_ref],
            metadata={RECORDED_TRACE_METADATA_KEY: recorded},
        )
        items.append(item)
    return items


def _paths_url(run_id) -> str:
    return reverse("r4-run-paths", kwargs={"run_id": run_id})


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_run_paths_otel_disabled_returns_200_from_recorded_trace(
    auth_client, organization, workspace, user, monkeypatch
):
    """With OTEL_ENABLED=False and zero tracer projects, RunPathsView resolves
    paths and graph metrics from PostgreSQL metadata[recorded_trace] instead
    of returning 503."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-otel-off"
    )
    binding = _binding()
    run = _create_run(version, examples, binding, ordinal=1)
    _create_recorded_items(run, examples, binding)

    # Ensure ClickHouse span store is never called when OTEL_ENABLED=False.
    def _fail_read_trace_detail(*_args, **_kwargs):
        raise AssertionError(
            "ClickHouse read_trace_detail must not run when OTEL is off"
        )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _fail_read_trace_detail,
    )

    response = auth_client.get(_paths_url(run.id))
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["status"] is True

    serializer = RunPathsResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors

    result = body["result"]
    assert result["run_id"] == str(run.id)
    assert result["label"] == "#1"
    assert result["scored"] == 2
    assert result["attempts"] == 2
    assert result["failed"] == 1
    assert result["node_source"] == "span_names"

    assert len(result["paths"]) == 1
    path = result["paths"][0]
    assert path["key"] == "p1"
    assert path["id"] == DEFAULT_RECORDED_SPAN_NAME
    assert path["attempts"] == 2
    assert path["failed"] == 1
    assert path["share"] == pytest.approx(1.0)
    assert path["fail_share"] == pytest.approx(0.5)
    assert path["example_count"] == 2
    assert path["example_rows"][0] == str(examples[1].example_id)
    assert set(path["example_rows"]) == {
        str(examples[0].example_id),
        str(examples[1].example_id),
    }
    assert path["steps"] == [
        {
            "name": DEFAULT_RECORDED_SPAN_NAME,
            "repeat": 1,
            # No evaluator row carries this pin's id: a plain word, never the id.
            "failing_checks": {"A check": 1},
        }
    ]

    nodes = {node["id"]: node for node in result["graph"]["nodes"]}
    assert set(nodes) == {"__start__", DEFAULT_RECORDED_SPAN_NAME, "__end__"}
    step_node = nodes[DEFAULT_RECORDED_SPAN_NAME]
    assert step_node["type"] == "llm"
    assert step_node["span_count"] == 2
    assert step_node["trace_count"] == 2
    assert step_node["error_count"] == 1
    assert step_node["avg_latency_ms"] == 150
    assert step_node["total_tokens"] == 130
    assert step_node["total_cost"] == pytest.approx(0.003)
    assert step_node["failing_checks"] == {"A check": 1}

    edge_pairs = {
        (edge["source"], edge["target"]): edge for edge in result["graph"]["edges"]
    }
    assert set(edge_pairs) == {
        ("__start__", DEFAULT_RECORDED_SPAN_NAME),
        (DEFAULT_RECORDED_SPAN_NAME, "__end__"),
    }
    for edge in edge_pairs.values():
        assert edge["transition_count"] == 2
        assert edge["trace_count"] == 2
        assert edge["error_count"] == 1
        assert edge["is_self_loop"] is False
    assert result["graph"]["path_edges"] == result["graph"]["edges"]


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_run_paths_otel_disabled_supports_compare_and_multi_span_graph_nodes(
    auth_client, organization, workspace, user
):
    """Compare query param and multi-span recorded traces with graph.node.id
    resolve cleanly when OTEL_ENABLED=False."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-compare-otel-off"
    )
    binding = _binding()
    primary = _create_run(version, examples, binding, ordinal=1)
    other = _create_run(version, examples, binding, ordinal=2)
    _create_recorded_items(primary, examples, binding)

    for example in examples:
        trace_id, root_span_id = _deterministic_ids(other.id, example.example_id, 1)
        child_a = f"{root_span_id}-a"
        child_b = f"{root_span_id}-b"
        spans: list[dict] = [
            {
                "id": root_span_id,
                "parent_span_id": None,
                "name": "experiment.trial",
                "observation_type": "chain",
                "start_time": "2026-12-19T00:00:00+00:00",
                "latency_ms": 90.0,
                "span_attributes": {
                    "fi.experiment.run_id": str(other.id),
                    "fi.experiment.example_id": str(example.example_id),
                    "fi.experiment.trial": 1,
                },
            },
            {
                "id": child_a,
                "parent_span_id": root_span_id,
                "name": "retrieve",
                "observation_type": "retrieval",
                "start_time": "2026-12-19T00:00:01+00:00",
                "latency_ms": 30.0,
                "span_attributes": {"graph.node.id": "retriever_node"},
            },
            {
                "id": child_b,
                "parent_span_id": root_span_id,
                "name": "answer",
                "observation_type": "generation",
                "start_time": "2026-12-19T00:00:02+00:00",
                "latency_ms": 60.0,
                "total_tokens": 40,
                "cost": 0.001,
                "span_attributes": {"graph.node.id": "answer_node"},
            },
        ]
        recorded = _recorded_trace_payload(
            run_id=other.id,
            example_id=example.example_id,
            trace_id=trace_id,
            root_span_id=root_span_id,
            root_span_name="experiment.trial",
            spans=spans,
        )
        ExperimentRunItem.no_workspace_objects.create(
            run=other,
            example_id=example.example_id,
            trial_number=1,
            status=ExperimentRunItem.Status.COMPLETED,
            trace_id=trace_id,
            root_span_id=root_span_id,
            score_refs=[
                {
                    "metric_id": binding["metric_id"],
                    "evaluator_version_id": binding["evaluator_version_id"],
                    "status": "assessed",
                    "value": 0.95,
                }
            ],
            metadata={RECORDED_TRACE_METADATA_KEY: recorded},
        )

    response = auth_client.get(_paths_url(primary.id), {"compare": str(other.id)})
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    serializer = RunPathsResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors

    compare = body["result"]["compare"]
    assert compare["run_id"] == str(other.id)
    assert compare["node_source"] == "graph_nodes"
    assert compare["attempts"] == 2
    assert compare["failed"] == 0
    assert compare["paths"][0]["id"] == "retriever_node → answer_node"


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_run_paths_read_the_time_a_native_prompt_trial_records(
    auth_client, organization, workspace, user
):
    """experiment_runner stores its two spans with ``duration_ms``: the whole
    try, evaluators included, and the model's own call, which is the step."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-native-time"
    )
    binding = _binding()
    run = _create_run(version, examples, binding)
    items = _create_recorded_items(run, examples, binding)
    for item, model_ms in zip(items, (56.25, 77.75), strict=True):
        span = {
            "start_time": "2026-12-24T16:52:21+00:00",
            "duration_ms": 4463.75,
            "status_code": "OK",
            "span_attributes": {
                "fi.experiment.run_id": str(run.id),
                "fi.experiment.example_id": str(item.example_id),
                "fi.experiment.trial": 1,
            },
        }
        item.metadata = {
            RECORDED_TRACE_METADATA_KEY: {
                "run_id": str(run.id),
                "example_id": str(item.example_id),
                "trial_number": 1,
                "trace_id": item.trace_id,
                "root_span_id": item.root_span_id,
                "root_span_name": DEFAULT_RECORDED_SPAN_NAME,
                "start_time": span["start_time"],
                "span_count": 2,
                "spans": [
                    {
                        **span,
                        "id": item.root_span_id,
                        "parent_span_id": None,
                        "name": DEFAULT_RECORDED_SPAN_NAME,
                        "span_kind": "CHAIN",
                    },
                    {
                        **span,
                        "id": uuid.uuid4().hex[:16],
                        "parent_span_id": item.root_span_id,
                        "name": "gpt-4o",
                        "span_kind": "LLM",
                        "duration_ms": model_ms,
                        "total_tokens": 14,
                        "cost": 0.000087,
                    },
                ],
            }
        }
        item.save(update_fields=["metadata"])

    response = auth_client.get(_paths_url(run.id))
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert [p["id"] for p in result["paths"]] == ["gpt-4o"]
    step = next(n for n in result["graph"]["nodes"] if n["id"] == "gpt-4o")
    assert step["avg_latency_ms"] == 67
    assert step["total_tokens"] == 28


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=True)
def test_run_paths_otel_enabled_preserves_span_store_behavior(
    auth_client, organization, workspace, user, monkeypatch
):
    """With OTEL_ENABLED=True, RunPathsView reads spans from the authorized
    span store, leaves out attempts whose trace ClickHouse misses, and returns
    503 when a read answers outside the project scope."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-otel-on"
    )
    binding = _binding()
    run = _create_run(version, examples, binding, ordinal=1)
    project = Project.no_workspace_objects.create(
        name="run-paths-otel-project",
        organization=organization,
        workspace=workspace,
        model_type="Numeric",
        trace_type="observe",
    )

    span_by_trace = {}
    for idx, example in enumerate(examples, start=1):
        trace_id = str(uuid.uuid4())
        root_span_id = f"otelroot{idx:08d}"
        child_span_id = f"otelstep{idx:08d}"
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status=ExperimentRunItem.Status.COMPLETED,
            trace_id=trace_id,
            root_span_id=root_span_id,
            score_refs=[
                {
                    "metric_id": binding["metric_id"],
                    "evaluator_version_id": binding["evaluator_version_id"],
                    "status": "assessed",
                    "value": 0.85,
                }
            ],
            metadata={},
        )
        span_by_trace[trace_id] = [
            {
                "id": root_span_id,
                "parent_span_id": None,
                "name": "experiment.trial",
                "observation_type": "chain",
                "start_time": "2026-12-19T00:00:00+00:00",
                "latency_ms": 50.0,
                "span_attributes": {
                    "fi.experiment.run_id": str(run.id),
                    "fi.experiment.example_id": str(example.example_id),
                    "fi.experiment.trial": 1,
                },
            },
            {
                "id": child_span_id,
                "parent_span_id": root_span_id,
                "name": "otel.llm.call",
                "observation_type": "generation",
                "start_time": "2026-12-19T00:00:01+00:00",
                "latency_ms": 40.0,
                "total_tokens": 25,
                "cost": 0.0005,
                "span_attributes": {},
            },
        ]

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: object(),
    )

    def _fake_read_trace_detail(*, trace_id, project_ids, **_kwargs):
        assert str(project.id) in project_ids
        return SimpleNamespace(
            project_id=str(project.id), spans=span_by_trace[trace_id]
        )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _fake_read_trace_detail,
    )

    ok_resp = auth_client.get(_paths_url(run.id))
    assert ok_resp.status_code == status.HTTP_200_OK
    ok_body = ok_resp.json()
    assert RunPathsResponseSerializer(data=ok_body).is_valid()
    assert ok_body["result"]["attempts"] == 2
    assert ok_body["result"]["paths"][0]["id"] == "otel.llm.call"

    # A trace absent from ClickHouse (no recorded_trace fallback) cannot appear
    # on a retry: the attempt is left out (scored, not an attempt), never a 503.
    def _missing_trace_detail(**_kwargs):
        raise TraceDetailNotFound("missing")

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _missing_trace_detail,
    )
    missing_resp = auth_client.get(_paths_url(run.id))
    assert missing_resp.status_code == status.HTTP_200_OK
    missing_body = missing_resp.json()
    assert RunPathsResponseSerializer(data=missing_body).is_valid()
    assert missing_body["result"]["scored"] == 2
    assert missing_body["result"]["attempts"] == 0
    assert missing_body["result"]["paths"] == []

    # Unauthorized project id in ClickHouse response must still fail with 503.
    def _foreign_project_detail(*, trace_id, **_kwargs):
        return SimpleNamespace(
            project_id=str(uuid.uuid4()), spans=span_by_trace[trace_id]
        )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _foreign_project_detail,
    )
    foreign_resp = auth_client.get(_paths_url(run.id))
    assert foreign_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=True)
def test_run_paths_leaves_out_unjoined_attempts_but_keeps_the_rest(
    auth_client, organization, workspace, user, monkeypatch
):
    """One attempt whose trace is missing, or whose root names another run,
    is left out; the run's other attempts still give their paths. A transient
    span store failure with no recorded fallback is still a 503."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-not-joined"
    )
    binding = _binding()
    run = _create_run(version, examples, binding, ordinal=1)
    project = Project.no_workspace_objects.create(
        name="run-paths-not-joined-project",
        organization=organization,
        workspace=workspace,
        model_type="Numeric",
        trace_type="observe",
    )
    span_by_trace = {}
    trace_ids = []
    for idx, example in enumerate(examples, start=1):
        trace_id = str(uuid.uuid4())
        root_span_id = f"joinroot{idx:08d}"
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status=ExperimentRunItem.Status.COMPLETED,
            trace_id=trace_id,
            root_span_id=root_span_id,
            score_refs=[
                {
                    "metric_id": binding["metric_id"],
                    "evaluator_version_id": binding["evaluator_version_id"],
                    "status": "assessed",
                    "value": 0.85,
                }
            ],
            metadata={},
        )
        trace_ids.append(trace_id)
        span_by_trace[trace_id] = [
            {
                "id": root_span_id,
                "parent_span_id": None,
                "name": "experiment.trial",
                "observation_type": "chain",
                "start_time": "2026-12-19T00:00:00+00:00",
                "latency_ms": 50.0,
                "span_attributes": {
                    "fi.experiment.run_id": str(run.id),
                    "fi.experiment.example_id": str(example.example_id),
                    "fi.experiment.trial": 1,
                },
            },
            {
                "id": f"joinstep{idx:08d}",
                "parent_span_id": root_span_id,
                "name": "otel.llm.call",
                "observation_type": "generation",
                "start_time": "2026-12-19T00:00:01+00:00",
                "latency_ms": 40.0,
                "total_tokens": 25,
                "cost": 0.0005,
                "span_attributes": {},
            },
        ]

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: object(),
    )

    def _read(*, trace_id, project_ids, **_kwargs):
        assert str(project.id) in project_ids
        if trace_id not in span_by_trace:
            raise TraceDetailNotFound("missing")
        return SimpleNamespace(
            project_id=str(project.id), spans=span_by_trace[trace_id]
        )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _read,
    )

    # The second attempt's trace was deleted from the span store.
    missing_spans = span_by_trace.pop(trace_ids[1])
    resp = auth_client.get(_paths_url(run.id))
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert RunPathsResponseSerializer(data=body).is_valid()
    assert body["result"]["scored"] == 2
    assert body["result"]["attempts"] == 1
    assert body["result"]["paths"][0]["id"] == "otel.llm.call"
    assert body["result"]["paths"][0]["example_rows"] == [str(examples[0].example_id)]

    # The second attempt's trace root names another run: never shown as ours.
    missing_spans[0]["span_attributes"]["fi.experiment.run_id"] = str(uuid.uuid4())
    span_by_trace[trace_ids[1]] = missing_spans
    resp = auth_client.get(_paths_url(run.id))
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body["result"]["scored"] == 2
    assert body["result"]["attempts"] == 1
    assert body["result"]["paths"][0]["example_rows"] == [str(examples[0].example_id)]

    # A span store outage can pass, so it stays a retryable 503.
    def _ch_down(**_kwargs):
        raise TraceDetailReadUnavailable("clickhouse_down")

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _ch_down,
    )
    down_resp = auth_client.get(_paths_url(run.id))
    assert down_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert down_resp.json()["code"] == "service_unavailable"


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=True)
def test_run_paths_otel_enabled_falls_back_to_recorded_trace_when_span_store_unavailable(
    auth_client, organization, workspace, user, monkeypatch
):
    """A run recorded with metadata[recorded_trace] still returns 200 if
    OTEL_ENABLED=True when the span store is unavailable or empty."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-fallback-on-ch-down"
    )
    binding = _binding()
    run = _create_run(version, examples, binding, ordinal=1)
    _create_recorded_items(run, examples, binding)
    Project.no_workspace_objects.create(
        name="run-paths-fallback-project",
        organization=organization,
        workspace=workspace,
        model_type="Numeric",
        trace_type="observe",
    )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: object(),
    )

    def _ch_down(**_kwargs):
        raise TraceDetailReadUnavailable("clickhouse_down")

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
        _ch_down,
    )

    response = auth_client.get(_paths_url(run.id))
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert RunPathsResponseSerializer(data=body).is_valid()
    assert body["result"]["attempts"] == 2
    assert body["result"]["paths"][0]["id"] == DEFAULT_RECORDED_SPAN_NAME


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_run_paths_otel_disabled_fails_closed_on_mismatched_or_missing_recorded_trace(
    auth_client, organization, workspace, user
):
    """Tampered recorded_trace metadata (wrong run_id/trace_id) or items with
    trace_id lacking recorded_trace must fail closed with 503 rather than
    fabricating or silently dropping attempts."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-fail-closed"
    )
    binding = _binding()
    run = _create_run(version, examples, binding, ordinal=1)

    trace_id, root_span_id = _deterministic_ids(run.id, examples[0].example_id, 1)
    tampered = _recorded_trace_payload(
        run_id=uuid.uuid4(),
        example_id=examples[0].example_id,
        trace_id=trace_id,
        root_span_id=root_span_id,
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=examples[0].example_id,
        trial_number=1,
        status=ExperimentRunItem.Status.COMPLETED,
        trace_id=trace_id,
        root_span_id=root_span_id,
        score_refs=[
            {
                "metric_id": binding["metric_id"],
                "evaluator_version_id": binding["evaluator_version_id"],
                "status": "assessed",
                "value": 0.9,
            }
        ],
        metadata={RECORDED_TRACE_METADATA_KEY: tampered},
    )

    resp = auth_client.get(_paths_url(run.id))
    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    # Missing recorded_trace on a traced item with no span store also returns 503.
    ExperimentRunItem.no_workspace_objects.filter(
        run=run, example_id=examples[0].example_id
    ).update(metadata={})
    missing_meta_resp = auth_client.get(_paths_url(run.id))
    assert missing_meta_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    # Recorded metadata whose span attributes name another run is our own
    # data disagreeing with itself: still 503, never a silently dropped try.
    foreign_attrs = _recorded_trace_payload(
        run_id=run.id,
        example_id=examples[0].example_id,
        trace_id=trace_id,
        root_span_id=root_span_id,
        attributes={"fi.experiment.run_id": str(uuid.uuid4())},
    )
    ExperimentRunItem.no_workspace_objects.filter(
        run=run, example_id=examples[0].example_id
    ).update(metadata={RECORDED_TRACE_METADATA_KEY: foreign_attrs})
    foreign_attrs_resp = auth_client.get(_paths_url(run.id))
    assert foreign_attrs_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_run_paths_recorded_trace_enforces_cross_org_and_cross_workspace_404(
    api_client, organization, workspace, user
):
    """Strict org and workspace tenancy returns 404 even when OTEL_ENABLED=False
    and valid recorded_trace rows exist in PostgreSQL."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-tenant-owner"
    )
    binding = _binding()
    run = _create_run(version, examples, binding, ordinal=1)
    _create_recorded_items(run, examples, binding)

    # 1. Cross-workspace caller within the same organization -> 404.
    other_ws = Workspace.no_workspace_objects.create(
        name="run-paths-other-ws",
        organization=organization,
        created_by=user,
        is_default=False,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=other_ws,
        level=Level.WORKSPACE_ADMIN,
        role="workspace_admin",
    )
    ws_key = OrgApiKey.no_workspace_objects.create(
        name="run-paths-other-ws-key",
        organization=organization,
        user=user,
        type="user",
        workspace=other_ws,
        api_key="rp-other-ws-pub",
        secret_key="rp-other-ws-sec",
    )
    other_ws_resp = api_client.get(
        _paths_url(run.id),
        HTTP_X_API_KEY=ws_key.api_key,
        HTTP_X_SECRET_KEY=ws_key.secret_key,
        HTTP_X_WORKSPACE_ID=str(other_ws.id),
    )
    assert other_ws_resp.status_code == status.HTTP_404_NOT_FOUND

    # 2. Cross-organization caller -> 404.
    other_org = Organization.objects.create(name="run-paths-other-org")
    other_user = User.objects.create_user(
        email="other-org-paths@example.com",
        password="test-password-123",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=other_user,
        organization=other_org,
        level=Level.ADMIN,
        role="Admin",
    )
    other_org_ws = Workspace.no_workspace_objects.create(
        name="run-paths-other-org-ws",
        organization=other_org,
        created_by=other_user,
        is_default=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=other_user,
        workspace=other_org_ws,
        level=Level.WORKSPACE_ADMIN,
        role="workspace_admin",
    )
    org_key = OrgApiKey.no_workspace_objects.create(
        name="run-paths-other-org-key",
        organization=other_org,
        user=other_user,
        type="user",
        workspace=other_org_ws,
        api_key="rp-other-org-pub",
        secret_key="rp-other-org-sec",
    )
    other_org_resp = api_client.get(
        _paths_url(run.id),
        HTTP_X_API_KEY=org_key.api_key,
        HTTP_X_SECRET_KEY=org_key.secret_key,
        HTTP_X_WORKSPACE_ID=str(other_org_ws.id),
    )
    assert other_org_resp.status_code == status.HTTP_404_NOT_FOUND

    # 3. Same-workspace caller attempting to compare against a run in another workspace -> 404.
    _, other_ws_version, other_ws_examples = _create_dataset_and_examples(
        organization, other_ws, user, name="run-paths-other-ws-compare-target"
    )
    other_ws_run = _create_run(other_ws_version, other_ws_examples, binding, ordinal=1)
    _create_recorded_items(other_ws_run, other_ws_examples, binding)
    owner_key = OrgApiKey.no_workspace_objects.create(
        name="run-paths-owner-ws-key",
        organization=organization,
        user=user,
        type="user",
        workspace=workspace,
        api_key="rp-owner-ws-pub",
        secret_key="rp-owner-ws-sec",
    )
    compare_resp = api_client.get(
        _paths_url(run.id),
        {"compare": str(other_ws_run.id)},
        HTTP_X_API_KEY=owner_key.api_key,
        HTTP_X_SECRET_KEY=owner_key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert compare_resp.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_run_paths_otel_disabled_without_evaluators_returns_200(
    auth_client, organization, workspace, user
):
    """A prompt experiment run without evaluator bindings still returns 200
    with recorded_trace paths when OTEL_ENABLED=False."""
    _, version, examples = _create_dataset_and_examples(
        organization, workspace, user, name="run-paths-no-evals"
    )
    identities = sorted(
        [{"example_id": str(ex.example_id), "trial_number": 1} for ex in examples],
        key=lambda entry: (entry["example_id"], entry["trial_number"]),
    )
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=version,
        task_kind="prompt",
        status=ExperimentRun.Status.COMPLETED,
        ordinal=1,
        metadata={
            "_futureagi_run_write": {
                "plan": {"identities": identities, "plan_hash": _digest(identities)}
            }
        },
        evaluator_versions=[],
    )
    for example in examples:
        trace_id, root_span_id = _deterministic_ids(run.id, example.example_id, 1)
        recorded = _recorded_trace_payload(
            run_id=run.id,
            example_id=example.example_id,
            trace_id=trace_id,
            root_span_id=root_span_id,
            latency_ms=75.0,
        )
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status=ExperimentRunItem.Status.COMPLETED,
            trace_id=trace_id,
            root_span_id=root_span_id,
            latency_ms=75.0,
            score_refs=[],
            metadata={RECORDED_TRACE_METADATA_KEY: recorded},
        )

    response = auth_client.get(_paths_url(run.id))
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert RunPathsResponseSerializer(data=body).is_valid()
    assert body["result"]["scored"] == 2
    assert body["result"]["attempts"] == 2
    assert body["result"]["failed"] == 0
    assert body["result"]["paths"][0]["id"] == DEFAULT_RECORDED_SPAN_NAME
