"""Webhook settings over mounted routes with real authentication and scoping."""

import socket
import threading
import time
from unittest.mock import patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from django.urls import include, path
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEndpoint,
)
from model_hub.services.skills_hub.events.outbox import (
    EVENT_TYPES,
    MAX_ENDPOINTS_PER_WORKSPACE,
)
from model_hub.services.skills_hub.events.signing import decrypt_secret, decrypt_url
from model_hub.services.skills_hub.labels import set_label
from model_hub.tests.skills_hub.webhook_support import (
    PUBLIC_ADDRESS,
    address_info,
    make_endpoint,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
BASE = "/model-hub/skills/webhooks/"
URL = "https://receiver.invalid/hook?token=query-secret-77aa"
ENDPOINT_FIELDS = {
    "id",
    "url_display",
    "url_redacted",
    "description",
    "event_types",
    "enabled",
    "disabled_at",
    "revision",
    "secret_hint",
    "created_at",
    "updated_at",
}


@pytest.fixture(autouse=True)
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def dns():
    """Answer only synthetic .invalid hosts; every other lookup stays real."""
    real = socket.getaddrinfo
    answers = {"address": PUBLIC_ADDRESS, "lookups": []}

    def resolve(host, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".invalid"):
            answers["lookups"].append(host)
            return address_info(answers["address"])
        return real(host, *args, **kwargs)

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=resolve):
        yield answers


def client_for(user, organization, workspace, *, kind="user"):
    key = OrgApiKey.objects.create(
        name="Synthetic webhook admin",
        type=kind,
        user=user if kind == "user" else None,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.fixture
def admin(user, organization, workspace):
    return client_for(user, organization, workspace)


def set_role(user, organization, workspace, role, level):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(role=role, level=level)


def create(client, body=None, key=None):
    headers = {} if key is False else {"HTTP_IDEMPOTENCY_KEY": str(key or uuid4())}
    return client.post(BASE, body or {"url": URL}, format="json", **headers)


def test_admin_creates_lists_and_sees_secret_once(admin):
    key = uuid4()
    created = create(admin, {"url": URL, "description": "Release bot"}, key)
    assert created.status_code == 201, created.data
    assert created["Cache-Control"] == "private, no-store"
    result = created.data["result"]
    assert result["secret_available"] is True
    assert result["secret"].startswith("whsec_")
    endpoint = result["endpoint"]
    assert set(endpoint) == ENDPOINT_FIELDS
    assert endpoint["url_display"] == "https://receiver.invalid"
    assert endpoint["url_redacted"] is True
    assert endpoint["event_types"] == ["skill.label.moved"]
    assert endpoint["secret_hint"] == result["secret"][-4:]
    stored = HubSkillWebhookEndpoint.objects.get(pk=endpoint["id"])
    assert result["secret"] not in stored.secret_ciphertext
    assert decrypt_secret(stored.secret_ciphertext) == result["secret"]
    assert decrypt_url(stored.url_ciphertext) == URL
    assert "query-secret" not in stored.url_ciphertext
    receipt = HubSkillContextOperation.objects.get(operation="webhook_endpoint")
    assert result["secret"] not in str(receipt.response)
    assert "query-secret" not in str(receipt.response)

    replay = create(admin, {"url": URL, "description": "Release bot"}, key)
    assert replay.status_code == 200
    assert replay.data["result"]["secret"] is None
    assert replay.data["result"]["secret_available"] is False
    assert replay.data["result"]["endpoint"]["id"] == endpoint["id"]
    assert HubSkillWebhookEndpoint.objects.count() == 1

    conflict = create(admin, {"url": URL, "description": "Changed"}, key)
    assert conflict.status_code == 409
    assert conflict.data["code"] == "idempotency_conflict"

    listing = admin.get(BASE)
    assert listing.status_code == 200
    page = listing.data["result"]
    assert page["count"] == 1
    assert set(page["results"][0]) == ENDPOINT_FIELDS
    text = str(listing.data)
    assert "query-secret" not in text
    assert "whsec_" not in text
    assert "secret_ciphertext" not in text


@pytest.mark.parametrize(
    ("body", "code"),
    [
        # Public, but plain HTTP: the body and any URL token would travel in clear.
        ({"url": "http://receiver.invalid/hook"}, "invalid_webhook_url"),
        ({"url": "https://user:pass@receiver.invalid/x"}, "invalid_webhook_url"),
        ({"url": "https://receiver.invalid/x#frag"}, "invalid_webhook_url"),
        ({"url": "ftp://receiver.invalid/x"}, "invalid_webhook_url"),
        ({"url": URL, "event_types": ["skill.unknown"]}, "invalid_webhook_events"),
        ({"url": URL, "event_types": []}, "invalid_webhook_events"),
        (
            {"url": URL, "event_types": ["skill.archived", "skill.archived"]},
            "invalid_webhook_events",
        ),
    ],
)
def test_create_rejects_bad_input_without_storing(admin, body, code):
    response = create(admin, body)
    assert response.status_code == 400, response.data
    assert response.data["code"] == code
    assert "pass" not in str(response.data)
    assert not HubSkillWebhookEndpoint.objects.exists()


@pytest.mark.parametrize(
    "withdrawn",
    ["skill.release_request.submitted", "skill.release_request.decided"],
)
def test_create_refuses_participant_only_release_request_types(admin, withdrawn):
    """Request metadata is readable only by the author and reviewers, so no
    endpoint can subscribe to it, alone or beside a supported type."""
    assert withdrawn not in EVENT_TYPES
    for chosen in ([withdrawn], ["skill.release_request.executed", withdrawn]):
        response = create(admin, {"url": URL, "event_types": chosen})
        assert response.status_code == 400, response.data
        assert response.data["code"] == "invalid_webhook_events"
    assert not HubSkillWebhookEndpoint.objects.exists()


def test_create_without_event_types_subscribes_to_label_moves_only(admin):
    """Not choosing never opts an endpoint into types added later."""
    created = create(admin, {"url": URL})
    assert created.status_code == 201, created.data
    assert created.data["result"]["endpoint"]["event_types"] == ["skill.label.moved"]
    assert HubSkillWebhookEndpoint.objects.get().event_types == ["skill.label.moved"]


@pytest.mark.parametrize("event_type", sorted(EVENT_TYPES))
def test_create_accepts_each_supported_type(admin, event_type):
    created = create(admin, {"url": URL, "event_types": [event_type]})
    assert created.status_code == 201, created.data
    assert created.data["result"]["endpoint"]["event_types"] == [event_type]
    assert HubSkillWebhookEndpoint.objects.get().event_types == [event_type]


def test_create_stores_chosen_types_sorted(admin):
    chosen = sorted(EVENT_TYPES, reverse=True)
    created = create(admin, {"url": URL, "event_types": chosen})
    assert created.status_code == 201, created.data
    assert created.data["result"]["endpoint"]["event_types"] == sorted(EVENT_TYPES)
    assert HubSkillWebhookEndpoint.objects.get().event_types == sorted(EVENT_TYPES)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.7", "169.254.169.254"])
def test_create_rejects_https_url_resolving_to_a_private_address(admin, dns, address):
    dns["address"] = address
    response = create(admin, {"url": "https://localhost.invalid/hook"})
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_webhook_url"
    # Refused on the resolved address, not on the scheme or the name.
    assert "localhost.invalid" in dns["lookups"]
    assert not HubSkillWebhookEndpoint.objects.exists()


def test_create_rejects_unknown_fields_and_requires_key(admin):
    unknown = create(admin, {"url": URL, "secret": "chosen"})
    assert unknown.status_code == 400
    missing = create(admin, key=False)
    assert missing.status_code == 428
    assert missing.data["code"] == "context_precondition_required"
    assert not HubSkillWebhookEndpoint.objects.exists()


def test_create_enforces_enabled_limit(admin, workspace):
    for _ in range(MAX_ENDPOINTS_PER_WORKSPACE):
        make_endpoint(workspace=workspace)
    response = create(admin)
    assert response.status_code == 400
    assert response.data["code"] == "webhook_limit_reached"


def test_create_without_encryption_key_is_unavailable(admin, settings):
    settings.INTEGRATION_ENCRYPTION_KEY = ""
    response = create(admin)
    assert response.status_code == 503
    assert response.data["code"] == "webhook_secret_unavailable"
    assert not HubSkillWebhookEndpoint.objects.exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://receiver.invalid/hooks/path-token-31bd",
        "https://receiver.invalid/hook?token=query-token-31bd",
        "https://receiver.invalid:8443/path-token-31bd/x?token=query-token-31bd",
    ],
)
def test_receiver_tokens_in_path_or_query_are_never_stored_or_returned_in_clear(
    admin, url
):
    created = create(admin, {"url": url})
    assert created.status_code == 201, created.data
    stored = HubSkillWebhookEndpoint.objects.get()
    for field in ("url_ciphertext", "url_display", "description", "secret_hint"):
        value = str(getattr(stored, field))
        assert "path-token" not in value
        assert "query-token" not in value
    assert decrypt_url(stored.url_ciphertext) == url
    assert stored.url_redacted is True
    expected = (
        "https://receiver.invalid:8443"
        if ":8443" in url
        else "https://receiver.invalid"
    )
    assert stored.url_display == expected
    for response in (created, admin.get(BASE)):
        text = str(response.data)
        assert "path-token" not in text
        assert "query-token" not in text


def test_registration_waits_only_a_bounded_time_for_dns(admin):
    from model_hub.services.skills_hub.events import endpoints as service

    release = threading.Event()

    def stalled(*args, **kwargs):
        release.wait(30)
        return address_info(PUBLIC_ADDRESS)

    try:
        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=stalled),
            patch.object(service, "DNS_TIMEOUT_SECONDS", 0.2),
        ):
            started = time.monotonic()
            response = create(admin)
            assert time.monotonic() - started < 5
    finally:
        # Free the shared resolver slot the stalled lookup still holds.
        release.set()
    assert response.status_code == 400
    assert response.data["code"] == "invalid_webhook_url"
    assert not HubSkillWebhookEndpoint.objects.exists()


def test_bare_origin_is_shown_without_a_redaction_marker(admin):
    created = create(admin, {"url": "https://receiver.invalid/"})
    assert created.status_code == 201, created.data
    endpoint = created.data["result"]["endpoint"]
    assert endpoint["url_display"] == "https://receiver.invalid"
    assert endpoint["url_redacted"] is False


@pytest.mark.parametrize("revocation", ["demoted", "key_disabled", "workspace_deleted"])
def test_access_revoked_during_url_validation_creates_nothing(
    admin, user, organization, workspace, revocation
):
    from model_hub.services.skills_hub.events import endpoints as service

    real_validate = service.validate_webhook_url

    def revoke_while_resolving(*args, **kwargs):
        real_validate(*args, **kwargs)
        if revocation == "demoted":
            set_role(
                user, organization, workspace, "workspace_member", Level.WORKSPACE_MEMBER
            )
        elif revocation == "key_disabled":
            OrgApiKey.no_workspace_objects.filter(user=user).update(enabled=False)
        else:
            type(workspace).no_workspace_objects.filter(pk=workspace.pk).update(
                is_active=False
            )

    with patch.object(
        service, "validate_webhook_url", side_effect=revoke_while_resolving
    ):
        response = create(admin)
    assert response.status_code == 403, response.data
    assert "whsec_" not in str(response.data)
    assert not HubSkillWebhookEndpoint.objects.exists()
    assert not HubSkillContextOperation.objects.filter(
        operation="webhook_endpoint"
    ).exists()


def test_admin_decisions_for_replays_and_listings_read_the_primary(
    admin, user, organization, workspace, settings, monkeypatch
):
    """With every model opted into the replica, the admin check behind a replay
    of an existing receipt and behind both listings, and the reads they make,
    are routed to the primary. A replica that has not yet seen a demotion
    therefore cannot hand a former admin endpoint metadata or delivery history."""
    from django.db import router

    from model_hub.services.skills_hub.events import endpoints as service
    from tfc.routers import ReadReplicaRouter

    key = uuid4()
    created = create(admin, {"url": URL}, key)
    assert created.status_code == 201, created.data
    endpoint_id = created.data["result"]["endpoint"]["id"]

    watched = {
        "User",
        "OrganizationMembership",
        "WorkspaceMembership",
        "OrgApiKey",
        "HubSkillContextOperation",
        "HubSkillWebhookEndpoint",
        "HubSkillWebhookDelivery",
    }
    depth = {"service": 0}
    routed = []

    class RecordingRouter(ReadReplicaRouter):
        def db_for_read(self, model, **hints):
            alias = super().db_for_read(model, **hints)
            if depth["service"] and model.__name__ in watched:
                routed.append((model.__name__, alias))
            # The decision is what is checked; the query stays on the test DB.
            return "default"

    def recording(function):
        def wrapper(**kwargs):
            depth["service"] += 1
            try:
                return function(**kwargs)
            finally:
                depth["service"] -= 1

        return wrapper

    settings.READ_REPLICA_OPT_IN = ["ALL_MODELS_USE_READ_REPLICA"]
    monkeypatch.setattr("tfc.routers._replica_configured", lambda: True)
    monkeypatch.setattr(router, "routers", [RecordingRouter()])
    for name in (
        "require_webhook_admin",
        "create_endpoint",
        "list_endpoints",
        "list_deliveries",
    ):
        monkeypatch.setattr(service, name, recording(getattr(service, name)))

    replay = create(admin, {"url": URL}, key)
    assert replay.status_code == 200, replay.data
    assert replay.data["result"]["secret"] is None
    assert admin.get(BASE).status_code == 200
    assert admin.get(f"{BASE}{endpoint_id}/deliveries/").status_code == 200
    names = {name for name, _ in routed}
    assert {
        "User",
        "OrganizationMembership",
        "HubSkillContextOperation",
        "HubSkillWebhookEndpoint",
        "HubSkillWebhookDelivery",
    } <= names
    assert {alias for _, alias in routed} == {"default"}

    # The same principal, demoted, gets no replay and no listings.
    routed.clear()
    set_role(user, organization, workspace, "workspace_member", Level.WORKSPACE_MEMBER)
    responses = [
        create(admin, {"url": URL}, key),
        admin.get(BASE),
        admin.get(f"{BASE}{endpoint_id}/deliveries/"),
    ]
    assert [response.status_code for response in responses] == [403] * 3
    assert all(
        response.data["code"] == "webhook_operation_forbidden"
        for response in responses
    )
    assert endpoint_id not in str([response.data for response in responses])
    assert routed
    assert {alias for _, alias in routed} == {"default"}


def test_an_enabled_endpoint_older_than_a_page_of_disabled_ones_stays_reachable(
    admin, workspace
):
    live = make_endpoint(workspace=workspace)
    for _ in range(30):
        make_endpoint(workspace=workspace, enabled=False)
    first = admin.get(BASE, {"page": 1, "page_size": 25}).data["result"]
    assert first["count"] == 31
    assert first["total_pages"] == 2
    assert first["results"][0]["id"] == str(live.pk)
    assert first["results"][0]["enabled"] is True
    disabled = admin.patch(
        f"{BASE}{live.pk}/", {"enabled": False, "revision": 1}, format="json"
    )
    assert disabled.status_code == 200
    second = admin.get(BASE, {"page": 2, "page_size": 25}).data["result"]
    assert len(second["results"]) == 6


def test_disable_cancels_pending_and_needs_current_revision(
    admin, workspace, hub_skill, hub_actor, publish_skill
):
    endpoint = make_endpoint(workspace=workspace)
    publish_skill(hub_skill)
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)
    assert HubSkillWebhookDelivery.objects.get().status == "pending"
    stale = admin.patch(
        f"{BASE}{endpoint.pk}/", {"enabled": False, "revision": 7}, format="json"
    )
    assert stale.status_code == 409
    assert stale.data["code"] == "webhook_conflict"
    disabled = admin.patch(
        f"{BASE}{endpoint.pk}/", {"enabled": False, "revision": 1}, format="json"
    )
    assert disabled.status_code == 200, disabled.data
    assert disabled.data["result"]["enabled"] is False
    assert disabled.data["result"]["revision"] == 2
    assert disabled.data["result"]["disabled_at"] is not None
    assert HubSkillWebhookDelivery.objects.get().status == "cancelled"
    deliveries = admin.get(f"{BASE}{endpoint.pk}/deliveries/")
    assert deliveries.status_code == 200
    [row] = deliveries.data["result"]["results"]
    assert row["status"] == "cancelled"
    assert row["label"] == "production"
    assert row["skill_id"] == str(hub_skill.pk)
    enabled = admin.patch(
        f"{BASE}{endpoint.pk}/", {"enabled": True, "revision": 2}, format="json"
    )
    assert enabled.status_code == 200
    assert enabled.data["result"]["disabled_at"] is None


def test_reenable_respects_the_limit(admin, workspace):
    disabled = make_endpoint(workspace=workspace, enabled=False)
    for _ in range(MAX_ENDPOINTS_PER_WORKSPACE):
        make_endpoint(workspace=workspace)
    response = admin.patch(
        f"{BASE}{disabled.pk}/", {"enabled": True, "revision": 1}, format="json"
    )
    assert response.status_code == 400
    assert response.data["code"] == "webhook_limit_reached"


@pytest.mark.parametrize("scope", ["workspace", "organization"])
def test_other_scope_endpoint_is_not_found(
    admin, scope, hub_other_workspace, hub_other_org_workspace
):
    foreign = make_endpoint(
        workspace=hub_other_workspace
        if scope == "workspace"
        else hub_other_org_workspace
    )
    patch_response = admin.patch(
        f"{BASE}{foreign.pk}/", {"enabled": False, "revision": 1}, format="json"
    )
    assert patch_response.status_code == 404
    assert admin.get(f"{BASE}{foreign.pk}/deliveries/").status_code == 404
    assert admin.get(BASE).data["result"]["count"] == 0
    foreign.refresh_from_db()
    assert foreign.enabled is True


@pytest.mark.parametrize(
    ("role", "level"),
    [
        ("workspace_member", Level.WORKSPACE_MEMBER),
        ("workspace_viewer", Level.WORKSPACE_VIEWER),
    ],
)
def test_non_admins_cannot_read_or_change_webhooks(
    admin, user, organization, workspace, role, level
):
    endpoint = make_endpoint(workspace=workspace)
    set_role(user, organization, workspace, role, level)
    responses = [
        admin.get(BASE),
        create(admin),
        admin.patch(
            f"{BASE}{endpoint.pk}/", {"enabled": False, "revision": 1}, format="json"
        ),
        admin.get(f"{BASE}{endpoint.pk}/deliveries/"),
    ]
    assert [response.status_code for response in responses] == [403] * 4
    assert responses[0].data["code"] == "webhook_operation_forbidden"
    assert responses[3].data["code"] == "webhook_operation_forbidden"
    if role == "workspace_member":
        assert responses[1].data["code"] == "webhook_operation_forbidden"
    assert HubSkillWebhookEndpoint.objects.count() == 1
    endpoint.refresh_from_db()
    assert endpoint.enabled is True


def test_workspace_admin_can_manage(admin, user, organization, workspace):
    set_role(user, organization, workspace, "workspace_admin", Level.WORKSPACE_ADMIN)
    assert create(admin).status_code == 201
    assert admin.get(BASE).data["result"]["count"] == 1


def test_system_key_is_rejected(user, organization, workspace):
    client = client_for(user, organization, workspace, kind="system")
    for response in (client.get(BASE), create(client)):
        assert response.status_code == 403
        assert response.data["code"] == "principal_not_supported"
    assert not HubSkillWebhookEndpoint.objects.exists()
