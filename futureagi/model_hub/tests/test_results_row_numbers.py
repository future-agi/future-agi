"""Results, Matrix, Paths and the CSV name a row by its number in the dataset.

The experiments are made through the endpoint the wizard uses and finished by the
recorder the worker uses. A dataset names its rows by their stored order, from 1.
"""

import csv
import io
import json
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.develop_dataset import Row
from model_hub.models.experiments import ExperimentRunItem, ExperimentsTable
from model_hub.models.native_experiment_runs import NativeExampleBinding
from model_hub.services.result_row_order import in_dataset_order
from model_hub.services.run_paths import _row_labels
from model_hub.tests import test_carry_over_create as helpers
from model_hub.tests.test_results_launch_reads import read, result, run_for, seed

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

dataset = helpers.dataset  # Rows 1 to 3: q-0, q-1 and q-2.
evaluator = helpers.evaluator


@pytest.fixture
def big(dataset):
    """Rows 1 to 12: an example's id never sorts them so by chance."""
    for order in range(3, 12):
        helpers._add_row(dataset, order, input=f"q-{order}", expected=f"a-{order}")
    return dataset


def _run(client, dataset, prompt_version, evaluator, rows=None):
    settings = helpers._settings(
        dataset,
        [helpers._prompt(prompt_version)],
        [helpers._metric(evaluator, dataset)],
        **({"row_ids": [str(row.id) for row in rows]} if rows else {}),
    )
    response, _ = helpers._create(client, settings)
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(
        id=response.data["result"]["experiment_id"]
    )
    (run,) = helpers._runs(experiment)
    helpers._finish(dataset, run)
    return run


def _rows(client, dataset, run, **query):
    query = {"runs": str(run.id), "baseline": "none", **query}
    return result(read(client, dataset, **query))["rows"]


def _numbers(client, dataset, run, **query):
    """[(the row's input, its number)] as the page lists them."""
    return [
        (row["inputs"]["input"], int(row["row_label"]))
        for row in _rows(client, dataset, run, **query)
    ]


def _expected(*orders):
    return [(f"q-{order}", order + 1) for order in orders]


def test_every_results_view_numbers_the_rows_as_the_dataset_does(
    auth_client, big, prompt_version, evaluator
):
    run = _run(auth_client, big, prompt_version, evaluator)

    assert _numbers(auth_client, big, run) == _expected(*range(12))
    grid = _rows(auth_client, big, run)
    assert [row["row_order"] for row in grid] == list(range(12))
    # The page names a Matrix row by `n`.
    matrix = _rows(auth_client, big, run, shape="matrix")
    assert [(row["n"], row["label"]) for row in matrix] == [
        (number, str(number)) for number in range(1, 13)
    ]
    labels = {row["example_id"]: row["row_label"] for row in grid}
    assert _row_labels(run) == labels
    # A page starts where the one before it ended.
    pages = [
        _numbers(auth_client, big, run, page=page, page_size=5) for page in range(3)
    ]
    assert [len(page) for page in pages] == [5, 5, 2]
    assert sum(pages, []) == _expected(*range(12))
    file = read(
        auth_client, big, runs=str(run.id), baseline="none", export="csv"
    ).content.decode("utf-8-sig")
    written = [line["row_label"] for line in csv.DictReader(io.StringIO(file))]
    assert written == [str(number) for number in range(1, 13)]


def test_a_run_on_some_rows_keeps_their_numbers(
    auth_client, big, prompt_version, evaluator
):
    rows = {row.order: row for row in Row.objects.filter(dataset=big)}
    run = _run(
        auth_client, big, prompt_version, evaluator, [rows[10], rows[2], rows[6]]
    )

    assert _numbers(auth_client, big, run) == _expected(2, 6, 10)
    matrix = _rows(auth_client, big, run, shape="matrix")
    assert [row["n"] for row in matrix] == [3, 7, 11]
    assert _numbers(auth_client, big, run, sort="-order") == _expected(10, 6, 2)
    filtered = json.dumps(
        [{"type": "rows", "ids": [_rows(auth_client, big, run)[2]["example_id"]]}]
    )
    assert _numbers(auth_client, big, run, filters=filtered) == _expected(10)
    # A formula means the number the page shows.
    filtered = json.dumps([{"type": "expression", "expr": "row = 7"}])
    assert _numbers(auth_client, big, run, filters=filtered) == _expected(6)


@pytest.mark.parametrize("sampled", [True, False])
def test_the_preview_of_an_evaluation_version_names_the_rows_so_too(
    auth_client, big, prompt_version, evaluator, sampled
):
    """The 'Row N' of 'See changes': the rows a version would score differently."""
    rows = {row.order: row for row in Row.objects.filter(dataset=big)}
    run = _run(auth_client, big, prompt_version, evaluator, [rows[10], rows[2]])
    labels = {
        row["example_id"]: int(row["row_label"]) for row in _rows(auth_client, big, run)
    }
    # Both rows passed. The version fails them: scored anew, or by its pass bar.
    fails = (
        {
            "_default_stored_evaluator": lambda *_: (
                lambda **_: {"status": "assessed", "value": 0.0}
            )
        }
        if sampled
        else {"pinned_score_passes": lambda *_: False}
    )

    with patch.multiple("model_hub.services.eval_version_impact", **fails):
        response = auth_client.get(
            f"/model-hub/eval-templates/{evaluator.id}/versions/1/preview/",
            {"run_id": str(run.id), **({"sample_size": 20} if sampled else {})},
        )

    assert response.status_code == 200, response.data
    preview = response.json()["result"]
    assert preview["would_flip_rows"] == [3, 11]
    assert [labels[example] for example in preview["would_flip"]] == [3, 11]
    if sampled:
        assert {
            score["example_id"]: score["row_number"]
            for score in preview["sampled_scores"]
        } == labels


def test_a_row_deleted_later_keeps_its_number_and_the_others_theirs(
    auth_client, big, prompt_version, evaluator
):
    run = _run(auth_client, big, prompt_version, evaluator)
    Row.objects.filter(dataset=big, order__in=[0, 4]).update(deleted=True)

    assert _numbers(auth_client, big, run) == _expected(*range(12))


def test_an_older_run_without_a_snapshot_reads_the_rows_own_order(
    organization, workspace, user, big
):
    version_of_big, _ = _version(big)
    examples = list(version_of_big.items.all())
    assert not NativeExampleBinding.objects.filter(version_item__in=examples).exists()
    Row.objects.filter(dataset=big, order=3).update(deleted=True)

    placed = in_dataset_order(version_of_big.id, examples)

    assert [(e.input["values"], place) for e, place in placed] == [
        (f"q-{order}", order) for order in range(12)
    ]


def _version(dataset):
    """A version with the dataset's rows, as a run made outside an experiment has."""
    from model_hub.services.dataset_version_service import (
        DatasetVersionItemInput,
        create_dataset_version,
    )

    rows = list(Row.objects.filter(dataset=dataset).order_by("-order"))
    return create_dataset_version(
        dataset=dataset,
        created_by=dataset.user,
        items=[
            DatasetVersionItemInput(
                legacy_row_id=row.id,
                input={"values": f"q-{row.order}"},
                metadata={"order": "third"},  # A customer's own word is no number.
            )
            for row in rows
        ],
    ), rows


def test_rows_with_one_order_are_counted_so_that_a_number_names_one_row(big):
    Row.objects.filter(dataset=big).update(order=0)
    version, _ = _version(big)

    placed = in_dataset_order(version.id, list(version.items.all()))

    assert [place for _, place in placed] == list(range(12))


def test_uploaded_examples_without_a_dataset_row_are_counted(
    auth_client, organization, workspace, user
):
    uploaded, version, examples = seed(organization, workspace, user, 9)
    run = run_for(version, examples)

    rows = _rows(auth_client, uploaded, run)

    assert [r["row_label"] for r in rows] == [str(i + 1) for i in range(9)]
    assert [r["example_id"] for r in rows] == [str(e.example_id) for e in examples]


def test_the_numbers_cost_no_query_per_row(auth_client, big, prompt_version, evaluator):
    few = _run(
        auth_client,
        big,
        prompt_version,
        evaluator,
        list(Row.objects.filter(dataset=big, order__lt=2)),
    )
    many = _run(auth_client, big, prompt_version, evaluator)
    counts = []
    for run in (few, few, many):
        with CaptureQueriesContext(connection) as queries:
            _rows(auth_client, big, run)
        counts.append(len(queries))
    assert counts[1] == counts[2]
    assert ExperimentRunItem.objects.filter(run=many).count() == 12
    assert DatasetVersionItem.objects.filter(
        dataset_version=many.dataset_version
    ).exists()
