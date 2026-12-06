"""Tracer ingest, trace reads and the Linear connection follow the
organization authentication resolved for the request, never the one the
legacy ``User.organization`` FK names.

U's FK names A; U works in B. Before this change OTLP spans and the
ingestion rate limit were attributed to A, trace navigation joined A's
annotations, the users list was read with A's id, and the Linear teams and
issues used A's connection.
"""

from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory

from accounts.tests.legacy_org_helpers import (
    key_headers,
    member_of_b_with_fk_a,
    org_with_workspace,
    signed_in,
    user_key,
)
from integrations.models.integration_connection import (
    IntegrationConnection,
    IntegrationPlatform,
)
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.tests.test_otlp import create_test_otlp_request
from tracer.views.otlp import OTLPTraceView
from tracer.views.trace import TraceView

LINEAR_TEAMS_URL = "/tracer/feed/integrations/linear/teams/"
TRACE_INDEX_URL = "/tracer/trace/get_trace_id_by_index/"
USERS_URL = "/tracer/users/"


@pytest.fixture
def orgs(db):
    org_a, ws_a = org_with_workspace("Legacy Org A")
    org_b, ws_b = org_with_workspace("Working Org B")
    return org_a, ws_a, org_b, ws_b


def _post_spans(key):
    """POST one OTLP span batch with ``key``. The trace routes are not wired
    in this build (ingest moved to the collector), so the view is called
    directly, through the same authentication classes."""
    request = APIRequestFactory().post(
        "/tracer/v1/traces",
        data=create_test_otlp_request(num_spans=1).SerializeToString(),
        content_type="application/x-protobuf",
        **key_headers(key),
    )
    clear_workspace_context()
    try:
        return OTLPTraceView.as_view()(request)
    finally:
        clear_workspace_context()


@pytest.mark.integration
@pytest.mark.django_db
class TestOtlpIngestFollowsTheRequestOrganization:
    def test_spans_land_in_the_working_organization(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        key = user_key(u, org_b, ws_b)

        with (
            patch("tracer.views.otlp.payload_storage.store", return_value="key-1"),
            patch(
                "tracer.views.otlp.bulk_create_observation_span_task.apply_async"
            ) as queued,
        ):
            response = _post_spans(key)

        assert response.status_code == status.HTTP_200_OK, response.content
        queued.assert_called_once()
        _, organization_id, user_id, workspace_id, _ = queued.call_args.kwargs["args"]
        assert organization_id == str(org_b.id)
        assert organization_id != str(org_a.id)
        assert user_id == str(u.id)
        assert workspace_id == str(ws_b.id)

    def test_a_user_removed_from_the_fk_organization_ingests_in_the_working_one(
        self, orgs
    ):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        key = user_key(u, org_b, ws_b)

        with (
            patch("tracer.views.otlp.payload_storage.store", return_value="key-1"),
            patch(
                "tracer.views.otlp.bulk_create_observation_span_task.apply_async"
            ) as queued,
        ):
            response = _post_spans(key)

        assert response.status_code == status.HTTP_200_OK, response.content
        queued.assert_called_once()
        _, organization_id, _, workspace_id, _ = queued.call_args.kwargs["args"]
        # The FK still names A, which they were removed from.
        assert organization_id == str(org_b.id)
        assert workspace_id == str(ws_b.id)


def _linear_connection(organization, workspace, credentials):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        platform=IntegrationPlatform.LINEAR,
        display_name=f"Linear {organization.name}",
        host_url="https://api.linear.app",
        encrypted_credentials=credentials,
        external_project_name=f"linear-{organization.id}",
    )


@pytest.mark.integration
@pytest.mark.django_db
class TestLinearConnectionFollowsTheRequestOrganization:
    @pytest.fixture(autouse=True)
    def _error_feed_entitled(self, monkeypatch):
        monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)

    def _teams(self, client):
        decrypted = []

        def decrypt(blob):
            decrypted.append(bytes(blob))
            return {"api_key": "linear-key"}

        with (
            patch(
                "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
                side_effect=decrypt,
            ),
            patch(
                "integrations.services.linear_service.LinearService.get_teams",
                return_value=[],
            ),
        ):
            response = client.get(LINEAR_TEAMS_URL)
        clear_workspace_context()
        return response, decrypted

    def test_the_working_organizations_connection_is_used(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        _linear_connection(org_a, ws_a, b"credentials-of-a")
        _linear_connection(org_b, ws_b, b"credentials-of-b")
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)

        response, decrypted = self._teams(signed_in(u, org_b, ws_b))

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["connected"] is True
        assert decrypted == [b"credentials-of-b"]

    def test_a_user_removed_from_the_fk_organization_never_gets_its_connection(
        self, orgs
    ):
        org_a, ws_a, org_b, ws_b = orgs
        _linear_connection(org_a, ws_a, b"credentials-of-a")
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)

        # Asking for A resolves to B, which has no Linear connection.
        response, decrypted = self._teams(signed_in(u, org_a, ws_a))

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["connected"] is False
        assert decrypted == []


def _experiment_trace(organization, workspace):
    project = Project.no_workspace_objects.create(
        name="experiment",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
    )
    version = ProjectVersion.objects.create(
        project=project, name="Run", version="v1", metadata={}
    )
    trace = Trace.objects.create(
        project=project, project_version=version, name="Experiment trace"
    )
    return version, trace


@pytest.mark.integration
@pytest.mark.django_db
class TestTraceReadsFollowTheRequestOrganization:
    def test_trace_navigation_joins_the_working_organizations_annotations(
        self, orgs, monkeypatch
    ):
        org_a, ws_a, org_b, ws_b = orgs
        version, trace = _experiment_trace(org_b, ws_b)
        joined_for = []

        def annotations(base_query, annotation_labels, organization):
            joined_for.append(organization)
            return base_query

        monkeypatch.setattr(
            TraceView, "_build_annotation_subqueries", staticmethod(annotations)
        )
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)

        response = signed_in(u, org_b, ws_b).get(
            TRACE_INDEX_URL,
            {"project_version_id": str(version.id), "trace_id": str(trace.id)},
        )
        clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        assert joined_for == [org_b]

    def test_the_users_list_is_read_in_the_working_organization(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        client = signed_in(u, org_b, ws_b)
        payload = {"table": [], "total_count": 0, "total_pages": 0}

        with patch("tracer.views.trace.UsersListManager") as manager_cls:
            manager_cls.return_value.list_payload.return_value = payload
            response = client.get(USERS_URL)
        clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        manager_cls.assert_called_once()
        assert manager_cls.call_args.kwargs["organization_id"] == str(org_b.id)
