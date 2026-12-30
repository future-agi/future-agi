"""Builder (non-viewer seat) plan-limit enforcement tests (Pricing V2).

Covers:
- Pure unit tests for ``enforce_builders_plan_limit`` (mirroring
  ``test_workspace_plan_limit.py``: Developer 1-builder cap, upgrade CTA,
  row-level org lock, V2 contract override, fallback, fail-closed, OSS/self-hosted).
- Full DRF API integration tests proving Developer Free orgs (builders_limit=1)
  cannot invite, accept, promote, or reactivate a 2nd builder via
  /accounts/organization/invite/, /accounts/workspace/invite/,
  /accounts/organization/invite/accept/, /accounts/organization/members/role/,
  or /accounts/organization/members/reactivate/, while Viewers remain allowed.
"""

import sys
import types
import uuid
from types import SimpleNamespace

import pytest
from rest_framework.test import APIClient

from accounts.invite_tokens import make_existing_user_invite_token
from accounts.models import Organization, User, Workspace
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.services import builder_plan_limit as bpl
from tfc.constants.levels import Level
from tfc.ee_gating import FeatureUnavailable


class _CountQS:
    def __init__(self, count):
        self._count = count
        self.filters = []

    def filter(self, **kwargs):
        self.filters.append(kwargs)
        return self

    def count(self):
        return self._count


class _LockQS:
    def __init__(self):
        self.locked = []

    def select_for_update(self, **kwargs):
        self.locked.append(kwargs)
        return self

    def filter(self, **kwargs):
        return self

    def first(self):
        return None


class _DummyAtomic:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


@pytest.fixture
def org():
    return SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())


@pytest.fixture
def env(monkeypatch):
    """Cloud deployment, `active` builders, plan entitlement `limit`."""
    state = {"cloud": True, "active": 1, "limit": 1, "calls": []}
    lock = _LockQS()
    members = _CountQS(0)

    from ee.usage import deployment
    from ee.usage.services import entitlements

    monkeypatch.setattr(
        deployment.DeploymentMode, "is_cloud", staticmethod(lambda: state["cloud"])
    )

    def get_entitlement(org_id, feature, use_cache=True):
        state["calls"].append((org_id, feature, use_cache))
        return state["limit"]

    monkeypatch.setattr(
        entitlements.Entitlements, "get_entitlement", staticmethod(get_entitlement)
    )
    monkeypatch.setattr(bpl.transaction, "atomic", lambda *a, **kw: _DummyAtomic())
    monkeypatch.setattr(bpl.Organization, "objects", lock, raising=False)

    def mem_filter(**kwargs):
        members._count = state["active"]
        return members.filter(**kwargs)

    monkeypatch.setattr(
        bpl.OrganizationMembership,
        "no_workspace_objects",
        SimpleNamespace(filter=mem_filter),
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", None)
    state["lock"] = lock
    state["members"] = members
    return state


def _install_v2(monkeypatch, result):
    mod = types.ModuleType("ee.cloud.billing.entitlements_v2")
    seen = []

    def check_v2_limit(organization, resource, *, current_or_requested, increment):
        seen.append((resource, current_or_requested, increment))
        if isinstance(result, Exception):
            raise result
        return result

    mod.check_v2_limit = check_v2_limit
    pkg = types.ModuleType("ee.cloud.billing")
    pkg.entitlements_v2 = mod
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", mod)
    return seen


def test_role_level_and_string_classification():
    assert bpl.is_builder_level(Level.VIEWER) is False
    assert bpl.is_builder_level(None) is False
    assert bpl.is_builder_level(Level.OPERATOR) is True
    assert bpl.is_builder_level(Level.MEMBER) is True
    assert bpl.is_builder_level(Level.ADMIN) is True
    assert bpl.is_builder_level(Level.OWNER) is True

    assert bpl.is_builder_role_string("Viewer") is False
    assert bpl.is_builder_role_string("workspace_viewer") is False
    assert bpl.is_builder_role_string("Workspace Viewer") is False
    assert bpl.is_builder_role_string("Member") is True
    assert bpl.is_builder_role_string("Admin") is True
    assert bpl.is_builder_role_string("workspace_member") is True
    assert bpl.is_builder_role_string("workspace_admin") is True


def test_developer_second_builder_is_refused_with_upgrade_link(org, env):
    env["active"], env["limit"] = 1, 1

    with pytest.raises(FeatureUnavailable) as exc:
        bpl.enforce_builders_plan_limit(org, increment=1)

    err = exc.value
    assert err.status_code == 402
    assert err.error_code == "ENTITLEMENT_LIMIT"
    assert err.feature == "builders_limit"
    assert "allows 1 builder" in str(err.detail)
    assert "Upgrade your plan" in str(err.detail)
    assert err.metadata == {
        "resource": "builders_limit",
        "current_usage": 1,
        "limit": 1,
        "upgrade_url": "/dashboard/settings/pricing",
    }
    assert err.upgrade_cta["url"] == "/dashboard/settings/pricing"
    assert env["calls"] == [(str(org.id), "builders_limit", False)]
    assert env["members"].filters == [
        {
            "organization": org,
            "is_active": True,
            "deleted": False,
            "level__gt": Level.VIEWER,
        }
    ]


def test_batch_invite_exceeding_limit_is_refused(org, env):
    env["active"], env["limit"] = 1, 2
    # 1 existing + 2 invited = 3 > 2 -> refused
    with pytest.raises(FeatureUnavailable) as exc:
        bpl.enforce_builders_plan_limit(org, increment=2)
    assert exc.value.status_code == 402
    assert exc.value.error_code == "ENTITLEMENT_LIMIT"


def test_count_is_taken_under_org_row_lock(org, env):
    env["active"], env["limit"] = 0, 1
    bpl.enforce_builders_plan_limit(org, increment=1)
    assert env["lock"].locked == [{"no_key": True}]


@pytest.mark.parametrize("limit", [-1, None, True])
def test_unlimited_or_unconfigured_limit_does_not_cap(org, env, limit):
    env["active"], env["limit"] = 50, limit
    bpl.enforce_builders_plan_limit(org, increment=5)


def test_self_hosted_is_uncapped_and_never_reads_entitlements(org, env):
    env["cloud"] = False
    env["active"], env["limit"] = 10, 1
    bpl.enforce_builders_plan_limit(org, increment=1)
    assert env["calls"] == []


def test_v2_reader_wins_and_refusal_reports_limit(org, env, monkeypatch):
    seen = _install_v2(
        monkeypatch,
        {"allowed": False, "limit": 1, "error_code": "PLAN_LIMIT_EXCEEDED"},
    )
    env["active"], env["limit"] = 1, -1

    with pytest.raises(FeatureUnavailable) as exc:
        bpl.enforce_builders_plan_limit(org, increment=1)

    assert seen == [("builders_limit", 1, 1)]
    assert exc.value.status_code == 402
    assert exc.value.metadata["limit"] == 1


def test_entitlement_service_error_fails_closed(org, env, monkeypatch):
    from ee.usage.services import entitlements

    def boom(*a, **kw):
        raise RuntimeError("redis down")

    monkeypatch.setattr(
        entitlements.Entitlements, "get_entitlement", staticmethod(boom)
    )
    with pytest.raises(FeatureUnavailable) as exc:
        bpl.enforce_builders_plan_limit(org, increment=1)
    assert exc.value.status_code == 402


# ── Live DB + DRF API integration tests ─────────────────────────────────────


def _make_org_and_owner(email_prefix="owner"):
    org = Organization.objects.create(name=f"org-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name="Default Workspace", organization=org, is_active=True
    )
    owner = User.objects.create(
        email=f"{email_prefix}-{uuid.uuid4().hex[:6]}@example.test",
        name="Org Owner",
        organization=org,
        organization_role="Owner",
        is_active=True,
    )
    owner.set_password("TestPass123!@#")
    owner.save()
    org_mem = OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        level=Level.OWNER,
        role="Owner",
        is_active=True,
        deleted=False,
    )
    WorkspaceMembership.objects.create(
        user=owner,
        workspace=ws,
        organization_membership=org_mem,
        level=Level.WORKSPACE_ADMIN,
        role="workspace_admin",
        is_active=True,
    )
    return org, ws, owner


def _force_cloud_builder_limit(monkeypatch, limit):
    from ee.usage import deployment
    from ee.usage.services import entitlements

    monkeypatch.setattr(
        deployment.DeploymentMode, "is_cloud", staticmethod(lambda: True)
    )
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", None)
    monkeypatch.setattr(
        entitlements.Entitlements,
        "get_entitlement",
        staticmethod(
            lambda org_id, feature, use_cache=True: (
                limit if feature == "builders_limit" else -1
            )
        ),
    )


@pytest.mark.django_db
def test_api_org_invite_refuses_second_builder_but_allows_viewer(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()

    client = APIClient()
    client.force_authenticate(user=owner)

    # 1. Inviting a Member (builder) on Developer (builders_limit=1) -> 402 ENTITLEMENT_LIMIT
    resp = client.post(
        "/accounts/organization/invite/",
        {
            "emails": ["second-builder@example.test"],
            "org_level": Level.MEMBER,
            "workspace_access": [],
        },
        format="json",
    )
    assert resp.status_code == 402, resp.content
    body = resp.json()
    assert body.get("code") == "ENTITLEMENT_LIMIT" or "ENTITLEMENT_LIMIT" in str(body)
    assert not OrganizationInvite.objects.filter(
        organization=org, target_email="second-builder@example.test"
    ).exists()

    # 2. Inviting a Viewer (read-only) -> 200 OK
    resp_v = client.post(
        "/accounts/organization/invite/",
        {
            "emails": ["readonly-viewer@example.test"],
            "org_level": Level.VIEWER,
            "workspace_access": [],
        },
        format="json",
    )
    assert resp_v.status_code == 200, resp_v.content


@pytest.mark.django_db
def test_api_legacy_workspace_invite_refuses_second_builder_but_allows_viewer(
    monkeypatch,
):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()

    client = APIClient()
    client.force_authenticate(user=owner)

    resp = client.post(
        "/accounts/workspace/invite/",
        {
            "emails": ["ws-builder@example.test"],
            "role": "Member",
            "select_all": True,
        },
        format="json",
    )
    assert resp.status_code == 402, resp.content

    resp_v = client.post(
        "/accounts/workspace/invite/",
        {
            "emails": ["ws-viewer@example.test"],
            "role": "Viewer",
            "select_all": True,
        },
        format="json",
    )
    assert resp_v.status_code == 200, resp_v.content


@pytest.mark.django_db
def test_api_invite_accept_refuses_builder_when_org_at_limit(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    _, _, invitee = _make_org_and_owner("invitee")

    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=invitee.email,
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
        invited_by=owner,
        workspace_access=[],
    )
    token = make_existing_user_invite_token(invitee, invite)

    client = APIClient()
    client.force_authenticate(user=invitee)
    resp = client.post(
        "/accounts/organization/invite/accept/",
        {"token": token},
        format="json",
    )
    assert resp.status_code == 402, resp.content
    assert not OrganizationMembership.objects.filter(
        organization=org, user=invitee, is_active=True
    ).exists()


@pytest.mark.django_db
def test_api_role_promotion_viewer_to_member_refused_at_limit(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer = User.objects.create(
        email=f"viewer-{uuid.uuid4().hex[:6]}@example.test",
        name="Viewer",
        organization=org,
        organization_role="Viewer",
        is_active=True,
    )
    v_mem = OrganizationMembership.objects.create(
        user=viewer,
        organization=org,
        level=Level.VIEWER,
        role="Viewer",
        is_active=True,
        deleted=False,
    )
    WorkspaceMembership.objects.create(
        user=viewer,
        workspace=ws,
        organization_membership=v_mem,
        level=Level.WORKSPACE_VIEWER,
        role="workspace_viewer",
        is_active=True,
    )

    client = APIClient()
    client.force_authenticate(user=owner)
    resp = client.post(
        "/accounts/organization/members/role/",
        {"user_id": str(viewer.id), "org_level": Level.MEMBER},
        format="json",
    )
    assert resp.status_code == 402, resp.content
    v_mem.refresh_from_db()
    assert v_mem.level == Level.VIEWER


@pytest.mark.django_db
def test_api_reactivate_builder_refused_at_limit(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    former = User.objects.create(
        email=f"former-{uuid.uuid4().hex[:6]}@example.test",
        name="Former Builder",
        organization=org,
        organization_role="Member",
        is_active=False,
    )
    OrganizationMembership.objects.create(
        user=former,
        organization=org,
        level=Level.MEMBER,
        role="Member",
        is_active=False,
        deleted=False,
    )

    client = APIClient()
    client.force_authenticate(user=owner)
    resp = client.post(
        "/accounts/organization/members/reactivate/",
        {"user_id": str(former.id)},
        format="json",
    )
    assert resp.status_code == 402, resp.content
