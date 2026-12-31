"""An uploaded run lists its rows in the dataset's row order, not by example id.

Example ids are random UUIDs. Here they run against the dataset's row order, so
a read that sorts by example id shows the dataset's last row as "Row 1".
"""

import csv
import io
import uuid

import pytest
from django.urls import reverse

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_read import list_items
from model_hub.services.experiment_run_traces import list_run_traces
from model_hub.services.experiment_run_writes import build_example_lookup

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

ROWS = 5
QUESTIONS = [f"question {n}" for n in range(1, ROWS + 1)]


def _example_id(place):
    """A later row gets a smaller id."""
    return uuid.UUID(int=(ROWS - place) << 64 | uuid.uuid4().int >> 64)


def _seed(organization, workspace, user, *, with_rows=True, trials=1):
    dataset = Dataset.no_workspace_objects.create(
        name="Row order",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem(
            dataset_version=version,
            example_id=_example_id(place),
            input={"question": question},
            legacy_row=(
                Row.no_workspace_objects.create(dataset=dataset, order=place)
                if with_rows
                else None
            ),
        )
        for place, question in enumerate(QUESTIONS)
    ]
    # With dataset rows, the version's items are saved in another order.
    DatasetVersionItem.no_workspace_objects.bulk_create(
        examples[::-1] if with_rows else examples
    )
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        expected_items=[
            (example.example_id, trial)
            for example in examples
            for trial in range(1, trials + 1)
        ],
        metadata={"name": "uploaded"},
    )
    ExperimentRunItem.no_workspace_objects.bulk_create(
        ExperimentRunItem(
            run=run,
            example_id=example.example_id,
            trial_number=trial,
            status="failed" if place % 2 else "completed",
            output={"text": f"Echo: {QUESTIONS[place]}"},
            trace_id=uuid.uuid4().hex,
        )
        for place, example in reversed(list(enumerate(examples)))
        for trial in range(trials, 0, -1)
    )
    ExperimentRun.no_workspace_objects.filter(pk=run.id).update(status="completed")
    run.refresh_from_db()
    ids = [str(example.example_id) for example in examples]
    assert ids == sorted(ids, reverse=True)
    return dataset, run, ids


def _listed(page):
    return [(str(item["example_id"]), item["trial_number"]) for item in page.items]


@pytest.mark.parametrize("with_rows", [True, False])
def test_every_run_read_lists_row_one_first(
    auth_client, organization, workspace, user, with_rows
):
    dataset, run, ids = _seed(organization, workspace, user, with_rows=with_rows)

    assert [example for example, _ in _listed(list_items(run))] == ids
    traces = list_run_traces(run, project_ids=[])
    assert [row["example_id"] for row in traces.not_joined] == ids
    lookup = build_example_lookup(run.dataset_version_id)
    assert lookup["ordered_example_ids"] == ids

    # The table of the run's page: "Row 1" is the dataset's first row.
    url = reverse("dataset-results", kwargs={"dataset_id": dataset.id})
    query = {"runs": str(run.id), "baseline": "none"}
    seen = []
    for page in range(3):
        response = auth_client.get(url, {**query, "page": page, "page_size": 2})
        assert response.status_code == 200, response.content
        seen += response.json()["result"]["rows"]
    assert [(row["row_label"], row["inputs"]["question"]) for row in seen] == [
        (str(number), question) for number, question in enumerate(QUESTIONS, 1)
    ]
    assert [row["row_order"] for row in seen] == list(range(ROWS))
    assert [row["results"][str(run.id)]["output"]["text"] for row in seen] == [
        f"Echo: {question}" for question in QUESTIONS
    ]

    newest_first = auth_client.get(url, {**query, "sort": "-order"})
    rows = newest_first.json()["result"]["rows"]
    assert [row["example_id"] for row in rows] == ids[::-1]

    export = auth_client.get(url, {**query, "export": "csv"})
    lines = csv.DictReader(io.StringIO(export.content.decode(), newline=""))
    assert [line["example_id"] for line in lines] == ids


def test_item_pages_neither_repeat_nor_skip_a_trial(organization, workspace, user):
    _, run, ids = _seed(organization, workspace, user, trials=2)
    expected = [(example, trial) for example in ids for trial in (1, 2)]

    seen = []
    for offset in range(0, len(expected), 3):
        page = list_items(run, limit=3, offset=offset)
        assert page.total == len(expected)
        assert page.has_more is (offset + 3 < len(expected))
        seen += _listed(page)
    assert seen == expected

    failed = list_items(run, statuses=["failed"])
    assert _listed(failed) == [
        (example, trial) for example in ids[1::2] for trial in (1, 2)
    ]


def test_an_item_whose_example_left_the_version_is_listed_last(
    organization, workspace, user
):
    _, run, ids = _seed(organization, workspace, user)
    DatasetVersionItem.no_workspace_objects.filter(
        dataset_version_id=run.dataset_version_id, example_id=ids[0]
    ).update(deleted=True)

    assert [example for example, _ in _listed(list_items(run))] == ids[1:] + ids[:1]
