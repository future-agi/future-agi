"""Primary-database pinning tests for system keys, unbound keys, and MCP calls."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import pytest
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.response import Response

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.api_key_user import INVALID_API_KEY_MESSAGE
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from mcp_server import mcp_app
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)

_REPLICA_AUTH_MODELS = [
    "User",
    "OrgApiKey",
    "OrganizationMembership",
    "Workspace",
    "WorkspaceMembership",
]


@pytest.fixture(autouse=True)
def _reset_contexts():
    yield
    mcp_app._clear_context()
    clear_workspace_context()


def _header_auth(key, *, workspace_id=None, method="GET", path="/api/test/"):
    request = MagicMock(spec=[])
    request.method = method
    request.path = path
    request.headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
    if workspace_id is not None:
        request.headers["X-Workspace-Id"] = str(workspace_id)
    request.GET = {}
    request.META = {}
    try:
        return APIKeyAuthentication().authenticate(request)
    finally:
        clear_workspace_context()


def test_system_key_auth_pins_membership_and_workspace_to_primary(
    lagging_replica,  # noqa: F811
    settings,
):
    org = make_organization()
    member = add_user(org, level=Level.MEMBER, days_old=3)
    key = make_key(org, member, key_type="system")
    create_workspace_membership(
        workspace=key.workspace,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
    )
    target_ws = Workspace.no_workspace_objects.create(
        name="System Target Workspace",
        organization=org,
        created_by=member,
        is_active=True,
    )
    create_workspace_membership(
        workspace=target_ws,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
    )
    settings.READ_REPLICA_OPT_IN = list(_REPLICA_AUTH_MODELS)
    lagging_replica.freeze()

    with lagging_replica.capture() as replica_queries:
        assert _header_auth(key, workspace_id=target_ws.pk) == (member, None)
        context = mcp_app._authenticate_and_set_context(
            key.api_key, key.secret_key, str(target_ws.pk)
        )
    assert len(replica_queries) == 0
    assert context is not None and context.workspace == target_ws
    mcp_app._clear_context()

    # Deactivating the named workspace on primary must be visible immediately.
    target_rows = Workspace.no_workspace_objects.filter(pk=target_ws.pk)
    target_rows.using("default").update(is_active=False)
    assert target_rows.using(lagging_replica.alias).get().is_active

    with lagging_replica.capture() as replica_queries:
        with pytest.raises(PermissionDenied, match="Access denied to this workspace"):
            _header_auth(key, workspace_id=target_ws.pk)
        with pytest.raises(mcp_app.WorkspaceDenied):
            mcp_app._authenticate_and_set_context(
                key.api_key, key.secret_key, str(target_ws.pk)
            )
    assert len(replica_queries) == 0

    # Removing the acting user's org membership on primary must reject the system key.
    memberships = OrganizationMembership.all_objects.filter(
        user=member, organization=org
    )
    memberships.using("default").delete()
    assert not memberships.using("default").exists()
    assert memberships.using(lagging_replica.alias).exists()

    with lagging_replica.capture() as replica_queries:
        with pytest.raises(AuthenticationFailed, match=INVALID_API_KEY_MESSAGE):
            _header_auth(key)
        mcp_context = mcp_app._authenticate_and_set_context(key.api_key, key.secret_key)
    assert mcp_context is None
    assert len(replica_queries) == 0


@pytest.mark.parametrize("change", ["inactive-workspace", "revoked-grant"])
def test_unbound_key_workspace_lookup_pins_to_primary(
    change,
    lagging_replica,  # noqa: F811
    settings,
):
    org = make_organization()
    member = add_user(org, level=Level.MEMBER)
    key = make_key(org, member, key_type="user", user=member)
    key.workspace = None
    key.save(update_fields=["workspace"])
    target_ws = Workspace.no_workspace_objects.create(
        name="Unbound Target Workspace",
        organization=org,
        created_by=member,
        is_active=True,
    )
    grant = create_workspace_membership(
        workspace=target_ws,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
    )
    settings.READ_REPLICA_OPT_IN = list(_REPLICA_AUTH_MODELS)
    lagging_replica.freeze()

    with lagging_replica.capture() as replica_queries:
        assert _header_auth(key, workspace_id=target_ws.pk) == (member, None)
        context = mcp_app._authenticate_and_set_context(
            key.api_key, key.secret_key, str(target_ws.pk)
        )
    assert len(replica_queries) == 0
    assert context is not None and context.workspace == target_ws
    mcp_app._clear_context()

    if change == "inactive-workspace":
        target_rows = Workspace.no_workspace_objects.filter(pk=target_ws.pk)
        target_rows.using("default").update(is_active=False)
        assert target_rows.using(lagging_replica.alias).get().is_active
    else:
        grant_rows = WorkspaceMembership.no_workspace_objects.filter(pk=grant.pk)
        grant_rows.using("default").update(is_active=False)
        assert grant_rows.using(lagging_replica.alias).get().is_active

    with lagging_replica.capture() as replica_queries:
        with pytest.raises(PermissionDenied, match="Access denied to this workspace"):
            _header_auth(key, workspace_id=target_ws.pk)
        with pytest.raises(mcp_app.WorkspaceDenied):
            mcp_app._authenticate_and_set_context(
                key.api_key, key.secret_key, str(target_ws.pk)
            )
    assert len(replica_queries) == 0


@pytest.mark.parametrize("with_api_key", [False, True], ids=["non-key", "api-key"])
@pytest.mark.parametrize(
    "scenario",
    ["inactive-workspace", "revoked-grant", "viewer-post-write", "viewer-get-write"],
)
def test_mcp_executor_pins_workspace_and_write_checks_to_primary(
    with_api_key,
    scenario,
    lagging_replica,  # noqa: F811
    settings,
):
    org = make_organization()
    member = add_user(org, level=Level.MEMBER)
    key = make_key(org, member, key_type="mcp", user=member)
    workspace = key.workspace
    grant = create_workspace_membership(
        workspace=workspace,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
    )
    api_key = key if with_api_key else None
    context = MCPRequestContext(member, org, workspace, api_key=api_key)
    if scenario == "viewer-post-write":
        tool = registry.get("create_prompt_template")
        arguments = {"name": "pinned-template"}
    elif scenario == "viewer-get-write":
        tool = registry.get("get_annotation_item_detail")
        arguments = {"queue_id": str(uuid4()), "id": str(uuid4()), "reserve": True}
    else:
        tool = registry.get("whoami")
        arguments = {}
    assert tool is not None

    settings.READ_REPLICA_OPT_IN = [
        "OrganizationMembership",
        "Workspace",
        "WorkspaceMembership",
    ]
    lagging_replica.freeze()
    view = Mock(return_value=Response({"result": {"ok": True}}))
    # Model a function view. A bare Mock synthesizes a class for any lookup.
    view.cls = None
    match = SimpleNamespace(func=view, args=(), kwargs={})

    with patch("mcp_server.api_executor.resolve", return_value=match):
        with lagging_replica.capture() as replica_queries:
            assert executor.execute_sync(tool, arguments, context) == {"ok": True}
        assert len(replica_queries) == 0
        view.assert_called_once()
        view.reset_mock()

        if scenario == "inactive-workspace":
            ws_rows = Workspace.no_workspace_objects.filter(pk=workspace.pk)
            ws_rows.using("default").update(is_active=False)
            assert ws_rows.using(lagging_replica.alias).get().is_active
        elif scenario == "revoked-grant":
            grant_rows = WorkspaceMembership.no_workspace_objects.filter(pk=grant.pk)
            grant_rows.using("default").update(is_active=False)
            assert grant_rows.using(lagging_replica.alias).get().is_active
        else:
            grant_rows = WorkspaceMembership.no_workspace_objects.filter(pk=grant.pk)
            grant_rows.using("default").update(
                level=Level.WORKSPACE_VIEWER,
                role=Level.to_ws_role(Level.WORKSPACE_VIEWER),
            )
            replica_grant = grant_rows.using(lagging_replica.alias).get()
            assert replica_grant.level == Level.WORKSPACE_MEMBER

        with lagging_replica.capture() as replica_queries:
            with pytest.raises(APIExecutionError) as exc:
                executor.execute_sync(tool, arguments, context)

    assert exc.value.status_code == 403
    assert len(replica_queries) == 0
    view.assert_not_called()
