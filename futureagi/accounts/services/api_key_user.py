"""Resolve the user an organization API key acts as."""

from __future__ import annotations

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace

# One answer for every refusal, so a caller cannot tell a wrong key pair from a
# key whose user can no longer act.
INVALID_API_KEY_MESSAGE = "Invalid API key or secret key"
# One answer for every reason a key's own workspace cannot be used.
BOUND_KEY_WORKSPACE_UNAVAILABLE = "This API key's workspace is not available"
# Key types whose user is null: the user who minted the key acts for it.
MINTER_ACTS_KEY_TYPES = frozenset({"coding_agent", "rl_trainer"})


def system_key_user(org_api_key: OrgApiKey) -> User | None:
    """The user a system key acts as, or ``None`` to refuse the key.

    The earliest created user (``created_at``, then ``pk``) whose own
    organization is the key's organization, whatever that user's state: the
    user the key acted as before. The key is refused unless that user's
    account is active and they hold an active membership of the organization.
    It never acts as a later user instead; the role is not checked.
    """
    organization_id = org_api_key.organization_id
    user: User | None = (
        User.objects.select_related("organization")
        .filter(organization_id=organization_id)
        .order_by("created_at", "pk")
        .first()
    )
    if user is None or not user.is_active:
        return None
    is_member = OrganizationMembership.no_workspace_objects.filter(
        user_id=user.pk,
        organization_id=organization_id,
        is_active=True,
        deleted=False,
    ).exists()
    return user if is_member else None


def api_key_user(org_api_key: OrgApiKey, *, minter_acts: bool = False) -> User | None:
    """The active user ``org_api_key`` acts as, or ``None`` to refuse the key.

    A system key acts as the user ``system_key_user`` picks. With
    ``minter_acts``, a coding agent or RL trainer key acts as the user who made
    it. Any other key acts as its own user. A missing or deactivated user gives
    ``None``.
    """
    if org_api_key.type == "system":
        return system_key_user(org_api_key)
    user: User | None
    if minter_acts and org_api_key.type in MINTER_ACTS_KEY_TYPES:
        user = org_api_key.minted_by
    else:
        user = org_api_key.user
    if user is None or not user.is_active:
        return None
    return user


def bound_key_workspace(org_api_key: OrgApiKey, user: User) -> Workspace | None:
    """The workspace a workspace-bound key acts in, or ``None`` to refuse the key.

    It is the key's own workspace while that workspace is active, not deleted,
    in the key's organization and open to ``user``. A key bound to a workspace
    acts only there, so callers refuse the request on ``None``.
    """
    # The key's row was loaded with its workspace, deleted rows included, so each
    # condition is checked here rather than by a second lookup.
    workspace: Workspace | None = org_api_key.workspace
    if (
        workspace is None
        or workspace.deleted
        or not workspace.is_active
        or workspace.organization_id != org_api_key.organization_id
        or not user.can_access_workspace(workspace)
    ):
        return None
    return workspace
