"""POST /accounts/omega/trigger-admission/: EE's signed check of a trigger's stored owner (OME-2220)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
import uuid

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.host_events.config import READY, EventChannelConfig, load_config
from accounts.models.organization_membership import OrganizationMembership
from accounts.tests.omega_test_support import (
    PRODUCTS,
    install_rollout,
    make_member,
    remove_rollout,
)
from accounts.views import omega_trigger_admission
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


@pytest.fixture
def rollout(monkeypatch):
    return install_rollout(monkeypatch)


@pytest.fixture
def no_rollout(monkeypatch):
    remove_rollout(monkeypatch)


URL = "/accounts/omega/trigger-admission/"
ISSUER = "https://omega-issuer.example.test"
KEY_ID = "admission-1"


@pytest.fixture
def channel_secret():
    return secrets.token_hex(32).encode()


@pytest.fixture
def channel(monkeypatch, channel_secret):
    config = EventChannelConfig(
        state=READY,
        issuer=ISSUER,
        url="https://ee.example.test/host/events",
        key_id=KEY_ID,
        secret=channel_secret,
    )
    monkeypatch.setattr(omega_trigger_admission, "load_config", lambda: config)
    return config


def body_for(user, workspace, **overrides):
    value = {
        "issuer": ISSUER,
        "subject": str(user.pk),
        "organizationId": str(workspace.organization_id),
        "workspaceId": str(workspace.pk),
        "product": "console",
        "nonce": str(uuid.uuid4()),
        "timestamp": int(time.time()),
    }
    value.update(overrides)
    return json.dumps(value).encode()


def post(body, secret, key_id=KEY_ID):
    signature = hmac.new(
        secret, omega_trigger_admission.DOMAIN + body, hashlib.sha256
    ).hexdigest()
    return APIClient().generic(
        "POST",
        URL,
        body,
        content_type="application/json",
        HTTP_X_OMEGA_ADMISSION_KEY_ID=key_id,
        HTTP_X_OMEGA_ADMISSION_SIGNATURE=signature,
    )


def test_route_is_mounted():
    assert reverse("omega_trigger_admission") == URL


def test_unconfigured_channel_is_503(user, workspace, monkeypatch, channel_secret):
    for name in ("OMEGA_SQUAD_DELEGATION_ISSUER", "OMEGA_HOST_EVENTS_URL"):
        monkeypatch.delenv(name, raising=False)
    response = post(body_for(user, workspace), channel_secret)
    assert response.status_code == 503
    assert response.json() == {"error": "admission_unavailable"}


def test_the_channel_reads_a_private_secret_file(monkeypatch, tmp_path, channel_secret):
    secret_file = tmp_path / "host-events-secret"
    secret_file.write_bytes(channel_secret)
    os.chmod(secret_file, 0o600)
    monkeypatch.setenv("OMEGA_SQUAD_DELEGATION_ISSUER", ISSUER)
    monkeypatch.setenv("OMEGA_HOST_EVENTS_URL", "https://ee.example.test/host/events")
    monkeypatch.setenv("OMEGA_HOST_EVENTS_KEY_ID", KEY_ID)
    monkeypatch.setenv("OMEGA_HOST_EVENTS_SECRET_FILE", str(secret_file))
    config = load_config()
    assert config.state == READY and config.secret == channel_secret
    os.chmod(secret_file, 0o644)
    assert load_config().state != READY


def test_owner_admitted_gets_the_workspace_products(user, workspace, channel, rollout):
    body = body_for(user, workspace)
    response = post(body, channel.secret)
    assert response.status_code == 200, response.content
    assert response.json() == {
        "nonce": json.loads(body)["nonce"],
        "products": PRODUCTS,
    }
    assert response["Cache-Control"] == "no-store"


def test_without_the_rollout_app_the_owner_is_not_admitted(
    user, workspace, channel, no_rollout
):
    response = post(body_for(user, workspace), channel.secret)
    assert response.status_code == 403
    assert response.json()["code"] == "omega_not_admitted"


def test_unreadable_rollout_store_is_503(user, workspace, channel, rollout):
    rollout.unavailable = True
    response = post(body_for(user, workspace), channel.secret)
    assert response.status_code == 503
    assert response.json() == {"error": "admission_unavailable"}


def test_removed_owner_is_refused_with_a_reason(user, workspace, channel, rollout):
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        is_active=False
    )
    response = post(body_for(user, workspace), channel.secret)
    assert response.status_code == 200
    assert response.json()["products"] == {}
    assert response.json()["reason"] == "owner_removed"
    assert rollout.calls == []


def test_a_member_may_not_keep_a_trigger_running(user, workspace, channel, rollout):
    member = make_member(
        user.organization,
        workspace,
        org_level=Level.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    response = post(body_for(member, workspace), channel.secret)
    assert response.status_code == 200
    assert response.json()["reason"] == "owner_role_denied"
    assert response.json()["products"] == {}


@pytest.mark.parametrize(
    "case",
    [
        "wrong_secret",
        "wrong_key_id",
        "other_issuer",
        "other_product",
        "stale",
        "huge_timestamp",
        "float_timestamp",
        "extra_field",
        "not_json",
        "too_large",
    ],
)
def test_bad_requests_are_refused(user, workspace, channel, rollout, case):
    secret, key_id = channel.secret, KEY_ID
    body = body_for(user, workspace)
    if case == "wrong_secret":
        secret = secrets.token_hex(32).encode()
    elif case == "wrong_key_id":
        key_id = "admission-2"
    elif case == "other_issuer":
        body = body_for(user, workspace, issuer="https://elsewhere.example.test")
    elif case == "other_product":
        body = body_for(user, workspace, product="hub")
    elif case == "stale":
        body = body_for(user, workspace, timestamp=int(time.time()) - 120)
    elif case == "huge_timestamp":
        body = body_for(user, workspace, timestamp=10**400)
    elif case == "float_timestamp":
        body = body_for(user, workspace, timestamp=time.time())
    elif case == "extra_field":
        body = body_for(user, workspace, extra="x")
    elif case == "not_json":
        body = b"not json"
    elif case == "too_large":
        body = body_for(user, workspace, nonce="x" * 5000)
    response = post(body, secret, key_id)
    assert response.status_code == 401
    assert response.json() == {"error": "admission_refused"}
    assert rollout.calls == []
