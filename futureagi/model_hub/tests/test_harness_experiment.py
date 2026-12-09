"""An Agent harness experiment is created, kept, and recorded into.

The harness runs in the user's own environment. The experiment keeps the
recipe it was given, and the harness records each row through an external run
created for that experiment. Another workspace can do neither.
"""

import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.tests.test_http_experiment_source import tenants  # noqa: F401

pytestmark = [pytest.mark.django_db]

CREATE = "/model-hub/experiments/v2/"
HARNESS = {
    "name": "Claude Code",
    "model": "claude-sonnet-4-5",
    "sandbox": None,
    "mcp_servers": [],
    "user_sim": None,
    "limits": {"max_turns": 30, "timeout_s": 600, "max_cost_usd": 0.5},
    "instructions": "Be brief.",
    "secrets": [],
}


def entry(**changes):
    body = {
        "target_type": "harness",
        "name": "Support harness",
        "harness_config": dict(HARNESS),
    }
    body.update(changes)
    return body


def create(actor, name, *entries):
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate

    dataset = actor["exp"]["dataset"]
    evaluator = EvalTemplate.no_workspace_objects.create(
        name=f"harness-check-{uuid.uuid4().hex[:8]}",
        organization=actor["org"],
        workspace=actor["workspace"],
        owner=OwnerChoices.USER.value,
        criteria="Evaluate {{output}}",
        config={"output": "score", "eval_type_id": "Equals"},
    )
    body = {
        "name": name,
        "dataset_id": str(dataset.pk),
        "prompt_config": list(entries),
        "user_eval_metrics": [
            {
                "template_id": str(evaluator.pk),
                "name": evaluator.name,
                "config": {"mapping": {"output": "output"}},
            }
        ],
    }
    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow",
        return_value="admitted",
    ):
        return actor["client"].post(CREATE, body, format="json"), dataset


def test_a_harness_experiment_is_created_and_keeps_its_recipe(tenants):  # noqa: F811
    actor = tenants["a"]

    response, dataset = create(actor, "Harness run", entry())

    assert response.status_code == 200, response.content
    experiment = ExperimentsTable.no_workspace_objects.get(
        dataset=dataset, name="Harness run"
    )
    (variant,) = experiment.experiment_datasets.all()
    assert variant.legacy_prompt_config["target_type"] == "harness"
    assert variant.legacy_prompt_config["harness_config"] == HARNESS
    assert not hasattr(variant, "prompt_config")
    assert not hasattr(variant, "agent_config")


def test_the_experiment_reads_its_harness_back(tenants):  # noqa: F811
    actor = tenants["a"]
    response, dataset = create(actor, "Harness readback", entry())
    assert response.status_code == 200, response.content
    experiment = ExperimentsTable.no_workspace_objects.get(
        dataset=dataset, name="Harness readback"
    )

    detail = actor["client"].get(f"{CREATE}{experiment.id}/")

    assert detail.status_code == 200, detail.content
    (shown,) = detail.json()["result"]["harness_configs"]
    assert shown["target_type"] == "harness"
    assert shown["harness_config"]["model"] == "claude-sonnet-4-5"


@pytest.mark.parametrize(
    "bad",
    [
        {"harness_config": {**HARNESS, "shell": "rm -rf /"}},
        {"harness_config": {**HARNESS, "limits": {"max_turns": 0}}},
        {"harness_config": "not an object"},
        {"model": "stray-model"},
    ],
)
def test_a_harness_entry_with_unknown_or_bad_settings_is_refused(tenants, bad):  # noqa: F811
    actor = tenants["a"]

    response, dataset = create(actor, "Refused harness", entry(**bad))

    assert response.status_code == 400, response.content
    assert not ExperimentsTable.no_workspace_objects.filter(
        dataset=dataset, name="Refused harness"
    ).exists()


def run_body(version, examples, experiment):
    return {
        "run_id": str(uuid.uuid4()),
        "dataset_version_id": str(version.id),
        "experiment_id": str(experiment.id),
        "expected_items": [
            {"example_id": str(example.example_id), "trial_number": 1}
            for example in examples
        ],
        "evaluator_metric_ids": [],
        "model_config": {"provider": "harness", "model": "claude-sonnet-4-5"},
        "metadata": {},
    }


@pytest.fixture
def harness_run(tenants):  # noqa: F811
    actor = tenants["a"]
    response, dataset = create(actor, "Recorded harness", entry())
    assert response.status_code == 200, response.content
    experiment = ExperimentsTable.no_workspace_objects.get(
        dataset=dataset, name="Recorded harness"
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version, input={"case": n}, expected={"answer": n}
        )
        for n in (1, 2)
    ]
    return actor, tenants["b"], experiment, version, examples


def test_rows_are_recorded_through_the_experiments_run(harness_run):
    actor, _other, experiment, version, examples = harness_run
    client = actor["client"]

    created = client.post(
        reverse("external-experiment-run-create"),
        run_body(version, examples, experiment),
        format="json",
    )
    assert created.status_code == 200, created.content
    run_id = created.json()["result"]["id"]
    items = [
        {
            "example_id": str(example.example_id),
            "trial_number": 1,
            "receipt_key": f"row-{index}",
            "status": "completed",
            "output": {"answer": str(example.input["case"])},
            "trace_id": f"trace-{index}",
            "root_span_id": f"span-{index}",
        }
        for index, example in enumerate(examples)
    ]
    recorded = client.post(
        reverse("external-experiment-run-results", kwargs={"run_id": run_id}),
        {"items": items},
        format="json",
    )

    assert recorded.status_code == 200, recorded.content
    run = ExperimentRun.no_workspace_objects.get(id=run_id)
    assert run.experiment_id == experiment.id
    assert run.status == "completed"
    assert run.items.count() == 2


def test_another_workspace_cannot_record_into_the_run(harness_run):
    actor, other, experiment, version, examples = harness_run
    created = actor["client"].post(
        reverse("external-experiment-run-create"),
        run_body(version, examples, experiment),
        format="json",
    )
    run_id = created.json()["result"]["id"]

    refused_create = other["client"].post(
        reverse("external-experiment-run-create"),
        run_body(version, examples, experiment),
        format="json",
    )
    refused_record = other["client"].post(
        reverse("external-experiment-run-results", kwargs={"run_id": run_id}),
        {
            "items": [
                {
                    "example_id": str(examples[0].example_id),
                    "trial_number": 1,
                    "receipt_key": "row-0",
                    "status": "completed",
                    "output": {"answer": "1"},
                }
            ]
        },
        format="json",
    )

    assert refused_create.status_code == 404, refused_create.content
    assert refused_record.status_code == 404, refused_record.content
    assert not ExperimentRun.no_workspace_objects.get(id=run_id).items.exists()
