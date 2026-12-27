"""A design's or customization's releases stay in the workspace they were built in: another
workspace of the same organization neither lists them nor builds on them. System releases and
releases with no workspace are seen everywhere."""

import hashlib
import json
import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessJob,
)
from simulate.serializers.harness_job import HOSTED_AGENT_MODELS
from simulate.services import harness_designs, harness_releases
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

RELEASES = "/simulate/api/harness-releases/"


def _workspace(organization, owner, name):
    return Workspace.objects.create(
        name=name,
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=owner,
    )


def _member_of(organization, workspace):
    """A client for an organization Member who belongs to `workspace` only."""
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = APIClient()
    client.force_authenticate(user=member)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    return client


def _release(organization, letter, name):
    """A release registered outside any workspace: a system one, or an organization-wide one."""
    with harness_releases.owned_by_organization(organization):
        return _stored(organization, letter, name)


def _stored(organization, letter, name):
    environment = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        digest="sha256:" + letter * 64,
        name=name,
        object_key=f"releases/{name}",
        manifest={},
        tools=[],
        policy={},
    )
    return HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        digest="sha256:" + letter.upper() * 64,
        name=f"{name}_base",
        environment=environment,
        object_key=f"releases/{name}_base",
        manifest={"scenarios": []},
        personas=[],
    )


@pytest.fixture
def scoped(organization, user, settings, monkeypatch, tmp_path):
    from simulate.temporal import client

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"
    monkeypatch.setattr(
        client, "start_hosted_harness_gateway_workflow", lambda *args: None
    )
    first = _workspace(organization, user, "Workspace A")
    second = _workspace(organization, user, "Workspace B")
    return SimpleNamespace(
        a=first,
        b=second,
        designed=_designed(organization, first, tmp_path, monkeypatch),
        system=_release(None, "f", "prebuilt"),
        org_wide=_release(organization, "e", "org_wide"),
        in_a=_member_of(organization, first),
        in_b=_member_of(organization, second),
    )


def _designed(organization, workspace, output, monkeypatch):
    """The suite a design job in `workspace` sealed and registered."""
    monkeypatch.setattr(harness_releases, "_upload", lambda *args: None)
    environment, suite = _sealed(output)
    attempt = uuid.uuid4()
    (output / "result.json").write_text(
        json.dumps(
            {
                "attempt_id": str(attempt),
                "status": "completed",
                "environment": {"digest": environment},
                "suite": {"digest": suite},
            }
        )
    )
    # Only the fields registration reads; no job row is needed.
    job = cast(
        HostedHarnessJob,
        SimpleNamespace(
            organization=organization,
            organization_id=organization.id,
            workspace=workspace,
            workspace_id=workspace.id,
            payload={"metadata": {"design": {}}},
        ),
    )
    result, failure = harness_designs._register(job, output, attempt)
    assert failure is None, failure
    return HarnessSuiteRelease.no_workspace_objects.get(id=result["suite"]["id"])


def _environment_ids(client):
    response = client.get(RELEASES)
    assert response.status_code == 200, response.content
    return {row["id"] for row in response.json()["results"]}


def _not_found(response):
    assert response.status_code == 404, response.content
    assert b"release_not_found" in response.content


def test_another_workspace_does_not_list_a_designs_release(scoped):
    seen_in_b = _environment_ids(scoped.in_b)
    assert str(scoped.designed.environment_id) not in seen_in_b
    assert str(scoped.system.environment_id) in seen_in_b
    assert str(scoped.org_wide.environment_id) in seen_in_b

    seen_in_a = _environment_ids(scoped.in_a)
    assert str(scoped.designed.environment_id) in seen_in_a
    assert str(scoped.system.environment_id) in seen_in_a


def test_another_workspace_cannot_build_on_a_designs_suite(scoped):
    suite = str(scoped.designed.id)
    key = lambda: f"k-{uuid.uuid4()}"  # noqa: E731
    _not_found(
        scoped.in_b.post(
            "/simulate/api/harness-hosted-agents/",
            {
                "suite_id": suite,
                "name": "Peek",
                "instructions": "Answer.",
                "model": HOSTED_AGENT_MODELS[0],
                "idempotency_key": key(),
            },
            format="json",
        )
    )
    _not_found(
        scoped.in_b.post(
            "/simulate/api/harness-releases/fit/",
            {"suite_id": suite, "agent_version_id": str(uuid.uuid4())},
            format="json",
        )
    )
    _not_found(
        scoped.in_b.post(
            "/simulate/api/harness-releases/customize/",
            {
                "suite_id": suite,
                "name": "Peek",
                "change": "Show me",
                "idempotency_key": key(),
            },
            format="json",
        )
    )
    _not_found(
        scoped.in_b.post(
            "/simulate/api/harness-environment-designs/",
            {
                "name": "Peek",
                "requirements": "Show me",
                "template_suite_id": suite,
                "idempotency_key": key(),
            },
            format="json",
        )
    )


def test_its_own_workspace_and_system_releases_still_build(scoped):
    def customize(client, suite):
        return client.post(
            "/simulate/api/harness-releases/customize/",
            {
                "suite_id": str(suite.id),
                "name": "Copy",
                "change": "Refunds need a supervisor",
                "idempotency_key": f"k-{uuid.uuid4()}",
            },
            format="json",
        )

    response = customize(scoped.in_a, scoped.designed)
    assert response.status_code == 202, response.content
    job = HostedHarnessJob.no_workspace_objects.latest("created_at")
    assert job.workspace_id == scoped.a.id
    assert customize(scoped.in_b, scoped.system).status_code == 202
    assert customize(scoped.in_b, scoped.org_wide).status_code == 202


def _sealed(output):
    """A design output with a sealed environment and suite, as the builder writes it."""

    def manifest(directory, filename, schema, files, **fields):
        directory.mkdir(parents=True)
        document = {"schema_version": schema, "name": "desk", "files": [], **fields}
        for name, data in files.items():
            content = json.dumps(data).encode()
            (directory / name).write_bytes(content)
            document["files"].append(
                {
                    "path": name,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
        document["digest"] = harness_releases._release_digest(document)
        (directory / filename).write_text(json.dumps(document))
        return document["digest"]

    environment = manifest(
        output / "environment",
        "release.json",
        harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        {"tools.json": [{"name": "lookup_order"}], "policy.json": {"rules": []}},
    )
    suite = manifest(
        output / "suite",
        "suite.json",
        harness_releases.SUITE_RELEASE_SCHEMA,
        {
            "provision.json": {"personas": []},
            "proofs.json": {"runtime": {"engine": "postgres"}},
        },
        environment={"digest": environment},
        scenarios=[],
    )
    return environment, suite


def test_a_design_registers_its_releases_in_its_workspace(
    organization, user, tmp_path, monkeypatch
):
    first = _workspace(organization, user, "Workspace A")
    second = _workspace(organization, user, "Workspace B")

    registered = _designed(organization, first, tmp_path, monkeypatch)

    assert registered.workspace_id == first.id
    assert registered.environment.workspace_id == first.id
    with pytest.raises(harness_releases.HostedHarnessError) as refused:
        harness_releases.visible_suite(organization, registered.id, second)
    assert refused.value.code == "release_not_found"
    assert (
        harness_releases.visible_suite(organization, registered.id, first) == registered
    )


def _job(organization, workspace, **metadata):
    from django.utils import timezone

    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"k-{uuid.uuid4()}",
        request_digest="sha256:" + "0" * 64,
        schema_version="v1",
        payload={"metadata": metadata},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="summary",
        max_artifact_bytes=1,
        deadline_at=timezone.now(),
    )


def test_the_migration_puts_existing_design_releases_in_their_jobs_workspace(
    organization, user
):
    import importlib

    from django.apps import apps

    backfill = importlib.import_module(
        "simulate.migrations.0199_backfill_harness_release_workspace"
    )._backfill
    first = _workspace(organization, user, "Workspace A")
    second = _workspace(organization, user, "Workspace B")
    designed = _release(organization, "a", "designed")
    copied = _release(organization, "b", "copied")
    shared = _release(organization, "c", "shared")
    plain = _release(organization, "d", "plain")

    def design(suite):
        return {
            "environment": {"id": str(suite.environment_id)},
            "suite": {"id": str(suite.id)},
        }

    _job(organization, first, design_result=design(designed))
    _job(
        organization,
        second,
        customization_result={
            "environment_release_id": str(copied.environment_id),
            "suite_release_id": str(copied.id),
        },
    )
    _job(organization, first, design_result=design(shared))
    _job(organization, second, design_result=design(shared))

    backfill(apps, None)

    def workspace_of(suite):
        suite.refresh_from_db()
        suite.environment.refresh_from_db()
        assert suite.environment.workspace_id == suite.workspace_id
        return suite.workspace_id

    assert workspace_of(designed) == first.id
    assert workspace_of(copied) == second.id
    # Built from jobs in two workspaces, and never by a job: organization-wide.
    assert workspace_of(shared) is None
    assert workspace_of(plain) is None


def test_releases_from_before_the_backfill_are_usable_in_every_workspace_again(
    organization, user
):
    import importlib
    from datetime import timedelta

    from django.apps import apps
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder

    first = _workspace(organization, user, "Workspace A")
    second = _workspace(organization, user, "Workspace B")
    earlier = _release(organization, "a", "earlier")
    later = _release(organization, "b", "later")
    backfilled_at = (
        MigrationRecorder(connection)
        .migration_qs.get(
            app="simulate", name="0199_backfill_harness_release_workspace"
        )
        .applied
    )
    for suite, created_at in (
        (earlier, backfilled_at - timedelta(days=30)),
        (later, backfilled_at + timedelta(seconds=1)),
    ):
        for row in (suite, suite.environment):
            type(row).no_workspace_objects.filter(id=row.id).update(
                workspace=first, created_at=created_at
            )

    def seen_in(workspace):
        return {
            row["name"]
            for row in harness_releases.list_releases(organization, workspace)
        } & {"earlier", "later"}

    assert seen_in(second) == set()

    importlib.import_module(
        "simulate.migrations.0219_earlier_harness_releases_organization_wide"
    )._make_earlier_releases_organization_wide(
        apps, SimpleNamespace(connection=connection)
    )

    assert seen_in(first) == {"earlier", "later"}
    assert seen_in(second) == {"earlier"}
    assert harness_releases.visible_suite(organization, earlier.id, second) == earlier
    with pytest.raises(harness_releases.HostedHarnessError):
        harness_releases.visible_suite(organization, later.id, second)


def test_null_workspace_suite_over_scoped_environment_stays_hidden_in_other_workspace(
    organization, user
):
    first = _workspace(organization, user, "Workspace A")
    second = _workspace(organization, user, "Workspace B")
    suite = _release(organization, "e", "scoped-env-null-suite")
    # Simulate a legacy or composition-edit suite whose workspace is NULL while its
    # environment belongs to Workspace A.
    suite.environment.workspace = first
    suite.environment.save(update_fields=["workspace"])
    suite.workspace = None
    suite.save(update_fields=["workspace"])

    assert harness_releases.visible_suite(organization, suite.id, first).id == suite.id
    with pytest.raises(harness_releases.HostedHarnessError) as refused:
        harness_releases.visible_suite(organization, suite.id, second)
    assert refused.value.code == "release_not_found"


def test_shared_with_widens_cross_workspace_reseal_and_keeps_same_workspace_retry(
    organization, user
):
    first = _workspace(organization, user, "Workspace A")
    second = _workspace(organization, user, "Workspace B")
    suite = _release(organization, "f", "reseal-check")
    suite.environment.workspace = first
    suite.environment.save(update_fields=["workspace"])
    suite.workspace = first
    suite.save(update_fields=["workspace"])

    # Re-sealing inside the same workspace keeps workspace ownership unchanged.
    same_env = harness_releases._shared_with(suite.environment, first)
    same_suite = harness_releases._shared_with(suite, first)
    same_env.refresh_from_db()
    same_suite.refresh_from_db()
    assert same_env.workspace_id == first.id
    assert same_suite.workspace_id == first.id

    # Re-sealing an identical release from another workspace widens both rows to org-wide.
    shared_env = harness_releases._shared_with(suite.environment, second)
    shared_suite = harness_releases._shared_with(suite, second)
    shared_env.refresh_from_db()
    shared_suite.refresh_from_db()
    assert shared_env.workspace_id is None
    assert shared_suite.workspace_id is None
