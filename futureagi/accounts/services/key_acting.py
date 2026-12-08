"""Request-scoped acting level of a key whose user has left its organization.

A user or MCP key whose account is active but holds no active membership of
the key's organization keeps working: at the level of its preserved
membership, capped at Member, and only in the workspace taken from the key.
Below organization Admin the user must also keep a membership row of that
workspace that is not deleted, and the key acts there at no more than that
row's level. Key authentication sets the value once every key check has
passed. The request middleware and the MCP entry point only clear it when a
request starts and restore it when the request ends. The membership helpers on
``User`` read it only for the user and organization it names.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

from rest_framework.exceptions import PermissionDenied

from tfc.constants.levels import Level

if TYPE_CHECKING:
    from accounts.models.user import OrgApiKey, User
    from accounts.models.workspace import Workspace

# Key types that act as their own user; every other type keeps its own rules.
KEY_ACTING_TYPES = frozenset({"user", "mcp"})
# One answer for every workspace or organization a request names but may not use.
KEY_SELECTOR_DENIED = "Access denied to this workspace"
# Request field names, compared without case, "_" or "-", that name a workspace
# or an organization.
_WORKSPACE_SUFFIXES = ("workspaceid", "workspaceids")
_WORKSPACE_NAMES = frozenset({"workspace", "workspaces"})
_ORGANIZATION_SUFFIXES = ("organizationid", "organizationids", "orgid", "orgids")
_ORGANIZATION_NAMES = frozenset({"organization", "organizations"})


class KeyActing(NamedTuple):
    """The user a key acts as, where, and at which levels.

    ``level`` is the organization level, capped at Member. ``workspace_level``
    is the level in the workspace ``workspace_id``, never above ``level``.
    """

    user_id: UUID
    organization_id: UUID
    level: int
    workspace_id: UUID
    workspace_level: int


ACTING: ContextVar[KeyActing | None] = ContextVar("key_acting", default=None)


def set_key_acting(acting: KeyActing) -> Token[KeyActing | None]:
    """Set the acting value for this context; only key authentication calls it."""
    return ACTING.set(acting)


def clear_key_acting() -> Token[KeyActing | None]:
    """Clear the acting value; pass the token to ``reset_key_acting`` later."""
    return ACTING.set(None)


def reset_key_acting(token: Token[KeyActing | None]) -> None:
    """Restore the value held before the call that returned ``token``."""
    ACTING.reset(token)


def get_key_acting() -> KeyActing | None:
    """The acting value of the current request, whichever user it names."""
    return ACTING.get()


def key_acting_for(
    user_id: UUID | None, organization_id: UUID | None
) -> KeyActing | None:
    """The acting value when it names this user in this organization."""
    acting = ACTING.get()
    if (
        acting is None
        or acting.user_id != user_id
        or acting.organization_id != organization_id
    ):
        return None
    return acting


def _is_id(value: object, expected: UUID) -> bool:
    try:
        return UUID(str(value)) == UUID(str(expected))
    except ValueError:
        return False


def _all_name(values: list[object], expected: UUID) -> bool:
    """Whether every value, lists flattened, is ``expected`` or names nothing."""
    pending = list(values)
    while pending:
        value = pending.pop()
        if isinstance(value, (list, tuple)):
            pending.extend(value)
        elif value is not None and value != "" and not _is_id(value, expected):
            return False
    return True


class KeyScope(NamedTuple):
    """A key's acting value and the workspace row it acts in."""

    acting: KeyActing
    workspace: Workspace

    def check_selectors(self, values: object) -> None:
        """Refuse any other workspace or organization that ``values`` names.

        Reads the top-level fields of a mapping (every value of a multi-valued
        field), or of each mapping in a list; data nested deeper is caller
        content, left to the workspace checks. A field named like
        ``workspace_id``, ``workspace_ids`` or ``workspace`` must name this
        workspace; one named like ``organization_id``, ``org_id`` or
        ``organization`` this organization. A null or empty value names nothing.
        """
        mappings = values if isinstance(values, (list, tuple)) else [values]
        for mapping in mappings:
            if not isinstance(mapping, Mapping):
                continue
            getlist = getattr(mapping, "getlist", None)
            for name in mapping:
                expected = self._named_by(str(name))
                if expected is None:
                    continue
                items = getlist(name) if callable(getlist) else [mapping[name]]
                if not _all_name(list(items), expected):
                    raise PermissionDenied(KEY_SELECTOR_DENIED)

    def _named_by(self, name: str) -> UUID | None:
        """The id a field called ``name`` must hold, or ``None`` for other fields."""
        field = name.lower().replace("_", "").replace("-", "")
        if field.endswith(_WORKSPACE_SUFFIXES) or field in _WORKSPACE_NAMES:
            return self.acting.workspace_id
        if field.endswith(_ORGANIZATION_SUFFIXES) or field in _ORGANIZATION_NAMES:
            return self.acting.organization_id
        return None


def _kept_workspace_level(
    user: User, workspace: Workspace, organization_level: int, level: int
) -> int | None:
    """The level a removed member's key acts at in ``workspace``, or ``None``.

    ``organization_level`` is the preserved membership's level and ``level``
    that level capped at Member. An organization Admin or Owner reached every
    workspace, so acts at ``level``. Below Admin the user must keep a
    membership row of ``workspace`` that is not deleted, active or not; the
    level is that row's, capped at Member and at ``level``. The cap at
    ``level`` is intended: an organization Viewer who held Workspace Member
    there acts as Workspace Viewer, reading but not writing. ``None`` when
    there is no such row or the row grants nothing.

    A Workspace Admin's removal from one workspace leaves that row off but not
    deleted while the user stays in the organization, so Reactivate can turn it
    back on; the organization removal that follows deletes it, so the key is
    refused there.
    """
    from accounts.models.workspace import WorkspaceMembership

    if organization_level >= Level.ADMIN:
        return level
    row = WorkspaceMembership.no_workspace_objects.filter(
        user_id=user.pk, workspace_id=workspace.pk, deleted=False
    ).first()
    if row is None:
        return None
    workspace_level: int = min(row.level_or_legacy, Level.WORKSPACE_MEMBER, level)
    if workspace_level < Level.WORKSPACE_VIEWER:
        return None
    return workspace_level


def resolve_key_scope(key: OrgApiKey, user: User) -> KeyScope | None:
    """The scope ``key`` acts in when its user has left the key's organization.

    ``None`` unless ``key`` is a user or MCP key whose user holds no active
    membership of the key's organization but a preserved one: inactive and not
    deleted. The usual resolution then applies, and it refuses a user who is
    no member, including one whose membership row was deleted. Otherwise the
    key acts at the preserved level capped at Member, in its bound workspace
    or, when unbound, the organization's existing default workspace; refused
    when that workspace cannot be used. Below organization Admin the user must
    also keep a membership row of that workspace that is not deleted, or the
    result is ``None`` and the usual resolution refuses the key; the key then
    acts there at no more than that row's level. Reads only: no row and no
    cache is written.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace
    from accounts.services.api_key_user import (
        BOUND_KEY_WORKSPACE_UNAVAILABLE,
        bound_key_workspace,
    )

    if key.type not in KEY_ACTING_TYPES:
        return None
    # At most one row per user and organization is not deleted; an active one
    # sorts first.
    row = (
        OrganizationMembership.no_workspace_objects.filter(
            user_id=user.pk, organization_id=key.organization_id, deleted=False
        )
        .order_by("-is_active")
        .first()
    )
    if row is None or row.is_active:
        return None
    organization_level: int = row.level_or_legacy
    level: int = min(organization_level, Level.MEMBER)
    if level < Level.VIEWER:
        # A role without a level grants nothing; the usual resolution refuses it.
        return None
    workspace: Workspace | None
    if key.workspace_id is not None:
        workspace = bound_key_workspace(key)
    else:
        workspace = Workspace.no_workspace_objects.filter(
            organization_id=key.organization_id, is_default=True, is_active=True
        ).first()
    if workspace is None:
        raise PermissionDenied(BOUND_KEY_WORKSPACE_UNAVAILABLE)
    workspace_level = _kept_workspace_level(user, workspace, organization_level, level)
    if workspace_level is None:
        # No workspace membership kept there; the usual resolution refuses it.
        return None
    acting = KeyActing(
        user.pk, key.organization_id, level, workspace.pk, workspace_level
    )
    return KeyScope(acting, workspace)
