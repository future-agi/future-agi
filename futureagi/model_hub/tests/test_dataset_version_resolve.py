from datetime import timedelta
from urllib.parse import quote

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionTag
from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")


@pytest.fixture
def resolve_dataset(organization, workspace, user):
    return Dataset.objects.create(
        name="Resolve dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def _url(dataset):
    return reverse("dataset-version-resolve", kwargs={"dataset_id": dataset.id})


def _version_at(dataset, when, **extra):
    version = DatasetVersion.objects.create(dataset=dataset, **extra)
    DatasetVersion.all_objects.filter(id=version.id).update(created_at=when)
    return version


def _tag(dataset, version, name):
    return DatasetVersionTag.objects.update_or_create(
        dataset=dataset, name=name, defaults={"version": version}
    )[0]


@pytest.mark.django_db
def test_resolve_by_tag_follows_tag_moves(auth_client, resolve_dataset):
    first = DatasetVersion.objects.create(dataset=resolve_dataset)
    second = DatasetVersion.objects.create(dataset=resolve_dataset)
    _tag(resolve_dataset, first, "prod")

    response = auth_client.get(_url(resolve_dataset), {"tag": "prod"})
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["version"]["id"] == str(first.id)

    _tag(resolve_dataset, second, "prod")
    response = auth_client.get(_url(resolve_dataset), {"tag": "prod"})
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["version"]["id"] == str(second.id)


@pytest.mark.django_db
def test_resolve_as_of_returns_latest_version_at_or_before_time(
    auth_client, resolve_dataset
):
    base = timezone.now() - timedelta(days=10)
    early = _version_at(resolve_dataset, base)
    middle = _version_at(resolve_dataset, base + timedelta(days=2))
    late = _version_at(resolve_dataset, base + timedelta(days=5))

    def resolve(moment):
        return auth_client.get(_url(resolve_dataset), {"as_of": moment.isoformat()})

    response = resolve(base + timedelta(days=3))
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["version"]["id"] == str(middle.id)

    exact = resolve(base + timedelta(days=2))
    assert exact.json()["result"]["version"]["id"] == str(middle.id)

    assert resolve(base + timedelta(days=9)).json()["result"]["version"]["id"] == str(
        late.id
    )
    assert resolve(base).json()["result"]["version"]["id"] == str(early.id)
    assert resolve(base - timedelta(seconds=1)).status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_resolve_requires_exactly_one_param(auth_client, resolve_dataset):
    version = DatasetVersion.objects.create(dataset=resolve_dataset)
    _tag(resolve_dataset, version, "prod")
    moment = quote(timezone.now().isoformat())

    neither = auth_client.get(_url(resolve_dataset))
    both = auth_client.get(f"{_url(resolve_dataset)}?tag=prod&as_of={moment}")

    assert neither.status_code == status.HTTP_400_BAD_REQUEST
    assert both.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_resolve_unknown_tag_is_404(auth_client, resolve_dataset):
    DatasetVersion.objects.create(dataset=resolve_dataset)

    response = auth_client.get(_url(resolve_dataset), {"tag": "missing"})

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_resolve_excludes_deleted_versions(auth_client, resolve_dataset):
    base = timezone.now() - timedelta(days=4)
    kept = _version_at(resolve_dataset, base)
    removed = _version_at(resolve_dataset, base + timedelta(days=1), deleted=True)
    _tag(resolve_dataset, removed, "gone")

    as_of = auth_client.get(
        _url(resolve_dataset), {"as_of": (base + timedelta(days=2)).isoformat()}
    )
    by_tag = auth_client.get(_url(resolve_dataset), {"tag": "gone"})

    assert as_of.status_code == status.HTTP_200_OK
    assert as_of.json()["result"]["version"]["id"] == str(kept.id)
    assert by_tag.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
@pytest.mark.parametrize("hidden_by", ["organization", "workspace"])
def test_resolve_other_workspace_dataset_is_404(
    auth_client, organization, user, hidden_by
):
    other_organization = (
        Organization.objects.create(name="Other resolve organization")
        if hidden_by == "organization"
        else organization
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other resolve workspace",
        organization=other_organization,
        created_by=user,
        is_default=False,
    )
    hidden = Dataset.no_workspace_objects.create(
        name="Hidden resolve dataset",
        organization=other_organization,
        workspace=other_workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=hidden)
    DatasetVersionTag.objects.create(dataset=hidden, version=version, name="prod")

    by_tag = auth_client.get(_url(hidden), {"tag": "prod"})
    as_of = auth_client.get(_url(hidden), {"as_of": timezone.now().isoformat()})

    for response in (by_tag, as_of):
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert str(version.id) not in str(response.data)


@pytest.mark.django_db
@pytest.mark.parametrize("capture", ["native-snapshot-v1", "http-append-v1"])
def test_resolve_as_of_skips_run_capture_versions(
    auth_client, resolve_dataset, capture
):
    base = timezone.now() - timedelta(days=6)
    saved = _version_at(resolve_dataset, base)
    _version_at(
        resolve_dataset, base + timedelta(days=1), metadata={"capture": capture}
    )

    response = auth_client.get(
        _url(resolve_dataset), {"as_of": (base + timedelta(days=2)).isoformat()}
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["version"]["id"] == str(saved.id)


@pytest.mark.django_db
def test_resolve_as_of_with_only_capture_versions_is_404(auth_client, resolve_dataset):
    base = timezone.now() - timedelta(days=3)
    _version_at(resolve_dataset, base, metadata={"capture": "native-snapshot-v1"})

    response = auth_client.get(
        _url(resolve_dataset), {"as_of": (base + timedelta(days=1)).isoformat()}
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_resolve_tag_still_returns_a_tagged_capture_version(
    auth_client, resolve_dataset
):
    captured = DatasetVersion.objects.create(
        dataset=resolve_dataset, metadata={"capture": "native-snapshot-v1"}
    )
    _tag(resolve_dataset, captured, "pinned")

    response = auth_client.get(_url(resolve_dataset), {"tag": "pinned"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["version"]["id"] == str(captured.id)


@pytest.mark.django_db
@pytest.mark.parametrize("spelling", ["PROD", "  prod  ", " Prod"])
def test_resolve_tag_ignores_case_and_padding(auth_client, resolve_dataset, spelling):
    version = DatasetVersion.objects.create(dataset=resolve_dataset)
    _tag(resolve_dataset, version, "prod")

    response = auth_client.get(_url(resolve_dataset), {"tag": spelling})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["version"]["id"] == str(version.id)
