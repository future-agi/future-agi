"""Edit experiment: the expected-answers column, named as the edit form names it."""

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import Column
from model_hub.models.experiments import ExperimentsTable
from model_hub.tests.test_carry_over_create import (
    CREATE,
    START,
    _column,
    _create,
    _finish,
    _metric,
    _prompt,
    _runs,
    _settings,
    dataset,  # noqa: F401
    evaluator,  # noqa: F401
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def experiment(auth_client, dataset, prompt_version, evaluator):  # noqa: F811
    response, _ = _create(
        auth_client,
        _settings(
            dataset,
            [_prompt(prompt_version)],
            [_metric(evaluator, dataset)],
            column_id=str(_column(dataset, "expected").id),
        ),
    )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(
        id=response.data["result"]["experiment_id"]
    )
    (run,) = _runs(experiment)
    _finish(dataset, run)
    experiment.status = StatusType.COMPLETED.value
    experiment.save(update_fields=["status"])
    return experiment


def _save(client, experiment, **body):
    with patch(START, return_value="wf-edit") as start:
        response = client.put(f"{CREATE}{experiment.id}/", body, format="json")
    experiment.refresh_from_db()
    return response, start


def _copy(experiment, column):
    return Column.objects.get(
        dataset_id=experiment.snapshot_dataset_id, source_id=str(column.id)
    )


def test_the_detail_names_the_dataset_column_the_form_lists(
    auth_client,
    dataset,  # noqa: F811
    experiment,
):
    detail = auth_client.get(f"{CREATE}{experiment.id}/").data["result"]
    expected = str(_column(dataset, "expected").id)
    assert detail["source_column_ids"][str(detail["column_id"])] == expected


def test_another_dataset_column_is_saved_as_the_experiments_own_copy(
    auth_client,
    dataset,  # noqa: F811
    experiment,
):
    picked = _column(dataset, "input")

    saved, _ = _save(auth_client, experiment, column_id=str(picked.id))

    assert saved.status_code == 200, saved.data
    assert experiment.column == _copy(experiment, picked)


def test_the_unchanged_column_scores_nothing_again(
    auth_client,
    dataset,  # noqa: F811
    experiment,
):
    before = experiment.column_id

    saved, start = _save(
        auth_client, experiment, column_id=str(_column(dataset, "expected").id)
    )

    assert saved.status_code == 200, saved.data
    assert experiment.column_id == before
    start.assert_not_called()


def test_no_reference_column_clears_it(auth_client, experiment):
    saved, start = _save(auth_client, experiment, column_id=None)

    assert saved.status_code == 200, saved.data
    assert experiment.column_id is None
    start.assert_not_called()


def test_a_column_of_another_dataset_is_refused(auth_client, experiment, user):
    stranger = Column.objects.create(
        name="elsewhere",
        dataset=experiment.dataset.__class__.objects.create(
            name="Another",
            organization=experiment.dataset.organization,
            workspace=experiment.dataset.workspace,
            user=user,
        ),
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    before = experiment.column_id

    for column_id in (stranger.id, uuid.uuid4()):
        refused, start = _save(auth_client, experiment, column_id=str(column_id))
        assert refused.status_code == 404, refused.data
        start.assert_not_called()
    assert experiment.column_id == before
