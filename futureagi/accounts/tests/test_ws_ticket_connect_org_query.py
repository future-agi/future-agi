"""Regression tests for BUG-03: POST /accounts/handoff/ws-ticket/ accepts
organization_id on /ws/connect/ and /ws/simulation-updates/ (matching the
frontend WebSocketProvider contract) while rejecting invalid UUIDs or untrusted keys.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import RequestFactory

from accounts.services.handoff_exchange import (
    KIND_WS,
    WS_QUERY_FIELDS,
    issue,
    redeem,
)
from accounts.views import handoff_exchange as views

APP_ORIGIN = "https://app.ws-ticket-org.test"


@pytest.fixture(autouse=True)
def isolated_ws_cache(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"ws-ticket-org-{uuid.uuid4()}",
        }
    }
    settings.APP_BASE_URL = APP_ORIGIN
    cache.clear()
    yield
    cache.clear()


def _post_ws_ticket(body, *, origin=APP_ORIGIN):
    user_id = uuid.uuid4()
    session_id = uuid.uuid4()
    fake_user = SimpleNamespace(pk=user_id, is_active=True, is_authenticated=True)
    rf = RequestFactory()
    request = rf.post(
        "/accounts/handoff/ws-ticket/",
        data=body,
        content_type="application/json",
        HTTP_ORIGIN=origin,
        HTTP_AUTHORIZATION="Bearer synthetic-access-token",
    )
    with (
        patch.object(views, "decode_token", return_value=(fake_user, "tok", None)),
        patch.object(
            views,
            "decrypt_message",
            return_value={"user_id": str(user_id), "id": str(session_id)},
        ),
    ):
        response = views.WebSocketTicketView.as_view()(request)
        response.render()
    return response, user_id, session_id


def test_ws_connect_accepts_organization_id_query_and_redeems_cleanly():
    assert "organization_id" in WS_QUERY_FIELDS["/ws/connect/"]
    org_id = str(uuid.uuid4())
    response, user_id, session_id = _post_ws_ticket(
        {"path": "/ws/connect/", "query": {"organization_id": org_id}}
    )
    assert response.status_code == 200
    ticket = response.data["ticket"]
    payload = redeem(ticket, KIND_WS)
    assert payload == {
        "user_id": str(user_id),
        "session_id": str(session_id),
        "path": "/ws/connect/",
        "query": {"organization_id": org_id},
    }


def test_ws_connect_accepts_empty_query_and_simulation_accepts_org_id():
    response, _, _ = _post_ws_ticket({"path": "/ws/connect/", "query": {}})
    assert response.status_code == 200

    org_id = str(uuid.uuid4())
    sim_resp, _, _ = _post_ws_ticket(
        {
            "path": "/ws/simulation-updates/",
            "query": {"test_id": "test-123", "organization_id": org_id},
        }
    )
    assert sim_resp.status_code == 200
    payload = redeem(sim_resp.data["ticket"], KIND_WS)
    assert payload["query"] == {"test_id": "test-123", "organization_id": org_id}


@pytest.mark.parametrize(
    "bad_query",
    [
        {"organization_id": "not-a-uuid"},
        {"organization_id": ""},
        {"token": "synthetic-bearer"},
        {"organization_id": str(uuid.uuid4()), "extra": "1"},
    ],
)
def test_ws_connect_refuses_invalid_organization_id_or_extra_keys(bad_query):
    response, _, _ = _post_ws_ticket({"path": "/ws/connect/", "query": bad_query})
    assert response.status_code == 400
    assert response.data["error"] == "handoff_refused"


def test_issue_normalizes_uuid_for_organization_id():
    org_id = uuid.uuid4()
    code = issue(
        KIND_WS,
        {
            "user_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "path": "/ws/connect/",
            "query": {"organization_id": str(org_id).upper()},
        },
    )
    payload = redeem(code, KIND_WS)
    assert payload["query"]["organization_id"] == str(org_id)
