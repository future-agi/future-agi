"""Template stream authorization with synthetic models and a stub channel layer."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync

from sockets.consumer import DataConsumer
from sockets.membership import MEMBERSHIP_CLOSE_CODE


@pytest.mark.django_db(transaction=True)
def test_only_the_templates_workspace_grants_access(user, organization, workspace):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from model_hub.models.run_prompt import PromptTemplate
    from sockets.template_scope import template_workspace_access
    from tfc.constants.levels import Level

    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        role="Member", level=Level.MEMBER
    )
    other = Workspace.no_workspace_objects.create(
        name="Other", organization=organization, created_by=user
    )
    WorkspaceMembership.no_workspace_objects.create(workspace=other, user=user)
    template = PromptTemplate.no_workspace_objects.create(
        name="Synthetic template", organization=organization, workspace=workspace
    )
    can_subscribe = async_to_sync(template_workspace_access)
    assert can_subscribe(user.pk, organization.pk, template.pk) is True
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(is_active=False)
    assert can_subscribe(user.pk, organization.pk, template.pk) is False
    assert user.can_access_workspace(other)


@pytest.mark.django_db(transaction=True)
def test_a_legacy_workspace_admin_row_does_not_open_every_workspace(
    user, organization, workspace
):
    from django.contrib.auth import get_user_model

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from model_hub.models.run_prompt import PromptTemplate
    from sockets.template_scope import template_workspace_access
    from tfc.constants.levels import Level

    # The caller's organization row is the ("workspace_admin", 8) pair an old
    # data migration stored; the caller has no row in the template's workspace.
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        role="workspace_admin", level=Level.ADMIN
    )
    other = Workspace.no_workspace_objects.create(
        name="Other", organization=organization, created_by=user
    )
    WorkspaceMembership.no_workspace_objects.filter(user=user, workspace=other).update(
        is_active=False
    )
    template = PromptTemplate.no_workspace_objects.create(
        name="Synthetic template", organization=organization, workspace=other
    )
    # Another member of the organization is Admin: the check reads the caller's
    # own row, not any Admin row of the organization.
    admin = get_user_model().objects.create_user(
        email="synthetic-admin@example.test",
        password="testpass123",
        name="synthetic-admin",
        organization=organization,
        organization_role="Admin",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=admin,
        organization=organization,
        role="Admin",
        level=Level.ADMIN,
        is_active=True,
    )
    can_subscribe = async_to_sync(template_workspace_access)
    assert can_subscribe(user.pk, organization.pk, template.pk) is False
    assert can_subscribe(admin.pk, organization.pk, template.pk) is True


@pytest.fixture
def consumer():
    socket = DataConsumer()
    socket.organization_id = str(uuid4())
    socket.room_group_name = f"org_{socket.organization_id}"
    socket.user = SimpleNamespace(id=uuid4())
    socket.scope = {}
    socket.channel_name = "synthetic-channel"
    socket.channel_layer = AsyncMock()
    socket.close = AsyncMock()
    socket.send_json = AsyncMock()
    socket._membership.mark_validated()
    return socket


@pytest.mark.django_db(transaction=True)
def test_deleted_template_cannot_rejoin_as_an_ordinary_uuid(
    consumer, user, organization, workspace
):
    from model_hub.models.run_prompt import PromptTemplate

    consumer.user = user
    consumer.organization_id = str(organization.pk)
    template = PromptTemplate.no_workspace_objects.create(
        name="Transient template", organization=organization, workspace=workspace
    )
    target = str(template.pk)
    async_to_sync(consumer.handle_subscribe)({"uuid": target})
    consumer.channel_layer.group_add.assert_awaited_once()

    PromptTemplate._base_manager.filter(pk=template.pk).delete()
    assert not PromptTemplate._base_manager.filter(pk=template.pk).exists()
    async_to_sync(consumer.membership_changed)(
        {"organization_id": str(organization.pk)}
    )
    assert consumer.send_json.await_args.args[0]["type"] == "subscription_denied"
    assert consumer.current_subscription is None

    async_to_sync(consumer.handle_subscribe)({"uuid": target.upper()})
    assert consumer.send_json.await_args.args[0]["type"] == "error"
    consumer.channel_layer.group_add.assert_awaited_once()
    consumer.send_json.reset_mock()
    async_to_sync(consumer.send_data)(event("subscription", target, "late"))
    consumer.send_json.assert_not_awaited()


def test_workspace_denial_does_not_join_template_group(consumer):
    target = uuid4()
    with patch(
        "sockets.consumer.template_workspace_access",
        new_callable=AsyncMock,
        create=True,
    ) as access:
        access.return_value = False
        asyncio.run(consumer.handle_subscribe({"uuid": str(target)}))
    consumer.channel_layer.group_add.assert_not_awaited()
    assert consumer.current_subscription is None
    assert consumer.send_json.await_args.args[0]["type"] == "error"
    access.assert_awaited_once_with(consumer.user.id, consumer.organization_id, target)


async def subscribe(consumer, target):
    with patch(
        "sockets.consumer.template_workspace_access", AsyncMock(return_value=True)
    ):
        await consumer.handle_subscribe({"uuid": str(target)})
    consumer.send_json.reset_mock()


def event(kind, target, marker):
    return {"target": {"kind": kind, "id": str(target)}, "data": {"marker": marker}}


@pytest.mark.parametrize("access", [False, None], ids=["denied", "deleted"])
@pytest.mark.parametrize("trigger", ["broadcast", "signal"])
def test_workspace_loss_preserves_organization_notifications(consumer, access, trigger):
    target = uuid4()
    notification = event("organization", consumer.organization_id, "notice")
    org_check = AsyncMock(return_value=True)

    async def run():
        await subscribe(consumer, target)
        group = consumer.current_subscription
        chunk = event("subscription", target, "chunk")
        await consumer.send_data(chunk)
        consumer.send_json.assert_awaited_once_with(chunk["data"])
        consumer.send_json.reset_mock()
        if trigger == "signal":
            await consumer.membership_changed(
                {"organization_id": consumer.organization_id}
            )
        else:
            clock.monotonic.return_value += 1
        await consumer.send_data(notification)
        await consumer.send_data(chunk)  # Already queued for the discarded group.
        assert consumer.current_subscription is None
        assert consumer._membership.template_id is None
        consumer.channel_layer.group_discard.assert_awaited_once_with(
            group, consumer.channel_name
        )
        consumer.close.assert_not_awaited()
        denial, broadcast = consumer.send_json.await_args_list
        assert denial.args[0]["type"] == "subscription_denied"
        assert denial.args[0]["uuid"] == str(target)
        assert broadcast.args == (notification["data"],)
        org_check.assert_awaited_once_with(consumer.user.id, consumer.organization_id)

    with (
        patch(
            "sockets.membership.template_workspace_access",
            AsyncMock(side_effect=[True, access]),
        ),
        patch("sockets.membership.database_sync_to_async", return_value=org_check),
        patch("sockets.membership.time") as clock,
    ):
        clock.monotonic.return_value = 100.0
        asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_template_stream_query_budget_and_forced_org_revocation(
    consumer, user, organization, workspace, django_assert_num_queries
):
    from accounts.models.organization_membership import OrganizationMembership
    from model_hub.models.run_prompt import PromptTemplate

    consumer.user = user
    consumer.organization_id = str(organization.pk)
    template = PromptTemplate.no_workspace_objects.create(
        name="Stream template", organization=organization, workspace=workspace
    )
    target = str(template.pk)
    chunk = event("subscription", target, "chunk")

    async def stream():
        for _ in range(1000):
            await consumer.send_data(chunk)

    # Count actual SQL, not calls to an async wrapper. Freeze time to measure
    # the high-throughput path: one SQL query per 64 frames, starting at 1.
    with patch("sockets.membership.time") as clock:
        clock.monotonic.return_value = 100.0
        with django_assert_num_queries(1):
            async_to_sync(consumer.handle_subscribe)({"uuid": target})
        consumer.send_json.reset_mock()
        consumer._membership.cache_org_2fa(True)
        with django_assert_num_queries(16):
            async_to_sync(stream)()
        assert consumer.send_json.await_count == 1000
        consumer.send_json.reset_mock()

        # The workspace grant is still active, but cannot authorize a socket
        # after org removal. Even within the budget the event must check now.
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)
        async_to_sync(consumer.membership_changed)(
            {"organization_id": str(organization.pk)}
        )
        consumer.close.assert_awaited_once_with(code=MEMBERSHIP_CLOSE_CODE)
        consumer.send_json.assert_not_awaited()


def test_disconnect_during_template_check_stops_followup_checks(consumer):
    target = uuid4()

    async def run():
        await subscribe(consumer, target)
        entered, release = asyncio.Event(), asyncio.Event()

        async def recheck(*args):
            entered.set()
            await release.wait()
            return False

        chunk = event("subscription", target, "queued")
        with (
            patch(
                "sockets.membership.template_workspace_access", side_effect=recheck
            ) as check,
            patch("sockets.membership.database_sync_to_async") as org_check,
        ):
            delivery = asyncio.create_task(consumer.send_data(chunk))
            await asyncio.wait_for(entered.wait(), timeout=2)
            await consumer.disconnect(1000)
            release.set()
            await delivery
            await consumer.membership_changed(
                {"organization_id": consumer.organization_id}
            )
            await consumer.send_data(chunk)
            check.assert_awaited_once()
            org_check.assert_not_called()
        consumer.send_json.assert_not_awaited()
        consumer.close.assert_not_awaited()

    asyncio.run(run())


def test_template_and_org_loss_closes_without_delivering(consumer):
    target = uuid4()

    async def run():
        await subscribe(consumer, target)
        await consumer.membership_changed({"organization_id": consumer.organization_id})
        await consumer.send_data(
            event("organization", consumer.organization_id, "notice")
        )
        consumer.send_json.assert_not_awaited()
        consumer.close.assert_awaited_once_with(code=MEMBERSHIP_CLOSE_CODE)

    with (
        patch(
            "sockets.membership.template_workspace_access",
            AsyncMock(return_value=False),
        ),
        patch(
            "sockets.membership.database_sync_to_async",
            return_value=AsyncMock(return_value=False),
        ),
    ):
        asyncio.run(run())


def test_uncertain_org_check_retries_without_dropping_subscription(consumer):
    from django.db import OperationalError

    target = uuid4()
    notification = event("organization", consumer.organization_id, "notice")

    async def run():
        await subscribe(consumer, target)
        await consumer.membership_changed({"organization_id": consumer.organization_id})
        assert consumer._membership.revalidation_pending
        assert consumer._membership.template_id == target
        consumer.channel_layer.group_discard.assert_not_awaited()
        consumer.send_json.assert_not_awaited()
        await consumer.send_data(notification)
        consumer.close.assert_not_awaited()
        assert consumer.send_json.await_args.args == (notification["data"],)
        assert not consumer._membership.revalidation_pending

    with (
        patch(
            "sockets.membership.template_workspace_access",
            AsyncMock(return_value=False),
        ),
        patch(
            "sockets.membership.database_sync_to_async",
            return_value=AsyncMock(side_effect=[OperationalError(), True]),
        ),
    ):
        asyncio.run(run())


def test_stale_workspace_denial_does_not_drop_replacement(consumer):
    target = uuid4()

    async def run():
        await subscribe(consumer, target)
        entered, release = asyncio.Event(), asyncio.Event()

        async def recheck(*args):
            entered.set()
            await release.wait()
            return False

        with (
            patch("sockets.membership.template_workspace_access", recheck),
            patch(
                "sockets.membership.database_sync_to_async",
                return_value=AsyncMock(return_value=True),
            ),
        ):
            delivery = asyncio.create_task(
                consumer.send_data(event("subscription", target, "old"))
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            await subscribe(
                consumer, target
            )  # Same UUID, newly authorized subscription.
            release.set()
            await delivery
        consumer.send_json.assert_not_awaited()
        assert consumer._membership.template_id == target
        assert consumer.current_subscription == consumer._uuid_group_name(target)

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_other_org_template_subscribe_matches_unknown_uuid_reply(
    consumer, user, organization
):
    from accounts.models import Organization
    from model_hub.models.run_prompt import PromptTemplate
    from sockets.template_scope import template_workspace_access

    other_org = Organization.objects.create(name="Other Org Scope Test")
    other_template = PromptTemplate.no_workspace_objects.create(
        name="Other org template", organization=other_org
    )
    unknown_id = uuid4()

    can_subscribe = async_to_sync(template_workspace_access)
    assert can_subscribe(user.pk, organization.pk, other_template.pk) is None
    assert can_subscribe(user.pk, organization.pk, unknown_id) is None

    consumer.user = user
    consumer.organization_id = str(organization.pk)

    async_to_sync(consumer.handle_subscribe)({"uuid": str(other_template.pk)})
    other_reply = dict(consumer.send_json.await_args.args[0])
    consumer.send_json.reset_mock()

    async_to_sync(consumer.handle_subscribe)({"uuid": str(unknown_id)})
    unknown_reply = dict(consumer.send_json.await_args.args[0])

    assert other_reply["type"] == unknown_reply["type"]
    assert other_reply.get("message") == unknown_reply.get("message")
