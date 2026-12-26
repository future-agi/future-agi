"""The Results read serves the share of N/A answers per evaluation and orders
rows by a system column.

- agg=na_rate is a choice the read's query accepts. Each summary entry carries
  `n_na` (rows whose tries hold no assessed value and an evaluator-written
  "na" status) and `na_rate`: n_na over the rows the evaluator answered
  (assessed or N/A). A metric with an N/A row says `answers_na`.
- delta:<column>:<run>:asc|desc and score:<column>:<run>:asc|desc accept the
  system columns ops:latency, ops:cost and ops:tokens, and refuse any other
  key that is not a metric the run scores.
"""

import uuid

import pytest
from rest_framework.exceptions import ValidationError

from model_hub.serializers.dataset_results import DatasetResultsQuerySerializer
from model_hub.tests import test_results_launch_reads as reads
from model_hub.tests.test_results_delta_sort import (
    ids,
    measured_pair,
    ordered,
)

pytestmark = pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")


def test_the_query_accepts_the_na_rate_aggregate():
    query = DatasetResultsQuerySerializer(
        data={"runs": str(uuid.uuid4()), "agg": "na_rate"}
    )
    assert query.is_valid(), query.errors
    assert query.validated_data["agg"] == "na_rate"
    with pytest.raises(ValidationError):
        DatasetResultsQuerySerializer(
            data={"runs": str(uuid.uuid4()), "agg": "nope"}
        ).is_valid(raise_exception=True)


def na_record(run, example, binding):
    return reads.record(
        run,
        example,
        score_refs=[
            {
                "metric_id": str(binding.metric.id),
                "evaluator_version_id": str(binding.version.id),
                "status": "na",
            }
        ],
    )


@pytest.mark.django_db
def test_the_summary_serves_the_share_of_rows_answered_na(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 5)
    run, binding = reads.pinned_run(version, examples, user, "numeric", True)
    other, _ = reads.pinned_run(version, examples, user, "numeric", True)
    # Run: two assessed rows, one N/A row (a share of 1 in 3), two unassessed.
    reads.score_record(run, examples[0], binding, 1)
    reads.score_record(run, examples[1], binding, 0.5)
    na_record(run, examples[2], binding)
    reads.record(run, examples[3])
    reads.record(run, examples[4])
    # Other run: every row assessed, so nothing is N/A.
    for example in examples:
        reads.score_record(other, example, binding, 1)
    summary = reads.result(
        reads.read(auth_client, dataset, runs=f"{run.id},{other.id}", baseline="none")
    )["summary"]
    metric = str(binding.metric.id)
    entry = summary["aggregates"][metric][str(run.id)]
    assert entry["n_na"] == 1
    assert entry["na_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert entry["n"] == 2 and entry["value"] == 0.75
    clean = summary["aggregates"][metric][str(other.id)]
    assert clean["n_na"] == 0 and clean["na_rate"] == 0
    (definition,) = [m for m in summary["metrics"] if m["key"] == metric]
    assert definition["answers_na"] is True


@pytest.mark.django_db
def test_a_metric_no_run_answered_na_does_not_say_it_answers_na(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run, binding = reads.pinned_run(version, examples, user, "numeric", True)
    for example in examples:
        reads.score_record(run, example, binding, 1)
    summary = reads.result(
        reads.read(auth_client, dataset, runs=str(run.id), baseline="none")
    )["summary"]
    (definition,) = [
        m for m in summary["metrics"] if m["key"] == str(binding.metric.id)
    ]
    assert not definition.get("answers_na")


@pytest.mark.django_db
def test_the_na_rate_aggregate_is_served_for_the_read(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run, binding = reads.pinned_run(version, examples, user, "numeric", True)
    reads.score_record(run, examples[0], binding, 1)
    na_record(run, examples[1], binding)
    summary = reads.result(
        reads.read(
            auth_client, dataset, runs=str(run.id), baseline="none", agg="na_rate"
        )
    )["summary"]
    assert summary["aggregates"][str(binding.metric.id)][str(run.id)]["na_rate"] == 0.5


# measured_pair gives the compared run a latency (30, 10, none, 30, 20) and a
# spend (.25, .5, .25, none, .75) per row.
@pytest.mark.django_db
def test_score_sorts_accept_the_system_columns(
    auth_client, organization, workspace, user
):
    dataset, examples, base, run, _ = measured_pair(organization, workspace, user)
    query = {"runs": f"{base.id},{run.id}", "baseline": "none"}
    # Lowest first; a row with an unknown value last, equal values in order.
    assert ordered(
        auth_client, dataset, **query, sort=f"score:ops:latency:{run.id}:asc"
    ) == ids(examples, [1, 4, 0, 3, 2])
    assert ordered(
        auth_client, dataset, **query, sort=f"score:ops:latency:{run.id}:desc"
    ) == ids(examples, [0, 3, 4, 1, 2])
    assert ordered(
        auth_client, dataset, **query, sort=f"score:ops:cost:{run.id}:asc"
    ) == ids(examples, [0, 2, 1, 4, 3])


@pytest.mark.django_db
def test_delta_sorts_accept_the_system_columns(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 4)
    base, binding = reads.pinned_run(version, examples, user, "numeric", True)
    run, _ = reads.pinned_run(version, examples, user, "numeric", True)
    # Latency of the baseline and the run per row: +10, -20, +5, unknown.
    pairs = [(10, 20), (50, 30), (5, 10), (None, 7)]
    for example, (before, after) in zip(examples, pairs, strict=True):
        reads.score_record(base, example, binding, 1, latency_ms=before)
        reads.score_record(run, example, binding, 1, latency_ms=after)
    query = {"runs": f"{base.id},{run.id}", "baseline": str(base.id)}
    # Lower is better, so a rise in latency is a drop: the worst row first.
    assert ordered(
        auth_client, dataset, **query, sort=f"delta:ops:latency:{run.id}:asc"
    ) == ids(examples, [0, 2, 1, 3])
    assert ordered(
        auth_client, dataset, **query, sort=f"delta:ops:latency:{run.id}:desc"
    ) == ids(examples, [1, 2, 0, 3])


@pytest.mark.django_db
def test_system_column_sorts_still_refuse_what_the_selection_does_not_hold(
    auth_client, organization, workspace, user
):
    dataset, _, base, run, _ = measured_pair(organization, workspace, user)
    elsewhere = uuid.uuid4()
    refused = {
        f"score:ops:latency:{elsewhere}:asc": "The sort names a run that is not in this selection",
        f"delta:ops:latency:{run.id}:asc": "The sort needs a baseline run to compare with",
        f"score:ops:nothing:{run.id}:asc": "The sort names a metric these runs do not score",
        f"variance:ops:latency:{run.id}": "The sort names a metric these runs do not score",
    }
    for sort, text in refused.items():
        response = reads.read(
            auth_client, dataset, runs=f"{base.id},{run.id}", baseline="none", sort=sort
        )
        assert response.status_code == 400, (sort, response.content)
        assert text in response.content.decode(), sort
