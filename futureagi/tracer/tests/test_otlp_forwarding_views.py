"""Changing a project's OTLP forwarding destination must not carry the saved
(write-only) headers to the new host."""

import socket
import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache

from accounts.models import Organization, User
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.otlp_forwarding import ProjectOtlpForwarding
from tracer.views.otlp_forwarding import OTLP_DESTINATION_CHANGE_NEEDS_HEADERS_MESSAGE

PUBLIC_IP = "93.184.216.34"
URL_A = "https://vendor-a.example.com/v1/traces"
URL_B = "https://vendor-b.example.com/v1/traces"


@pytest.fixture(autouse=True)
def _public_dns():
    def fake(host, port, timeout):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]

    with patch("tracer.services.otlp_forwarding._getaddrinfo", side_effect=fake):
        yield


@pytest.fixture(autouse=True)
def _clear_rate_limit():
    cache.clear()
    yield
    cache.clear()


def _url(project):
    return f"/tracer/project/{project.id}/otlp-forwarding/"


def _put(client, project, url, **extra):
    body = {"endpoint_url": url, "enabled": True, "sampling_ratio": 1.0, **extra}
    return client.put(_url(project), body, format="json")


def _message(resp):
    body = resp.json()
    return body.get("error") or body.get("detail") or body.get("result")


def _row(project):
    return ProjectOtlpForwarding.all_objects.get(project=project)


def _saved_headers(project):
    blob = _row(project).headers_encrypted
    return CredentialManager.decrypt(bytes(blob)) if blob else {}


@pytest.fixture
def saved(auth_client, observe_project):
    resp = _put(
        auth_client,
        observe_project,
        URL_A,
        headers={"Authorization": "Bearer S"},
    )
    assert resp.status_code == 200, resp.content
    assert _result(resp)["has_headers"] is True
    return observe_project


def _result(resp):
    body = resp.json()
    return body.get("result", body)


@pytest.mark.django_db
@pytest.mark.api
class TestOtlpForwardingDestinationChange:
    def test_host_change_without_headers_is_refused(self, auth_client, saved):
        audits = AuditLog.objects.filter(
            action=AuditAction.OTLP_FORWARDING_CHANGED
        ).count()

        resp = _put(auth_client, saved, URL_B)

        assert resp.status_code == 400, resp.content
        assert _message(resp) == OTLP_DESTINATION_CHANGE_NEEDS_HEADERS_MESSAGE
        assert _row(saved).endpoint_url == URL_A
        assert _saved_headers(saved) == {"Authorization": "Bearer S"}
        assert (
            AuditLog.objects.filter(action=AuditAction.OTLP_FORWARDING_CHANGED).count()
            == audits
        )

    @pytest.mark.parametrize(
        "new_url",
        [
            "https://vendor-a.example.com:8443/v1/traces",
            "https://vendor-a.example.com/other",
            "https://vendor-a.example.com/v1/traces?x=1",
        ],
    )
    def test_port_path_or_query_change_is_refused(self, auth_client, saved, new_url):
        resp = _put(auth_client, saved, new_url)

        assert resp.status_code == 400, resp.content
        assert _message(resp) == OTLP_DESTINATION_CHANGE_NEEDS_HEADERS_MESSAGE
        assert _row(saved).endpoint_url == URL_A

    def test_host_change_with_new_headers_is_allowed(self, auth_client, saved):
        resp = _put(auth_client, saved, URL_B, headers={"Authorization": "Bearer T"})

        assert resp.status_code == 200, resp.content
        assert _row(saved).endpoint_url == URL_B
        assert _saved_headers(saved) == {"Authorization": "Bearer T"}

    def test_host_change_with_cleared_headers_is_allowed(self, auth_client, saved):
        resp = _put(auth_client, saved, URL_B, headers={})

        assert resp.status_code == 200, resp.content
        assert _result(resp)["has_headers"] is False
        assert _row(saved).headers_encrypted is None

    def test_same_destination_keeps_headers(self, auth_client, saved):
        same = "HTTPS://Vendor-A.Example.com:443/v1/traces/"

        resp = auth_client.put(
            _url(saved),
            {"endpoint_url": same, "enabled": False, "sampling_ratio": 0.5},
            format="json",
        )

        assert resp.status_code == 200, resp.content
        assert _result(resp)["has_headers"] is True
        assert _row(saved).enabled is False
        assert _saved_headers(saved) == {"Authorization": "Bearer S"}

    def test_first_save_without_headers_is_allowed(self, auth_client, observe_project):
        resp = _put(auth_client, observe_project, URL_B)

        assert resp.status_code == 200, resp.content
        assert _result(resp)["has_headers"] is False

    def test_soft_deleted_row_same_url_does_not_revive_headers(
        self, auth_client, saved
    ):
        _row(saved).delete()
        assert _row(saved).headers_encrypted

        resp = _put(auth_client, saved, URL_A)

        assert resp.status_code == 200, resp.content
        assert _result(resp)["has_headers"] is False
        assert _row(saved).headers_encrypted is None

    def test_soft_deleted_row_new_url_is_not_refused(self, auth_client, saved):
        _row(saved).delete()

        resp = _put(auth_client, saved, URL_B)

        assert resp.status_code == 200, resp.content
        assert _result(resp)["has_headers"] is False
        assert _row(saved).endpoint_url == URL_B

    def test_test_ping_after_refused_change_goes_to_original_host(
        self, auth_client, saved
    ):
        assert _put(auth_client, saved, URL_B).status_code == 400

        with patch(
            "tracer.services.otlp_forwarding._http_post", return_value=200
        ) as post:
            resp = auth_client.post(f"{_url(saved)}test/", {}, format="json")

        assert resp.status_code == 200, resp.content
        post.assert_called_once()
        assert post.call_args.kwargs["url"] == URL_A
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer S"


@pytest.fixture
def other_org_client(db):
    org = Organization.objects.create(name="Other Organization")
    other = User.objects.create_user(
        email=f"otlp-other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=other,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=other,
        workspace=workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.mark.django_db
@pytest.mark.api
def test_other_org_cannot_change_destination(other_org_client, saved):
    resp = _put(other_org_client, saved, URL_B, headers={"Authorization": "Bearer X"})

    assert resp.status_code == 404, resp.content
    assert _row(saved).endpoint_url == URL_A
    assert _saved_headers(saved) == {"Authorization": "Bearer S"}
