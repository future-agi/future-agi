"""Support sessions cannot create or end an Omega agent Observe link."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.services.sos_service import start_sos_session
from omega_rollout import products as rollout_products
from omega_rollout.testing import admit_for_tests
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

OBSERVE_URL = "/tracer/omega/agents/agent-123/observe/"


@pytest.fixture(autouse=True)
def _release_agent_observe(settings):
    settings.OMEGA_RELEASED_PARTS = "agent_observe"


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _full_scope_api_key_client(user, workspace):
    raw_secret = f"secret_{uuid.uuid4().hex}"
    fields = {
        "organization": user.organization,
        "user": user,
        "api_key": f"pq_{uuid.uuid4().hex}",
        "secret_key": raw_secret,
        "name": f"key-full-{uuid.uuid4().hex[:6]}",
        "enabled": True,
        "type": "user",
        "workspace": workspace,
    }
    if any(field.name == "scope" for field in OrgApiKey._meta.get_fields()):
        fields["scope"] = "full"
    OrgApiKey.objects.create(**fields)
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=fields["api_key"],
        HTTP_X_SECRET_KEY=raw_secret,
    )
    return client


def _target():
    return SimpleNamespace(
        project=SimpleNamespace(id=uuid.uuid4(), name="agent/demo-123"),
        link=SimpleNamespace(agent_name="demo"),
        alerts=[],
        alerts_deferred=None,
        mistakes=SimpleNamespace(
            status="off",
            sampling_rate=None,
            reason=None,
            reason_code=None,
            message=None,
        ),
    )


def _assert_support_session_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def test_support_session_post_and_delete_are_refused_without_writes(user, workspace):
    admit_for_tests(user.organization, products=(rollout_products.CONSOLE,))
    client = _support_client(user, workspace)

    with (
        patch("tracer.views.omega_agents.ensure_agent_observe_link") as ensure,
        patch("tracer.views.omega_agents.unlink_agent_observe") as unlink,
    ):
        post_response = client.post(OBSERVE_URL, {"name": "demo"}, format="json")
        delete_response = client.delete(OBSERVE_URL)

    _assert_support_session_refused(post_response)
    _assert_support_session_refused(delete_response)
    ensure.assert_not_called()
    unlink.assert_not_called()


def test_signed_in_workspace_writer_keeps_post_and_delete_behavior(user, workspace):
    admit_for_tests(user.organization, products=(rollout_products.CONSOLE,))
    client = sign_in(user, workspace=workspace)

    with (
        patch(
            "tracer.views.omega_agents.ensure_agent_observe_link",
            return_value=_target(),
        ) as ensure,
        patch(
            "tracer.views.omega_agents.unlink_agent_observe",
            return_value=True,
        ) as unlink,
    ):
        post_response = client.post(OBSERVE_URL, {"name": "demo"}, format="json")
        delete_response = client.delete(OBSERVE_URL)

    assert post_response.status_code == status.HTTP_200_OK, post_response.content
    assert delete_response.status_code == status.HTTP_200_OK, delete_response.content
    ensure.assert_called_once_with(
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        ee_agent_id="agent-123",
        agent_name="demo",
    )
    unlink.assert_called_once_with(workspace=workspace, ee_agent_id="agent-123")


def test_full_scope_api_key_keeps_post_and_delete_behavior(user, workspace):
    admit_for_tests(user.organization, products=(rollout_products.CONSOLE,))
    client = _full_scope_api_key_client(user, workspace)

    with (
        patch(
            "tracer.views.omega_agents.ensure_agent_observe_link",
            return_value=_target(),
        ) as ensure,
        patch(
            "tracer.views.omega_agents.unlink_agent_observe",
            return_value=True,
        ) as unlink,
    ):
        post_response = client.post(OBSERVE_URL, {"name": "demo"}, format="json")
        delete_response = client.delete(OBSERVE_URL)

    assert post_response.status_code == status.HTTP_200_OK, post_response.content
    assert delete_response.status_code == status.HTTP_200_OK, delete_response.content
    ensure.assert_called_once()
    unlink.assert_called_once()


def test_unauthenticated_post_and_delete_remain_401():
    client = APIClient()

    post_response = client.post(OBSERVE_URL, {"name": "demo"}, format="json")
    delete_response = client.delete(OBSERVE_URL)

    assert post_response.status_code == status.HTTP_401_UNAUTHORIZED
    assert delete_response.status_code == status.HTTP_401_UNAUTHORIZED
