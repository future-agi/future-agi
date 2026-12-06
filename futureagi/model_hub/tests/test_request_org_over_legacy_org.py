"""Model hub reads and writes follow the organization authentication resolved
for the request, never the one the legacy ``User.organization`` FK names.

U's FK names A; U works in B. Before this change the performance views read
ClickHouse with A's id, and a new TTS voice was saved in A.
"""

import pytest
from rest_framework import status

from accounts.tests.legacy_org_helpers import (
    member_of_b_with_fk_a,
    org_with_workspace,
    signed_in,
)
from model_hub.models.tts_voices import TTSVoice
from model_hub.tests.test_performance_contracts import (
    _create_metric,
    _create_model,
    _performance_detail_payload,
)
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

    def test_a_new_voice_is_saved_in_the_working_organization(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)

        response = signed_in(u, org_b, ws_b).post(
            TTS_VOICES_URL, _voice_payload("request-org-voice"), format="json"
        )
        clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        voice = TTSVoice.no_workspace_objects.get(name="request-org-voice")
        assert voice.organization_id == org_b.id

    def test_a_user_removed_from_the_fk_organization_writes_nothing_there(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)

        # Asking for A resolves to B: the voice is B's, never A's.
        response = signed_in(u, org_a, ws_a).post(
            TTS_VOICES_URL, _voice_payload("removed-member-voice"), format="json"
        )
        clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        voice = TTSVoice.no_workspace_objects.get(name="removed-member-voice")
        assert voice.organization_id == org_b.id
        assert not TTSVoice.no_workspace_objects.filter(organization=org_a).exists()
