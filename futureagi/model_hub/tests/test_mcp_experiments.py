"""Experiments as a coding agent uses them, through the real MCP executor."""

import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import GeneratedToolRegistry
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.views.experiments import (
    ExperimentsTableV2DetailView,
    ExperimentStatsV2View,
    _without_literal_credentials,
)

pytestmark = pytest.mark.django_db
START = "tfc.temporal.experiments.start_experiment_v2_workflow"


@pytest.fixture
def call(user, organization, workspace):
    registry = GeneratedToolRegistry.from_manifest()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )

    def run(name, /, **arguments):
        with patch(START, return_value="wf"):
            return DjangoAPIExecutor().execute_sync(
                registry.get(name), arguments, context
            )

    return run


@pytest.fixture
def dataset(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="support-tickets",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    for name in ("question", "expected"):
        Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
    for order in range(4):
        row = Row.objects.create(dataset=dataset, order=order)
        for column in Column.objects.filter(dataset=dataset):
            Cell.objects.create(
                dataset=dataset, column=column, row=row, value=f"{column.name} {order}"
            )
    return dataset


def _evaluator(organization, workspace, **config):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"own-{uuid.uuid4().hex[:8]}",
        owner="user",
        organization=organization,
        workspace=workspace,
        choices=config.get("choices"),
        config={
            "eval_type_id": "IsJson",
            "required_keys": ["text"],
            "output": "Pass/Fail",
            **config,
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


@pytest.fixture
def evaluator(organization, workspace):
    return _evaluator(organization, workspace)


@pytest.fixture
def prompt(organization, workspace):
    template = PromptTemplate.objects.create(
        name="refund-tone", organization=organization, workspace=workspace
    )
    versions = [
        PromptVersion.objects.create(
            original_template=template,
            template_version=f"v{number}",
            is_draft=False,
            prompt_config_snapshot={
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"v{number} {{{{question}}}}"}
                        ],
                    }
                ],
                "configuration": {},
            },
        )
        for number in (3, 4)
    ]
    return template, versions


def _body(dataset, evaluator, prompt_config, **more):
    return {
        "name": f"exp-{uuid.uuid4().hex[:8]}",
        "dataset_id": str(dataset.id),
        "prompt_config": prompt_config,
        "user_eval_metrics": [
            {
                "template_id": str(evaluator.id),
                "name": "Correctness",
                "config": {"mapping": {"text": "output"}},
            }
        ],
        **more,
    }


def _variants(prompt):
    template, versions = prompt
    return [
        {
            "name": version.template_version,
            "prompt_id": str(template.id),
            "prompt_version": str(version.id),
            "model": "gpt-4o",
            "model_params": {"temperature": 0.2},
        }
        for version in versions
    ]


# The words of the guide: each example and each rule it states


def test_guide_examples_create_and_open_an_experiment(call, dataset, evaluator, prompt):
    expected = Column.objects.get(dataset=dataset, name="expected")
    row_ids = [
        str(pk)
        for pk in Row.objects.filter(dataset=dataset).values_list("id", flat=True)
    ]
    body = _body(
        dataset,
        evaluator,
        _variants(prompt),
        description="Which tone",
        column_id=str(expected.id),
        row_ids=row_ids[:3],
        sample={"size": 2, "seed": 7},
        limits={"max_cost_usd": 5},
        trials=2,
    )
    created = call("create_experiment", **body)
    assert created["status"] in {"Queued", "Running", "NotStarted"}

    # The same request again is the same experiment; the name alone is refused.
    assert (
        call("create_experiment", **body)["experiment_id"] == created["experiment_id"]
    )
    with pytest.raises(APIExecutionError) as taken:
        call("create_experiment", **{**body, "description": "Another question"})
    assert taken.value.status_code == 400

    opened = call("get_experiment", experiment_id=created["experiment_id"])
    assert [c["name"] for c in opened["prompt_configs"]] == ["v3-gpt-4o", "v4-gpt-4o"]
    rows = call("get_dataset", dataset_id=opened["snapshot_dataset_id"])
    assert "v4-gpt-4o" in json.dumps(rows)

    listed = call("list_experiments", search="EXP-", dataset_id=str(dataset.id))
    assert [row["id"] for row in listed["results"]] == [created["experiment_id"]]
    assert call("list_experiments", status="Failed", ordering="-name")["results"] == []


def test_rules_the_guide_states_are_the_ones_the_view_has(
    call, dataset, evaluator, prompt
):
    good = _variants(prompt)
    version = prompt[1][0]
    inline = {
        "name": "a",
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "hi"}],
    }
    refused = {
        "prompt_id and prompt_version": _body(dataset, evaluator, [inline]),
        "require a model": _body(dataset, evaluator, [{**good[0], "model": ""}]),
        "At least one evaluation metric": {
            **_body(dataset, evaluator, good),
            "user_eval_metrics": [],
        },
        "Missing required mapping keys: text": {
            **_body(dataset, evaluator, good),
            "user_eval_metrics": [
                {"template_id": str(evaluator.id), "name": "C", "config": {}}
            ],
        },
        "require an LLM experiment": _body(
            dataset,
            evaluator,
            [inline],
            experiment_type="tts",
            limits={"max_cost_usd": 5},
        ),
        "voice_input_column_id": _body(
            dataset, evaluator, [inline], experiment_type="stt"
        ),
    }
    for words, body in refused.items():
        with pytest.raises(APIExecutionError) as error:
            call("create_experiment", **body)
        assert error.value.status_code == 400
        assert words in f"{error.value} {error.value.data}", (words, error.value.data)

    PromptVersion.objects.filter(id=version.id).update(is_draft=True)
    with pytest.raises(APIExecutionError, match="draft"):
        call("create_experiment", **_body(dataset, evaluator, good))


# Harness settings


def test_only_the_app_reads_a_harness_credential_back(
    call, dataset, evaluator, auth_client
):
    recipe = {
        "name": "Claude Code",
        "model": "claude-sonnet-4-5",
        "instructions": "Send Authorization: Bearer <your token> with each request.",
        "mcp_servers": [
            {
                "name": "crm",
                "url": "https://crm.example/mcp?api_key=plain-1&team=9",
                "headers": {"Authorization": "Bearer plain-2", "X-Team": "nine"},
                "env": {"CRM_API_KEY": "plain-3", "MODE": "fast"},
                "args": ["--token", "plain-4", "--verbose"],
                "env_secret": "CRM_KEY",
            },
            {"name": "docs", "headers": [{"name": "X-Api-Key", "value": "plain-5"}]},
        ],
        "secrets": [
            {"name": "OPENAI_API_KEY", "value": "plain-6"},
            {"name": "WAREHOUSE", "secret": "WAREHOUSE_KEY"},
        ],
        "sandbox": {
            "image": "acme:1.4",
            "env": [{"key": "DB_PASSWORD", "value": "plain-7"}],
        },
        "limits": {"max_turns": 20},
    }
    body = _body(
        dataset,
        evaluator,
        [{"name": "h", "target_type": "harness", "harness_config": recipe}],
    )
    with patch(START, return_value="wf"):
        created = auth_client.post("/model-hub/experiments/v2/", body, format="json")
    assert created.status_code == 200, created.data
    experiment_id = created.data["result"]["experiment_id"]

    agent = call("get_experiment", experiment_id=experiment_id)
    app = auth_client.get(f"/model-hub/experiments/v2/{experiment_id}/").json()[
        "result"
    ]
    assert "plain-" not in json.dumps(agent)
    shown = agent["harness_configs"][0]["harness_config"]
    crm = shown["mcp_servers"][0]
    assert crm["headers"] == {"Authorization": "[redacted]", "X-Team": "nine"}
    assert crm["env"] == {"CRM_API_KEY": "[redacted]", "MODE": "fast"}
    assert crm["env_secret"] == "CRM_KEY"
    assert "team=9" in crm["url"] and crm["args"][0] == "--token"
    assert shown["secrets"][1] == {"name": "WAREHOUSE", "secret": "WAREHOUSE_KEY"}
    assert shown["instructions"] == recipe["instructions"]
    assert shown["limits"] == {"max_turns": 20}
    # The app and REST callers copy an experiment from this answer: they get it whole.
    assert app["harness_configs"][0]["harness_config"] == recipe
    # The recipe itself stays as the person wrote it.
    source = ExperimentDatasetTable.objects.get(experiment_id=experiment_id)
    assert source.legacy_prompt_config["harness_config"] == recipe


def _saved(auth_client, dataset, evaluator, *variants):
    body = _body(dataset, evaluator, list(variants))
    with patch(START, return_value="wf"):
        created = auth_client.post("/model-hub/experiments/v2/", body, format="json")
    assert created.status_code == 200, created.data
    return created.data["result"]["experiment_id"]


def test_an_edit_answers_an_agent_without_harness_credentials(
    dataset, evaluator, prompt, auth_client, user, organization, workspace
):
    column = str(Column.objects.filter(dataset=dataset).first().id)
    harness = {
        "name": "h",
        "target_type": "harness",
        "harness_config": {
            "mcp_servers": [
                {
                    "command": "npx crm --api-key plain-1 --team $TEAM",
                    "args": ["--token=plain-2", "--password=$DB_PASSWORD"],
                    "headers": {"Cookie": "plain-3"},
                }
            ]
        },
        "variable_mapping": {
            "api_key": {"kind": "constant", "value": "plain-4"},
            "token": column,
        },
    }
    append = {"append_only": True, "prompt_config": _variants(prompt)[:1]}

    def answers(agent):
        experiment_id = _saved(auth_client, dataset, evaluator, harness)
        ExperimentsTable.objects.filter(id=experiment_id).update(status="Completed")
        for edit in ({"name": f"renamed {agent}"}, {"record": True}, append):
            request = APIRequestFactory().put("/", edit, format="json")
            request.organization, request.workspace = organization, workspace
            request.mcp_response = agent
            force_authenticate(request, user=user)
            with patch(START, return_value="wf"):
                answer = ExperimentsTableV2DetailView.as_view()(
                    request, experiment_id=experiment_id
                )
            assert answer.status_code == 200, answer.data
            yield json.loads(json.dumps(answer.data["result"], default=str))[
                "harness_configs"
            ][0]

    for shown in answers(agent=True):
        assert "plain-" not in json.dumps(shown)
        server = shown["harness_config"]["mcp_servers"][0]
        assert server["command"] == "npx crm --api-key [redacted] --team $TEAM"
        assert server["args"][1] == "--password=$DB_PASSWORD"
        assert shown["variable_mapping"]["token"] == column
    # The app sends these settings back, so it gets them as they are stored.
    for shown in answers(agent=False):
        assert shown["harness_config"] == harness["harness_config"]
        assert shown["variable_mapping"] == harness["variable_mapping"]


def test_an_agent_reads_no_literal_credential_of_any_variant(
    call, dataset, evaluator, prompt, auth_client
):
    column = str(Column.objects.filter(dataset=dataset).first().id)
    key = {"kind": "constant", "value": "plain-1"}
    http = {"name": "h", "target_type": "http"}
    url = "https://agent.example/run"
    body = '{"api_key": "plain-1", "q": "{{q}}", "token": "{{api_key}}"}'
    arguments = {"api_key": key, "q": {"kind": "column"}}
    variants = [
        {
            **http,
            "http": {"url": url, "body_template": body},
            "variable_mapping": {"q": column, "api_key": key},
        },
        {
            **http,
            "http": {
                "url": url,
                "protocol": "mcp_tool",
                "mcp_tool": {"tool": "find", "arguments": arguments},
            },
            "variable_mapping": {"q": column},
        },
        {
            **_variants(prompt)[0],
            "model_params": {"temperature": 0.2, "max_tokens": 9, "api_key": "plain-1"},
        },
    ]
    for variant in variants:
        experiment_id = _saved(auth_client, dataset, evaluator, variant)
        shown = call("get_experiment", experiment_id=experiment_id)
        assert "plain-1" not in json.dumps(shown, default=str)
        # The app edits these settings and sends them back: it gets them whole.
        app = auth_client.get(f"/model-hub/experiments/v2/{experiment_id}/").json()
        assert "plain-1" in json.dumps(app["result"])
        if shown["prompt_configs"]:
            params = shown["prompt_configs"][0]["model_params"]
            assert (params["temperature"], params["max_tokens"]) == (0.2, 9)
        else:
            source = shown["http_configs"][0]
            assert source["variable_mapping"]["q"] == column
            if source["http"].get("body_template"):
                assert '"q": "{{q}}"' in source["http"]["body_template"]
                assert '"token": "{{api_key}}"' in source["http"]["body_template"]


def test_a_recipe_without_credentials_is_shown_as_stored():
    # What the web app stores (harnessDefaults.js, recipeModel.js).
    recipe = {
        "name": "Claude Code",
        "sandbox": {"image": "acme-support-sandbox:1.4", "cpu": 2},
        "mcp_servers": [
            {
                "name": "crm",
                "transport": "stdio",
                "command": "npx -y @acme/crm-mcp",
                "url": None,
                "env_secret": "CRM_KEY",
                "tools": ["lookup"],
                "tool_count": 1,
                "from": "recipe",
            }
        ],
        "secrets": [{"name": "CRM_KEY"}],
        "user_sim": None,
        "limits": {"max_turns": 20, "max_cost_usd": 0.5},
    }
    assert _without_literal_credentials(recipe) == recipe


# Averages


def test_an_agent_reads_no_literal_credential_of_an_older_experiment(
    call, dataset, evaluator, prompt, auth_client
):
    """Its prompts are only inline. The settings of an evaluator can hold a header."""
    experiment_id = _saved(auth_client, dataset, evaluator, _variants(prompt)[0])
    experiment = ExperimentsTable.objects.get(id=experiment_id)
    metric = experiment.user_eval_template_ids.get()
    mapping = metric.config.get("mapping")
    metric.config = {
        **metric.config,
        "config": {
            "url": "https://check.example/run",
            "headers": {"Authorization": "Bearer plain-1"},
        },
    }
    metric.save(update_fields=["config"])
    shown = call("get_experiment", experiment_id=experiment_id)
    assert "plain-1" not in json.dumps(shown, default=str)
    settings = shown["user_eval_metrics"][0]["config"]
    assert settings["config"]["url"] == "https://check.example/run"
    assert settings["mapping"] == mapping

    older = ExperimentsTable.objects.create(
        name="older",
        dataset=dataset,
        user=experiment.user,
        prompt_config=[
            {
                "name": "short",
                "messages": [{"role": "user", "content": "Hi"}],
                "model": ["gpt-4o"],
                "configuration": {},
                "model_params": {"gpt-4o": {"api_key": "plain-1", "temperature": 0.2}},
            }
        ],
    )
    shown = call("get_experiment", experiment_id=str(older.id))
    assert "plain-1" not in json.dumps(shown, default=str)
    assert "0.2" in json.dumps(shown["inline_prompt_configs"])
    # The app and REST callers send these settings back, so they get them whole.
    for experiment_id in (experiment.id, older.id):
        app = auth_client.get(f"/model-hub/experiments/v2/{experiment_id}/").json()
        assert "plain-1" in json.dumps(app["result"])


def _score(experiment, variant_name, values, metric_index=0):
    """Give the variant's evaluator column one cell per row; None is a failed one."""
    variant = ExperimentDatasetTable.objects.get(
        experiment=experiment, name=variant_name
    )
    column = variant.columns.filter(
        source=SourceChoices.EXPERIMENT_EVALUATION.value
    ).order_by("created_at")[metric_index]
    rows = Row.objects.filter(dataset=experiment.snapshot_dataset).order_by("order")
    Cell.objects.filter(column=column).delete()
    for row, value in zip(rows, values, strict=True):
        Cell.objects.create(
            dataset=experiment.snapshot_dataset,
            column=column,
            row=row,
            value=value or "",
            status=(CellStatus.PASS if value else CellStatus.ERROR).value,
        )


def _stats(experiment, user, organization, workspace, *, agent):
    request = APIRequestFactory().get("/")
    request.organization, request.workspace = organization, workspace
    request.mcp_response = agent
    force_authenticate(request, user=user)
    response = ExperimentStatsV2View.as_view()(request, experiment_id=experiment.id)
    assert response.status_code == 200, response.data
    return response.data["result"]


def test_an_agent_sees_how_many_rows_an_average_is_made_of(
    call, dataset, evaluator, prompt, user, organization, workspace
):
    created = call("create_experiment", **_body(dataset, evaluator, _variants(prompt)))
    experiment = ExperimentsTable.objects.get(id=created["experiment_id"])
    _score(experiment, "v3-gpt-4o", ["Passed", "Passed", "Passed", "Failed"])
    _score(experiment, "v4-gpt-4o", ["Passed", None, None, None])

    for_agent = _stats(experiment, user, organization, workspace, agent=True)
    v3, v4 = sorted(
        for_agent["table_data"], key=lambda row: row["experiment_dataset_name"]
    )
    assert (v3["Correctness"], v4["Correctness"]) == (75.0, 100.0)
    assert (v3["rows"], v3["scored_rows"]) == (4, {"Correctness": 4})
    assert (v4["rows"], v4["scored_rows"]) == (4, {"Correctness": 1})
    assert "dataset_id" not in v3 and v3["variant_id"]

    # The web app keeps its table.
    for_app = _stats(experiment, user, organization, workspace, agent=False)
    assert for_app["column_config"] == for_agent["column_config"]
    assert not {"rows", "scored_rows", "variant_id"} & set(for_app["table_data"][0])
    assert for_app["table_data"][0]["dataset_id"]


def test_scores_without_an_average_are_not_called_unscored(
    call, dataset, prompt, user, organization, workspace
):
    evaluator = _evaluator(organization, workspace)
    created = call("create_experiment", **_body(dataset, evaluator, _variants(prompt)))
    experiment = ExperimentsTable.objects.get(id=created["experiment_id"])
    # A composite evaluator has no output type of its own.
    evaluator.template_type, evaluator.config = "composite", {}
    evaluator.save(update_fields=["template_type", "config"])
    _score(experiment, "v3-gpt-4o", ["0.8000", "0.8000", "0.8000", "All good"])

    row = next(
        row
        for row in _stats(experiment, user, organization, workspace, agent=True)[
            "table_data"
        ]
        if row["experiment_dataset_name"] == "v3-gpt-4o"
    )
    assert "Correctness" not in row["scored_rows"]


def test_an_evaluator_that_answers_in_words_has_no_average_for_an_agent(
    call, dataset, prompt, user, organization, workspace
):
    evaluator = _evaluator(
        organization, workspace, output="choices", choices=["Billing", "Refund"]
    )
    created = call("create_experiment", **_body(dataset, evaluator, _variants(prompt)))
    experiment = ExperimentsTable.objects.get(id=created["experiment_id"])
    _score(experiment, "v3-gpt-4o", ["Billing", "Refund", "Billing", None])

    row = next(
        row
        for row in _stats(experiment, user, organization, workspace, agent=True)[
            "table_data"
        ]
        if row["experiment_dataset_name"] == "v3-gpt-4o"
    )
    assert row["Correctness"] is None
    assert row["scored_rows"] == {"Correctness": 3}


def _first_variant(call, dataset, prompt, evaluator, values):
    created = call("create_experiment", **_body(dataset, evaluator, _variants(prompt)))
    experiment = ExperimentsTable.objects.get(id=created["experiment_id"])
    _score(experiment, "v3-gpt-4o", values)
    return experiment


def _v3(table):
    return next(row for row in table if row["experiment_dataset_name"] == "v3-gpt-4o")


LABELS = {"1": 0, "2": 0.25, "3": 0.5, "4": 0.75, "5": 1}
WORDS = {"good": 1, "partly": 0.5, "bad": 0}
SCALE = {"output": "choices", "choices": list(LABELS)}


@pytest.mark.parametrize(
    ("config", "values", "average", "scored"),
    [
        # A label with a score: the runner saves both.
        (
            {**SCALE, "choice_scores": LABELS},
            ["{'score': 0.75, 'choice': '4'}"] * 4,
            75.0,
            {"Correctness": 4},
        ),
        (
            {"output": "choices", "choices": list(WORDS), "choice_scores": WORDS},
            [
                "{'score': 1.0, 'choice': 'good'}",
                "{'score': 0.0, 'choice': 'bad'}",
                "{'score': 0.5, 'choice': 'partly'}",
                None,
            ],
            50.0,
            {"Correctness": 3},
        ),
        # A composite evaluator names no output; a row without a score has a text.
        ({"output": None}, ["0.8000", "0.6000", "No child ran.", None], 70.0, 2),
        ({"output": None}, ["No child ran."] * 4, None, {}),
        # Numbers without scores keep their own scale, as the tool text says.
        (SCALE, ["['4']", "['5']", "['4']", "['5']"], 4.5, {"Correctness": 4}),
        # A number that is only a label is no score.
        (SCALE, ["4", "5", "4", "5"], None, {}),
    ],
    ids=["numbers", "words", "composite", "no-score", "own-scale", "plain-label"],
)
def test_an_agent_gets_the_average_of_the_saved_scores(
    call,
    dataset,
    prompt,
    user,
    organization,
    workspace,
    config,
    values,
    average,
    scored,
):
    evaluator = _evaluator(organization, workspace, **config)
    experiment = _first_variant(call, dataset, prompt, evaluator, values)
    row = _v3(
        _stats(experiment, user, organization, workspace, agent=True)["table_data"]
    )
    assert row["Correctness"] == average
    if isinstance(scored, int):
        scored = {"Correctness": scored}
    assert row["scored_rows"] == scored


def test_an_experiment_from_before_snapshots_is_explained_too(
    call, dataset, prompt, user, organization, workspace
):
    evaluator = _evaluator(
        organization, workspace, output="choices", choices=["Billing", "Refund"]
    )
    experiment = _first_variant(
        call, dataset, prompt, evaluator, ["Billing", "Refund", "Billing", None]
    )
    experiment.experiments_datasets.set(
        ExperimentDatasetTable.objects.filter(experiment=experiment)
    )
    ExperimentsTable.objects.filter(id=experiment.id).update(snapshot_dataset=None)

    row = _v3(
        _stats(experiment, user, organization, workspace, agent=True)["table_data"]
    )
    assert row["Correctness"] is None
    assert row["scored_rows"] == {"Correctness": 3}
    assert row["variant_id"] and "dataset_id" not in row

    for_app = _v3(
        _stats(experiment, user, organization, workspace, agent=False)["table_data"]
    )
    assert for_app["Correctness"] == 100 and "scored_rows" not in for_app


# Lists and pages


def test_an_agent_gets_ten_runs_unless_it_asks_for_more(
    call, dataset, evaluator, prompt, auth_client
):
    created = call("create_experiment", **_body(dataset, evaluator, _variants(prompt)))
    experiment_id = created["experiment_id"]
    with patch(
        "model_hub.services.results_catalog.experiment_runs_detail",
        return_value={
            "runs": [],
            "runs_total": 0,
            "runs_has_more": False,
            "runs_next": None,
        },
    ) as page:
        call("get_experiment", experiment_id=experiment_id)
        call("get_experiment", experiment_id=experiment_id, limit=50)
        auth_client.get(f"/model-hub/experiments/v2/{experiment_id}/")
    assert [sent.kwargs["limit"] for sent in page.call_args_list] == [10, 50, 500]


def test_a_date_the_list_cannot_read_is_a_400(auth_client):
    answer = auth_client.get(
        "/model-hub/experiments/v2/list/", {"created_at": "2026-12-01"}
    )
    assert answer.status_code == 400
    assert "YYYY-MM-DD HH:MM:SS" in json.dumps(answer.json())
