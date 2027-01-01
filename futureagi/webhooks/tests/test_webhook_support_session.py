"""A support session reads the webhooks API and changes nothing through it.

Each write route is called three ways as the same organization Admin: with a support
session, with the Admin's own sign-in and with the Admin's own API key.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.urls import reverse

from accounts.models.audit_log import AuditLog
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from tfc.constants.levels import Level
from tfc.tests.sign_in import SignedInClient, sign_in
from webhooks import api_deliveries, api_endpoint_ops, api_test, crypto
from webhooks.core.signing import new_secret
from webhooks.models import (
    ApiAction,
    Delivery,
    Endpoint,
    EndpointState,
    Event,
    Policy,
    Secret,
    Subscription,
)
from webhooks.store import OrmStore
from webhooks.tests.api_support import client_for, person, pub
from webhooks.tests.factories import make_endpoint
from webhooks.urls import urlpatterns
from webhooks.views import WebhookAPIView

pytestmark = [pytest.mark.django_db, pytest.mark.api]

WRITE_METHODS = ("post", "put", "patch", "delete")
STORED: tuple[Any, ...] = (
    ApiAction,
    Delivery,
    Endpoint,
    EndpointState,
    Event,
    Policy,
    Secret,
    Subscription,
)
PREVIEW = "webhooks-preview"
NEW_ENDPOINT = {
    "name": "new-hook",
    "url": "https://hooks.acme.ai/new",
    "subscriptions": [{"event_type": "prompt.*"}],
}
MOVED_ENDPOINT = {"name": "moved-hook", "url": "https://hooks.acme.ai/moved"}
SAMPLE = {"event_type": "prompt.label.changed"}

# (route name, method, the scene's row in the path, body, status for the Admin)
WRITES: list[tuple[str, str, str | None, dict[str, Any] | None, int]] = [
    ("webhooks-endpoints", "post", None, NEW_ENDPOINT, 201),
    ("webhooks-endpoint", "patch", "endpoint", MOVED_ENDPOINT, 200),
    ("webhooks-endpoint", "delete", "endpoint", None, 200),
    ("webhooks-endpoint-enable", "post", "turned_off", {}, 200),
    ("webhooks-endpoint-disable", "post", "endpoint", {}, 200),
    ("webhooks-endpoint-resume", "post", "endpoint", {"mode": "send"}, 200),
    ("webhooks-endpoint-rotate-secret", "post", "endpoint", {}, 200),
    ("webhooks-endpoint-revoke-previous-secret", "post", "endpoint", {}, 200),
    ("webhooks-endpoint-test", "post", "endpoint", SAMPLE, 202),
    ("webhooks-delivery-redeliver", "post", "failed", {}, 202),
    ("webhooks-deliveries-redeliver", "post", None, {"status": "failed"}, 200),
    ("webhooks-policy", "put", None, {"members_can_manage": True}, 200),
    ("webhooks-policy-workspace", "put", "workspace", {"allowed_hosts": []}, 200),
    (PREVIEW, "post", None, SAMPLE, 200),
]
READS: list[tuple[str, str | None]] = [
    ("webhooks-endpoints", None),
    ("webhooks-endpoint", "endpoint"),
    ("webhooks-endpoint-deliveries", "endpoint"),
    ("webhooks-endpoint-activity", "endpoint"),
    ("webhooks-deliveries", None),
    ("webhooks-delivery", "failed"),
    ("webhooks-events", None),
    ("webhooks-event-types", None),
    ("webhooks-egress-ips", None),
    ("webhooks-policy", None),
    ("webhooks-policy-workspace", "workspace"),
]

each_write = pytest.mark.parametrize(
    ("route", "method", "target", "body", "expected"),
    WRITES,
    ids=[f"{method}-{route}" for route, method, *_ in WRITES],
)


@pytest.fixture
def wake(monkeypatch):
    """Stands in for the signal that wakes the sender; a test send does not wait."""
    signal = MagicMock()
    for module in (api_deliveries, api_endpoint_ops, api_test):
        monkeypatch.setattr(module, "notify", signal)
    monkeypatch.setattr(api_test, "TEST_WAIT_S", 0.0)
    return signal


@pytest.fixture
def scene(env, wake, organization, workspace):
    """An endpoint with two live secrets, one failed and one paused delivery, a second
    endpoint that is turned off, and an organization Admin."""
    endpoint = make_endpoint(organization, workspace, name="live-hook")
    Secret.objects.create(
        organization=organization,
        endpoint=endpoint,
        secret_encrypted=crypto.encrypt(new_secret()),
        tail="prev",
        state="previous",
    )
    for key in ("first", "second"):
        pub(organization, workspace, key)
    OrmStore().fan_out(int(time.time() * 1000), 10)
    failed, paused = Delivery.objects.filter(endpoint=endpoint).order_by("id")
    Delivery.objects.filter(id=failed.id).update(status="failed")
    Delivery.objects.filter(id=paused.id).update(status="paused")
    EndpointState.objects.filter(endpoint=endpoint).update(paused_count=1)
    turned_off = make_endpoint(
        organization,
        workspace,
        name="off-hook",
        status="disabled_manual",
        disabled_reason="manual",
    )
    admin = person(organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, "admin")
    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        endpoint=endpoint,
        turned_off=turned_off,
        failed=failed,
        admin=admin,
    )


def _support_client(scene) -> SignedInClient:
    access = start_sos_session(scene.admin, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(scene.organization.id),
        HTTP_X_WORKSPACE_ID=str(scene.workspace.id),
    )
    return client


def _own_client(scene, credential):
    if credential == "api_key":
        return client_for(scene.admin, scene.organization, scene.workspace)
    return sign_in(scene.admin, workspace=scene.workspace)


def _path(scene, route, target):
    return reverse(route, args=[getattr(scene, target).id] if target else [])


def _call(client, scene, route, method, target, body):
    if route == "webhooks-deliveries-redeliver":
        body = {**body, "endpoint": scene.endpoint.id}
    return getattr(client, method)(_path(scene, route, target), body, format="json")


def _stored():
    """Every webhooks row, with its audit entries."""
    rows = {m.__name__: list(m.objects.order_by("pk").values()) for m in STORED}
    audit = AuditLog.no_workspace_objects.filter(scope="webhooks")
    rows["AuditLog"] = list(audit.order_by("pk").values())
    return rows


def _assert_support_refused(response) -> None:
    assert response.status_code == 403, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@each_write
def test_support_session_cannot_write(
    scene, wake, route, method, target, body, expected
):
    saved = _stored()

    response = _call(_support_client(scene), scene, route, method, target, body)

    _assert_support_refused(response)
    assert _stored() == saved
    wake.assert_not_called()


@pytest.mark.parametrize("credential", ["sign_in", "api_key"])
@each_write
def test_admin_still_writes(scene, route, method, target, body, expected, credential):
    saved = _stored()

    response = _call(_own_client(scene, credential), scene, route, method, target, body)

    assert response.status_code == expected, response.content
    # A preview only renders a sample request, so it stores nothing for anyone.
    assert (_stored() != saved) is (route != PREVIEW)


@pytest.mark.parametrize(
    ("route", "method", "target"),
    [
        ("webhooks-endpoint", "put", "endpoint"),
        ("webhooks-events", "post", None),
        ("webhooks-policy", "patch", None),
        ("webhooks-policy-workspace", "patch", "workspace"),
    ],
)
def test_support_session_is_refused_on_methods_a_route_lacks(
    scene, route, method, target
):
    refused = _call(_support_client(scene), scene, route, method, target, {})
    own = _call(_own_client(scene, "sign_in"), scene, route, method, target, {})

    _assert_support_refused(refused)
    assert own.status_code == 405, own.content


@pytest.mark.parametrize(("route", "target"), READS, ids=[r for r, _ in READS])
def test_support_session_still_reads(scene, route, target):
    response = _support_client(scene).get(_path(scene, route, target))

    assert response.status_code == 200, response.content
    assert response.json()["status"] is True


@pytest.mark.parametrize("method", ["head", "options"])
def test_support_session_keeps_the_other_safe_methods(scene, method):
    path = _path(scene, "webhooks-endpoint", "endpoint")

    response = getattr(_support_client(scene), method)(path)

    assert response.status_code == 200, response.content


def test_every_route_refuses_support_writes_and_is_covered_here():
    reads: set[str | None] = set()
    writes: set[tuple[str | None, str]] = set()
    for pattern in urlpatterns:
        callback: Any = pattern.callback
        view = callback.view_class
        assert issubclass(view, WebhookAPIView), pattern.name
        if hasattr(view, "get"):
            reads.add(pattern.name)
        writes |= {(pattern.name, m) for m in WRITE_METHODS if hasattr(view, m)}

    assert reads == {route for route, _ in READS}
    assert writes == {(route, method) for route, method, *_ in WRITES}
