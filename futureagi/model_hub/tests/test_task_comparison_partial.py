"""Task comparison keeps unscored checks without hiding scored results."""

import uuid

import pytest

from model_hub.models.experiments import ExperimentRun
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from model_hub.tests.test_results_launch_reads import (
    pinned_run,
    record,
    score_record,
    seed,
)
from model_hub.tests.test_task_comparison import query, task_url

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

# (output type, score status, score value, expected pass flag)
PASS = ("pass_fail", "assessed", 1, True)
FAIL = ("pass_fail", "assessed", 0, False)
NO_THRESHOLD = ("percentage", "assessed", 0.75, None)
JUDGE_ERROR = ("pass_fail", "error", None, None)


def two_metric_run(version, example, user, first, second_type):
    second = create_or_reuse_external_metric(
        dataset=version.dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="fixture-second-check",
            output_type=second_type,
            source_hash="b" * 64,
        ),
    )
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        evaluator_metrics=[first.metric, second.metric],
        expected_items=[(example.example_id, 1)],
    )
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(status="completed")
    return run, second


@pytest.mark.parametrize("carried", [False, True], ids=["recorded", "carried"])
@pytest.mark.parametrize(
    "first_score, second_score, outcome, partial",
    [
        pytest.param(PASS, PASS, "pass", False, id="all-pass"),
        pytest.param(PASS, FAIL, "fail", False, id="scored-failure"),
        pytest.param(PASS, NO_THRESHOLD, "pass", True, id="pass-without-threshold"),
        pytest.param(NO_THRESHOLD, NO_THRESHOLD, "unknown", False, id="all-unscored"),
        pytest.param(PASS, JUDGE_ERROR, "pass", True, id="pass-with-judge-error"),
        pytest.param(FAIL, NO_THRESHOLD, "fail", True, id="fail-without-threshold"),
    ],
)
def test_task_trial_uses_scored_checks(
    auth_client,
    organization,
    workspace,
    user,
    first_score,
    second_score,
    outcome,
    partial,
    carried,
):
    dataset, version, examples = seed(organization, workspace, user, 1)
    example = examples[0]
    other, first = pinned_run(version, examples, user, output_type=first_score[0])
    score_record(other, example, first, first_score[2])
    run, second = two_metric_run(version, example, user, first, second_score[0])
    evidence = list(zip((first, second), (first_score, second_score), strict=True))
    record(
        run,
        example,
        metadata={"carried": True} if carried else {},
        score_refs=[
            {
                "metric_id": str(binding.metric.id),
                "evaluator_version_id": str(binding.version.id),
                "status": status,
                "value": value,
            }
            for binding, (_, status, value, _) in evidence
        ],
    )

    response = auth_client.get(task_url(dataset), query(run, other, example))
    assert response.status_code == 200, response.content
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    checks = {check["key"]: check for check in trial["checks"]}
    assert len(trial["checks"]) == 2
    for binding, (_, status, value, passed) in evidence:
        key = str(binding.metric.id)
        assert checks[key]["passed"] is passed
        assert checks[key]["score"] == value
        assert trial["scores"][key]["status"] == status

    if carried:
        assert trial["outcome"] == "carried"
        assert trial["carried_outcome"] == outcome
    else:
        assert trial["outcome"] == outcome
        assert "carried_outcome" not in trial

    if partial:
        assert trial["partial"] is True
        assert trial["scored_checks"] == 1
        assert trial["unscored_checks"] == 1
    else:
        assert {"partial", "scored_checks", "unscored_checks"}.isdisjoint(trial)
