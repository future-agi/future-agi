"""Workspace access-gating for the prompt-stream WS protocol.

Pulled out of ``PromptStreamConsumer`` (TH-5944 follow-up — SRP review
comment on PR #959) so the access rules — "which workspace does this
request act on, and is the user allowed to use it" — can be unit-tested
without any Channels/consumer machinery, and so the consumer class is left
with just message routing + wiring frames/managers around this gate's
decisions.

Framework-agnostic by design: ``WorkspaceAccessGate`` takes plain values in
(``user``, ``workspace_id``) and returns a plain ``WorkspaceAccessResult``
out. It never calls ``send_json``/``close`` itself — the caller (the
consumer) decides how to surface ``result.message``/``result.reason`` on its
socket, including which WS close code to use. This keeps the gate reusable
for any future non-WS caller too (e.g. a plain HTTP view) without dragging
in Channels.
"""

from dataclasses import dataclass

from channels.db import database_sync_to_async
from django.core.exceptions import ValidationError

from accounts.authentication import WORKSPACE_WRITE_DENIED
from accounts.models import Workspace

NOT_FOUND = "not_found"
PERMISSION_DENIED = "permission_denied"


@dataclass
class WorkspaceAccessResult:
    """Outcome of a :class:`WorkspaceAccessGate` resolve.

    ``reason`` is one of ``None`` (granted), :data:`NOT_FOUND`, or
    :data:`PERMISSION_DENIED` — the caller maps ``reason`` to its own
    transport-specific error code (e.g. a WS close code).
    """

    workspace: Workspace | None
    org_id: str | None = None
    reason: str | None = None
    message: str | None = None

    @property
    def ok(self) -> bool:
        return self.workspace is not None


class WorkspaceAccessGate:
    """Resolves + gates ``(workspace, org)`` access for a user + workspace id.

    Single source of truth for TH-5944: the workspace the caller selected
    (not connect-time membership order) determines the org, and access is
    always re-checked against the *current* ``user``/``workspace_id`` rather
    than anything cached from an earlier point in the connection's lifetime.
    """

    def __init__(self, *, user, workspace_id, auth_scope=None):
        self.user = user
        self.workspace_id = workspace_id
        self.auth_scope = auth_scope

    async def fetch_workspace(self) -> Workspace | None:
        if not self.workspace_id:
            return None
        try:
            return await database_sync_to_async(
                lambda: Workspace.objects.get(id=self.workspace_id, is_active=True)
            )()
        except (Workspace.DoesNotExist, ValueError, ValidationError):
            return None

    async def resolve(self, *, require_write=True) -> WorkspaceAccessResult:
        """Full resolve for execute paths: fetch + access-check + derive org.

        With ``require_write`` (the default) the user must also be allowed to
        write in the workspace: the same ``user.can_write_to_workspace`` rule
        the REST API applies to every POST/PUT/PATCH/DELETE in
        ``APIKeyAuthentication._set_workspace_context``. A read-only member
        (Viewer) is refused with :data:`PERMISSION_DENIED`.
        """
        workspace = await self.fetch_workspace()
        if workspace is None:
            message = (
                "Workspace not found or inactive."
                if self.workspace_id
                else "workspace_id query param is required."
            )
            return WorkspaceAccessResult(
                workspace=None, reason=NOT_FOUND, message=message
            )

        if self.auth_scope is not None and str(workspace.organization_id) != str(
            self.auth_scope.org_id
        ):
            return WorkspaceAccessResult(
                workspace=None,
                reason=PERMISSION_DENIED,
                message="You do not have permission to use this workspace.",
            )

        can_access = await database_sync_to_async(self.user.can_access_workspace)(
            workspace
        )
        if not can_access:
            return WorkspaceAccessResult(
                workspace=None,
                reason=PERMISSION_DENIED,
                message="You do not have permission to use this workspace.",
            )

        if require_write:
            can_write = await database_sync_to_async(self.user.can_write_to_workspace)(
                workspace
            )
            if not can_write:
                return WorkspaceAccessResult(
                    workspace=None,
                    reason=PERMISSION_DENIED,
                    message=WORKSPACE_WRITE_DENIED,
                )

        return WorkspaceAccessResult(
            workspace=workspace, org_id=workspace.organization_id
        )

    async def resolve_org_for_stop(self) -> str | None:
        """Best-effort org resolution for stop handlers.

        Stop is idempotent and best-effort — unlike :meth:`resolve`, this
        skips the access check entirely and just reports the org if the
        workspace exists, letting the caller decide how to handle a miss.
        """
        workspace = await self.fetch_workspace()
        if (
            workspace is not None
            and self.auth_scope is not None
            and str(workspace.organization_id) != str(self.auth_scope.org_id)
        ):
            return None
        return workspace.organization_id if workspace else None


@database_sync_to_async
def has_global_workspace_access(user, organization_id) -> bool:
    """Return whether ``user`` has global workspace access in ``organization_id``."""
    from accounts.models import Organization

    if user is None or organization_id is None:
        return False
    try:
        organization = Organization.objects.filter(id=organization_id).first()
    except (ValueError, ValidationError):
        return False
    if organization is None:
        return False
    return bool(user.has_global_workspace_access(organization))


def workspace_membership_is_active(user_id, organization_id, workspace_id) -> bool:
    """Return whether ``user_id`` can still access active ``workspace_id``."""
    if user_id is None or organization_id is None or workspace_id is None:
        return False
    from accounts.models.user import User

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return False
    try:
        workspace = Workspace.no_workspace_objects.filter(
            id=workspace_id,
            organization_id=organization_id,
            is_active=True,
        ).first()
    except (ValueError, ValidationError):
        return False
    if workspace is None:
        return False
    return bool(user.can_access_workspace(workspace))
