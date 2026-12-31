"""The sources New experiment offers: what the server reports, and that each one it
reports runs from the wizard's own request to the results screen."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings

from model_hub.models.api_key import SecretModel
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.services import http_experiment_source, voice_experiment_source
from model_hub.services.experiment_run_sources import (
    AGENTS_TURNED_OFF,
    experiment_run_sources,
)
from model_hub.services.experiment_submit import state_of
from model_hub.views.experiment_runner import ExperimentRunner

pytestmark = pytest.mark.django_db

CREATE = "/model-hub/experiments/v2/"
MCP_TOOLS = "/model-hub/r4/mcp/list-tools/"
MCP_CALL = "/model-hub/r4/mcp/call/"
START = "tfc.temporal.experiments.start_experiment_v2_workflow"
SEND = "tfc.utils.outbound_destination.request"


@pytest.fixture
def dataset(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="Run sources",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    columns = {
        "question": DataTypeChoices.TEXT.value,
        "amount": DataTypeChoices.INTEGER.value,
    }
    for name, data_type in columns.items():
        Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
        )
    for order in range(2):
        row = Row.objects.create(dataset=dataset, order=order)
        for column in Column.objects.filter(dataset=dataset):
            value = f"q-{order}" if column.name == "question" else str(order + 5)
            Cell.objects.create(dataset=dataset, column=column, row=row, value=value)
    return dataset


@pytest.fixture
def evaluator(organization, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"own-{uuid.uuid4().hex[:8]}",
        owner="user",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "IsJson",
            "required_keys": ["text"],
            "output": "Pass/Fail",
        },
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot=template.config,
    )
    return template


def _column(dataset, name):
    return str(Column.objects.get(dataset=dataset, name=name).id)


def _create(client, dataset, evaluator, entry):
    with patch(START, return_value="wf"):
        return client.post(
            CREATE,
            {
                "name": f"exp-{uuid.uuid4().hex[:8]}",
                "dataset_id": str(dataset.id),
                "experiment_type": "llm",
                "column_id": None,
                "prompt_config": [entry],
                "user_eval_metrics": [
                    {
                        "template_id": str(evaluator.id),
                        "name": "Is JSON",
                        "config": {"mapping": {"text": "output"}},
                    }
                ],
            },
            format="json",
        )


def _reply(body, status_code=200, headers=None):
    text = body if isinstance(body, str) else json.dumps(body)
    return SimpleNamespace(
        status_code=status_code,
        headers={"Content-Type": "application/json", **(headers or {})},
        text=text,
        json=lambda: json.loads(text),
    )


def _run(created, answer):
    """Run every row as the workflow does; ``answer(request)`` is the endpoint."""
    assert created.status_code == 200, created.data
    experiment = ExperimentsTable.objects.get(
        id=created.data["result"]["experiment_id"]
    )
    source = ExperimentDatasetTable.objects.get(experiment=experiment)
    admission = state_of(experiment)["admission_id"]
    sent = []
    runner = ExperimentRunner(experiment.id)
    runner.load_experiment()
    http_experiment_source.prepare_http_experiment(runner, admission)

    def request(**call):
        sent.append(call)
        return answer(call)

    with patch(SEND, side_effect=request):
        plan = http_experiment_source.setup_http_source(
            str(experiment.id), str(source.id), admission
        )
        for row_id in plan["row_ids"]:
            outcome = http_experiment_source.run_http_snapshot_row(
                str(experiment.id), str(source.id), row_id, admission
            )
            assert outcome["status"] == "COMPLETED", outcome
    return experiment, plan["column_id"], sent


def _shown(client, experiment, column_id):
    """The outputs the experiment's results screen reads."""
    response = client.get(f"{CREATE}{experiment.id}/rows/")
    assert response.status_code == 200, response.data
    return [row[column_id]["cell_value"] for row in response.data["result"]["table"]]


class TestReport:
    def test_the_api_reports_what_this_workspace_can_run(self, auth_client, workspace):
        response = auth_client.get("/api/capabilities/")

        assert response.status_code == 200, response.data
        report = response.data["experiment_run_sources"]
        assert report["workspace_id"] == str(workspace.id)
        for kind in ("prompt", "agent", "http", "a2a", "mcp_tool", "traces"):
            assert report["sources"][kind] == {"available": True, "reason": None}
        # Nothing on the server places a call per dataset row.
        assert report["sources"]["voice"] == {
            "available": False,
            "reason": voice_experiment_source.CALLS_NOT_PLACED,
        }

    def test_voice_is_offered_once_a_worker_places_its_calls(self, auth_client):
        with patch.object(
            voice_experiment_source, "calls_are_placed", return_value=True
        ):
            report = experiment_run_sources(uuid.uuid4())
            api_report = auth_client.get("/api/capabilities/").data[
                "experiment_run_sources"
            ]
        assert report["sources"]["voice"] == {"available": True, "reason": None}
        assert api_report["sources"]["voice"] == {"available": True, "reason": None}

    @override_settings(DSX_CONSOLE_AGENT_EXPERIMENTS_ENABLED=False)
    def test_agent_runs_follow_the_switch_that_refuses_them(self, auth_client):
        sources = experiment_run_sources(uuid.uuid4())["sources"]
        api_sources = auth_client.get("/api/capabilities/").data[
            "experiment_run_sources"
        ]["sources"]
        assert sources["agent"] == {"available": False, "reason": AGENTS_TURNED_OFF}
        assert sources["prompt"]["available"] is True
        assert api_sources["agent"] == {
            "available": False,
            "reason": AGENTS_TURNED_OFF,
        }
        assert api_sources["prompt"]["available"] is True


class TestCreateToResults:
    def test_http_endpoint(self, auth_client, dataset, evaluator):
        created = _create(
            auth_client,
            dataset,
            evaluator,
            {
                "target_type": "http",
                "http": {
                    "url": "https://example.com/reply",
                    "method": "POST",
                    "headers": [],
                    "body_template": '{"message": "{{customer}}"}',
                    "output_path": "$.reply",
                    "streaming": False,
                    "audio": "text",
                },
                "variable_mapping": {"customer": _column(dataset, "question")},
            },
        )

        experiment, column_id, sent = _run(
            created,
            lambda call: _reply(
                {"reply": f"Answer to {json.loads(call['data'])['message']}"}
            ),
        )

        assert len(sent) == 2
        assert _shown(auth_client, experiment, column_id) == [
            "Answer to q-0",
            "Answer to q-1",
        ]

    def test_a2a_agent(self, auth_client, dataset, evaluator):
        created = _create(
            auth_client,
            dataset,
            evaluator,
            {
                "target_type": "a2a",
                "name": "A2A · Support · refunds",
                "a2a": {
                    "card_url": "https://agent.example.com",
                    "card": {"name": "Support", "url": "https://agent.example.com/a2a"},
                    "skill_id": "refunds",
                    "text_column": _column(dataset, "question"),
                    "data_columns": [],
                    "context_column": None,
                    "auth": {"name": "Authorization", "secret": ""},
                },
            },
        )

        def agent(call):
            message = json.loads(call["data"])
            assert message["method"] == "message/send"
            text = message["params"]["message"]["parts"][0]["text"]
            return _reply(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "kind": "message",
                        "role": "agent",
                        "parts": [{"kind": "text", "text": f"Agent on {text}"}],
                    },
                }
            )

        experiment, column_id, _ = _run(created, agent)

        assert _shown(auth_client, experiment, column_id) == [
            "Agent on q-0",
            "Agent on q-1",
        ]

    def test_mcp_tool_behind_a_session_and_a_secret(
        self, auth_client, dataset, evaluator, organization, workspace
    ):
        SecretModel.no_workspace_objects.create(
            name="MCP_TOKEN",
            key="token-1",
            organization=organization,
            workspace=workspace,
        )
        created = _create(
            auth_client,
            dataset,
            evaluator,
            {
                "target_type": "mcp_tool",
                "name": "MCP · shop · lookup",
                "mcp_tool": {
                    "server": {
                        "transport": "http",
                        "url": "https://mcp.example.com/mcp",
                        "name": "shop",
                    },
                    "tool": "lookup",
                    "arguments": {
                        "text": {
                            "kind": "column",
                            "column": _column(dataset, "question"),
                        },
                        "amount": {
                            "kind": "column",
                            "column": _column(dataset, "amount"),
                        },
                        "limit": {"kind": "constant", "value": 3},
                        "note": {"kind": "empty"},
                    },
                    "auth": {"kind": "bearer", "secret": "MCP_TOKEN"},
                },
            },
        )

        def server(call):
            assert call["headers"]["Authorization"] == "Bearer token-1"
            message = json.loads(call["data"])
            if message["method"] == "initialize":
                return _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {"protocolVersion": "2025-03-26"},
                    },
                    headers={"Mcp-Session-Id": "s-1"},
                )
            if call["headers"].get("Mcp-Session-Id") != "s-1":
                return _reply("Bad Request: Missing session ID", status_code=400)
            if message["method"] == "notifications/initialized":
                return _reply("", status_code=202)
            arguments = message["params"]["arguments"]
            # Typed as the columns are, and an argument left empty is left out.
            assert type(arguments["amount"]) is int
            assert arguments["limit"] == 3
            assert "note" not in arguments
            return _reply(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": f"{arguments['text']}:{arguments['amount']}",
                            }
                        ]
                    },
                }
            )

        experiment, column_id, sent = _run(created, server)

        assert _shown(auth_client, experiment, column_id) == ["q-0:5", "q-1:6"]
        calls = [json.loads(call["data"])["method"] for call in sent]
        one_row = [
            "tools/call",
            "initialize",
            "notifications/initialized",
            "tools/call",
        ]
        assert calls == one_row * 2


class TestRefusals:
    @pytest.mark.parametrize("side_effects", ["stubs", "dry_run"])
    def test_an_mcp_run_never_promises_stand_in_answers(
        self, auth_client, dataset, evaluator, side_effects
    ):
        entry = {
            "target_type": "mcp_tool",
            "mcp_tool": {
                "server": {"transport": "http", "url": "https://mcp.example.com/mcp"},
                "tool": "refund",
                "arguments": {},
                "side_effects": side_effects,
            },
        }
        refused = _create(auth_client, dataset, evaluator, entry)
        with patch(SEND) as send:
            tested = auth_client.post(
                MCP_CALL,
                {
                    "server": entry["mcp_tool"]["server"],
                    "tool": "refund",
                    "side_effects": side_effects,
                },
                format="json",
            )

        assert refused.status_code == tested.status_code == 400
        assert "calls the tool on your server" in str(refused.data)
        send.assert_not_called()
        assert not ExperimentsTable.objects.filter(dataset=dataset).exists()

    def test_a_voice_run_is_refused_where_no_call_would_be_placed(
        self, auth_client, dataset, evaluator
    ):
        refused = _create(
            auth_client,
            dataset,
            evaluator,
            {
                "target_type": "http",
                "name": "Voice agent",
                "http": {
                    "protocol": "voice",
                    "agent_definition_id": str(uuid.uuid4()),
                    "scenario_id": str(uuid.uuid4()),
                },
                "variable_mapping": {},
            },
        )

        assert refused.status_code == 400, refused.data
        assert voice_experiment_source.CALLS_NOT_PLACED in str(refused.data)


class TestMcpCard:
    """The card's Connect and Test on one row."""

    def test_connect_lists_the_tools_of_a_server_with_sessions(self, auth_client):
        def server(**call):
            message = json.loads(call["data"])
            if message["method"] == "initialize":
                return _reply(
                    {"result": {"protocolVersion": "2025-06-18"}},
                    headers={"Mcp-Session-Id": "s-2"},
                )
            if "Mcp-Session-Id" not in call["headers"]:
                return _reply(
                    {"error": {"message": "Server not initialized"}}, status_code=400
                )
            if message["method"] == "notifications/initialized":
                return _reply("", status_code=202)
            return _reply({"result": {"tools": [{"name": "lookup"}]}})

        with patch(SEND, side_effect=server):
            response = auth_client.post(
                MCP_TOOLS,
                {
                    "transport": "http",
                    "url": "https://mcp.example.com/mcp",
                    "name": "",
                    "headers": [],
                },
                format="json",
            )

        assert response.status_code == 200, response.data
        assert [t["name"] for t in response.data["result"]["tools"]] == ["lookup"]

    def test_one_row_sends_the_mapped_columns_as_a_run_does(self, auth_client, dataset):
        row = Row.objects.get(dataset=dataset, order=1)
        with patch(
            SEND,
            return_value=_reply(
                {"result": {"content": [{"type": "text", "text": "ok"}]}}
            ),
        ) as send:
            response = auth_client.post(
                MCP_CALL,
                {
                    "server": {
                        "transport": "http",
                        "url": "https://mcp.example.com/mcp",
                    },
                    "tool": "lookup",
                    # The argument's name is not the column's name.
                    "arguments": {
                        "text": {
                            "kind": "column",
                            "column": _column(dataset, "question"),
                        },
                        "count": {
                            "kind": "column",
                            "column": _column(dataset, "amount"),
                        },
                    },
                    "side_effects": "real",
                    "dataset_id": str(dataset.id),
                    "row_id": str(row.id),
                },
                format="json",
            )

        assert response.status_code == 200, response.data
        assert response.data["result"]["output"] == "ok"
        assert json.loads(send.call_args.kwargs["data"])["params"]["arguments"] == {
            "text": "q-1",
            "count": 6,
        }


def test_a_refusal_that_names_no_session_is_not_sent_again():
    calls = []

    def send(**call):
        calls.append(call)
        return _reply("order_id is required", status_code=400)

    response = http_experiment_source.mcp_exchange(send, headers={}, body="{}")

    assert response.status_code == 400
    assert len(calls) == 1
