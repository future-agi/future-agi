"""Tracer ingest and the Linear connection follow the organization
authentication resolved for the request, never the one the legacy
``User.organization`` FK names.

U's FK names A; U works in B. Before this change OTLP spans and the
ingestion rate limit were attributed to A, and the Linear teams and issues
used A's connection.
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
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.tests.test_otlp import create_test_otlp_request
from tracer.views.otlp import OTLPTraceView

LINEAR_TEAMS_URL = "/tracer/feed/integrations/linear/teams/"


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

    def test_a_user_removed_from_the_fk_organization_cannot_ingest_there(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        key_in_a = user_key(u, org_a, ws_a)

        with (
            patch("tracer.views.otlp.payload_storage.store", return_value="key-1"),
            patch(
                "tracer.views.otlp.bulk_create_observation_span_task.apply_async"
            ) as queued,
        ):
            response = _post_spans(key_in_a)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        queued.assert_not_called()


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
