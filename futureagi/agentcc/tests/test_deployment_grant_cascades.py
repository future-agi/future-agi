"""FA-1 repair r2, part A (Opus lens #6451): every way a parent, a workspace,
a grant row or a console action can end a grant also ends its key, and a
grant never outlives or outlasts what it came from.

Transactional, as the rotation suites are: the race needs two connections,
the console revoke needs real commits, and the hard deletes run their
on-commit pushes.
"""

import threading
import time
from datetime import timedelta

import pytest
from django.db import connection
from django.urls import include, path
from django.utils import timezone

from agentcc.models import AgentccAPIKey, AgentccDeploymentGrant
from agentcc.services import auth_bridge
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    GATEWAY_TARGETS,
    MetadataGateway,
    _env,
    _grant_model,
    _mint,
    _parent,
    _url,
    gateway,
    world,
)
from agentcc.tests.test_ee_agent_key_mint_idempotency import (
    _a_backend_waits_on_this_connection,
)
from agentcc.tests.test_mcp_service_provisioning import ENSURE, _bearer, _ensure, _seed

urlpatterns = [
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db(transaction=True),
    pytest.mark.urls(__name__),
]


def _revoke_parent_url(parent):
    return f"/agentcc/mcp/service/agent-keys/{parent.gateway_key_id}/revoke/"


def _assert_dead(grant_id, gateway):
    grant = _grant_model().objects.get(pk=grant_id)
    assert grant.revoked_at is not None, "grant row still live"
    assert grant.api_key.status == AgentccAPIKey.REVOKED
    assert grant.api_key.gateway_key_id in gateway.revoked
    return grant


# --- 1. The mint / parent-revoke race ----------------------------------------


class _RaceGateway(MetadataGateway):
    """The grant key's create (inside the mint's transaction, after its live
    check of the parent) starts EE's revoke of the parent on another
    connection and holds until that revoke is waiting on a lock the mint
    holds, so the two overlap for certain, with no sleeps. A mint that holds
    no lock on the parent never makes the revoke wait."""

    def __init__(self):
        super().__init__()
        self.during_create = None
        self.revoke_waited = None
        self.thread = None
        self.revoke_status = None

    def create_key(self, *args, **kwargs):
        hook, self.during_create = self.during_create, None
        if hook is not None:
            hook(self)
        return super().create_key(*args, **kwargs)


@pytest.fixture
def race_gateway(monkeypatch):
    fake = _RaceGateway()
    for target in GATEWAY_TARGETS:
        monkeypatch.setattr(target, lambda: fake, raising=False)
    return fake


def test_a_parent_revoke_that_commits_during_a_mint_leaves_no_live_grant(
    world, race_gateway
):
    org, owner, workspace, ee, parent = world
    answers = {}

    def revoke_on_another_connection(gw):
        def run():
            try:
                answers["revoke"] = ee.post(
                    _revoke_parent_url(parent), {}, format="json"
                )
            finally:
                connection.close()

        gw.thread = threading.Thread(target=run, name="revoke")
        gw.thread.start()
        deadline = time.monotonic() + 6
        while not _a_backend_waits_on_this_connection():
            if time.monotonic() > deadline:
                gw.revoke_waited = False
                return
            time.sleep(0.05)
        gw.revoke_waited = True

    race_gateway.during_create = revoke_on_another_connection
    minted = _mint(ee, parent)
    race_gateway.thread.join(30)
    assert answers["revoke"].status_code == 200, answers["revoke"].content[:300]
    assert race_gateway.revoke_waited is True, (
        "the parent's revoke did not wait for the mint: the mint holds no lock "
        "on its parent"
    )
    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.REVOKED
    # Whichever order the two commit in, no grant stays live under a revoked
    # parent: the mint either lost (403) or the revoke then cascaded.
    for grant in _grant_model().objects.all():
        assert grant.revoked_at is not None
        assert grant.api_key.status == AgentccAPIKey.REVOKED
        assert grant.api_key.gateway_key_id in race_gateway.revoked
    assert minted.status_code in (201, 403)
    assert not _grant_model().objects.filter(revoked_at__isnull=True).exists()


# --- 2. sync_keys adopting a gateway-initiated revoke of the parent -------------


def test_sync_keys_adopting_a_gateway_revoke_of_the_parent_revokes_its_grants(
    world, gateway
):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    gateway.listing = [
        {
            "id": parent.gateway_key_id,
            "status": "revoked",
            "key_prefix": parent.key_prefix,
            "metadata": {"org_id": str(org.id)},
        }
    ]
    auth_bridge.sync_keys(org)
    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.REVOKED
    _assert_dead(made["grant_id"], gateway)


# --- 3. A workspace delete ----------------------------------------------------------


def test_deleting_a_workspace_revokes_its_grants(world, gateway):
    org, owner, workspace, ee, parent = world
    from agentcc.tests.test_mcp_service_provisioning import _workspace

    doomed = _workspace(org, owner, "Doomed")
    doomed_parent = _parent(org, doomed, owner)
    kept = _mint(ee, parent).json()["result"]
    gone = _mint(ee, doomed_parent).json()["result"]

    response = _bearer(owner).delete(f"/accounts/workspaces/{doomed.id}/")
    assert response.status_code == 200, response.content[:300]
    doomed.refresh_from_db()
    assert doomed.is_active is False
    _assert_dead(gone["grant_id"], gateway)
    # Another workspace's grants stand.
    assert _grant_model().objects.get(pk=kept["grant_id"]).revoked_at is None


def test_deactivating_a_workspace_through_save_revokes_its_grants(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    workspace.is_active = False
    workspace.save()
    _assert_dead(made["grant_id"], gateway)


# --- 4. A hard delete of a grant row ----------------------------------------------------


@pytest.mark.parametrize("how", ["instance", "queryset", "parent", "workspace"])
def test_a_hard_delete_never_leaves_the_grant_key_active(world, gateway, how):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = _grant_model().objects.get(pk=made["grant_id"])
    key_id, gateway_key_id = grant.api_key_id, grant.api_key.gateway_key_id
    if how == "instance":
        grant.delete()
    elif how == "queryset":
        _grant_model().objects.filter(pk=grant.pk).delete()
    elif how == "parent":
        AgentccAPIKey._base_manager.filter(pk=parent.pk).delete()
    else:
        type(workspace).objects.filter(pk=workspace.pk).delete()
    assert not _grant_model().objects.filter(pk=grant.pk).exists()
    key = AgentccAPIKey._base_manager.filter(pk=key_id).first()
    assert key is None or key.status == AgentccAPIKey.REVOKED or key.deleted
    assert gateway_key_id in gateway.revoked


# --- 5. Expiry and the parent's liveness ----------------------------------------------------


def test_a_grant_never_outlives_its_parents_expiry(world):
    org, owner, workspace, ee, parent = world
    soon = timezone.now() + timedelta(days=2)
    AgentccAPIKey.no_workspace_objects.filter(pk=parent.pk).update(expires_at=soon)
    made = _mint(ee, parent).json()["result"]
    grant = _grant_model().objects.get(pk=made["grant_id"])
    assert grant.expires_at <= soon
    assert grant.api_key.expires_at <= soon
    assert made["expires_at"] == grant.expires_at.isoformat().replace("+00:00", "Z")


def test_grant_keys_of_a_dead_parent_are_not_loaded(world):
    org, owner, workspace, ee, parent = world
    live = _mint(ee, parent).json()["result"]
    other = _parent(org, workspace, owner)
    dead = {
        "revoked": _mint(ee, other).json()["result"],
        "expired": _mint(ee, _parent(org, workspace, owner)).json()["result"],
        "deleted": _mint(ee, _parent(org, workspace, owner)).json()["result"],
    }
    parents = {
        name: _grant_model().objects.get(pk=g["grant_id"]).parent_key
        for name, g in dead.items()
    }
    # Each parent dies without the cascade (a bulk update, as a stale row).
    AgentccAPIKey.no_workspace_objects.filter(pk=parents["revoked"].pk).update(
        status=AgentccAPIKey.REVOKED
    )
    AgentccAPIKey.no_workspace_objects.filter(pk=parents["expired"].pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    AgentccAPIKey._base_manager.filter(pk=parents["deleted"].pk).update(deleted=True)

    loadable = set(
        auth_bridge.gateway_loadable_keys().values_list("gateway_key_id", flat=True)
    )
    grants = _grant_model().objects
    assert grants.get(pk=live["grant_id"]).api_key.gateway_key_id in loadable
    for name, made in dead.items():
        key = grants.get(pk=made["grant_id"]).api_key
        assert key.gateway_key_id not in loadable, name


# --- 6. Rotation by ensure -----------------------------------------------------------------


def test_rotation_by_ensure_revokes_the_old_parents_grants(
    world, gateway, monkeypatch
):
    org, owner, workspace, ee, parent = world
    # The rotation goes through EE's ensure, which binds an agent key: open
    # that gate for this test (it is off in the release).
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)
    monkeypatch.setenv(provisioning.PUBLIC_URL_ENV, "https://gateway.example.com")
    monkeypatch.delenv(provisioning.FALLBACK_URL_ENV, raising=False)
    monkeypatch.delenv(provisioning.MCP_ENDPOINT_ENV, raising=False)
    _seed(org)
    new_parent = _parent(org, workspace, owner)
    old = _mint(ee, parent).json()["result"]
    new = _mint(ee, new_parent).json()["result"]

    _ensure(ee, workspace, "conn-1", ["github"], parent.gateway_key_id)
    assert _grant_model().objects.get(pk=old["grant_id"]).revoked_at is None
    _ensure(ee, workspace, "conn-1", ["github"], new_parent.gateway_key_id)
    _assert_dead(old["grant_id"], gateway)
    # The new parent's grants stand.
    assert _grant_model().objects.get(pk=new["grant_id"]).revoked_at is None


# --- 7. A console revoke of the grant key itself -----------------------------------------------


def test_a_console_revoke_of_a_grant_key_marks_the_grant_revoked(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = _grant_model().objects.get(pk=made["grant_id"])
    response = _bearer(owner).post(f"/agentcc/api-keys/{grant.api_key_id}/revoke/")
    assert response.status_code == 200, response.content[:300]
    grant.refresh_from_db()
    assert grant.api_key.status == AgentccAPIKey.REVOKED
    assert grant.revoked_at is not None, "EE's list would still call it live"
    listed = ee.get(_url(parent)).json()["result"]["grants"]
    assert [g["revoked_at"] is not None for g in listed] == [True]
    # EE's own revoke afterwards is still fine (kill switch repeats).
    assert ee.delete(_url(parent, made["grant_id"]), {"reason": "grant_rejected"}, format="json").status_code == 200
