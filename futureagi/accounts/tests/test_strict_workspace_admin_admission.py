"""Tests for strict Workspace Admin seat admission across RBAC helpers."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from accounts.models.workspace import (
    admitted_seat_level,
    seat_admits_workspace_admin,
)
from accounts.services.member_role_service import _revocable_workspace_ids
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import get_effective_workspace_level


def _make_seat(*, role: str, level: int | None, workspace_id=None):
    level_or_legacy = (
        level if level is not None else Level.STRING_TO_LEVEL.get(role, Level.VIEWER)
    )
    return SimpleNamespace(
        role=role,
        level=level,
        level_or_legacy=level_or_legacy,
        workspace_id=workspace_id or uuid4(),
    )


def test_admitted_seat_level_refuses_org_text_role_as_workspace_admin():
    """A workspace seat carrying only an org-level text role cannot admit Workspace Admin."""
    org_admin_text_seat = _make_seat(role="Admin", level=None)
    org_owner_text_seat = _make_seat(role="Owner", level=Level.WORKSPACE_ADMIN)
    real_ws_admin_seat = _make_seat(
        role=OrganizationRoles.WORKSPACE_ADMIN.value, level=Level.WORKSPACE_ADMIN
    )
    legacy_ws_admin_seat = _make_seat(role="Workspace Admin", level=None)
    lowered_text_seat = _make_seat(
        role=OrganizationRoles.WORKSPACE_MEMBER.value, level=Level.WORKSPACE_ADMIN
    )

    assert not seat_admits_workspace_admin(org_admin_text_seat)
    assert not seat_admits_workspace_admin(org_owner_text_seat)
    assert admitted_seat_level(org_admin_text_seat) == Level.WORKSPACE_MEMBER
    assert admitted_seat_level(org_owner_text_seat) == Level.WORKSPACE_MEMBER

    assert seat_admits_workspace_admin(real_ws_admin_seat)
    assert admitted_seat_level(real_ws_admin_seat) == Level.WORKSPACE_ADMIN
    assert seat_admits_workspace_admin(legacy_ws_admin_seat)
    assert admitted_seat_level(legacy_ws_admin_seat) == Level.WORKSPACE_ADMIN

    assert not seat_admits_workspace_admin(lowered_text_seat)
    assert admitted_seat_level(lowered_text_seat) == Level.WORKSPACE_MEMBER
    assert admitted_seat_level(None) == 0


def test_get_effective_workspace_level_caps_org_text_workspace_seat():
    """get_effective_workspace_level applies strict Workspace Admin admission."""
    org_membership = SimpleNamespace(level_or_legacy=Level.MEMBER)
    org_text_ws_seat = _make_seat(role="Admin", level=None)
    real_ws_admin_seat = _make_seat(
        role=OrganizationRoles.WORKSPACE_ADMIN.value, level=Level.WORKSPACE_ADMIN
    )

    with (
        patch("tfc.permissions.utils.get_org_membership", return_value=org_membership),
        patch(
            "accounts.models.workspace.WorkspaceMembership.no_workspace_objects"
        ) as mgr,
    ):
        mgr.get.return_value = org_text_ws_seat
        level_for_org_text = get_effective_workspace_level(
            user=SimpleNamespace(id=uuid4()), workspace_id=uuid4()
        )
        assert level_for_org_text == Level.WORKSPACE_MEMBER
        assert level_for_org_text < Level.WORKSPACE_ADMIN

        mgr.get.return_value = real_ws_admin_seat
        level_for_real_ws_admin = get_effective_workspace_level(
            user=SimpleNamespace(id=uuid4()), workspace_id=uuid4()
        )
        assert level_for_real_ws_admin == Level.WORKSPACE_ADMIN


def test_revocable_workspace_ids_excludes_org_text_seats():
    """An actor below org Admin revokes only in strict Workspace Admin seats."""
    ws_org_text = uuid4()
    ws_real_admin = uuid4()
    seats = [
        _make_seat(role="Admin", level=None, workspace_id=ws_org_text),
        _make_seat(
            role=OrganizationRoles.WORKSPACE_ADMIN.value,
            level=Level.WORKSPACE_ADMIN,
            workspace_id=ws_real_admin,
        ),
    ]
    qs = MagicMock()
    qs.only.return_value = seats

    with (
        patch(
            "accounts.services.member_role_service.WorkspaceMembership.no_workspace_objects"
        ) as mgr,
        # An org member, not an org Admin: scoped to the seats it administers.
        patch(
            "accounts.services.member_role_service.get_org_membership",
            return_value=None,
        ),
    ):
        mgr.filter.return_value = qs
        admin_ws_ids = _revocable_workspace_ids(
            organization=SimpleNamespace(id=uuid4()),
            actor=SimpleNamespace(id=uuid4()),
        )

    assert admin_ws_ids == {ws_real_admin}
    assert ws_org_text not in admin_ws_ids


def test_connector_and_annotation_queue_ws_admin_helpers_enforce_strict_rule():
    """Connector and annotation-queue helpers refuse org-text-only workspace seats."""
    from ee.falcon_ai.views_connectors import _is_workspace_admin
    from model_hub.models.annotation_queues import (
        user_has_annotation_queue_admin_access,
    )

    org_text_seat = _make_seat(role="Owner", level=None)
    real_ws_admin = _make_seat(
        role=OrganizationRoles.WORKSPACE_ADMIN.value, level=Level.WORKSPACE_ADMIN
    )

    with patch(
        "ee.falcon_ai.views_connectors.WorkspaceMembership.no_workspace_objects"
    ) as mgr:
        mgr.filter.return_value.first.return_value = org_text_seat
        assert _is_workspace_admin(SimpleNamespace(id=uuid4()), uuid4()) is False

        mgr.filter.return_value.first.return_value = real_ws_admin
        assert _is_workspace_admin(SimpleNamespace(id=uuid4()), uuid4()) is True

    org = SimpleNamespace(id=uuid4())
    queue = SimpleNamespace(
        organization=org,
        workspace=SimpleNamespace(id=uuid4(), organization_id=org.id),
    )
    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
        has_global_workspace_access=lambda _org: False,
    )
    with (
        patch(
            "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects"
        ) as org_mgr,
        patch(
            "accounts.models.workspace.WorkspaceMembership.no_workspace_objects"
        ) as ws_mgr,
    ):
        org_mgr.filter.return_value.values.return_value = [user.id]
        ws_mgr.filter.return_value.order_by.return_value.first.return_value = (
            org_text_seat
        )
        assert user_has_annotation_queue_admin_access(queue, user) is False

        ws_mgr.filter.return_value.order_by.return_value.first.return_value = (
            real_ws_admin
        )
        assert user_has_annotation_queue_admin_access(queue, user) is True
