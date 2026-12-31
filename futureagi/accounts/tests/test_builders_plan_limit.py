"""Builder (non-viewer seat) plan-limit enforcement tests (Pricing V2).

Covers:
- Pure unit tests for ``enforce_builders_plan_limit`` and builder classification
  (Developer 1-builder cap, upgrade CTA, row-level org lock, V2 contract override,
  fallback, fail-closed, OSS/self-hosted, and unified org+workspace builder counting).
- Full DRF API, model, service, and AI-tool integration tests proving Developer Free
  orgs (builders_limit=1) cannot bypass the builder cap via:
  1. Inviting org_level=VIEWER with a write-capable workspace_access seat
     (POST /accounts/organization/invite/ and AI tool invite_users)
  2. Workspace-level promotions (POST /accounts/workspace/<id>/members/role/,
     POST /accounts/user/role/update/, and AI tool add_workspace_member)
  3. Direct member_role_service.update_member_role or AI tool update_user_role
  4. Invite acceptance via OrganizationInvite.accept, /accounts/organization/invite/accept/,
     /accounts/accept-invitation/<uidb64>/<token>/, or token_service.accept_pending_invites
  5. Legacy workspace invite (/accounts/workspace/invite/) or member reactivation
     (/accounts/organization/members/reactivate/), while read-only Viewers remain allowed.
"""

import sys
import types
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts.invite_tokens import make_existing_user_invite_token
from accounts.models import Organization, User, Workspace
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.services import builder_plan_limit as bpl
from accounts.services import member_role_service, token_service
from accounts.views import workspace_management
from accounts.views.signup import invite_token_generator
from ai_tools.base import ToolContext
from ai_tools.tools.users.add_workspace_member import (
    AddWorkspaceMemberInput,
    AddWorkspaceMemberTool,
)
from ai_tools.tools.users.invite_users import InviteUsersInput, InviteUsersTool
from ai_tools.tools.users.update_user_role import (
    UpdateUserRoleInput,
    UpdateUserRoleTool,
)
from tfc.constants.levels import Level
from tfc.ee_gating import FeatureUnavailable


class _UserIdQS:
    def __init__(self, get_ids):
        self._get_ids = get_ids
        self.filters = []

    def filter(self, **kwargs):
        self.filters.append(kwargs)
        return self

    def values_list(self, field, flat=False):
        assert field == "user_id" and flat is True
        return list(self._get_ids())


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


def _hide_v2_reader(monkeypatch):
    """Make ``from ee.cloud.billing import entitlements_v2`` fail, as without
    the Cloud package.

    The import reads the package's attribute before ``sys.modules``, so once any
    earlier test has loaded the real reader, the ``None`` entry alone hides
    nothing and the real plan limit answers instead of the test's.
    """
    package = sys.modules.get("ee.cloud.billing")
    if package is not None:
        monkeypatch.delattr(package, "entitlements_v2", raising=False)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", None)


@pytest.fixture
def org():
    return SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())


@pytest.fixture
def env(monkeypatch):
    """Cloud deployment, `active` org builders, `ws_active` workspace-only builders, plan `limit`."""
    state = {
        "cloud": True,
        "active": 1,
        "ws_active": 0,
        "org_ids": None,
        "ws_ids": None,
        "limit": 1,
        "calls": [],
    }
    lock = _LockQS()

    def _org_ids():
        if state["org_ids"] is not None:
            return state["org_ids"]
        return [f"org-user-{i}" for i in range(state["active"])]

    def _ws_ids():
        if state["ws_ids"] is not None:
            return state["ws_ids"]
        return [f"ws-user-{i}" for i in range(state["ws_active"])]

    members = _UserIdQS(_org_ids)
    ws_members = _UserIdQS(_ws_ids)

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
    monkeypatch.setattr(
        bpl.OrganizationMembership,
        "no_workspace_objects",
        SimpleNamespace(filter=members.filter),
        raising=False,
    )
    monkeypatch.setattr(
        bpl.WorkspaceMembership,
        "no_workspace_objects",
        SimpleNamespace(filter=ws_members.filter),
        raising=False,
    )
    _hide_v2_reader(monkeypatch)
    state["lock"] = lock
    state["members"] = members
    state["ws_members"] = ws_members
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

    assert bpl.workspace_access_grants_builder(None) is False
    assert bpl.workspace_access_grants_builder([]) is False
    assert (
        bpl.workspace_access_grants_builder(
            [{"workspace_id": "w1", "level": Level.WORKSPACE_VIEWER}]
        )
        is False
    )
    assert (
        bpl.workspace_access_grants_builder(
            [{"workspace_id": "w1", "level": Level.WORKSPACE_MEMBER}]
        )
        is True
    )
    assert (
        bpl.invite_grants_builder(
            Level.VIEWER, [{"workspace_id": "w1", "level": Level.WORKSPACE_VIEWER}]
        )
        is False
    )
    assert (
        bpl.invite_grants_builder(
            Level.VIEWER, [{"workspace_id": "w1", "level": Level.WORKSPACE_MEMBER}]
        )
        is True
    )


def test_count_active_builders_unions_org_and_workspace_seats_without_double_counting(
    org, env
):
    shared_user = uuid.uuid4()
    ws_only_builder = uuid.uuid4()
    env["org_ids"] = [shared_user]
    env["ws_ids"] = [shared_user, ws_only_builder]

    assert bpl.count_active_builders(org) == 2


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
            "organization_id": org.id,
            "is_active": True,
            "deleted": False,
            "level__gt": Level.VIEWER,
        }
    ]
    assert env["ws_members"].filters == [
        {
            "workspace__organization_id": org.id,
            "workspace__is_active": True,
            "is_active": True,
            "deleted": False,
            "level__gt": Level.WORKSPACE_VIEWER,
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
    bpl.enforce_new_builder_seats(org, [uuid.uuid4(), None])
    assert env["calls"] == []
    assert env["members"].filters == []
    assert env["ws_members"].filters == []


def test_new_builder_seats_counts_only_users_without_a_seat(org, env):
    org_builder, ws_builder, newcomer = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    env["org_ids"], env["ws_ids"] = [org_builder], [ws_builder]
    env["limit"] = 2

    # At the limit, users who already hold a seat need no new one.
    bpl.enforce_new_builder_seats(org, [org_builder, ws_builder])
    assert env["calls"] == []

    # A user without a seat, or an address without an account, does.
    for user_ids in ([newcomer], [None], [org_builder, newcomer]):
        with pytest.raises(FeatureUnavailable) as exc:
            bpl.enforce_new_builder_seats(org, user_ids)
        assert exc.value.error_code == "ENTITLEMENT_LIMIT"

    # Every new seat in a batch counts: 2 held + 2 new > 3.
    env["limit"] = 3
    bpl.enforce_new_builder_seats(org, [org_builder, newcomer])
    with pytest.raises(FeatureUnavailable):
        bpl.enforce_new_builder_seats(org, [newcomer, None])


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


def test_hiding_the_v2_reader_works_after_it_was_loaded(org, env, monkeypatch):
    seen = _install_v2(monkeypatch, {"allowed": False, "limit": 1})
    _hide_v2_reader(monkeypatch)
    env["active"], env["limit"] = 1, 2

    bpl.enforce_builders_plan_limit(org, increment=1)

    assert seen == []
    assert env["calls"] == [(str(org.id), "builders_limit", False)]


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


# ── Live DB + DRF API / Model / Service / AI-tool integration tests ─────────


def _make_org_and_owner(email_prefix="owner"):
    org = Organization.objects.create(name=f"org-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name="Default Workspace", organization=org, is_active=True, is_default=True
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


def _make_viewer(org, ws, email_prefix="viewer"):
    viewer = User.objects.create(
        email=f"{email_prefix}-{uuid.uuid4().hex[:6]}@example.test",
        name="Org Viewer",
        organization=org,
        organization_role="Viewer",
        is_active=True,
    )
    viewer.set_password("TestPass123!@#")
    viewer.save()
    v_mem = OrganizationMembership.objects.create(
        user=viewer,
        organization=org,
        level=Level.VIEWER,
        role="Viewer",
        is_active=True,
        deleted=False,
    )
    ws_mem = WorkspaceMembership.objects.create(
        user=viewer,
        workspace=ws,
        organization_membership=v_mem,
        level=Level.WORKSPACE_VIEWER,
        role="workspace_viewer",
        is_active=True,
    )
    return viewer, v_mem, ws_mem


def _force_cloud_builder_limit(monkeypatch, limit):
    from ee.usage import deployment
    from ee.usage.services import entitlements

    monkeypatch.setattr(
        deployment.DeploymentMode, "is_cloud", staticmethod(lambda: True)
    )
    _hide_v2_reader(monkeypatch)
    monkeypatch.setattr(
        entitlements.Entitlements,
        "get_entitlement",
        staticmethod(
            lambda org_id, feature, use_cache=True: (
                limit if feature == "builders_limit" else -1
            )
        ),
    )


def _assert_invitee_refusal(resp):
    """The refusal tells an invitee whom to ask, not to upgrade a plan."""
    text = resp.content.decode()
    assert bpl.INVITEE_LIMIT_MESSAGE in text
    assert "ENTITLEMENT_LIMIT" in text
    assert "Upgrade your plan" not in text
    assert bpl.PLANS_UPGRADE_URL not in text


@pytest.mark.django_db
def test_db_count_active_builders_counts_workspace_member_on_org_viewer():
    org, ws, owner = _make_org_and_owner()
    # Owner has both org OWNER and workspace ADMIN -> still counts as 1 builder
    assert bpl.count_active_builders(org) == 1

    # Org Viewer with WORKSPACE_VIEWER -> does not add a builder
    viewer, _, ws_mem = _make_viewer(org, ws)
    assert bpl.count_active_builders(org) == 1

    # Org Viewer upgraded to WORKSPACE_MEMBER -> counts as 2nd builder
    ws_mem.level = Level.WORKSPACE_MEMBER
    ws_mem.role = "workspace_member"
    ws_mem.save(update_fields=["level", "role"])
    assert bpl.count_active_builders(org) == 2
    assert bpl.active_builder_user_ids(org, [owner.pk, viewer.pk]) == {
        owner.pk,
        viewer.pk,
    }

    # A bare id or any object carrying the id finds the same seats.
    for ref in (org.id, str(org.id), SimpleNamespace(id=org.id)):
        assert bpl.count_active_builders(ref) == 2
        assert bpl.active_builder_user_ids(ref, [owner.pk, viewer.pk]) == {
            owner.pk,
            viewer.pk,
        }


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

    # 2. Inviting org_level=VIEWER WITH a write-capable workspace_access seat -> 402
    resp_ws_bypass = client.post(
        "/accounts/organization/invite/",
        {
            "emails": ["ws-builder-bypass@example.test"],
            "org_level": Level.VIEWER,
            "workspace_access": [
                {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        },
        format="json",
    )
    assert resp_ws_bypass.status_code == 402, resp_ws_bypass.content
    assert not OrganizationInvite.objects.filter(
        organization=org, target_email="ws-builder-bypass@example.test"
    ).exists()

    # 3. Inviting a pure Viewer (with read-only workspace seat) -> 200 OK
    resp_v = client.post(
        "/accounts/organization/invite/",
        {
            "emails": ["readonly-viewer@example.test"],
            "org_level": Level.VIEWER,
            "workspace_access": [
                {"workspace_id": str(ws.id), "level": Level.WORKSPACE_VIEWER}
            ],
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
def test_api_invite_accept_refuses_builder_and_ws_builder_when_org_at_limit(
    monkeypatch,
):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    _, _, invitee = _make_org_and_owner("invitee")

    # Org-level builder invite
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
    _assert_invitee_refusal(resp)
    assert not OrganizationMembership.objects.filter(
        organization=org, user=invitee, is_active=True
    ).exists()

    # Org-Viewer + WORKSPACE_MEMBER invite
    invite.level = Level.VIEWER
    invite.workspace_access = [
        {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
    ]
    invite.save(update_fields=["level", "workspace_access"])
    token2 = make_existing_user_invite_token(invitee, invite)
    resp2 = client.post(
        "/accounts/organization/invite/accept/",
        {"token": token2},
        format="json",
    )
    assert resp2.status_code == 402, resp2.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING


@pytest.mark.django_db
def test_signup_accept_invitation_mail_refuses_builder_at_limit(monkeypatch):
    """/accounts/accept-invitation/<uidb64>/<token>/ must enforce builders_limit."""
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()

    invited = User.objects.create(
        email=f"signup-invitee-{uuid.uuid4().hex[:6]}@example.test",
        name="Invited User",
        organization=org,
        organization_role="Viewer",
        invited_by=owner,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=invited.email,
        level=Level.VIEWER,
        status=InviteStatus.PENDING,
        invited_by=owner,
        workspace_access=[
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
    )
    uidb64 = urlsafe_base64_encode(force_bytes(invited.pk))
    token = f"offer-{invite_token_generator.for_offer(invite).make_token(invited)}"

    client = APIClient()
    resp = client.post(
        f"/accounts/accept-invitation/{uidb64}/{token}/",
        {
            "new_password": "StrongPassword123!@#",
            "repeat_password": "StrongPassword123!@#",
        },
        format="json",
    )
    assert resp.status_code == 402, resp.content
    _assert_invitee_refusal(resp)
    invited.refresh_from_db()
    invite.refresh_from_db()
    assert invited.is_active is False
    assert invite.status == InviteStatus.PENDING
    assert not OrganizationMembership.objects.filter(
        organization=org, user=invited, is_active=True
    ).exists()


@pytest.mark.django_db
def test_token_service_accept_pending_invites_skips_over_limit_builder_without_failing_login(
    monkeypatch,
):
    """token_service.accept_pending_invites must refuse over-limit builder invites."""
    _force_cloud_builder_limit(monkeypatch, 1)
    org_builder, ws_builder, owner_builder = _make_org_and_owner("owner-b")
    org_viewer, ws_viewer, owner_viewer = _make_org_and_owner("owner-v")
    _, _, invitee = _make_org_and_owner("login-invitee")

    builder_invite = OrganizationInvite.objects.create(
        organization=org_builder,
        target_email=invitee.email,
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
        invited_by=owner_builder,
        workspace_access=[],
    )
    viewer_invite = OrganizationInvite.objects.create(
        organization=org_viewer,
        target_email=invitee.email,
        level=Level.VIEWER,
        status=InviteStatus.PENDING,
        invited_by=owner_viewer,
        workspace_access=[
            {"workspace_id": str(ws_viewer.id), "level": Level.WORKSPACE_VIEWER}
        ],
    )

    # Must not raise so sign-in succeeds, must refuse builder_invite, and must still accept viewer_invite
    token_service.accept_pending_invites(invitee)

    builder_invite.refresh_from_db()
    viewer_invite.refresh_from_db()
    assert builder_invite.status == InviteStatus.PENDING
    assert not OrganizationMembership.objects.filter(
        organization=org_builder, user=invitee, is_active=True
    ).exists()
    assert viewer_invite.status == InviteStatus.ACCEPTED
    assert OrganizationMembership.objects.filter(
        organization=org_viewer, user=invitee, is_active=True, level=Level.VIEWER
    ).exists()


@pytest.mark.django_db
def test_sign_in_succeeds_when_an_older_invite_is_over_the_limit(monkeypatch):
    """An ordinary sign-in accepts invites whose email had no accept link."""
    _force_cloud_builder_limit(monkeypatch, 1)
    org, _, owner = _make_org_and_owner("owner-b")
    _, _, invitee = _make_org_and_owner("sign-in-invitee")
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=invitee.email,
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
        invited_by=owner,
        workspace_access=[],
    )
    monkeypatch.setattr(
        token_service,
        "_sign_in_invites_sent_before",
        lambda: timezone.now() + timedelta(days=1),
    )
    monkeypatch.setattr(token_service, "accept_link_was_sent", lambda invite: False)

    tokens = token_service.issue_tokens(invitee)

    assert tokens["access"] and tokens["refresh"]
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert bpl.count_active_builders(org) == 1


@pytest.mark.django_db
def test_api_role_promotion_viewer_to_member_refused_at_limit(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, v_mem, _ = _make_viewer(org, ws)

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
def test_api_workspace_member_role_promotion_refused_at_limit(monkeypatch):
    """POST /accounts/workspace/<id>/members/role/ must enforce builders_limit."""
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, _, ws_mem = _make_viewer(org, ws)

    client = APIClient()
    client.force_authenticate(user=owner)
    resp = client.post(
        f"/accounts/workspace/{ws.id}/members/role/",
        {"user_id": str(viewer.id), "ws_level": Level.WORKSPACE_MEMBER},
        format="json",
    )
    assert resp.status_code == 402, resp.content
    ws_mem.refresh_from_db()
    assert ws_mem.level == Level.WORKSPACE_VIEWER


@pytest.mark.django_db
def test_api_legacy_user_role_update_refuses_org_and_workspace_promotion_at_limit(
    monkeypatch,
):
    """Legacy POST /accounts/user/role/update/ must enforce builders_limit for both org & workspace roles."""
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, v_mem, ws_mem = _make_viewer(org, ws)

    client = APIClient()
    client.force_authenticate(user=owner)

    resp_org = client.post(
        "/accounts/user/role/update/",
        {"user_id": str(viewer.id), "new_role": "Member", "workspace_id": str(ws.id)},
        format="json",
    )
    assert resp_org.status_code == 402, resp_org.content
    v_mem.refresh_from_db()
    assert v_mem.level == Level.VIEWER

    resp_ws = client.post(
        "/accounts/user/role/update/",
        {
            "user_id": str(viewer.id),
            "new_role": "workspace_member",
            "workspace_id": str(ws.id),
        },
        format="json",
    )
    assert resp_ws.status_code == 402, resp_ws.content
    ws_mem.refresh_from_db()
    assert ws_mem.level == Level.WORKSPACE_VIEWER


@pytest.mark.django_db
def test_service_and_ai_tools_refuse_builder_promotion_and_invite_at_limit(monkeypatch):
    """Direct member_role_service and AI tools (update_user_role, add_workspace_member, invite_users)."""
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, v_mem, ws_mem = _make_viewer(org, ws)

    # 1. Direct service call: org-level promotion -> raises FeatureUnavailable
    with pytest.raises(FeatureUnavailable) as exc_org:
        member_role_service.update_member_role(
            organization=org,
            actor=owner,
            target_user_id=viewer.id,
            org_level=Level.MEMBER,
        )
    assert exc_org.value.status_code == 402
    assert exc_org.value.error_code == "ENTITLEMENT_LIMIT"

    # 2. Direct service call: workspace-level promotion -> raises FeatureUnavailable
    with pytest.raises(FeatureUnavailable) as exc_ws:
        member_role_service.update_member_role(
            organization=org,
            actor=owner,
            target_user_id=viewer.id,
            ws_level=Level.WORKSPACE_MEMBER,
            workspace_id=ws.id,
        )
    assert exc_ws.value.status_code == 402
    assert exc_ws.value.error_code == "ENTITLEMENT_LIMIT"

    ctx = ToolContext(user=owner, organization=org, workspace=ws, support_session=False)

    # 3. AI tool update_user_role (org + workspace) -> returns ENTITLEMENT_LIMIT error
    res_org = UpdateUserRoleTool().execute(
        UpdateUserRoleInput(user_id=viewer.id, new_role="Member", level="org"), ctx
    )
    assert res_org.is_error is True
    assert res_org.error_code == "ENTITLEMENT_LIMIT"

    res_ws = UpdateUserRoleTool().execute(
        UpdateUserRoleInput(
            user_id=viewer.id,
            new_role="workspace_member",
            level="workspace",
            workspace_id=ws.id,
        ),
        ctx,
    )
    assert res_ws.is_error is True
    assert res_ws.error_code == "ENTITLEMENT_LIMIT"

    # 4. AI tool add_workspace_member -> returns ENTITLEMENT_LIMIT error
    res_add = AddWorkspaceMemberTool().execute(
        AddWorkspaceMemberInput(
            workspace_id=ws.id, user_id=viewer.id, role="workspace_member"
        ),
        ctx,
    )
    assert res_add.is_error is True
    assert res_add.error_code == "ENTITLEMENT_LIMIT"

    # 5. AI tool invite_users with builder role -> refuses creating invite
    res_inv = InviteUsersTool().execute(
        InviteUsersInput(
            emails=["ai-tool-builder@example.test"],
            role="workspace_member",
            workspace_ids=[ws.id],
        ),
        ctx,
    )
    assert not OrganizationInvite.objects.filter(
        organization=org, target_email="ai-tool-builder@example.test"
    ).exists()
    assert res_inv.is_error or (res_inv.data and res_inv.data.get("errors"))

    v_mem.refresh_from_db()
    ws_mem.refresh_from_db()
    assert v_mem.level == Level.VIEWER
    assert ws_mem.level == Level.WORKSPACE_VIEWER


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
        deactivation_source=str(org.id),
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


def test_invitee_wording_replaces_only_the_limit_refusal(org, env, monkeypatch):
    env["active"], env["limit"] = 1, 1
    with pytest.raises(FeatureUnavailable) as exc:
        bpl.enforce_invitee_builder_seat(org, uuid.uuid4())
    assert exc.value.status_code == 402
    assert exc.value.error_code == "ENTITLEMENT_LIMIT"
    assert str(exc.value.detail) == bpl.INVITEE_LIMIT_MESSAGE
    assert exc.value.upgrade_cta is None
    assert exc.value.metadata == {"resource": "builders_limit"}

    # An entitlement outage is not a full organization.
    def boom(*a, **kw):
        raise RuntimeError("redis down")

    monkeypatch.setattr(bpl, "_builders_plan_limit", boom)
    with pytest.raises(FeatureUnavailable) as outage:
        bpl.enforce_invitee_builder_seat(org, uuid.uuid4())
    assert "service is unavailable" in str(outage.value.detail)


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _add_members(owner, ws, *entries):
    return _client(owner).post(
        f"/accounts/workspaces/{ws.id}/members/",
        {"users": [{"email": email, "role": role} for email, role in entries]},
        format="json",
    )


@pytest.mark.django_db
def test_api_workspace_members_add_refuses_builder_at_limit(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, _, ws_mem = _make_viewer(org, ws)

    # Promoting a Viewer, in any batch, refuses the batch as a 402.
    for entries in (
        [(viewer.email, "workspace_member")],
        [(viewer.email, "workspace_admin")],
        [(viewer.email, "Member")],
        [("new-viewer@example.test", "workspace_viewer"), (viewer.email, "Admin")],
        [("new-builder@example.test", "workspace_member")],
    ):
        resp = _add_members(owner, ws, *entries)
        assert resp.status_code == 402, (entries, resp.content)
        assert "ENTITLEMENT_LIMIT" in resp.content.decode()

    # The role defaults to Workspace Member, a builder.
    resp = _client(owner).post(
        f"/accounts/workspaces/{ws.id}/members/",
        {"users": [{"email": viewer.email}]},
        format="json",
    )
    assert resp.status_code == 402, resp.content

    ws_mem.refresh_from_db()
    assert ws_mem.level == Level.WORKSPACE_VIEWER
    assert not User.objects.filter(
        email__in=["new-viewer@example.test", "new-builder@example.test"]
    ).exists()

    # Viewers stay free.
    resp = _add_members(owner, ws, ("new-viewer@example.test", "workspace_viewer"))
    assert resp.status_code == 201, resp.content


@pytest.mark.django_db
def test_api_workspace_members_add_counts_only_new_seats(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 2)
    org, ws, owner = _make_org_and_owner()
    member, _, seat = _make_viewer(org, ws)
    other, other_mem, _ = _make_viewer(org, ws, "other")

    # One free seat: the same address twice takes one seat, not two.
    resp = _add_members(
        owner, ws, (member.email, "workspace_member"), (member.email, "Member")
    )
    assert resp.status_code == 201, resp.content

    # At the limit, a current builder can still move between builder roles.
    resp = _add_members(owner, ws, (member.email, "workspace_admin"))
    assert resp.status_code == 201, resp.content
    seat.refresh_from_db()
    assert seat.level == Level.WORKSPACE_ADMIN

    # A removed member keeps the existing 400, not a plan refusal.
    other_mem.is_active = False
    other_mem.save(update_fields=["is_active"])
    resp = _add_members(owner, ws, (other.email, "workspace_member"))
    assert resp.status_code == 400, resp.content


@pytest.mark.django_db
def test_api_workspace_members_add_counts_a_person_waiting_on_their_invite(monkeypatch):
    """They get the workspace seat before they accept, so it is counted now."""
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    invitee = User.objects.create(
        email=f"waiting-{uuid.uuid4().hex[:6]}@example.test",
        name="Waiting",
        organization=org,
        organization_role="Viewer",
        invited_by=owner,
        is_active=False,
    )
    OrganizationMembership.all_objects.create(
        user=invitee,
        organization=org,
        level=Level.VIEWER,
        role="Viewer",
        invited_by=owner,
        is_active=False,
    )
    OrganizationInvite.objects.create(
        organization=org,
        target_email=invitee.email,
        level=Level.VIEWER,
        status=InviteStatus.PENDING,
        invited_by=owner,
        workspace_access=[],
    )

    resp = _add_members(owner, ws, (invitee.email, "workspace_member"))
    assert resp.status_code == 402, resp.content
    assert not WorkspaceMembership._base_manager.filter(user=invitee).exists()

    # With a free seat the add goes through and takes it.
    _force_cloud_builder_limit(monkeypatch, 2)
    resp = _add_members(owner, ws, (invitee.email, "workspace_member"))
    assert resp.status_code == 201, resp.content
    assert bpl.count_active_builders(org) == 2


@pytest.mark.django_db
def test_api_contract_builders_limit_is_read_by_the_cloud_reader(monkeypatch):
    """The Cloud package's own reader, not a stand-in, applies the contract."""
    pytest.importorskip("ee.cloud.billing.entitlements_v2")
    from ee.usage import deployment
    from ee.usage.models.custom_billing import OrganizationBillingContract

    monkeypatch.setattr(
        deployment.DeploymentMode, "is_cloud", staticmethod(lambda: True)
    )
    org, ws, owner = _make_org_and_owner()
    first, _, _ = _make_viewer(org, ws, "first")
    second, _, _ = _make_viewer(org, ws, "second")

    # Without a contract, the Developer plan has one builder: the owner.
    resp = _add_members(owner, ws, (first.email, "workspace_member"))
    assert resp.status_code == 402, resp.content
    assert "Your plan allows 1 builder " in resp.content.decode()

    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        plan_display_name="Two builders",
        status="active",
        extra_limits={"builders_limit": 2},
    )
    resp = _add_members(owner, ws, (first.email, "workspace_member"))
    assert resp.status_code == 201, resp.content
    resp = _add_members(owner, ws, (second.email, "workspace_member"))
    assert resp.status_code == 402, resp.content
    assert "Your plan allows 2 builders " in resp.content.decode()


def _update_user(owner, target, **fields):
    return _client(owner).post(
        "/accounts/update-user/",
        {"user_id": str(target.id), **fields},
        format="json",
    )


@pytest.mark.django_db
def test_api_update_user_refuses_promotion_at_limit(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, v_mem, _ = _make_viewer(org, ws)

    for role in ("Member", "Admin", "Owner"):
        resp = _update_user(owner, viewer, name="Renamed", organization_role=role)
        assert resp.status_code == 402, (role, resp.content)
    v_mem.refresh_from_db()
    viewer.refresh_from_db()
    assert v_mem.level == Level.VIEWER
    assert viewer.organization_role == "Viewer"
    assert viewer.name == "Org Viewer"

    # An account with no membership row holds its role in the legacy field.
    legacy = User.objects.create(
        email=f"legacy-{uuid.uuid4().hex[:6]}@example.test",
        name="Legacy",
        organization=org,
        organization_role="Viewer",
        is_active=True,
    )
    resp = _update_user(owner, legacy, organization_role="Member")
    assert resp.status_code == 402, resp.content

    # A rename and a Viewer role need no seat.
    assert _update_user(owner, viewer, name="Renamed").status_code == 200
    assert _update_user(owner, viewer, organization_role="Viewer").status_code == 200


@pytest.mark.django_db
def test_api_update_user_moves_builder_between_roles_at_limit(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 2)
    org, ws, owner = _make_org_and_owner()
    member, m_mem, _ = _make_viewer(org, ws)
    for role, level in (("Member", Level.MEMBER), ("Admin", Level.ADMIN)):
        resp = _update_user(owner, member, organization_role=role)
        assert resp.status_code == 200, resp.content
        m_mem.refresh_from_db()
        assert m_mem.level == level


def _sign_up_invite(monkeypatch, owner, *members):
    """POST the sign-up "invite your team" step; returns (response, mail mock)."""
    mail = MagicMock()
    monkeypatch.setattr(workspace_management, "email_helper", mail)
    monkeypatch.setattr(
        workspace_management, "log_and_deduct_cost_for_resource_request", None
    )
    resp = _client(owner).post(
        "/accounts/team/users/",
        {
            "members": [
                {"email": email, "name": "Teammate", "organization_role": role}
                for email, role in members
            ]
        },
        format="json",
    )
    return resp, mail


@pytest.mark.django_db
def test_api_sign_up_invite_refuses_builder_before_sending(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, _, owner = _make_org_and_owner()
    emails = ["team-viewer@example.test", "team-builder@example.test"]

    for role in ("Member", "Admin"):
        resp, mail = _sign_up_invite(
            monkeypatch, owner, (emails[0], "Viewer"), (emails[1], role)
        )
        assert resp.status_code == 402, (role, resp.content)
        assert "Your plan allows 1 builder" in resp.content.decode()
        mail.assert_not_called()
    assert not User.objects.filter(email__in=emails).exists()
    assert not OrganizationInvite.objects.filter(organization=org).exists()

    # Viewer invites go out as before.
    resp, mail = _sign_up_invite(monkeypatch, owner, (emails[0], "Viewer"))
    assert resp.status_code == 201, resp.content
    mail.assert_called_once()
    assert OrganizationInvite.objects.filter(
        organization=org, target_email=emails[0], level=Level.VIEWER
    ).exists()


@pytest.mark.django_db
def test_api_sign_up_invite_counts_the_whole_batch(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 2)
    _, _, owner = _make_org_and_owner()
    two = [("b1@example.test", "Member"), ("b2@example.test", "Member")]

    resp, mail = _sign_up_invite(monkeypatch, owner, *two)
    assert resp.status_code == 402, resp.content
    mail.assert_not_called()
    assert not User.objects.filter(email__in=[e for e, _ in two]).exists()

    resp, _ = _sign_up_invite(monkeypatch, owner, two[0])
    assert resp.status_code == 201, resp.content


@pytest.mark.django_db
def test_api_sign_up_invite_rechecks_the_seat_when_it_is_taken(monkeypatch):
    """A seat taken after the batch check refuses that address only."""
    _force_cloud_builder_limit(monkeypatch, 1)
    _, _, owner = _make_org_and_owner()
    real = workspace_management.enforce_new_builder_seats
    calls = []

    def skip_batch_check(organization, user_ids):
        calls.append(list(user_ids))
        if len(calls) > 1:
            real(organization, calls[-1])

    monkeypatch.setattr(
        workspace_management, "enforce_new_builder_seats", skip_batch_check
    )
    resp, mail = _sign_up_invite(monkeypatch, owner, ("late@example.test", "Member"))
    assert resp.status_code == 400, resp.content
    assert "Your plan allows 1 builder" in resp.content.decode()
    assert calls == [[None], [None]]
    mail.assert_not_called()
    assert not User.objects.filter(email="late@example.test").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("cloud", [True, False])
def test_api_sign_up_invite_unlimited_plan_and_self_hosted(monkeypatch, cloud):
    from ee.usage import deployment

    _force_cloud_builder_limit(monkeypatch, -1 if cloud else 1)
    monkeypatch.setattr(
        deployment.DeploymentMode, "is_cloud", staticmethod(lambda: cloud)
    )
    _, _, owner = _make_org_and_owner()
    resp, mail = _sign_up_invite(
        monkeypatch,
        owner,
        ("p1@example.test", "Member"),
        ("p2@example.test", "Admin"),
    )
    assert resp.status_code == 201, resp.content
    assert mail.call_count == 2


def _remove(member, org_mem, *seats, old_seats=()):
    """Turn a member off as the remove endpoint does: the membership and
    ``seats`` share one timestamp. ``old_seats`` went off a month earlier."""
    now = timezone.now()
    OrganizationMembership.all_objects.filter(pk=org_mem.pk).update(
        is_active=False, updated_at=now
    )
    for seat in seats:
        WorkspaceMembership._base_manager.filter(pk=seat.pk).update(
            is_active=False, updated_at=now
        )
    for seat in old_seats:
        WorkspaceMembership._base_manager.filter(pk=seat.pk).update(
            is_active=False, updated_at=now - timedelta(days=30)
        )


def _second_seat(org, member, org_mem, level):
    ws = Workspace.objects.create(name="Second", organization=org, is_active=True)
    return WorkspaceMembership.objects.create(
        user=member,
        workspace=ws,
        organization_membership=org_mem,
        level=level,
        role=Level.to_ws_role(level),
        is_active=True,
    )


def _reactivate(owner, member):
    return _client(owner).post(
        "/accounts/organization/members/reactivate/",
        {"user_id": str(member.id)},
        format="json",
    )


@pytest.mark.django_db
def test_api_reactivate_viewer_with_old_builder_seat_is_allowed(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, v_mem, ws_mem = _make_viewer(org, ws)
    old_seat = _second_seat(org, viewer, v_mem, Level.WORKSPACE_MEMBER)
    _remove(viewer, v_mem, ws_mem, old_seats=[old_seat])

    resp = _reactivate(owner, viewer)
    assert resp.status_code == 200, resp.content
    for row in (v_mem, ws_mem, old_seat):
        row.refresh_from_db()
    assert v_mem.is_active and ws_mem.is_active
    assert old_seat.is_active is False
    assert bpl.count_active_builders(org) == 1


@pytest.mark.django_db
def test_api_reactivate_viewer_refused_when_builder_seat_returns(monkeypatch):
    _force_cloud_builder_limit(monkeypatch, 1)
    org, ws, owner = _make_org_and_owner()
    viewer, v_mem, ws_mem = _make_viewer(org, ws)
    seat = _second_seat(org, viewer, v_mem, Level.WORKSPACE_MEMBER)
    _remove(viewer, v_mem, ws_mem, seat)

    resp = _reactivate(owner, viewer)
    assert resp.status_code == 402, resp.content
    v_mem.refresh_from_db()
    seat.refresh_from_db()
    assert v_mem.is_active is False
    assert seat.is_active is False


@pytest.mark.django_db
def test_api_reactivate_member_who_still_holds_a_builder_seat(monkeypatch):
    """A seat already counted is not counted a second time."""
    _force_cloud_builder_limit(monkeypatch, 2)
    org, ws, owner = _make_org_and_owner()
    member, mem, ws_mem = _make_viewer(org, ws)
    OrganizationMembership.objects.filter(pk=mem.pk).update(
        level=Level.MEMBER, role="Member"
    )
    _second_seat(org, member, mem, Level.WORKSPACE_MEMBER)
    _remove(member, mem, ws_mem)
    assert bpl.count_active_builders(org) == 2

    resp = _reactivate(owner, member)
    assert resp.status_code == 200, resp.content
    assert bpl.count_active_builders(org) == 2
