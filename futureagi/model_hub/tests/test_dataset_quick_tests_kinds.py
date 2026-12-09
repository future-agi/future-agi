"""Try an agent or an HTTP endpoint on one dataset row.

Same route and same hidden host as the prompt quick test
(test_dataset_quick_tests.py); only the config kind changes. The agent kind
reuses the full create's graph admission, agent config and output columns; the
HTTP kind reuses the full create's HTTP source, output column and run binding.
Only workflow dispatch is replaced.
"""

import pytest

from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentDatasetTable,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.experiment_run_writes import _planned
from model_hub.tests import test_dataset_quick_tests as quick
from model_hub.tests.test_experiment_native_graph import make_graph

tenants = quick.tenants
world = quick.world
assert_refused = quick.assert_refused
lists = quick.lists
post_quick_test = quick.post_quick_test

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def agent(world):
    graph, version, node = make_graph(world["actor"])
    return {"graph": graph, "version": version, "node": node}


def agent_body(world, agent, **config):
    return {
        "row_id": str(world["rows"][1].id),
        "trials": 1,
        "config": {
            "kind": "agent",
            "agent_id": str(agent["graph"].id),
            "agent_version": str(agent["version"].id),
            **config,
        },
    }


def http_body(world, mapping=None, **http):
    return {
        "row_id": str(world["rows"][1].id),
        "trials": 1,
        "config": {
            "kind": "http",
            "http": {
                "url": "https://endpoint.example/answer",
                "method": "POST",
                "body_template": '{"question": "{{question}}"}',
                "output_path": "$.reply",
                **http,
            },
            "variable_mapping": (
                {"question": str(world["column"].id)} if mapping is None else mapping
            ),
        },
    }


def started(world, body):
    before = set(ExperimentsTable.all_objects.values_list("id", flat=True))
    response, full, subset = post_quick_test(world, body)
    assert response.status_code == 202, response.content
    payload = response.json()
    assert payload["status"] is True
    assert set(payload["result"]) == {"run_id", "experiment_id"}
    assert full.call_count + subset.call_count == 1
    created = ExperimentsTable.all_objects.exclude(id__in=before)
    assert created.count() == 1
    host = created.get()
    assert str(host.id) == payload["result"]["experiment_id"]
    assert host.dataset_id == world["dataset"].id
    assert host.run_metadata.get("kind") == "quick_test"
    return host, payload["result"]


def assert_one_run_for_the_row(world, host, result):
    row = world["rows"][1]
    snapshot_rows = Row.no_workspace_objects.filter(dataset=host.snapshot_dataset)
    assert snapshot_rows.count() == 1
    values = Cell.no_workspace_objects.filter(
        row=snapshot_rows.get(), column__source_id=str(world["column"].id)
    ).values_list("value", flat=True)
    assert list(values) == ["quick-input-1"]
    runs = ExperimentRun.no_workspace_objects.filter(experiment=host)
    assert runs.count() == 1
    run = runs.get()
    assert str(run.id) == result["run_id"]
    assert run.metadata.get("kind") == "quick_test"
    assert NativeRunBinding.objects.filter(run=run).count() == 1
    example = NativeExampleBinding.objects.select_related("version_item").get(
        snapshot__experiment=host
    )
    assert example.source_row_id == row.id
    assert _planned(run) == {(str(example.version_item.example_id), 1)}
    return run


def assert_hidden_from_lists(world, result):
    after = lists(world)
    for name, ids in after.items():
        assert result["experiment_id"] not in ids, name
        assert str(world["ordinary"].id) in ids, name


# --- agent ---------------------------------------------------------------


def test_agent_quick_test_runs_the_chosen_row_once_as_a_graph_run(world, agent):
    host, result = started(world, agent_body(world, agent))
    config = ExperimentAgentConfig.no_workspace_objects.get(
        experiment_dataset__experiment=host
    )
    assert config.graph_id == agent["graph"].id
    assert config.graph_version_id == agent["version"].id
    outputs = config.experiment_dataset.columns.filter(
        source="experiment", deleted=False
    )
    assert [c.metadata["node_id"] for c in outputs] == [str(agent["node"].id)]
    run = assert_one_run_for_the_row(world, host, result)
    assert run.task_kind == "graph"
    assert run.agent_version_id == agent["version"].id


def test_agent_quick_test_stays_out_of_experiment_lists(world, agent):
    _, result = started(world, agent_body(world, agent))
    assert_hidden_from_lists(world, result)


def test_agent_version_of_another_tenant_is_not_found(world):
    graph, version, _ = make_graph(world["other"])
    body = agent_body(world, {"graph": graph, "version": version})
    response = assert_refused(world, body, 404)
    assert b"quick-input-" not in response.content


def test_unknown_agent_version_is_not_found(world, agent):
    graph, _, _ = make_graph(world["actor"])
    body = agent_body(world, agent, agent_version=str(graph.id))
    assert_refused(world, body, 404)


def test_draft_agent_version_is_refused_before_any_write(world):
    graph, version, _ = make_graph(world["actor"], status="draft")
    assert_refused(world, agent_body(world, {"graph": graph, "version": version}), 403)


def test_agent_version_of_another_agent_is_refused_before_any_write(world, agent):
    other_graph, _, _ = make_graph(world["actor"])
    body = agent_body(world, agent, agent_id=str(other_graph.id))
    assert_refused(world, body, 403)


@pytest.mark.parametrize(
    "config",
    [
        {"unexpected": True},
        {"model": {"id": "gpt-4o-mini"}},
        {"prompt_version_id": "00000000-0000-0000-0000-000000000001"},
        {"name": "Renamed"},
        {"variable_mapping": {}},
        {"agent_version": "not-a-uuid"},
    ],
    ids=[
        "unknown-key",
        "prompt-model",
        "prompt-version",
        "name",
        "http-mapping",
        "invalid-version",
    ],
)
def test_invalid_agent_config_is_rejected_before_any_write(world, agent, config):
    assert_refused(world, agent_body(world, agent, **config), 400)


def test_agent_config_without_a_version_is_rejected(world, agent):
    body = agent_body(world, agent)
    body["config"].pop("agent_version")
    assert_refused(world, body, 400)


@pytest.mark.parametrize("kind", [[1], {"a": 1}, 7, None], ids=str)
def test_non_string_kind_is_a_bad_request_naming_the_kind(world, agent, kind):
    body = agent_body(world, agent)
    body["config"]["kind"] = kind
    response = assert_refused(world, body, 400)
    assert "kind" in str(response.json())


# --- http ----------------------------------------------------------------


def test_http_quick_test_runs_the_chosen_row_once_as_an_http_run(world):
    host, result = started(world, http_body(world))
    source = ExperimentDatasetTable.no_workspace_objects.get(experiment=host)
    config = source.legacy_prompt_config
    assert config["target_type"] == "http"
    assert config["http"]["url"] == "https://endpoint.example/answer"
    assert config["variable_mapping"] == {"question": str(world["column"].id)}
    assert source.columns.filter(source="experiment", deleted=False).count() == 1
    run = assert_one_run_for_the_row(world, host, result)
    assert run.task_kind == "external"
    assert run.metadata["native_identity"]["execution_mode"] == "http"


def test_http_quick_test_stays_out_of_experiment_lists(world):
    _, result = started(world, http_body(world))
    assert_hidden_from_lists(world, result)


def test_http_mapping_to_a_column_of_another_dataset_is_refused(world):
    foreign = Column.no_workspace_objects.filter(
        dataset=world["other"]["exp"]["dataset"]
    ).first()
    body = http_body(world, mapping={"question": str(foreign.id)})
    response = assert_refused(world, body, 400)
    assert b"quick-input-" not in response.content


def test_http_mapping_to_an_unknown_column_is_refused(world):
    body = http_body(
        world, mapping={"question": "00000000-0000-0000-0000-00000000000a"}
    )
    assert_refused(world, body, 400)


def test_http_quick_test_on_another_tenant_dataset_is_not_found(world):
    other = world["other"]
    body = http_body(world)
    assert_refused(world, body, 404, client=other["client"])


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.update(unexpected=True),
        lambda c: c["http"].update(unexpected=True),
        lambda c: c.update(agent_version="00000000-0000-0000-0000-000000000001"),
        lambda c: c.update(name="Endpoint"),
        lambda c: c["http"].update(streaming=True),
        lambda c: c["http"].update(url="ftp://endpoint.example/"),
        lambda c: c.update(variable_mapping={" question": "x"}),
        lambda c: c.pop("http"),
    ],
    ids=[
        "unknown-key",
        "unknown-http-key",
        "agent-field",
        "name",
        "streaming",
        "bad-scheme",
        "untrimmed-mapping",
        "missing-http",
    ],
)
def test_invalid_http_config_is_rejected_before_any_write(world, change):
    body = http_body(world)
    change(body["config"])
    assert_refused(world, body, 400)
