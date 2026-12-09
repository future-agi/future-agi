"""Get started does not count a quick test as the user's first experiment.

Try on one row runs on a hidden host experiment that no list shows, so it
does not complete the experiment step either.
"""

import pytest

from accounts.views.user import get_user_checks
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable


@pytest.fixture
def dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Checks",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


@pytest.mark.django_db
def test_a_quick_test_alone_does_not_complete_the_experiment_step(user, dataset):
    ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        user=user,
        name="Quick test 1a2b",
        run_metadata={"kind": "quick_test"},
    )
    assert get_user_checks(user)["experiment"] is False


@pytest.mark.django_db
def test_a_visible_experiment_completes_the_experiment_step(user, dataset):
    ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Visible experiment"
    )
    assert get_user_checks(user)["experiment"] is True
