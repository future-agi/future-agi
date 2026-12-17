"""The dataset baseline pin (GET/PUT/DELETE datasets/{id}/baseline/) through
the real view: pin, replace, refuse, unpin, tenant scope and write access."""

import uuid

import pytest
from django.urls import reverse
from rest_framework import status

from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import DatasetBaseline, ExperimentRun
from model_hub.tests.test_results_launch_reads import run_for, seed

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

EMPTY = {"baseline_run_id": None, "label": None, "pinned_by": None, "pinned_at": None}


def _url(dataset):
    return reverse("dataset-baseline", kwargs={"dataset_id": dataset.id})


def _put(client, dataset, run_id, **extra):
    return client.put(_url(dataset), {"run_id": str(run_id), **extra}, format="json")


def test_pin_replace_refuse_and_unpin_round_trip(
    auth_client, organization, workspace, user
):
    dataset, version, examples = seed(organization, workspace, user)
    first = run_for(version, examples, ordinal=1)
    failed = run_for(version, examples, ordinal=2, status="failed")
    partial = run_for(version, examples, ordinal=3, status="partial")

    unpinned = auth_client.get(_url(dataset))
    assert unpinned.status_code == status.HTTP_200_OK, unpinned.content
    assert unpinned.json()["result"] == EMPTY

    pinned = _put(auth_client, dataset, first.id)
    assert pinned.status_code == status.HTTP_200_OK, pinned.content
    body = pinned.json()["result"]
    assert body["baseline_run_id"] == str(first.id)
    assert body["label"] == "#1"
    assert body["pinned_by"] in {getattr(user, "name", "") or user.email, user.email}
    assert body["pinned_at"] is not None
    assert auth_client.get(_url(dataset)).json()["result"] == body

    replaced = _put(auth_client, dataset, partial.id)
    assert replaced.status_code == status.HTTP_200_OK, replaced.content
    assert replaced.json()["result"]["label"] == "#3"
    assert DatasetBaseline.all_objects.filter(dataset=dataset).count() == 1

    refused = _put(auth_client, dataset, failed.id)
    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert "failed" in refused.content.decode()
    assert auth_client.get(_url(dataset)).json()["result"]["baseline_run_id"] == str(
        partial.id
    )

    removed = auth_client.delete(_url(dataset))
    assert removed.status_code == status.HTTP_200_OK, removed.content
    assert removed.json()["result"] == EMPTY
    assert auth_client.get(_url(dataset)).json()["result"] == EMPTY
    assert auth_client.delete(_url(dataset)).status_code == status.HTTP_200_OK

    again = _put(auth_client, dataset, first.id)
    assert again.status_code == status.HTTP_200_OK, again.content
    assert DatasetBaseline.all_objects.filter(dataset=dataset).count() == 1


def test_runs_that_cannot_be_pinned(auth_client, organization, workspace, user):
    dataset, version, examples = seed(organization, workspace, user)
    draft = run_for(version, examples, ordinal=1, status="draft")
    sample = run_for(version, examples, ordinal=2)
    sample.metadata = {**sample.metadata, "non_final": True}
    sample.save(update_fields=["metadata"])
    _, other_version, other_examples = seed(organization, workspace, user)
    elsewhere = run_for(other_version, other_examples)

    assert _put(auth_client, dataset, draft.id).status_code == status.HTTP_409_CONFLICT
    non_final = _put(auth_client, dataset, sample.id)
    assert non_final.status_code == status.HTTP_409_CONFLICT
    assert "non-final" in non_final.content.decode()
    assert (
        _put(auth_client, dataset, elsewhere.id).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        _put(auth_client, dataset, uuid.uuid4()).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        _put(auth_client, dataset, elsewhere.id, extra=1).status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert not DatasetBaseline.all_objects.filter(
        dataset=dataset, deleted=False
    ).exists()


def test_a_deleted_pinned_run_reads_as_no_baseline(
    auth_client, organization, workspace, user
):
    dataset, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    assert _put(auth_client, dataset, run.id).status_code == status.HTTP_200_OK
    ExperimentRun.no_workspace_objects.filter(id=run.id).update(deleted=True)
    assert auth_client.get(_url(dataset)).json()["result"] == EMPTY
    assert _put(auth_client, dataset, run.id).status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize(
    "hidden_by", ["organization", "workspace", "deleted", "missing"]
)
def test_a_dataset_outside_the_caller_scope_is_404_for_every_method(
    auth_client, organization, workspace, user, hidden_by
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    dataset, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    if hidden_by == "organization":
        other = Organization.objects.create(name="other-baseline-org")
        Dataset.no_workspace_objects.filter(id=dataset.id).update(organization=other)
    elif hidden_by == "workspace":
        other = Workspace.no_workspace_objects.create(
            name="other-baseline-workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        Dataset.no_workspace_objects.filter(id=dataset.id).update(workspace=other)
    elif hidden_by == "deleted":
        Dataset.no_workspace_objects.filter(id=dataset.id).update(deleted=True)
    else:
        dataset = Dataset(id=uuid.uuid4())
    read = auth_client.get(_url(dataset))
    assert read.status_code == status.HTTP_404_NOT_FOUND
    assert str(run.id) not in read.content.decode()
    assert _put(auth_client, dataset, run.id).status_code == status.HTTP_404_NOT_FOUND
    assert auth_client.delete(_url(dataset)).status_code == status.HTTP_404_NOT_FOUND
    assert not DatasetBaseline.all_objects.filter(run=run).exists()


def test_a_viewer_reads_the_pin_but_cannot_change_it(
    auth_client, organization, workspace, user
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    dataset, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    assert _put(auth_client, dataset, run.id).status_code == status.HTTP_200_OK
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=Level.VIEWER, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(level=Level.WORKSPACE_VIEWER, role="workspace_viewer")
    read = auth_client.get(_url(dataset))
    assert read.status_code == status.HTTP_200_OK, read.content
    assert read.json()["result"]["baseline_run_id"] == str(run.id)
    assert _put(auth_client, dataset, run.id).status_code == status.HTTP_403_FORBIDDEN
    assert auth_client.delete(_url(dataset)).status_code == status.HTTP_403_FORBIDDEN
    assert auth_client.get(_url(dataset)).json()["result"]["baseline_run_id"] == str(
        run.id
    )


def test_unauthenticated_baseline_calls_are_refused(
    api_client, organization, workspace, user
):
    dataset, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    assert api_client.get(_url(dataset)).status_code in (401, 403)
    assert _put(api_client, dataset, run.id).status_code in (401, 403)
    assert api_client.delete(_url(dataset)).status_code in (401, 403)
    assert not DatasetBaseline.all_objects.filter(dataset=dataset).exists()
