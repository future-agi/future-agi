"""Model hub reads and writes follow the organization authentication resolved
for the request, never the one the legacy ``User.organization`` FK names.

U's FK names A; U works in B. Before this change the performance views read
ClickHouse with A's id, a voice created on a request with no organization was
saved in A, and annotation assignment accepted or refused a user by the FK
rather than by their membership.
"""

import pytest
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.tests.legacy_org_helpers import (
    member_of_b_with_fk_a,
    org_with_workspace,
    signed_in,
)
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.develop_annotations import Annotations
from model_hub.models.tts_voices import TTSVoice
from model_hub.tests.test_performance_contracts import (
    _create_metric,
    _create_model,
    _performance_detail_payload,
)
from model_hub.views.tts_voices import TTSVoiceViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

TTS_VOICES_URL = "/model-hub/tts-voices/"


@pytest.fixture
def orgs(db):
    org_a, ws_a = org_with_workspace("Legacy Org A")
    org_b, ws_b = org_with_workspace("Working Org B")
    return org_a, ws_a, org_b, ws_b


def _voice_payload(name):
    return {
        "name": name,
        "description": "Created by a member whose FK names another org",
        "voice_id": "voice-1",
        "provider": "rime",
        "model": "arcana",
    }


@pytest.mark.integration
@pytest.mark.django_db
class TestModelHubFollowsTheRequestOrganization:
    def test_performance_details_are_read_in_the_working_organization(
        self, orgs, monkeypatch
    ):
        org_a, ws_a, org_b, ws_b = orgs
        model = _create_model(org_b, ws_b, "request-org-model")
        metric = _create_metric(model)
        read_with = []

        def details(organization_id, *args, **kwargs):
            read_with.append(str(organization_id))
            return []

        monkeypatch.setattr(
            "model_hub.views.performance.calculate_performance_details", details
        )
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)

        response = signed_in(u, org_b, ws_b).post(
            f"/model-hub/performance/detail/{model.id}/",
            _performance_detail_payload(metric.id),
            format="json",
        )
        clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        assert read_with == [str(org_b.id)]

    def test_without_a_request_organization_no_voice_is_saved(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        # Forced authentication resolves no organization, so the view is
        # left with only the FK, which names A.
        request = APIRequestFactory().post(
            TTS_VOICES_URL, _voice_payload("no-org-voice"), format="json"
        )
        force_authenticate(request, user=u)

        clear_workspace_context()
        try:
            response = TTSVoiceViewSet.as_view({"post": "create"})(request)
        finally:
            clear_workspace_context()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        assert not TTSVoice.no_workspace_objects.filter(name="no-org-voice").exists()
        assert not TTSVoice.no_workspace_objects.filter(organization=org_a).exists()


def _annotation_in(organization, workspace):
    return Annotations.objects.create(
        name="Request org annotation",
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.integration
@pytest.mark.django_db
class TestAnnotationAssignmentFollowsMembership:
    def test_a_member_whose_fk_names_another_organization_can_be_assigned(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        annotation = _annotation_in(org_b, ws_b)

        annotation.assigned_users.set([u])

        annotation.validate_assigned_users()

    def test_a_user_removed_from_the_organization_cannot_be_assigned(self, orgs):
        _, _, org_b, ws_b = orgs
        # The FK still names B, but their membership of B is inactive.
        removed = _make_workspace_user(
            org_b,
            ws_b,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="removed-from-b",
        )
        OrganizationMembership._base_manager.filter(
            user=removed, organization=org_b
        ).update(is_active=False)
        removed.refresh_from_db()
        assert removed.organization_id == org_b.id
        annotation = _annotation_in(org_b, ws_b)

        annotation.assigned_users.set([removed])

        with pytest.raises(ValidationError):
            annotation.validate_assigned_users()
