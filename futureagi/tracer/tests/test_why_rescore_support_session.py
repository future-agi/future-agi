# ruff: noqa: F811

"""Why re-score refuses support sessions before billing or writes."""

from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.services.sos_service import start_sos_session
from tfc.ee_gating import EEFeature, FeatureUnavailable
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.services.why import events
from tracer.tests.test_why_markers import EDITOR, VIEWER, _member
from tracer.tests.test_why_rescore import (  # noqa: F401
    billed,
    jev_key_saved,
    measured,
    reads,
    retained_sources,
    row_ids,
    started,
    tone,
    written,
)

pytestmark = pytest.mark.django_db

URL = "/tracer/why/rescore/"


@pytest.fixture
def why_member(organization, workspace, monkeypatch, settings):
    """A real signed-in workspace member with the Why route enabled."""
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision
    from tracer.services.why import gate

    settings.TOPICS_TAB = settings.TOPICS_LIVE = True
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(gate, "why_enabled", lambda request: True)
    return _member(organization, workspace, **EDITOR)


@pytest.fixture
def viewer(organization, workspace):
    return _member(organization, workspace, **VIEWER)


def _support_client(user, workspace):
    access = start_sos_session(user, source="why-rescore-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


@pytest.mark.parametrize("mode", ["quote", "start"])
def test_support_session_cannot_quote_or_start_rescore(
    mode, tone, why_member, workspace, started
):
    explanation = measured(tone)
    payload = {"explanation_id": str(explanation.id)}
    if mode == "start":
        payload.update(confirmed_rows=50, confirm=True)
    before = written()
    client = _support_client(why_member, workspace)

    with patch("tracer.views.why_rescore._take") as take:
        response = client.post(URL, payload, format="json")

    _assert_support_refused(response)
    take.assert_not_called()
    assert started == []
    assert written() == before


def test_a_workspace_member_can_quote_and_start_rescore(
    tone, why_member, organization, workspace, billed, started, monkeypatch
):
    explanation = measured(tone)
    monkeypatch.setattr(events, "connected_rows", reads(row_ids(30), row_ids(20, "a")))
    client = sign_in(
        why_member,
        organization=organization,
        workspace=workspace,
    )

    quote = client.post(URL, {"explanation_id": str(explanation.id)}, format="json")
    assert quote.status_code == status.HTTP_409_CONFLICT, quote.content
    assert quote.json()["code"] == "confirm_required"

    started_response = client.post(
        URL,
        {"explanation_id": str(explanation.id), "confirmed_rows": 50},
        format="json",
    )
    assert started_response.status_code == status.HTTP_201_CREATED, (
        started_response.content
    )
    assert started_response.json()["result"]["status"] == "running"
    assert len(started) == 1


@pytest.mark.parametrize("blocked_by", ["license", "why_enabled"])
def test_support_refusal_precedes_license_why_gate_and_validation(
    blocked_by, why_member, workspace, monkeypatch
):
    if blocked_by == "license":
        denied = FeatureUnavailable(EEFeature.INSIGHTS)
        with patch(
            "tfc.ee_gating.check_ee_feature", side_effect=denied
        ) as check_license:
            response = _support_client(why_member, workspace).post(
                URL, {}, format="json"
            )
        check_license.assert_not_called()
    else:
        from tracer.services.why import gate

        monkeypatch.setattr(gate, "why_enabled", lambda request: False)
        response = _support_client(why_member, workspace).post(URL, {}, format="json")

    _assert_support_refused(response)


def test_a_viewer_keeps_the_existing_write_refusal(
    tone, viewer, organization, workspace
):
    explanation = measured(tone)
    before = written()
    client = sign_in(viewer, organization=organization, workspace=workspace)

    response = client.post(
        URL,
        {"explanation_id": str(explanation.id), "confirmed_rows": 50},
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert "Write access denied to this workspace" in str(response.data)
    assert written() == before


def test_an_unauthenticated_request_stays_unauthorized(tone):
    explanation = measured(tone)
    before = written()

    response = APIClient().post(
        URL,
        {"explanation_id": str(explanation.id), "confirmed_rows": 50},
        format="json",
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content
    assert written() == before
