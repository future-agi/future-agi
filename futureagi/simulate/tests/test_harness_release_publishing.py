"""Publishing an organization environment release and installing it by version."""

import hashlib
import uuid

import pytest
from django.core.exceptions import ValidationError

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from simulate.models import HarnessEnvironmentInstall, HarnessEnvironmentRelease
from simulate.tests.test_harness_catalogue import _system_release_context
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-releases/publishing/"


def _release(organization, name="support-desk", seed=None):
    digest = "sha256:" + hashlib.sha256((seed or uuid.uuid4().hex).encode()).hexdigest()
    with _system_release_context(organization):
        return HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            digest=digest,
            name=name,
            object_key=f"harness-releases/test/{digest[7:]}.tar.gz",
            manifest={"name": name, "digest": digest},
            tools=[],
            policy={"rules": []},
        )


def _member(organization, workspace, level):
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={"role": OrganizationRoles.MEMBER, "level": level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": "Workspace Member",
            "level": level,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return member


def _client(user, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


@pytest.fixture
def member_client(user, workspace):
    client = _client(_member(user.organization, workspace, Level.MEMBER), workspace)
    yield client
    client.stop_workspace_injection()


def test_owner_publishes(auth_client, user):
    release = _release(user.organization)
    response = auth_client.post(
        BASE + "publish/", {"release_id": str(release.id)}, format="json"
    )
    assert response.status_code == 200, response.content
    assert response.json()["visibility"] == "org"
    assert response.json()["version"] == 1
    release.refresh_from_db()
    assert release.visibility == "org" and release.published_by_id == user.id


def test_member_cannot_publish(member_client, user):
    release = _release(user.organization)
    response = member_client.post(
        BASE + "publish/", {"release_id": str(release.id)}, format="json"
    )
    assert response.status_code == 403
    release.refresh_from_db()
    assert release.visibility == "private"


def test_published_release_is_immutable(auth_client, user):
    release = _release(user.organization)
    auth_client.post(BASE + "publish/", {"release_id": str(release.id)}, format="json")
    again = auth_client.post(
        BASE + "publish/", {"release_id": str(release.id)}, format="json"
    )
    assert again.status_code == 409
    release.refresh_from_db()
    release.manifest = {"changed": True}
    with pytest.raises(ValidationError):
        release.save()
    release.refresh_from_db()
    release.visibility = "private"
    with pytest.raises(ValidationError):
        release.save()


def test_system_release_refused(auth_client):
    system = _release(None)
    response = auth_client.post(
        BASE + "publish/", {"release_id": str(system.id)}, format="json"
    )
    assert response.status_code == 400
    system.refresh_from_db()
    assert system.visibility == "private" and system.published_at is None
    system.visibility = "org"
    with pytest.raises(ValidationError):
        system.save()


def test_list_versions(auth_client, member_client, user):
    first, second, third = (_release(user.organization) for _ in range(3))
    _release(user.organization, name="other")
    for release in (first, second):
        auth_client.post(
            BASE + "publish/", {"release_id": str(release.id)}, format="json"
        )
    owner_view = auth_client.get(BASE + "versions/", {"name": "support-desk"}).json()
    assert [(one["version"], one["published"]) for one in owner_view["results"]] == [
        (1, True),
        (2, True),
        (3, False),
    ]
    member_view = member_client.get(BASE + "versions/", {"name": "support-desk"})
    assert member_view.status_code == 200
    assert [one["release_id"] for one in member_view.json()["results"]] == [
        str(first.id),
        str(second.id),
    ]


def test_install_versions_side_by_side(auth_client, member_client, user, workspace):
    first, second = _release(user.organization), _release(user.organization)
    for release in (first, second):
        auth_client.post(
            BASE + "publish/", {"release_id": str(release.id)}, format="json"
        )
    one = member_client.post(
        BASE + "install/", {"name": "support-desk", "version": 1}, format="json"
    )
    assert one.status_code == 201, one.content
    assert one.json()["release_id"] == str(first.id)
    two = member_client.post(
        BASE + "install/", {"name": "support-desk", "version": 2}, format="json"
    )
    assert two.status_code == 201
    assert two.json()["release_id"] == str(second.id)
    repeat = member_client.post(
        BASE + "install/", {"name": "support-desk", "version": 1}, format="json"
    )
    assert repeat.status_code == 200
    installs = member_client.get(BASE + "installs/", {"name": "support-desk"}).json()
    assert [(one["version"], one["release_id"]) for one in installs["results"]] == [
        (1, str(first.id)),
        (2, str(second.id)),
    ]
    assert (
        HarnessEnvironmentInstall.no_workspace_objects.filter(
            workspace=workspace
        ).count()
        == 2
    )


def test_unpublished_version_cannot_be_installed(member_client, user):
    _release(user.organization)
    response = member_client.post(
        BASE + "install/", {"name": "support-desk", "version": 1}, format="json"
    )
    assert response.status_code == 404


def test_other_organization_refused(auth_client, user):
    release = _release(user.organization)
    auth_client.post(BASE + "publish/", {"release_id": str(release.id)}, format="json")

    other_org = Organization.objects.create(name="Other Organization")
    outsider = User.objects.create_user(
        email=f"outsider-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Outsider",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=outsider,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    other_workspace = Workspace.objects.create(
        name="Other",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=outsider,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=outsider,
        workspace=other_workspace,
        defaults={"role": "Workspace Owner", "level": Level.OWNER, "is_active": True},
    )
    client = _client(outsider, other_workspace)
    try:
        assert (
            client.post(
                BASE + "publish/", {"release_id": str(release.id)}, format="json"
            ).status_code
            == 404
        )
        assert (
            client.get(BASE + "versions/", {"name": "support-desk"}).json()["results"]
            == []
        )
        assert (
            client.post(
                BASE + "install/", {"name": "support-desk", "version": 1}, format="json"
            ).status_code
            == 404
        )
        assert client.get(BASE + "installs/").json()["results"] == []
    finally:
        client.stop_workspace_injection()
    assert not HarnessEnvironmentInstall.no_workspace_objects.exists()


def test_installed_versions_expose_runnable_suites_side_by_side(
    auth_client, member_client, user, workspace
):
    from simulate.models import HarnessSuiteRelease
    from simulate.services.harness_releases import visible_suite

    first, second = _release(user.organization), _release(user.organization)
    suite_v1 = HarnessSuiteRelease.no_workspace_objects.create(
        organization=user.organization,
        digest="sha256:" + hashlib.sha256(b"suite-v1").hexdigest(),
        name="support-desk_base",
        environment=first,
        object_key="harness-releases/test/suite-v1.tar.gz",
        manifest={
            "name": "support-desk_base",
            "scenarios": [{"key": "c1", "origin": "base"}],
        },
        personas=[],
    )
    suite_v2 = HarnessSuiteRelease.no_workspace_objects.create(
        organization=user.organization,
        digest="sha256:" + hashlib.sha256(b"suite-v2").hexdigest(),
        name="support-desk_base",
        environment=second,
        object_key="harness-releases/test/suite-v2.tar.gz",
        manifest={
            "name": "support-desk_base",
            "scenarios": [
                {"key": "c1", "origin": "base"},
                {"key": "c2", "origin": "base"},
            ],
        },
        personas=[],
    )
    for release in (first, second):
        auth_client.post(
            BASE + "publish/", {"release_id": str(release.id)}, format="json"
        )
    res1 = member_client.post(
        BASE + "install/", {"name": "support-desk", "version": 1}, format="json"
    )
    res2 = member_client.post(
        BASE + "install/", {"name": "support-desk", "version": 2}, format="json"
    )
    assert res1.status_code == 201 and res2.status_code == 201
    assert res1.json()["can_run"] is True
    assert res1.json()["release"]["suites"][0]["id"] == str(suite_v1.id)
    assert res2.json()["release"]["suites"][0]["id"] == str(suite_v2.id)

    installs = member_client.get(BASE + "installs/", {"name": "support-desk"}).json()[
        "results"
    ]
    assert [
        (row["version"], row["can_run"], row["release"]["suites"][0]["scenario_count"])
        for row in installs
    ] == [
        (1, True, 1),
        (2, True, 2),
    ]
    assert visible_suite(user.organization, suite_v1.id).id == suite_v1.id
    assert visible_suite(user.organization, suite_v2.id).id == suite_v2.id
