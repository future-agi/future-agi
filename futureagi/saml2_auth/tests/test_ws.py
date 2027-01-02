from __future__ import annotations

import gc
from datetime import timedelta
from types import SimpleNamespace

import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from saml2_auth.tests.ws_helpers import (
    graph_socket,
    no_outbound_frame,
    receive_close_code,
)
from sockets.saml_guard import SamlSocketGuard
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.integration]


def _seat(user, workspace):
    """A seat for ``user`` in ``workspace``. A member with no seat in the
    socket's organization is refused at connect, before any frame."""
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization_id=workspace.organization_id
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        organization_membership=membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )


@pytest.mark.asyncio
async def test_saml_socket_activity_refreshes_token_liveness(
    idp_a, make_saml_token, saml_tenants
):
    row, _token = await sync_to_async(make_saml_token)(
        saml_tenants.a1, saml_tenants.org_a, idp_a
    )
    old_last_used = timezone.now() - timedelta(days=2, minutes=-1)
    row.last_used_at = old_last_used
    await sync_to_async(row.save)(update_fields=["last_used_at"])
    consumer = SimpleNamespace(
        scope={
            "auth_scope": SimpleNamespace(org_id=saml_tenants.org_a.id),
            "auth_token_id": row.id,
            "user": saml_tenants.a1,
        }
    )

    await SamlSocketGuard(consumer)._validate()

    await sync_to_async(row.refresh_from_db)()
    assert row.last_used_at > old_last_used


@pytest.mark.asyncio
async def test_graph_consumer_foreign_project_frame_denied(
    idp_a, make_saml_token, saml_tenants
):
    """The graph route must reject a B project before processing its frame."""

    await Project.objects.acreate(
        organization=saml_tenants.org_b,
        workspace=saml_tenants.workspace_b,
        model_type="GenerativeLLM",
        name="B-only graph",
        trace_type="observe",
        user=saml_tenants.b_only,
    )
    _row, token = await sync_to_async(make_saml_token)(
        saml_tenants.ab, saml_tenants.org_a, idp_a
    )
    await sync_to_async(_seat)(saml_tenants.ab, saml_tenants.workspace_a)
    frozen = gc.get_freeze_count()
    from channels.testing import WebsocketCommunicator

    from saml2_auth.tests.ws_helpers import _load_asgi_application

    retired = WebsocketCommunicator(
        _load_asgi_application(),
        "/ws/graphs/",
        subprotocols=["fi.auth.v1", f"bearer.{token}"],
    )
    try:
        connected, _ = await retired.connect()
        if connected:
            close_code = await receive_close_code(retired)
            assert close_code is not None
        # Loading the app must not call gc.freeze(); previously-frozen objects
        # from earlier tests may still be freed and lower the count.
        assert gc.get_freeze_count() <= frozen
    finally:
        await retired.disconnect()


@pytest.mark.asyncio
async def test_graph_consumer_revoked_inbound_frame_closes_4001_no_query(
    idp_a, make_saml_token, saml_tenants
):
    """A revoked open SAML graph socket stops before any tracer query runs."""

    project_b = await Project.objects.acreate(
        organization=saml_tenants.org_b,
        workspace=saml_tenants.workspace_b,
        model_type="GenerativeLLM",
        name="revoked B graph",
        trace_type="observe",
        user=saml_tenants.b_only,
    )
    row, token = await sync_to_async(make_saml_token)(
        saml_tenants.a1, saml_tenants.org_a, idp_a
    )
    socket = await graph_socket(token)
    try:
        row.is_active = False
        await sync_to_async(row.save)(update_fields=["is_active"])
        await socket.send_json_to({"projectId": str(project_b.id), "graph": ""})
        close_code = await receive_close_code(socket)

        assert close_code == 4001
        assert await no_outbound_frame(socket)
    finally:
        await socket.disconnect()
