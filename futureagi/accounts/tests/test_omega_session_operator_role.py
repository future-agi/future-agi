"""Unit tests for operator role mapping in Omega session delegation and host events."""

from __future__ import annotations

import base64
import json
import uuid
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from accounts.host_events.interpret import (
    EVENT_MEMBERSHIP_REMOVED,
    EVENT_ROLE_CHANGED,
    Lookups,
    interpret,
)
from accounts.omega_session import (
    ASSERTION_PREFIX,
    AUDIENCE,
    HostAssertionSigner,
    delegation_role,
    emergency_authority,
)
from accounts.views.rbac_views import _is_custom_role_assignment
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles, RoleMapping, RolePermissions


def _ephemeral_signer() -> HostAssertionSigner:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return HostAssertionSigner(
        issuer="https://app.futureagi.com",
        key_id="kid-operator-test",
        private_key=private_key,
    )


def _decode_claims(token: str) -> dict:
    assert token.startswith(ASSERTION_PREFIX)
    compact = token[len(ASSERTION_PREFIX) :]
    payload_b64 = compact.split(".")[1]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


@pytest.mark.parametrize(
    ("org_level", "ws_level", "expected"),
    [
        (Level.OWNER, Level.WORKSPACE_VIEWER, "owner"),
        (Level.OWNER, None, "owner"),
        (Level.ADMIN, Level.WORKSPACE_VIEWER, "admin"),
        (Level.ADMIN, None, "admin"),
        (Level.MEMBER, Level.WORKSPACE_ADMIN, "member"),
        (Level.MEMBER, Level.WORKSPACE_MEMBER, "member"),
        (Level.MEMBER, Level.WORKSPACE_OPERATOR, "operator"),
        (Level.OPERATOR, Level.WORKSPACE_ADMIN, "operator"),
        (Level.OPERATOR, Level.WORKSPACE_MEMBER, "operator"),
        (Level.OPERATOR, Level.WORKSPACE_OPERATOR, "operator"),
    ],
)
def test_delegation_role_maps_operator_without_collapsing_or_promoting(
    org_level, ws_level, expected
):
    assert delegation_role(org_level, ws_level) == expected


@pytest.mark.parametrize(
    ("org_level", "ws_level"),
    [
        (Level.MEMBER, Level.WORKSPACE_VIEWER),
        (Level.MEMBER, None),
        (Level.OPERATOR, Level.WORKSPACE_VIEWER),
        (Level.OPERATOR, None),
        (Level.VIEWER, Level.WORKSPACE_ADMIN),
        (Level.VIEWER, Level.WORKSPACE_MEMBER),
        (Level.VIEWER, Level.WORKSPACE_OPERATOR),
        (Level.VIEWER, Level.WORKSPACE_VIEWER),
        (Level.VIEWER, None),
    ],
)
def test_delegation_role_refuses_viewer_and_unassigned_workspace(org_level, ws_level):
    with pytest.raises(ValueError, match="No compatible delegation role"):
        delegation_role(org_level, ws_level)


def test_host_assertion_signer_issues_operator_role_and_caps_emergency_control():
    signer = _ephemeral_signer()
    issued = signer.issue(
        subject="user-op-1",
        organization_id="org-1",
        workspace_id="ws-1",
        role="operator",
        audience=AUDIENCE,
        now=1_760_000_000,
        auth_method="session",
        credential_id="sid-1",
        auth_time=1_760_000_000,
    )
    claims = _decode_claims(issued["accessToken"])
    assert claims["role"] == "operator"
    assert claims["sub"] == "user-op-1"
    assert "emergency_control" not in claims

    assert emergency_authority(Level.OPERATOR, Level.WORKSPACE_ADMIN, "session") is None
    with pytest.raises(ValueError, match="Invalid emergency authority"):
        signer.issue(
            subject="user-op-1",
            organization_id="org-1",
            workspace_id="ws-1",
            role="operator",
            audience=AUDIENCE,
            now=1_760_000_000,
            auth_method="session",
            credential_id="sid-1",
            auth_time=1_760_000_000,
            emergency_control="organization",
        )


def test_operator_is_builtin_read_only_workspace_role_not_write_role():
    assert Level.OPERATOR == 2
    assert Level.WORKSPACE_OPERATOR == 2
    assert Level.get_default_ws_level(Level.OPERATOR) == Level.WORKSPACE_OPERATOR
    assert Level.to_org_string(Level.OPERATOR) == "Operator"
    assert Level.to_ws_string(Level.WORKSPACE_OPERATOR) == "Workspace Operator"
    assert Level.to_ws_role(Level.WORKSPACE_OPERATOR) == "workspace_operator"
    assert (
        RoleMapping.get_workspace_role(OrganizationRoles.OPERATOR)
        == OrganizationRoles.WORKSPACE_OPERATOR
    )
    assert OrganizationRoles.OPERATOR in RolePermissions.READ_ACCESS_ROLES
    assert OrganizationRoles.WORKSPACE_OPERATOR in RolePermissions.READ_ACCESS_ROLES
    assert OrganizationRoles.OPERATOR not in RolePermissions.WRITE_ACCESS_ROLES
    assert (
        OrganizationRoles.WORKSPACE_OPERATOR not in RolePermissions.WRITE_ACCESS_ROLES
    )
    assert not _is_custom_role_assignment({"org_level": Level.OPERATOR})
    assert not _is_custom_role_assignment({"ws_level": Level.WORKSPACE_OPERATOR})
    assert not _is_custom_role_assignment({"role": "operator"})
    assert not _is_custom_role_assignment({"ws_role": "workspace_operator"})


def test_host_events_interpret_handles_operator_transitions():
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()

    def row(source, old, new, ws=None):
        return SimpleNamespace(
            source=source,
            user_id=user_id,
            organization_id=org_id,
            workspace_id=ws,
            old_state=old,
            new_state=new,
        )

    def state(level, role="Operator"):
        return {"is_active": True, "deleted": False, "level": level, "role": role}

    lookups_member = Lookups(
        org_level=lambda *_: Level.MEMBER, organizations_of=lambda *_: {org_id}
    )

    # Org Member -> Operator emits role.changed with role="operator"
    ev_down = interpret(
        row(
            "organization_membership",
            state(Level.MEMBER, "Member"),
            state(Level.OPERATOR),
        ),
        lookups_member,
    )
    assert ev_down is not None
    assert (ev_down["type"], ev_down["role"]) == (EVENT_ROLE_CHANGED, "operator")

    # Org Operator -> Viewer emits membership.removed
    ev_removed = interpret(
        row(
            "organization_membership",
            state(Level.OPERATOR),
            state(Level.VIEWER, "Viewer"),
        ),
        lookups_member,
    )
    assert ev_removed is not None
    assert ev_removed["type"] == EVENT_MEMBERSHIP_REMOVED

    # Org Viewer -> Operator is a grant (no revocation event)
    assert (
        interpret(
            row(
                "organization_membership",
                state(Level.VIEWER, "Viewer"),
                state(Level.OPERATOR),
            ),
            lookups_member,
        )
        is None
    )

    # Workspace Member -> Workspace Operator for an Org Member forces workspace reconnect
    ev_ws_demote = interpret(
        row(
            "workspace_membership",
            state(Level.WORKSPACE_MEMBER, "workspace_member"),
            state(Level.WORKSPACE_OPERATOR, "workspace_operator"),
            ws=ws_id,
        ),
        lookups_member,
    )
    assert ev_ws_demote is not None
    assert ev_ws_demote["type"] == EVENT_MEMBERSHIP_REMOVED
    assert ev_ws_demote["workspaceId"] == str(ws_id)

    # Workspace Operator -> Workspace Member is a promotion (no revocation event)
    assert (
        interpret(
            row(
                "workspace_membership",
                state(Level.WORKSPACE_OPERATOR, "workspace_operator"),
                state(Level.WORKSPACE_MEMBER, "workspace_member"),
                ws=ws_id,
            ),
            lookups_member,
        )
        is None
    )
