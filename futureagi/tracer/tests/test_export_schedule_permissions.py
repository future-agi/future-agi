"""Scheduled exports are changed only by an organization Owner or Admin, or an
Admin of the workspace. Every other member keeps read access. Each successful
change leaves an audit row that never holds a destination or credential value.
"""

import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework import serializers, status

from accounts.models import User
from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from integrations.permissions import INTEGRATION_ADMIN_MESSAGE
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.export_schedule import ExportSchedule
from tracer.models.project import Project
from tracer.tests.test_export_schedule import (  # noqa: F401
    credentials,
    export_project,
    schedule,
)

pytestmark = [pytest.mark.django_db, pytest.mark.api]

LIST_URL = "/tracer/export-schedules/"
ACTION = "tracer.export_schedule_changed"

ORG_ROLES = {
    Level.OWNER: OrganizationRoles.OWNER,
    Level.ADMIN: OrganizationRoles.ADMIN,
    Level.MEMBER: OrganizationRoles.MEMBER,
    Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
}
WORKSPACE_ROLES = {
    Level.WORKSPACE_ADMIN: OrganizationRoles.WORKSPACE_ADMIN,
    Level.WORKSPACE_MEMBER: OrganizationRoles.WORKSPACE_MEMBER,
    Level.WORKSPACE_VIEWER: OrganizationRoles.WORKSPACE_VIEWER,
}
SECRETS = ("export-test", "test-access", "test-secret", "amazonaws", "archive")


def _user_in(organization, workspace, org_level, workspace_level):
    user = User.objects.create_user(
        email=f"exp-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Export Role User",
        organization=organization,
        organization_role=ORG_ROLES[org_level],
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=ORG_ROLES[org_level],
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=WORKSPACE_ROLES[workspace_level],
        level=workspace_level,
        organization_membership=membership,
        is_active=True,
    )
    return user


@pytest.fixture
def make_client():
    clients = []

    def build(user, workspace):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.stop_workspace_injection()


@pytest.fixture
def roles(make_client, organization, workspace):
    def client_for(org_level, workspace_level):
        return make_client(
            _user_in(organization, workspace, org_level, workspace_level), workspace
        )

    return {
        "viewer": client_for(Level.VIEWER, Level.WORKSPACE_VIEWER),
        "member": client_for(Level.MEMBER, Level.WORKSPACE_MEMBER),
        "member_with_workspace_viewer": client_for(
            Level.MEMBER, Level.WORKSPACE_VIEWER
        ),
        "owner": client_for(Level.OWNER, Level.WORKSPACE_MEMBER),
        "admin": client_for(Level.ADMIN, Level.WORKSPACE_MEMBER),
        "workspace_admin": client_for(Level.MEMBER, Level.WORKSPACE_ADMIN),
    }


@pytest.fixture
def project(export_project):  # noqa: F811
    return export_project


def _payload(project, credentials):  # noqa: F811
    return {
        "project_id": str(project.id),
        "row_type": "traces",
        "filters": {"filters": []},
        "format": "csv",
        "interval": "hourly",
        "credentials": credentials,
        "destination": {
            "bucket": "export-test",
            "prefix": "archive",
            "region": "us-east-1",
        },
    }


def _audit_rows():
    return list(AuditLog.objects.filter(action=ACTION))


DENIED = ["viewer", "member", "member_with_workspace_viewer"]
ALLOWED = ["owner", "admin", "workspace_admin"]


class TestWritesAreLimitedToIntegrationAdmins:
    @pytest.mark.parametrize("role", DENIED)
    def test_create_is_refused(self, roles, role, project, credentials):  # noqa: F811
        response = roles[role].post(
            LIST_URL, _payload(project, credentials), format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert "detail" in response.json()
        assert not ExportSchedule.objects.exists()
        assert _audit_rows() == []

    @pytest.mark.parametrize("role", DENIED)
    def test_patch_is_refused(self, roles, role, schedule):  # noqa: F811
        response = roles[role].patch(
            f"{LIST_URL}{schedule.id}/", {"enabled": False}, format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        schedule.refresh_from_db()
        assert schedule.enabled is True
        assert _audit_rows() == []

    @pytest.mark.parametrize("role", DENIED)
    def test_delete_is_refused(self, roles, role, schedule):  # noqa: F811
        response = roles[role].delete(f"{LIST_URL}{schedule.id}/")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert ExportSchedule.objects.filter(pk=schedule.pk).exists()
        assert _audit_rows() == []

    @pytest.mark.parametrize("role", DENIED + ALLOWED)
    def test_every_member_can_still_read(self, roles, role, schedule):  # noqa: F811
        assert roles[role].get(f"{LIST_URL}{schedule.id}/").status_code == 200
        listed = roles[role].get(LIST_URL, {"project_id": str(schedule.project_id)})
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["results"]] == [str(schedule.id)]

    @pytest.mark.parametrize("role", ALLOWED)
    def test_integration_admins_create_change_and_remove(
        self,
        roles,
        role,
        project,
        credentials,  # noqa: F811
    ):
        client = roles[role]
        created = client.post(LIST_URL, _payload(project, credentials), format="json")
        assert created.status_code == 201, created.content
        schedule_id = created.json()["id"]

        patched = client.patch(
            f"{LIST_URL}{schedule_id}/", {"enabled": False}, format="json"
        )
        assert patched.status_code == 200, patched.content

        assert client.delete(f"{LIST_URL}{schedule_id}/").status_code == 204
        assert not ExportSchedule.objects.filter(pk=schedule_id).exists()


class TestEachChangeIsAudited:
    def test_create_update_and_remove_write_one_row_each(
        self,
        roles,
        project,
        credentials,  # noqa: F811
        organization,
        workspace,  # noqa: F811
    ):
        client = roles["admin"]
        schedule_id = client.post(
            LIST_URL, _payload(project, credentials), format="json"
        ).json()["id"]
        client.patch(
            f"{LIST_URL}{schedule_id}/",
            {"enabled": False, "interval": "daily"},
            format="json",
        )
        client.delete(f"{LIST_URL}{schedule_id}/")

        rows = sorted(_audit_rows(), key=lambda row: row.created_at)
        assert [row.metadata["change"] for row in rows] == [
            "created",
            "updated",
            "removed",
        ]
        for row in rows:
            assert row.scope == "workspace"
            assert str(row.target_id) == schedule_id
            assert row.organization_id == organization.id
            assert row.actor is not None
            assert row.metadata["destination_type"] == "s3"
        assert rows[0].metadata["enabled"] is True
        assert rows[0].metadata["cadence"] == "hourly"
        assert rows[1].metadata["enabled"] is False
        assert rows[1].metadata["cadence"] == "daily"
        # A change names the fields it set, sorted; never their values.
        assert rows[1].metadata["changed_fields"] == ["enabled", "interval"]
        assert "changed_fields" not in rows[0].metadata
        assert "changed_fields" not in rows[2].metadata

    def test_audit_rows_hold_no_destination_or_credential_value(
        self,
        roles,
        project,
        credentials,  # noqa: F811
    ):
        client = roles["owner"]
        schedule_id = client.post(
            LIST_URL, _payload(project, credentials), format="json"
        ).json()["id"]
        client.patch(
            f"{LIST_URL}{schedule_id}/",
            {"destination": {"bucket": "other-bucket", "region": "eu-west-1"}},
            format="json",
        )
        client.delete(f"{LIST_URL}{schedule_id}/")

        rows = sorted(_audit_rows(), key=lambda row: row.created_at)
        assert len(rows) == 3
        for row in rows:
            text = json.dumps([row.metadata, row.changes])
            for value in SECRETS + ("other-bucket", "eu-west-1"):
                assert value not in text
            assert set(row.metadata) <= {
                "change",
                "destination_type",
                "enabled",
                "cadence",
                "changed_fields",
            }
        assert rows[1].metadata["changed_fields"] == ["destination"]

    def test_a_rejected_request_writes_no_audit_row(
        self,
        roles,
        project,
        credentials,  # noqa: F811
    ):
        bad = _payload(project, credentials)
        bad["interval"] = "weekly"
        response = roles["admin"].post(LIST_URL, bad, format="json")
        assert response.status_code == 400
        assert _audit_rows() == []


class TestConnectionTestIsLimitedToIntegrationAdmins:
    @pytest.mark.parametrize("role", DENIED)
    def test_a_non_admin_cannot_test_a_destination(
        self,
        roles,
        role,
        project,
        credentials,  # noqa: F811
    ):
        payload = _payload(project, credentials)
        body = {
            "project_id": payload["project_id"],
            "destination": payload["destination"],
            "credentials": payload["credentials"],
        }
        with patch("tracer.services.export_destination.build_destination") as build:
            response = roles[role].post(
                f"{LIST_URL}test-connection/", body, format="json"
            )

        assert response.status_code == 403
        build.assert_not_called()


WAREHOUSE_DESTINATIONS = {
    "s3": {"bucket": "export-test", "prefix": "archive", "region": "us-east-1"},
    "bigquery": {
        "type": "bigquery",
        "project_id": "acme-analytics",
        "dataset": "traces",
        "table": "spans",
    },
    "snowflake": {
        "type": "snowflake",
        "account": "acme-xy12345",
        "user": "EXPORTER",
        "warehouse": "EXPORT_WH",
        "database": "ANALYTICS",
        "schema": "PUBLIC",
        "table": "TRACES",
    },
}


class TestAuditRowsNameTheRealDestinationType:
    @pytest.mark.parametrize("kind", ["s3", "bigquery", "snowflake"])
    def test_update_and_remove_record_the_schedules_destination_type(
        self,
        roles,
        project,
        credentials,  # noqa: F811
        kind,  # noqa: F811
    ):
        warehouse = kind != "s3"
        created = ExportSchedule.objects.create(
            project=project,
            row_type="traces",
            filters={"filters": []},
            # Warehouses load uncompressed Parquet only.
            format="parquet" if warehouse else "csv",
            compression="none",
            interval="hourly",
            destination=WAREHOUSE_DESTINATIONS[kind],
            encrypted_credentials=CredentialManager.encrypt(credentials),
        )
        client = roles["admin"]
        patched = client.patch(
            f"{LIST_URL}{created.id}/", {"enabled": False}, format="json"
        )
        assert patched.status_code == 200, patched.content
        assert client.delete(f"{LIST_URL}{created.id}/").status_code == 204

        rows = sorted(_audit_rows(), key=lambda row: row.created_at)
        assert [row.metadata["change"] for row in rows] == ["updated", "removed"]
        assert [row.metadata["destination_type"] for row in rows] == [kind, kind]


class TestTheRoleIsCheckedBeforeTheBody:
    """A refused role learns nothing from body validation: the 403 comes
    first, and no validator that reads the project's fields or the
    destination runs."""

    @pytest.mark.parametrize("role", DENIED)
    def test_an_invalid_body_from_a_refused_role_is_403_not_400(
        self,
        roles,
        role,
        project,
        credentials,  # noqa: F811
        schedule,  # noqa: F811
    ):
        bad = _payload(project, credentials)
        bad["interval"] = "weekly"
        assert roles[role].post(LIST_URL, bad, format="json").status_code == 403
        assert roles[role].post(LIST_URL, {}, format="json").status_code == 403
        patched = roles[role].patch(
            f"{LIST_URL}{schedule.id}/", {"interval": "weekly"}, format="json"
        )
        assert patched.status_code == 403
        tested = roles[role].post(f"{LIST_URL}test-connection/", {}, format="json")
        assert tested.status_code == 403
        assert _audit_rows() == []

    def test_create_does_not_validate_the_query_for_a_refused_role(
        self,
        roles,
        project,
        credentials,  # noqa: F811
    ):
        with patch(
            "tracer.serializers.export_schedule.validate_export_query",
            side_effect=serializers.ValidationError({"filters": "Unknown field."}),
        ) as validate:
            response = roles["viewer"].post(
                LIST_URL, _payload(project, credentials), format="json"
            )
        assert response.status_code == 403, response.content
        # The console shows this reason when it is refused.
        assert response.json()["detail"] == INTEGRATION_ADMIN_MESSAGE
        validate.assert_not_called()

    def test_update_does_not_validate_the_destination_for_a_refused_role(
        self,
        roles,
        schedule,  # noqa: F811
    ):
        with patch(
            "tracer.serializers.export_schedule.validate_destination",
            side_effect=serializers.ValidationError({"bucket": "Invalid."}),
        ) as validate:
            response = roles["viewer"].patch(
                f"{LIST_URL}{schedule.id}/",
                {"destination": {"bucket": "other-bucket", "region": "eu-west-1"}},
                format="json",
            )
        assert response.status_code == 403, response.content
        validate.assert_not_called()

    def test_connection_test_does_not_validate_credentials_for_a_refused_role(
        self,
        roles,
        project,
        credentials,  # noqa: F811
    ):
        payload = _payload(project, credentials)
        body = {
            "project_id": payload["project_id"],
            "destination": payload["destination"],
            "credentials": payload["credentials"],
        }
        with patch(
            "tracer.serializers.export_schedule.validate_credentials",
            side_effect=serializers.ValidationError({"credentials": "Invalid."}),
        ) as validate:
            response = roles["viewer"].post(
                f"{LIST_URL}test-connection/", body, format="json"
            )
        assert response.status_code == 403, response.content
        validate.assert_not_called()

    @pytest.mark.parametrize("role", DENIED + ALLOWED)
    def test_a_schedule_out_of_scope_is_not_found_before_the_role_or_body(
        self,
        roles,
        role,
        schedule,  # noqa: F811
    ):
        other = Organization.objects.create(name="Other export organization")
        foreign = Project.no_workspace_objects.create(
            name="Other",
            organization=other,
            trace_type="observe",
            model_type="GenerativeLLM",
        )
        ExportSchedule.objects.filter(pk=schedule.pk).update(project=foreign)
        url = f"{LIST_URL}{schedule.id}/"
        client = roles[role]
        assert (
            client.patch(url, {"interval": "weekly"}, format="json").status_code == 404
        )
        assert client.patch(url, {"enabled": False}, format="json").status_code == 404
        assert client.delete(url).status_code == 404
        assert ExportSchedule.objects.filter(pk=schedule.pk, enabled=True).exists()
        assert _audit_rows() == []


class TestAProjectOutOfScopeIsNotFoundBeforeTheBody:
    """An admin naming another organization's project on create or connection
    test gets 404 before the body is validated, so "Unknown export field" cannot
    reveal that project's columns."""

    def _foreign_project(self):
        other = Organization.objects.create(name="Other export organization")
        return Project.no_workspace_objects.create(
            name="Other",
            organization=other,
            trace_type="observe",
            model_type="GenerativeLLM",
        )

    @pytest.mark.parametrize("role", ALLOWED)
    def test_create_naming_a_foreign_project_is_not_found(
        self,
        roles,
        role,
        credentials,  # noqa: F811
    ):
        foreign = self._foreign_project()
        payload = _payload(foreign, credentials)
        with patch(
            "tracer.serializers.export_schedule.validate_export_query"
        ) as validate:
            response = roles[role].post(LIST_URL, payload, format="json")
        assert response.status_code == 404, response.content
        validate.assert_not_called()
        assert not ExportSchedule.objects.exists()

    @pytest.mark.parametrize("role", ALLOWED)
    def test_connection_test_naming_a_foreign_project_is_not_found(
        self,
        roles,
        role,
        credentials,  # noqa: F811
    ):
        foreign = self._foreign_project()
        payload = _payload(foreign, credentials)
        body = {
            "project_id": payload["project_id"],
            "destination": payload["destination"],
            "credentials": payload["credentials"],
        }
        response = roles[role].post(f"{LIST_URL}test-connection/", body, format="json")
        assert response.status_code == 404, response.content


class TestAFailedAuditWriteUndoesTheChange:
    """The audit row is written in the change's transaction, and a failure to
    write it is raised, never logged and swallowed."""

    def test_create_is_rolled_back(self, roles, project, credentials):  # noqa: F811
        with patch.object(
            AuditLog.objects, "create", side_effect=RuntimeError("audit store down")
        ):
            with pytest.raises(RuntimeError):
                roles["admin"].post(
                    LIST_URL, _payload(project, credentials), format="json"
                )
        assert not ExportSchedule.objects.exists()

    def test_update_and_remove_are_rolled_back(self, roles, schedule):  # noqa: F811
        url = f"{LIST_URL}{schedule.id}/"
        with patch.object(
            AuditLog.objects, "create", side_effect=RuntimeError("audit store down")
        ):
            with pytest.raises(RuntimeError):
                roles["admin"].patch(url, {"enabled": False}, format="json")
            with pytest.raises(RuntimeError):
                roles["admin"].delete(url)
        schedule.refresh_from_db()
        assert schedule.enabled is True
