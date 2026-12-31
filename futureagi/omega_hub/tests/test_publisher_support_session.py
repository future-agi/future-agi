"""A session started by support reads a publisher's pages but cannot change them."""

from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from accounts.services.sos_service import start_sos_session
from omega_hub.models import (
    AuditEvent,
    CheckJob,
    Entry,
    HubToken,
    Publisher,
    Submission,
    Version,
)
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import entry_files, submit, token_client

pytestmark = pytest.mark.django_db

API = "/omega-hub/v1"
PROFILE = f"{API}/publishers/c-test"
ENTRY = f"{API}/entries/c-test/notes-plugin"
PNG = b"\x89PNG\r\n\x1a\n"
MODELS = (AuditEvent, CheckJob, Entry, Publisher, Submission, Version)


def _rows():
    return [list(model.objects.order_by("pk").values()) for model in MODELS]


def _upload_picture(client):
    picture = SimpleUploadedFile("new.png", PNG, content_type="image/png")
    return client.post(f"{PROFILE}/avatar", {"avatar": picture}, format="multipart")


def _write(client, action, world, waiting):
    if action == "submit":
        return submit(client, "c-test", entry_files("first-agent"))
    if action == "avatar":
        return _upload_picture(client)
    if action == "update":
        return client.patch(PROFILE, {"bio": "Tides and winds."}, format="json")
    organization = {
        "handle": "carol-boats",
        "kind": "organization",
        "displayName": "Carol Boats",
        "organizationId": str(world.carol.organization.id),
    }
    path, data = {
        "withdraw": (f"{API}/submissions/{waiting}/withdraw", {}),
        "yank": (f"{ENTRY}/versions/1.0.0/yank", {"reason": "It leaks."}),
        "unlist": (f"{ENTRY}/unlist", {}),
        "create": (f"{API}/publishers", organization),
        "verify": (f"{PROFILE}/verification-request", {"evidence": "See my site."}),
    }[action]
    return client.post(path, data, format="json")


@pytest.fixture
def support(world):
    client = APIClient()
    access = start_sos_session(world.carol.user, source="test")["access"]
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(world.carol.organization.id),
        HTTP_X_WORKSPACE_ID=str(world.carol.workspace.id),
    )
    return client


@pytest.fixture
def waiting(world):
    """The id of an upload that waits for its checks, beside one published entry."""
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    created = submit(world.c, "c-test", entry_files("first-agent"))
    assert created.status_code == 201, created.content
    return created.json()["id"]


@pytest.mark.parametrize(
    ("action", "status"),
    [
        ("submit", 201),
        ("withdraw", 200),
        ("yank", 200),
        ("unlist", 200),
        ("create", 201),
        ("update", 200),
        ("avatar", 200),
        ("verify", 200),
    ],
)
def test_only_the_owners_own_session_writes(world, support, waiting, action, status):
    before = _rows()

    refused = _write(support, action, world, waiting)

    assert refused.status_code == 403, refused.content
    assert refused.json()["error"]["code"] == "support_session"
    assert _rows() == before

    allowed = _write(world.c, action, world, waiting)
    assert allowed.status_code == status, allowed.content
    assert _rows() != before


def test_a_support_session_still_reads(world, support, waiting):
    assert _upload_picture(world.c).status_code == 200

    for path in (
        f"{API}/me",
        f"{API}/me/tokens",
        f"{API}/submissions",
        f"{API}/submissions/{waiting}",
        f"{API}/submissions/{waiting}/bundle",
        f"{API}/publishers",
        PROFILE,
        f"{PROFILE}/avatar",
        ENTRY,
    ):
        answer = support.get(path)
        assert answer.status_code == 200, (path, answer.content)


def test_a_support_session_can_still_revoke_a_token(world, support):
    token = world.token_c_obj

    revoked = support.delete(f"{API}/me/tokens/{token.pk}")

    assert revoked.status_code == 200, revoked.content
    assert HubToken.objects.get(pk=token.pk).revoked_at is not None


@pytest.mark.parametrize(
    ("action", "status"), [("submit", 201), ("withdraw", 200), ("yank", 200)]
)
def test_a_hub_token_still_publishes(world, waiting, action, status):
    client = token_client(world.token_c)

    allowed = _write(client, action, world, waiting)

    assert allowed.status_code == status, allowed.content
    assert client.get(f"{API}/submissions").status_code == 200
