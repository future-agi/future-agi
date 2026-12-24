"""The sandbox harness provider answers only for its caller's jobs.

One sandbox server is shared by every organization and workspace on an
install, and its job list is not scoped. The platform records which
organization and workspace created each job and lists, reads, cancels and
adjusts only those.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import HarnessEnvironmentCredentials
from simulate.services.harness_credentials import save_environment_credentials
from simulate.services.harness_provider import SandboxHarnessProvider

CLIENT = "simulate.services.harness_sandbox.HarnessSandboxClient"


def _server_job(job_id):
    return {"job": {"job_id": job_id}, "status": {"stage": "running"}}


def _request(user, organization, workspace, **data):
    return SimpleNamespace(
        user=user,
        organization=organization,
        workspace=workspace,
        validated_data=data,
        validated_query_data={},
    )


@pytest.fixture
def tenants(db, user, organization, workspace):
    second_workspace = Workspace.objects.create(
        name="Second", organization=organization, is_active=True, created_by=user
    )
    other_organization = Organization.objects.create(name="Other Organization")
    other_workspace = Workspace.objects.create(
        name="Other", organization=other_organization, is_active=True, created_by=user
    )
    owners = {
        "job-a": (organization, workspace),
        "job-b": (organization, second_workspace),
        "job-c": (other_organization, other_workspace),
    }
    for job_id, (owner, owner_workspace) in owners.items():
        save_environment_credentials(
            job_id,
            environment_values={},
            secret_refs={},
            organization=owner,
            workspace=owner_workspace,
        )
    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        second_workspace=second_workspace,
        other_organization=other_organization,
        other_workspace=other_workspace,
    )


@pytest.mark.django_db
def test_each_tenant_lists_only_its_own_jobs(user, tenants):
    server_list = [_server_job(job_id) for job_id in ("job-a", "job-b", "job-c")]
    server_list.append(_server_job("job-without-a-record"))
    provider = SandboxHarnessProvider()
    scopes = {
        "job-a": (tenants.organization, tenants.workspace),
        "job-b": (tenants.organization, tenants.second_workspace),
        "job-c": (tenants.other_organization, tenants.other_workspace),
    }

    for expected, (organization, workspace) in scopes.items():
        with patch(f"{CLIENT}.list_jobs", return_value=server_list):
            response = provider.list(_request(user, organization, workspace))

        assert response.status_code == 200
        assert [job["job"]["job_id"] for job in response.data] == [expected]


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["retrieve", "cancel"])
def test_another_tenant_s_job_is_not_found(user, tenants, action):
    provider = SandboxHarnessProvider()
    request = _request(user, tenants.organization, tenants.workspace)

    with (
        patch(f"{CLIENT}.get") as get,
        patch(f"{CLIENT}.cancel") as cancel,
    ):
        other_org = getattr(provider, action)(request, "job-c")
        other_workspace = getattr(provider, action)(request, "job-b")

    assert other_org.status_code == other_workspace.status_code == 404
    get.assert_not_called()
    cancel.assert_not_called()


@pytest.mark.django_db
def test_another_tenant_s_job_cannot_be_adjusted(user, tenants):
    provider = SandboxHarnessProvider()
    request = _request(user, tenants.organization, tenants.workspace)

    with patch(f"{CLIENT}.adjust") as adjust:
        response = provider.adjust(request, "job-c")

    assert response.status_code == 404
    adjust.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["retrieve", "cancel"])
def test_the_caller_s_own_job_is_forwarded(user, tenants, action):
    provider = SandboxHarnessProvider()
    request = _request(user, tenants.organization, tenants.workspace)
    answer = _server_job("job-a")

    with (
        patch(f"{CLIENT}.get", return_value=answer) as get,
        patch(f"{CLIENT}.cancel", return_value=answer) as cancel,
    ):
        response = getattr(provider, action)(request, "job-a")

    assert response.status_code == 200
    assert response.data == answer
    assert (get if action == "retrieve" else cancel).call_args.args == ("job-a",)


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_creating_a_job_records_its_organization_and_workspace(user, workspace):
    from simulate.tests.test_harness_provider import _v1_payload

    client = APIClient()
    client.force_authenticate(user=user)

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="a" * 40,
        ),
        patch(f"{CLIENT}.submit", return_value=_server_job("job-new")),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/", _v1_payload(), format="json"
        )

    assert response.status_code == 202, response.content
    record = HarnessEnvironmentCredentials.no_workspace_objects.get(
        harness_job_id="job-new"
    )
    assert record.organization_id == user.organization_id
