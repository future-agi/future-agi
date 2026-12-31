"""Support sessions can read Skills settings but cannot change them."""

import socket
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.services.sos_service import start_sos_session
from model_hub.models.skills_hub_v12 import HubSkillContextCredential
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEndpoint,
)
from model_hub.services.skills_hub.labels import set_label
from model_hub.tests.skills_hub.webhook_support import PUBLIC_ADDRESS, address_info

pytestmark = pytest.mark.django_db
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
CREDENTIALS_URL = "/model-hub/skills/contexts/credentials/"
WEBHOOKS_URL = "/model-hub/skills/webhooks/"
WEBHOOK_URL = "https://receiver.invalid/support-session-test"


@pytest.fixture(autouse=True)
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture(autouse=True)
def skills_settings(settings):
    settings.SKILLS_CONTEXT_CONSUMPTION_ENABLED = True
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def dns():
    real = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".invalid"):
            return address_info(PUBLIC_ADDRESS)
        return real(host, *args, **kwargs)

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=resolve):
        yield


@pytest.fixture
def admin(user, organization, workspace):
    key = OrgApiKey.objects.create(
        name="Skills support-session regression admin",
        type="user",
        user=user,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.fixture
def published(hub_skill, publish_skill, make_skill_files):
    return publish_skill(
        hub_skill,
        files=make_skill_files(
            extra=[
                {
                    "path": f"references/{i:02}.md",
                    "content": "Review synthetic policy.\n",
                }
                for i in range(30)
            ]
        ),
        labels=["production"],
    ).version


def support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )
    return client


def credential_body(published):
    return {
        "purpose": "consume",
        "grants": [
            {
                "kind": "skill",
                "resource_id": str(published.skill_id),
                "labels": ["production"],
                "version_ids": [],
            }
        ],
        "binding_ids": [],
        "expires_at": (timezone.now() + timedelta(days=1)).isoformat(),
    }


def assert_support_session_refused(response):
    assert response.status_code == 403, response.data
    assert response.data["code"] == "support_session"


def test_support_session_cannot_mint_or_revoke_credentials(
    admin, user, workspace, published
):
    body = credential_body(published)
    created = admin.post(
        CREDENTIALS_URL,
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert created.status_code == 201, created.data
    credential_id = created.data["result"]["id"]
    initial_rows = list(HubSkillContextCredential.objects.order_by("pk").values())

    support = support_client(user, workspace)
    listing = support.get(CREDENTIALS_URL)
    assert listing.status_code == 200, listing.data

    refused_mint = support.post(
        CREDENTIALS_URL,
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert_support_session_refused(refused_mint)
    refused_revoke = support.delete(f"{CREDENTIALS_URL}{credential_id}/")
    assert_support_session_refused(refused_revoke)
    current_rows = list(HubSkillContextCredential.objects.order_by("pk").values())
    assert current_rows == initial_rows

    revoked = admin.delete(f"{CREDENTIALS_URL}{credential_id}/")
    assert revoked.status_code == 204, revoked.data
    credential = HubSkillContextCredential.objects.get(pk=credential_id)
    assert credential.revoked_at is not None


def test_support_session_cannot_create_or_disable_webhooks(
    admin, user, workspace, hub_skill, hub_actor, publish_skill
):
    created = admin.post(
        WEBHOOKS_URL,
        {"url": WEBHOOK_URL},
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert created.status_code == 201, created.data
    endpoint_id = created.data["result"]["endpoint"]["id"]
    initial_rows = list(HubSkillWebhookEndpoint.objects.order_by("pk").values())

    support = support_client(user, workspace)
    listing = support.get(WEBHOOKS_URL)
    assert listing.status_code == 200, listing.data

    refused_create = support.post(
        WEBHOOKS_URL,
        {"url": "https://receiver.invalid/support-session-new"},
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert_support_session_refused(refused_create)
    assert list(HubSkillWebhookEndpoint.objects.order_by("pk").values()) == initial_rows

    publish_skill(hub_skill)
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)
    delivery = HubSkillWebhookDelivery.objects.get(endpoint_id=endpoint_id)
    assert delivery.status == HubSkillWebhookDelivery.Status.PENDING
    deliveries = support.get(f"{WEBHOOKS_URL}{endpoint_id}/deliveries/")
    assert deliveries.status_code == 200, deliveries.data

    refused_disable = support.patch(
        f"{WEBHOOKS_URL}{endpoint_id}/",
        {"enabled": False, "revision": 1},
        format="json",
    )
    assert_support_session_refused(refused_disable)
    endpoint = HubSkillWebhookEndpoint.objects.get(pk=endpoint_id)
    delivery.refresh_from_db()
    assert endpoint.enabled is True
    assert endpoint.revision == 1
    assert delivery.status == HubSkillWebhookDelivery.Status.PENDING

    disabled = admin.patch(
        f"{WEBHOOKS_URL}{endpoint_id}/",
        {"enabled": False, "revision": 1},
        format="json",
    )
    assert disabled.status_code == 200, disabled.data
    delivery.refresh_from_db()
    assert delivery.status == HubSkillWebhookDelivery.Status.CANCELLED
