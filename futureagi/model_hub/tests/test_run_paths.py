"""Persisted run paths through the real route; only the span store is replaced."""

import uuid
from types import SimpleNamespace

import pytest

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from tracer.models.project import Project
from tracer.services.clickhouse.v2 import trace_detail_reads

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def run(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Path examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    return ExperimentRun.no_workspace_objects.create(
        dataset_version=version,
        status="completed",
        ordinal=1,
    )


def _item(run, trace=None, **kwargs):
    return ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=uuid.uuid4(),
        trace_id=trace,
        root_span_id="root" if trace else None,
        **{"status": "completed", **kwargs},
    )


def _span(item, name, ident, parent="root", node=None, **kwargs):
    attrs = {
        "fi.experiment.run_id": str(item.run_id),
        "fi.experiment.example_id": str(item.example_id),
    }
    if node:
        attrs["graph.node.id"] = node
    return {
        "id": ident,
        "name": name,
        "parent_span_id": parent,
        "attrs_string": attrs,
        "attrs_number": {"fi.experiment.trial": item.trial_number},
        "attrs_bool": {},
        "span_attributes": "{}",
        "start_time": ident,
        "observation_type": "tool",
        "latency_ms": 10,
        "total_tokens": 2,
        "cost": 0.001,
        **kwargs,
    }


def _tree(item, names, nodes=None):
    return [
        _span(item, "experiment.trial", "root", parent=""),
        *[
            _span(item, name, f"s{i}", node=nodes[i] if nodes else None)
            for i, name in enumerate(names)
        ],
    ]


@pytest.fixture
def store(monkeypatch, organization, workspace):
    project = Project.no_workspace_objects.create(
        name="Path traces",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    fake = SimpleNamespace(spans={}, calls=[], project=str(project.id))

    def read(**kwargs):
        fake.calls.append(kwargs)
        if kwargs["trace_id"] not in fake.spans:
            raise trace_detail_reads.TraceDetailNotFound
        return SimpleNamespace(
            spans=tuple(fake.spans[kwargs["trace_id"]]),
            project_id=fake.project,
        )

    monkeypatch.setattr(trace_detail_reads, "read_trace_detail", read)
    # Constructing a query service is not part of this route's DB proof.
    from tracer.services.clickhouse.v2 import query_service

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", object)
    return fake


def _get(client, run, **query):
    ident = run.id if hasattr(run, "id") else run
    return client.get(f"/model-hub/r4/runs/{ident}/paths/", query)


def test_empty_run_has_the_exact_aggregate_contract(auth_client, run):
    response = _get(auth_client, run)
    assert response.status_code == 200
    assert response.json() == {
        "status": True,
        "result": {
            "run_id": str(run.id),
            "label": "#1",
            "scored": 0,
            "attempts": 0,
            "failed": 0,
            "node_source": "span_names",
            "paths": [],
            "graph": {"nodes": [], "edges": [], "path_edges": []},
        },
    }


def test_repeated_steps_metrics_examples_and_readback(auth_client, run, store):
    good = _item(run, "good")
    bad = _item(run, "bad", status="failed", error={"kind": "task"})
    for item in (good, bad):
        store.spans[item.trace_id] = _tree(item, ["lookup", "lookup", "reply"])
    before = list(ExperimentRunItem.no_workspace_objects.filter(run=run).values())
    response = _get(auth_client, run)
    assert response.status_code == 200
    data = response.json()["result"]
    assert (data["attempts"], data["failed"], data["scored"]) == (2, 1, 2)
    assert data["paths"] == [
        {
            "id": "lookup ×2 → reply",
            "key": "p1",
            "steps": [{"name": "lookup", "repeat": 2}, {"name": "reply", "repeat": 1}],
            "attempts": 2,
            "failed": 1,
            "share": 1.0,
            "fail_share": 0.5,
            "example_rows": [str(bad.example_id), str(good.example_id)],
            "example_labels": [None, None],
            "example_count": 2,
        }
    ]
    nodes = {node["id"]: node for node in data["graph"]["nodes"]}
    assert nodes["lookup"] == {
        "id": "lookup",
        "name": "lookup",
        "type": "tool",
        "span_count": 4,
        "avg_latency_ms": 10,
        "total_tokens": 8,
        "total_cost": 0.004,
        "error_count": 1,
        "trace_count": 2,
        "failing_checks": {},
    }
    assert nodes["__start__"]["trace_count"] == 2
    assert nodes["__end__"]["error_count"] == 1
    assert data["graph"]["path_edges"] == data["graph"]["edges"]
    assert data["graph"]["edges"][1] == {
        "source": "lookup",
        "target": "lookup",
        "transition_count": 2,
        "avg_latency_ms": 0,
        "total_tokens": 0,
        "total_cost": 0,
        "error_count": 1,
        "trace_count": 2,
        "is_self_loop": True,
    }
    assert _get(auth_client, run).json() == response.json()
    assert (
        list(ExperimentRunItem.no_workspace_objects.filter(run=run).values()) == before
    )
    assert all(call["project_ids"] == [store.project] for call in store.calls)
    assert all(call["include_annotations"] is False for call in store.calls)


def test_graph_identity_and_comparison_use_persisted_steps(auth_client, run, store):
    item = _item(run, "a")
    store.spans["a"] = _tree(item, ["renamed span"], nodes=["answer"])
    other = ExperimentRun.no_workspace_objects.create(
        dataset_version=run.dataset_version,
        status="completed",
        ordinal=2,
    )
    second = _item(other, "b")
    store.spans["b"] = _tree(second, ["older span"], nodes=["answer"])
    response = _get(auth_client, run, compare=str(other.id))
    assert response.status_code == 200
    data = response.json()["result"]
    assert data["node_source"] == "graph_nodes"
    assert data["paths"][0]["id"] == "answer"
    assert data["compare"] == _get(auth_client, other).json()["result"]
    assert data["compare"]["paths"][0]["id"] == data["paths"][0]["id"]
    assert data["compare"]["run_id"] == str(other.id)


def test_unscored_infrastructure_and_nested_spans_do_not_invent_paths(
    auth_client,
    run,
    store,
):
    for state in ("pending", "running", "skipped"):
        _item(run, f"excluded-{state}", status=state)
    _item(run, "infra", status="failed", error={"kind": "infrastructure"})
    _item(run)  # Completed but no recorded trace: scored, not a path.
    item = _item(run, "visible")
    store.spans["visible"] = [
        *_tree(item, ["answer"]),
        _span(item, "nested", "nested", parent="s0"),
        _span(item, "unrelated", "stray", parent="other-root"),
    ]
    response = _get(auth_client, run)
    assert response.status_code == 200
    data = response.json()["result"]
    assert (data["scored"], data["attempts"]) == (2, 1)
    assert data["paths"][0]["id"] == "answer"
    assert [call["trace_id"] for call in store.calls] == ["visible"]


def test_pinned_verdict_failure_is_at_end_without_span_evidence(
    auth_client,
    run,
    store,
):
    metric, version = str(uuid.uuid4()), str(uuid.uuid4())
    run.evaluator_versions = [
        {
            "metric_id": metric,
            "evaluator_version_id": version,
            "output_type_normalized": "boolean",
        }
    ]
    run.save(update_fields=["evaluator_versions"])
    item = _item(
        run,
        "scored",
        score_refs=[
            {
                "metric_id": metric,
                "evaluator_version_id": version,
                "status": "assessed",
                "value": 0,
            }
        ],
    )
    _item(run, "unassessed")
    store.spans["scored"] = _tree(item, ["answer"])
    response = _get(auth_client, run)
    assert response.status_code == 200
    data = response.json()["result"]
    assert (data["scored"], data["failed"]) == (1, 1)
    # No evaluator row carries this pin's id: a plain word, never the id.
    assert data["graph"]["nodes"][-1]["failing_checks"] == {"A check": 1}
    assert data["graph"]["nodes"][1]["failing_checks"] == {}


@pytest.mark.parametrize("hidden_by", ["organization", "workspace", "deleted"])
@pytest.mark.parametrize("comparison", [False, True])
def test_hidden_run_is_not_found_before_any_trace_read(
    auth_client,
    run,
    store,
    organization,
    workspace,
    user,
    hidden_by,
    comparison,
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    visible_version = run.dataset_version
    if comparison and hidden_by != "deleted":
        visible_dataset = Dataset.no_workspace_objects.create(
            name="Visible paths",
            organization=organization,
            workspace=workspace,
            user=user,
            column_order=[],
            column_config={},
        )
        visible_version = DatasetVersion.no_workspace_objects.create(
            dataset=visible_dataset,
        )
    visible = ExperimentRun.no_workspace_objects.create(
        dataset_version=visible_version,
        status="completed",
    )
    if hidden_by == "organization":
        other = Organization.objects.create(name="Other path organization")
        Dataset.no_workspace_objects.filter(id=run.dataset_version.dataset_id).update(
            organization=other,
        )
    elif hidden_by == "workspace":
        other = Workspace.no_workspace_objects.create(
            name="Other paths",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        Dataset.no_workspace_objects.filter(id=run.dataset_version.dataset_id).update(
            workspace=other,
        )
    else:
        ExperimentRun.no_workspace_objects.filter(id=run.id).update(deleted=True)
    response = (
        _get(auth_client, visible, compare=str(run.id))
        if comparison
        else _get(auth_client, run)
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "Run not found"
    assert store.calls == []


@pytest.mark.parametrize(
    "query",
    [
        {"compare": "not-a-uuid"},
        {"compare": ""},
        {"extra": "value"},
        {"compare": [str(uuid.uuid4()), str(uuid.uuid4())]},
    ],
)
def test_invalid_queries_are_refused(auth_client, run, store, query):
    assert _get(auth_client, run, **query).status_code == 400
    assert store.calls == []


def test_unknown_run_and_cross_dataset_comparison_are_not_found(
    auth_client,
    run,
    store,
    organization,
    workspace,
    user,
):
    assert _get(auth_client, uuid.uuid4()).status_code == 404
    dataset = Dataset.no_workspace_objects.create(
        name="Another dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    other = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    response = _get(auth_client, run, compare=str(other.id))
    assert response.status_code == 404
    assert response.json()["detail"] == "Run not found"
    assert store.calls == []


@pytest.mark.parametrize("problem", ["missing", "run", "example", "trial"])
def test_unjoined_trace_is_left_out_without_leaking_spans(
    auth_client,
    run,
    store,
    problem,
):
    item = _item(run, "unjoined")
    if problem != "missing":
        store.spans["unjoined"] = _tree(item, ["private span"])
        root = store.spans["unjoined"][0]
        if problem == "trial":
            root["attrs_number"]["fi.experiment.trial"] = 99
        else:
            key = "run_id" if problem == "run" else "example_id"
            root["attrs_string"][f"fi.experiment.{key}"] = str(uuid.uuid4())
    response = _get(auth_client, run)
    assert response.status_code == 200
    data = response.json()["result"]
    assert data["scored"] == 1
    assert data["attempts"] == 0
    assert data["paths"] == []
    assert "private span" not in str(response.content)


def test_no_authorized_project_is_a_retryable_error(auth_client, run):
    _item(run, "not-readable")
    response = _get(auth_client, run)  # No project in scope, never query the store.
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"


def test_query_is_read_only_and_requires_authentication(auth_client, api_client, run):
    url = f"/model-hub/r4/runs/{run.id}/paths/"
    assert auth_client.post(url, {}, format="json").status_code == 405
    assert api_client.get(url).status_code in (401, 403)
    assert ExperimentRunItem.no_workspace_objects.filter(run=run).count() == 0


@pytest.mark.parametrize("graph", [False, True])
def test_span_verdicts_count_once_per_attempt_on_the_owning_step(
    auth_client,
    run,
    store,
    graph,
):
    metric, version = str(uuid.uuid4()), str(uuid.uuid4())
    run.evaluator_versions = [
        {
            "metric_id": metric,
            "evaluator_version_id": version,
            "output_type_normalized": "boolean",
        }
    ]
    run.save(update_fields=["evaluator_versions"])
    item = _item(
        run,
        "steps",
        score_refs=[
            {
                "metric_id": metric,
                "evaluator_version_id": version,
                "status": "assessed",
                "value": 0,
                "span_id": "child",
                "trace_id": "steps",
            }
        ],
    )
    store.spans["steps"] = [
        *_tree(item, ["lookup", "lookup"], nodes=["tool", "tool"] if graph else None),
        _span(item, "internal", "child", parent="s0"),
    ]
    # Typed numeric span attributes are represented as Float64 by ClickHouse.
    store.spans["steps"][0]["attrs_number"]["fi.experiment.trial"] = 1.0
    response = _get(auth_client, run)
    assert response.status_code == 200
    data = response.json()["result"]
    name = "tool" if graph else "lookup"
    assert data["paths"][0]["steps"] == [
        {
            "name": name,
            "repeat": 2,
            # No evaluator row carries this pin's id: a plain word, never the id.
            "failing_checks": {"A check": 1},
        }
    ]
    assert data["graph"]["nodes"][1]["failing_checks"] == {"A check": 1}
    assert data["graph"]["nodes"][-1]["failing_checks"] == {}
    assert data["graph"]["nodes"][1]["span_count"] == 2
    assert data["graph"]["nodes"][1]["error_count"] == 1


def test_recorded_otel_trace_id_uses_the_stored_uuid(auth_client, run, store):
    trace = uuid.uuid4()
    item = _item(run, trace.hex)
    store.spans[str(trace)] = _tree(item, ["answer"])
    response = _get(auth_client, run)
    assert response.status_code == 200
    assert response.json()["result"]["attempts"] == 1
    assert [call["trace_id"] for call in store.calls] == [str(trace)]


def test_examples_are_unique_bounded_and_failed_first(auth_client, run, store):
    failed_row = None
    for index in range(8):
        item = _item(run, f"t{index}", status="failed" if index == 7 else "completed")
        store.spans[item.trace_id] = _tree(item, ["answer"])
        if index == 7:
            failed_row = str(item.example_id)
    response = _get(auth_client, run)
    assert response.status_code == 200
    path = response.json()["result"]["paths"][0]
    assert (path["attempts"], path["failed"], path["example_count"]) == (8, 1, 8)
    assert path["share"] == 1.0 and path["fail_share"] == 0.125
    assert len(path["example_rows"]) == 6
    assert len(set(path["example_rows"])) == 6
    assert path["example_rows"][0] == failed_row
    assert path["example_labels"] == [None] * 6


def test_invalid_pinned_evidence_is_refused(auth_client, run, store):
    _item(
        run,
        "bad-score",
        score_refs=[
            {
                "metric_id": str(uuid.uuid4()),
                "evaluator_version_id": str(uuid.uuid4()),
                "status": "assessed",
                "value": 1,
            }
        ],
    )
    response = _get(auth_client, run)
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Score evidence does not match the pinned evaluator"
    )
    assert store.calls == []


@pytest.mark.parametrize("failure", ["store", "budget"])
def test_store_and_aggregate_limits_never_return_partial_success(
    auth_client,
    run,
    store,
    monkeypatch,
    failure,
):
    item = _item(run, "bounded")
    store.spans["bounded"] = _tree(item, ["answer"])
    if failure == "store":

        def unavailable(**kwargs):
            raise trace_detail_reads.TraceDetailReadUnavailable("deadline_exceeded")

        monkeypatch.setattr(trace_detail_reads, "read_trace_detail", unavailable)
    else:
        monkeypatch.setattr("model_hub.services.run_paths.MAX_SPANS", 1)
    response = _get(auth_client, run)
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    assert response.json()["result"] == (
        "Paths are temporarily unavailable. Please retry."
    )


def test_run_picker_catalog_leads_to_the_same_persisted_paths(auth_client, run, store):
    item = _item(run, "catalog-trace")
    store.spans[item.trace_id] = _tree(item, ["answer"])
    dataset_id = str(run.dataset_version.dataset_id)
    response = auth_client.get(
        f"/model-hub/datasets/{dataset_id}/runs/",
        {"include": "metrics,config,lineage"},
    )
    assert response.status_code == 200
    catalog = response.json()["result"]
    assert catalog["count"] == 1
    assert catalog["has_more"] is False
    assert [row["run_id"] for row in catalog["results"]] == [str(run.id)]
    row = catalog["results"][0]
    assert row["dataset_id"] == dataset_id
    assert row["label"] == "#1"
    assert "config" in row
    paths = _get(auth_client, row["run_id"])
    assert paths.status_code == 200
    assert paths.json()["result"]["paths"][0]["example_rows"] == [
        str(item.example_id),
    ]


@pytest.mark.parametrize("field", ["run_id", "example_id", "trial"])
def test_descendant_identity_cannot_cross_attempts(auth_client, run, store, field):
    item = _item(run, "wrong-child")
    store.spans[item.trace_id] = _tree(item, ["private child"])
    child = store.spans[item.trace_id][1]
    if field == "trial":
        child["attrs_number"]["fi.experiment.trial"] = 2
    else:
        child["attrs_string"][f"fi.experiment.{field}"] = str(uuid.uuid4())
    response = _get(auth_client, run)
    assert response.status_code == 503
    assert response.json()["detail"] == (
        "Paths are temporarily unavailable. Please retry."
    )
    assert "private child" not in str(response.content)


@pytest.mark.parametrize("problem", ["duplicate_id", "ambiguous_root"])
def test_ambiguous_span_identity_handling(auth_client, run, store, problem):
    item = _item(run, "ambiguous")
    store.spans[item.trace_id] = _tree(item, ["answer"])
    if problem == "duplicate_id":
        store.spans[item.trace_id].append(
            _span(item, "other physical span", "s0", start_time="later"),
        )
        response = _get(auth_client, run)
        assert response.status_code == 503
        assert response.json()["code"] == "service_unavailable"
    else:
        item.root_span_id = None
        item.save(update_fields=["root_span_id"])
        store.spans[item.trace_id].append(
            _span(item, "second root", "another-root", parent=""),
        )
        response = _get(auth_client, run)
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["scored"] == 1
        assert data["attempts"] == 0
        assert data["paths"] == []
        assert "answer" not in str(response.content)
        assert "second root" not in str(response.content)


@pytest.mark.parametrize("field", ["latency_ms", "total_tokens", "cost"])
def test_overflowing_span_metrics_are_retryable(auth_client, run, store, field):
    item = _item(run, "extreme")
    store.spans[item.trace_id] = _tree(item, ["answer", "answer"])
    for span in store.spans[item.trace_id][1:]:
        span[field] = 1e308
    response = _get(auth_client, run)
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"


@pytest.mark.parametrize("field", ["organization_id", "workspace_id"])
def test_inconsistent_version_scope_is_not_visible(auth_client, run, store, field):
    DatasetVersion.no_workspace_objects.filter(id=run.dataset_version_id).update(
        **{field: None},
    )
    response = _get(auth_client, run)
    assert response.status_code == 404
    assert response.json()["detail"] == "Run not found"
    assert store.calls == []


@pytest.mark.parametrize("hidden_by", ["organization", "workspace", "deleted"])
def test_trace_reads_exclude_other_projects(
    auth_client,
    run,
    store,
    organization,
    workspace,
    user,
    hidden_by,
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    other_org, other_ws = organization, workspace
    if hidden_by == "organization":
        other_org = Organization.objects.create(name="Hidden path project")
        other_ws = None
    elif hidden_by == "workspace":
        other_ws = Workspace.no_workspace_objects.create(
            name="Hidden project workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
    Project.no_workspace_objects.create(
        name="Excluded traces",
        organization=other_org,
        workspace=other_ws,
        model_type="GenerativeLLM",
        trace_type="observe",
        deleted=hidden_by == "deleted",
    )
    item = _item(run, "scoped")
    store.spans[item.trace_id] = _tree(item, ["answer"])
    response = _get(auth_client, run)
    assert response.status_code == 200
    assert response.json()["result"]["attempts"] == 1
    assert [call["project_ids"] for call in store.calls] == [[store.project]]


def test_trace_reader_cannot_return_an_unscoped_project(auth_client, run, store):
    item = _item(run, "wrong-project")
    store.spans[item.trace_id] = _tree(item, ["private answer"])
    store.project = str(uuid.uuid4())
    response = _get(auth_client, run)
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    assert "private answer" not in str(response.content)


def test_mixed_graph_instrumentation_keeps_every_traced_attempt(
    auth_client,
    run,
    store,
):
    graph = _item(run, "graph")
    plain = _item(run, "plain", status="failed")
    store.spans[graph.trace_id] = _tree(graph, ["answer"], nodes=["graph-answer"])
    store.spans[plain.trace_id] = _tree(plain, ["answer"])
    response = _get(auth_client, run)
    assert response.status_code == 200
    data = response.json()["result"]
    assert data["node_source"] == "span_names"
    assert (data["scored"], data["attempts"], data["failed"]) == (2, 2, 1)
    assert [path["id"] for path in data["paths"]] == ["answer"]
    assert data["paths"][0]["share"] == 1.0
    assert data["paths"][0]["fail_share"] == 0.5
