"""FA-1 repair r3 (lens #6788 F1, F2): the mint locks the workspace row, and
every path that takes more than one grant lock takes them in the documented
order (see the module comment in ``agentcc.services.deployment_grants``):

    org lock, workspace row, parent key row, grant row(s), the grant's key row.

Deterministic, no sleeps: one connection holds a lock, another connection runs
the operation, and ``pg_blocking_pids`` says when it is waiting. What the
waiting operation already holds is then probed with ``FOR UPDATE NOWAIT``.
"""

import threading
import time

import pytest
from django.db import DatabaseError, connection, transaction

from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey, AgentccDeploymentGrant
from agentcc.services import deployment_grants
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    GATEWAY_TARGETS,
    MetadataGateway,
    _env,
    _grant_model,
    _mint,
    _url,
    gateway,
    world,
)
from agentcc.tests.test_ee_agent_key_mint_idempotency import (
    _a_backend_waits_on_this_connection,
)
from agentcc.tests.test_mcp_service_provisioning import _bearer

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db(transaction=True),
]


def _another_connection(work, out, name):
    def run():
        try:
            out[name] = work()
        finally:
            connection.close()

    thread = threading.Thread(target=run, name=name)
    thread.start()
    return thread


def _a_waiter_appears(seconds=8):
    deadline = time.monotonic() + seconds
    while not _a_backend_waits_on_this_connection():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def _lock(queryset, pk):
    """Lock the row, waiting for it (this connection, inside its transaction)."""
    list(queryset.select_for_update().filter(pk=pk).values_list("pk", flat=True))


def _is_locked_by_another(queryset, pk):
    """True when another transaction holds the row's lock."""
    try:
        with transaction.atomic():
            list(
                queryset.select_for_update(nowait=True)
                .filter(pk=pk)
                .values_list("pk", flat=True)
            )
    except DatabaseError:
        return True
    return False


WORKSPACES = Workspace._base_manager
KEYS = AgentccAPIKey.no_workspace_objects
GRANTS = AgentccDeploymentGrant.objects


# --- F1: the mint vs a workspace deactivation -------------------------------------------


def test_a_mint_waits_for_a_workspace_deactivation_and_is_then_refused(world, gateway):
    org, owner, workspace, ee, parent = world
    out = {}
    with transaction.atomic():
        _lock(WORKSPACES, workspace.pk)
        WORKSPACES.filter(pk=workspace.pk).update(is_active=False)
        thread = _another_connection(lambda: _mint(ee, parent), out, "mint")
        waited = _a_waiter_appears()
    thread.join(30)
    assert waited, "the mint did not wait for the workspace row: it locks none"
    # It re-read is_active under the lock, so it saw the deactivation.
    assert out["mint"].status_code == 403, out["mint"].content[:300]
    assert not GRANTS.exists()
    assert gateway.created == []


def test_a_workspace_deactivation_that_commits_after_a_mint_revokes_its_grant(
    world, gateway
):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    workspace.is_active = False
    workspace.save()
    grant = GRANTS.get(pk=made["grant_id"])
    assert grant.revoked_at is not None
    assert grant.api_key.gateway_key_id in gateway.revoked


def test_the_mint_locks_the_workspace_before_the_parent(world, gateway):
    org, owner, workspace, ee, parent = world
    out = {}
    with transaction.atomic():
        _lock(KEYS, parent.pk)
        thread = _another_connection(lambda: _mint(ee, parent), out, "mint")
        waited = _a_waiter_appears()
        holds_workspace = _is_locked_by_another(WORKSPACES, workspace.pk)
    thread.join(30)
    assert waited, "the mint did not wait for its parent's row"
    assert holds_workspace, (
        "the mint waits for the parent's row without the workspace row: "
        "workspace (2) must come before parent (3)"
    )
    assert out["mint"].status_code == 201, out["mint"].content[:300]


def test_the_workspace_cascade_locks_the_workspace_before_the_grants(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = GRANTS.get(pk=made["grant_id"])
    out = {}
    with transaction.atomic():
        _lock(WORKSPACES, workspace.pk)
        thread = _another_connection(
            lambda: deployment_grants.revoke_workspace_grants(workspace), out, "cascade"
        )
        waited = _a_waiter_appears()
        grant_free = not _is_locked_by_another(GRANTS, grant.pk)
    thread.join(30)
    assert waited, "the cascade did not wait for the workspace row: it locks none"
    assert grant_free, "the cascade locked a grant before the workspace row"
    assert out["cascade"] == [grant.api_key.gateway_key_id]
    assert GRANTS.get(pk=grant.pk).revoked_at is not None


# --- F2: the grant row before the grant's key row ---------------------------------------


def test_a_console_revoke_of_a_grant_key_locks_the_grant_before_its_key(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = GRANTS.get(pk=made["grant_id"])
    out = {}
    with transaction.atomic():
        _lock(GRANTS, grant.pk)
        thread = _another_connection(
            lambda: _bearer(owner).post(f"/agentcc/api-keys/{grant.api_key_id}/revoke/"),
            out,
            "console",
        )
        waited = _a_waiter_appears()
        key_free = not _is_locked_by_another(KEYS, grant.api_key_id)
    thread.join(30)
    assert waited, "the console revoke did not wait for the grant row"
    assert key_free, "the console revoke locked the grant's key before its grant row"
    assert out["console"].status_code == 200, out["console"].content[:300]
    grant.refresh_from_db()
    assert grant.revoked_at is not None


def test_ees_delete_locks_the_grant_before_its_key(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = GRANTS.get(pk=made["grant_id"])
    out = {}
    with transaction.atomic():
        _lock(GRANTS, grant.pk)
        thread = _another_connection(
            lambda: ee.delete(
                _url(parent, made["grant_id"]), {"reason": "grant_rejected"}, format="json"
            ),
            out,
            "delete",
        )
        waited = _a_waiter_appears()
        key_free = not _is_locked_by_another(KEYS, grant.api_key_id)
    thread.join(30)
    assert waited and key_free
    assert out["delete"].status_code == 200, out["delete"].content[:300]
