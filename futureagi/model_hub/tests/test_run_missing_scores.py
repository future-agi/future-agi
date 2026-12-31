"""The runs list says how many scores a finished run is missing, and why.

A refused score is stored on the try with status "error" and the refusal's
text. The run itself stays completed, so without the count the list, the header
and the status showed a plain "Completed".
"""

import pytest

from model_hub.tests import test_results_launch_reads as reads

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

LIMIT = "Rate limit reached. Please try again later or upgrade your plan."


def score(binding, status, **fields):
    return {
        "metric_id": str(binding.metric.id),
        "evaluator_version_id": str(binding.version.id),
        "status": status,
        **fields,
    }


def listed(client, dataset, run):
    page = reads.result(reads.read(client, dataset, "dataset-results-runs"))
    return next(r for r in page["results"] if r["run_id"] == str(run.id))


def test_a_run_with_refused_scores_says_how_many_and_why(
    organization, workspace, user, auth_client
):
    dataset, version, examples = reads.seed(organization, workspace, user, 5)
    run, binding = reads.pinned_run(version, examples, user)
    refs = [
        score(binding, "error", explanation="Provider timeout"),
        score(binding, "error", explanation=LIMIT),
        score(binding, "error", explanation=LIMIT),
        # A row the evaluator had nothing to score on is not a missing score.
        score(binding, "not_assessed"),
        score(binding, "assessed", value=1),
    ]
    for example, ref in zip(examples, refs, strict=True):
        reads.record(run, example, score_refs=[ref])

    answer = listed(auth_client, dataset, run)

    assert answer["status"] == "completed"
    assert answer["progress"]["scores_failed"] == 3
    assert answer["progress"]["scores_failed_reason"] == LIMIT


@pytest.mark.parametrize(
    "stored", [{}, {"explanation": 'Traceback: File "/app/x.py", line 3'}]
)
def test_a_score_that_failed_otherwise_is_counted_and_its_raw_text_kept_back(
    organization, workspace, user, auth_client, stored
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run, binding = reads.pinned_run(version, examples, user)
    reads.record(run, examples[0], score_refs=[score(binding, "error", **stored)])

    progress = listed(auth_client, dataset, run)["progress"]

    assert (progress["scores_failed"], progress["scores_failed_reason"]) == (1, None)


def test_a_run_that_has_every_score_says_nothing(
    organization, workspace, user, auth_client
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run, binding = reads.pinned_run(version, examples, user)
    reads.record(run, examples[0], score_refs=[score(binding, "assessed", value=0)])
    # The answer itself failed: that try is an errored row, not a missing score.
    reads.record(
        run,
        examples[1],
        status="failed",
        error={"message": "boom"},
        score_refs=[score(binding, "error", explanation=LIMIT)],
    )

    assert "scores_failed" not in listed(auth_client, dataset, run)["progress"]
