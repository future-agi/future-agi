"""CSV download returns only the caller's own dataset when names repeat."""

import csv
import io
import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


def make_reviews_dataset(organization, workspace, marker):
    dataset = Dataset.no_workspace_objects.create(
        name="reviews", organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        dataset=dataset,
        name="marker",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=column, row=row, value=marker)
    return dataset


def make_second_member():
    second_org = Organization.objects.create(name="Second organization")
    second_user = User.objects.create_user(
        email=f"second-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Second User",
        organization=second_org,
        organization_role=OrganizationRoles.OWNER,
    )
    second_workspace = Workspace.objects.create(
        name="Second workspace",
        organization=second_org,
        is_default=True,
        is_active=True,
        created_by=second_user,
    )
    return second_org, second_user, second_workspace


def download(client, dataset):
    return client.get(f"/model-hub/develops/{dataset.id}/download_dataset/")


def csv_rows(response):
    content = b"".join(response.streaming_content).decode()
    return list(csv.reader(io.StringIO(content)))


def test_same_name_datasets_download_only_own_rows(
    auth_client, organization, workspace
):
    dataset_a = make_reviews_dataset(organization, workspace, "only-A")
    second_org, second_user, second_workspace = make_second_member()
    dataset_b = make_reviews_dataset(second_org, second_workspace, "only-B")
    client_b = WorkspaceAwareAPIClient()
    client_b.force_authenticate(user=second_user)
    client_b.set_workspace(second_workspace)

    response_a = download(auth_client, dataset_a)
    response_b = download(client_b, dataset_b)
    repeat_b = download(client_b, dataset_b)

    assert response_a.status_code == 200
    assert csv_rows(response_a) == [["marker"], ["only-A"]]
    assert response_b.status_code == 200
    assert csv_rows(response_b) == [["marker"], ["only-B"]]
    assert repeat_b.status_code == 200
    assert csv_rows(repeat_b) == [["marker"], ["only-B"]]
    assert download(auth_client, dataset_b).status_code == 404
    assert download(client_b, dataset_a).status_code == 404


def test_download_without_bound_workspace_stays_in_own_organization(
    user, organization, workspace
):
    own_dataset = make_reviews_dataset(organization, workspace, "only-A")
    second_org, _second_user, second_workspace = make_second_member()
    other_dataset = make_reviews_dataset(second_org, second_workspace, "only-B")
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)

    from unittest.mock import patch

    from model_hub.views.develop_dataset import DownloadDatasetView

    original_initial = DownloadDatasetView.initial

    def _bind_org_without_workspace(view_self, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return original_initial(view_self, request, *args, **kwargs)

    with patch.object(DownloadDatasetView, "initial", _bind_org_without_workspace):
        own_response = download(client, own_dataset)
        other_response = download(client, other_dataset)

    assert own_response.status_code == 200
    assert csv_rows(own_response) == [["marker"], ["only-A"]]
    assert other_response.status_code == 404
    assert b"only-B" not in other_response.content
