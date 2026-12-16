"""Regression tests for per-socket attachment read cap and ordinary-login detached revocation."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from accounts.models import Organization, User
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.falcon_ai.consumers import (
    MAX_CONCURRENT_ATTACHMENT_READS_PER_ORG,
    MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET,
    FalconAIConsumer,
    _get_org_attachment_semaphore,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_attachment_consumer(org_id: str) -> FalconAIConsumer:
    consumer = FalconAIConsumer.__new__(FalconAIConsumer)
    consumer.organization = SimpleNamespace(id=org_id, pk=org_id)
    consumer.organization_id = org_id
    consumer.user = SimpleNamespace(id="user-1")
    return consumer


@pytest.mark.asyncio
async def test_single_chat_with_ten_slow_images_holds_at_most_two_threads_while_other_chat_finishes():
    """One chat with 10 slow images holds <= 2 pool threads while another chat finishes promptly."""
    org_id = str(uuid4())
    chat_a = _make_attachment_consumer(org_id)
    chat_b = _make_attachment_consumer(org_id)

    lock = threading.Lock()
    in_flight_a = 0
    max_in_flight_a = 0
    two_started = threading.Event()
    release_slow = threading.Event()

    def slow_read_a(self, falcon_file, size, deadline=None):
        nonlocal in_flight_a, max_in_flight_a
        with lock:
            in_flight_a += 1
            if in_flight_a > max_in_flight_a:
                max_in_flight_a = in_flight_a
            if in_flight_a >= MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET:
                two_started.set()
        release_slow.wait(timeout=5.0)
        with lock:
            in_flight_a -= 1
        return f"img-a-{falcon_file.id}"

    def fast_read_b(self, falcon_file, size, deadline=None):
        return "img-b-ok"

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10.0
    files_a = [
        SimpleNamespace(id=uuid4(), size=128, organization_id=org_id) for _ in range(10)
    ]
    file_b = SimpleNamespace(id=uuid4(), size=128, organization_id=org_id)

    chat_a._read_attachment = slow_read_a.__get__(chat_a, FalconAIConsumer)
    chat_b._read_attachment = fast_read_b.__get__(chat_b, FalconAIConsumer)

    with patch.object(FalconAIConsumer, "_log_unreadable_attachment"):
        tasks_a = [
            asyncio.create_task(chat_a._await_attachment_read(f, deadline))
            for f in files_a
        ]
        # Wait until Chat A has filled its 2-slot per-socket cap.
        assert await asyncio.to_thread(two_started.wait, 5.0)
        # Give any excess tasks a brief window to prove they stay queued behind the cap.
        await asyncio.sleep(0.05)
        assert max_in_flight_a == MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET

        # Another chat in the SAME organization still completes promptly while Chat A is blocked.
        result_b = await asyncio.wait_for(
            chat_b._await_attachment_read(file_b, deadline), timeout=2.0
        )
        assert result_b == "img-b-ok"

        release_slow.set()
        results_a = await asyncio.gather(*tasks_a)

    assert len(results_a) == 10
    assert all(r is not None and r.startswith("img-a-") for r in results_a)
    assert max_in_flight_a == MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET


@pytest.mark.asyncio
async def test_cancelling_attachment_read_while_waiting_on_org_semaphore_releases_socket_slot():
    """Cancelling reads blocked on the org semaphore must release per-socket slots."""
    org_id = str(uuid4())
    consumer = _make_attachment_consumer(org_id)
    consumer._read_attachment = (
        lambda falcon_file, size, deadline=None: "recovered-ok"
    )

    loop = asyncio.get_running_loop()
    org_sem = _get_org_attachment_semaphore(loop, org_id)
    for _ in range(MAX_CONCURRENT_ATTACHMENT_READS_PER_ORG):
        await org_sem.acquire()

    try:
        deadline = loop.time() + 10.0
        files = [
            SimpleNamespace(id=uuid4(), size=64, organization_id=org_id)
            for _ in range(MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET)
        ]
        queued_tasks = [
            asyncio.create_task(consumer._await_attachment_read(f, deadline))
            for f in files
        ]
        await asyncio.sleep(0.05)

        for task in queued_tasks:
            task.cancel()
        results = await asyncio.gather(*queued_tasks, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) for r in results)
    finally:
        for _ in range(MAX_CONCURRENT_ATTACHMENT_READS_PER_ORG):
            org_sem.release()

    # If socket_sem slots leaked on CancelledError, this read would deadlock until timeout.
    recovered_file = SimpleNamespace(id=uuid4(), size=64, organization_id=org_id)
    result = await asyncio.wait_for(
        consumer._await_attachment_read(recovered_file, loop.time() + 5.0),
        timeout=2.0,
    )
    assert result == "recovered-ok"


@pytest.mark.django_db
def test_detached_access_allowed_now_refuses_revoked_ordinary_login_token():
    """Revoking an ordinary (non-SAML) login AuthToken stops detached run access."""
    org = Organization.objects.create(
        name=f"falcon-detach-{uuid4().hex[:8]}",
        display_name="Falcon Detach Org",
    )
    user = User.objects.create_user(
        email=f"falcon-detach-{uuid4().hex[:8]}@example.com",
        password="TestPassword123!",
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    workspace = Workspace.no_workspace_objects.create(
        name=f"ws-{uuid4().hex[:8]}",
        organization=org,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role="member",
    )
    token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS,
        is_active=True,
    )

    consumer = FalconAIConsumer.__new__(FalconAIConsumer)
    consumer.user = user
    consumer.organization = org
    consumer.organization_id = str(org.pk)
    consumer.workspace = workspace
    consumer.scope = {"auth_token_id": token.id}

    assert consumer._detached_access_allowed_now() is True

    # Simulate ordinary logout retiring the access token row.
    AuthToken.objects.filter(pk=token.pk).update(is_active=False)
    assert consumer._detached_access_allowed_now() is False

    # Deleting the token row also fails closed.
    AuthToken.objects.filter(pk=token.pk).delete()
    assert consumer._detached_access_allowed_now() is False
