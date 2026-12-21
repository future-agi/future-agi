"""The Results read serves the lowest and highest row value per evaluation.

- agg=lowest and agg=highest are choices the read's query accepts.
- Each summary entry carries `lowest` and `highest`: the smallest and largest
  assessed row value of the run, from the same rows as its mean and median.
  A run with no assessed row has neither (None), never a zero.
"""

import uuid

import pytest

from model_hub.serializers.dataset_results import DatasetResultsQuerySerializer
from model_hub.services.results_grid import highest, lowest
from model_hub.tests import test_results_launch_reads as reads

pytestmark = pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")


@pytest.mark.parametrize("agg", ["lowest", "highest"])
def test_the_query_accepts_the_lowest_and_highest_aggregates(agg):
    query = DatasetResultsQuerySerializer(data={"runs": str(uuid.uuid4()), "agg": agg})
    assert query.is_valid(), query.errors
    assert query.validated_data["agg"] == agg


def test_lowest_and_highest_read_finite_values_only():
    values = [0.5, None, float("nan"), 0, 1, float("inf"), "0.9"]
    assert lowest(values) == 0
    assert highest(values) == 1
    assert lowest([]) is None and highest([]) is None
    assert lowest([None, float("nan")]) is None
    assert highest([None, float("nan")]) is None


@pytest.mark.django_db
def test_the_summary_serves_the_lowest_and_highest_row_value(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 4)
    run, binding = reads.pinned_run(version, examples, user, "numeric", True)
    empty, _ = reads.pinned_run(version, examples, user, "numeric", True)
    # Three assessed rows (a zero among them) and one row with no score.
    reads.score_record(run, examples[0], binding, 0.5)
    reads.score_record(run, examples[1], binding, 0)
    reads.score_record(run, examples[2], binding, 0.75)
    reads.record(run, examples[3])
    for example in examples:
        reads.record(empty, example)
    summary = reads.result(
        reads.read(
            auth_client,
            dataset,
            runs=f"{run.id},{empty.id}",
            baseline="none",
            agg="lowest",
        )
    )["summary"]
    metric = str(binding.metric.id)
    entry = summary["aggregates"][metric][str(run.id)]
    assert entry["n"] == 3
    assert entry["lowest"] == 0
    assert entry["highest"] == 0.75
    assert entry["median"] == 0.5
    unscored = summary["aggregates"][metric][str(empty.id)]
    assert unscored["lowest"] is None and unscored["highest"] is None
