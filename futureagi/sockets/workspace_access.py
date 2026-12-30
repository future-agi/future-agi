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
from uuid import UUID

from channels.db import database_sync_to_async
from django.core.exceptions import ValidationError

from accounts.authentication import WORKSPACE_WRITE_DENIED
from accounts.models import Workspace
from accounts.waitlist.gate import org_is_gated, waitlist_env_enabled
from sockets.org_scope import check_socket_org_2fa

NOT_FOUND = "not_found"
PERMISSION_DENIED = "permission_denied"
ORG_2FA_REQUIRED = "2fa_required"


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

        if not await check_socket_org_2fa(self.user, workspace.organization_id):
            return WorkspaceAccessResult(
                workspace=None,
                reason=ORG_2FA_REQUIRED,
                message="2FA required",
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

        if waitlist_env_enabled() and await database_sync_to_async(org_is_gated)(
            workspace.organization_id
        ):
            return WorkspaceAccessResult(
                workspace=None,
                reason=PERMISSION_DENIED,
                message="You're on the early-access list.",
            )

        return WorkspaceAccessResult(
            workspace=workspace, org_id=workspace.organization_id
        )

    async def resolve_org_for_stop(self) -> str | None:
        """Resolve the organization for stop handlers after verifying workspace access.

        Enforces the same SAML organization-scope and ``can_access_workspace``
        checks as :meth:`resolve` (with ``require_write=False``) so callers
        cannot interrupt streams in workspaces or organizations they cannot access.
        """
        result = await self.resolve(require_write=False)
        if not result.ok:
            return None
        return result.org_id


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


def user_can_access_workspace_scope(
    user_id,
    organization_id,
    workspace_id,
    *,
    socket_workspace_id=None,
) -> bool:
    """Return whether ``user_id`` may receive events for the workspace scope.

    Mirrors the HTTP workspace rule:
    - An explicit ``workspace_id`` requires an active workspace in
      ``organization_id`` and ``user.can_access_workspace(workspace)``.
    - ``workspace_id is None`` belongs to the organization's active default
      workspace when one exists; otherwise only an organization Admin or
      Owner (``user.has_global_workspace_access``) may access it.
    - When ``socket_workspace_id`` is bound on the socket, the resolved
      workspace must also match it.
    """
    if user_id is None or organization_id is None:
        return False
    from accounts.models.organization import Organization
    from accounts.models.user import User

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return False

    if workspace_id is not None:
        if socket_workspace_id is not None:
            if str(workspace_id) != str(socket_workspace_id):
                return False
        try:
            workspace = (
                Workspace.no_workspace_objects.filter(
                    id=workspace_id,
                    organization_id=organization_id,
                    is_active=True,
                    deleted=False,
                )
                .select_related("organization")
                .first()
            )
        except (ValueError, ValidationError, TypeError):
            return False
        if workspace is None:
            return False
        return bool(user.can_access_workspace(workspace))

    try:
        default_workspace = (
            Workspace.no_workspace_objects.filter(
                organization_id=organization_id,
                is_default=True,
                is_active=True,
                deleted=False,
            )
            .select_related("organization")
            .first()
        )
    except (ValueError, ValidationError, TypeError):
        return False
    if default_workspace is not None:
        if socket_workspace_id is not None:
            if str(default_workspace.id) != str(socket_workspace_id):
                return False
        return bool(user.can_access_workspace(default_workspace))

    if socket_workspace_id is not None:
        return False
    try:
        organization = Organization.objects.filter(id=organization_id).first()
    except (ValueError, ValidationError, TypeError):
        return False
    if organization is None:
        return False
    return bool(user.has_global_workspace_access(organization))


def run_test_workspace_access(
    user,
    organization_id,
    test_id,
    *,
    requested_workspace_id=None,
) -> tuple[bool, str | None, bool]:
    """Authorize ``user`` to subscribe to simulation updates for ``test_id``.

    Returns ``(allowed, bound_workspace_id, require_global_access)``:
    - When ``test_id`` matches a ``RunTest`` row, it must belong to
      ``organization_id``, not be deleted, and its workspace (or the
      organization's active default workspace when ``workspace`` is null;
      or global workspace access when no active default workspace exists)
      must authorize ``user`` and match ``requested_workspace_id`` if given.
    - When no ``RunTest`` row exists for a valid UUID ``test_id``, an
      explicitly gated ``requested_workspace_id`` or the organization's
      active default workspace / global workspace access rule decides.
    """
    if (
        user is None
        or not getattr(user, "is_active", False)
        or organization_id is None
        or not test_id
    ):
        return False, None, False

    from accounts.models.organization import Organization
    from simulate.models.run_test import RunTest

    try:
        run_test_uuid = UUID(str(test_id))
    except (ValueError, TypeError, AttributeError):
        return False, None, False

    run_test = (
        RunTest._base_manager.filter(id=run_test_uuid)
        .select_related("organization", "workspace__organization")
        .first()
    )
    if run_test is not None:
        if run_test.deleted or str(run_test.organization_id) != str(organization_id):
            return False, None, False
        workspace = run_test.workspace
        if workspace is not None:
            if (
                workspace.deleted
                or not workspace.is_active
                or workspace.organization_id != run_test.organization_id
            ):
                return False, None, False
            if requested_workspace_id is not None:
                if str(workspace.id) != str(requested_workspace_id):
                    return False, None, False
            if not user.can_access_workspace(workspace):
                return False, None, False
            return True, str(workspace.id), False
        default_workspace = (
            Workspace.no_workspace_objects.filter(
                organization_id=run_test.organization_id,
                is_default=True,
                is_active=True,
                deleted=False,
            )
            .select_related("organization")
            .first()
        )
        if default_workspace is not None:
            if requested_workspace_id is not None:
                if str(default_workspace.id) != str(requested_workspace_id):
                    return False, None, False
            if not user.can_access_workspace(default_workspace):
                return False, None, False
            return True, str(default_workspace.id), False
        if requested_workspace_id is not None:
            return False, None, False
        if user.has_global_workspace_access(run_test.organization):
            return True, None, True
        return False, None, False

    if requested_workspace_id is not None:
        return True, str(requested_workspace_id), False

    try:
        default_workspace = (
            Workspace.no_workspace_objects.filter(
                organization_id=organization_id,
                is_default=True,
                is_active=True,
                deleted=False,
            )
            .select_related("organization")
            .first()
        )
    except (ValueError, ValidationError, TypeError):
        return False, None, False
    if default_workspace is not None:
        if user.can_access_workspace(default_workspace):
            return True, str(default_workspace.id), False
        return False, None, False

    try:
        organization = Organization.objects.filter(id=organization_id).first()
    except (ValueError, ValidationError, TypeError):
        return False, None, False
    if organization is not None and user.has_global_workspace_access(organization):
        return True, None, True
    return False, None, False


def environment_workspace_access(
    user,
    organization_id,
    environment_id,
    *,
    requested_workspace_id=None,
) -> tuple[bool, str | None, bool]:
    """Verify ``user`` may subscribe to Epoch updates for ``environment_id``.

    Enforces organization and workspace ownership against ``HostedHarnessJob``
    and fails closed when the environment does not exist, is deleted, or
    belongs to another organization or workspace.
    """

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or organization_id is None
        or not environment_id
    ):
        return False, None, False

    from simulate.models.hosted_harness import HostedHarnessJob

    try:
        env_uuid = UUID(str(environment_id))
    except (ValueError, TypeError, AttributeError):
        return False, None, False

    environment = (
        HostedHarnessJob._base_manager.filter(id=env_uuid)
        .select_related("organization", "workspace__organization")
        .first()
    )
    if (
        environment is None
        or environment.deleted
        or str(environment.organization_id) != str(organization_id)
    ):
        return False, None, False

    workspace = environment.workspace
    if workspace is not None:
        if (
            workspace.deleted
            or not workspace.is_active
            or workspace.organization_id != environment.organization_id
        ):
            return False, None, False
        if requested_workspace_id is not None:
            if str(workspace.id) != str(requested_workspace_id):
                return False, None, False
        if not user.can_access_workspace(workspace):
            return False, None, False
        return True, str(workspace.id), False

    default_workspace = (
        Workspace.no_workspace_objects.filter(
            organization_id=environment.organization_id,
            is_default=True,
            is_active=True,
            deleted=False,
        )
        .select_related("organization")
        .first()
    )
    if default_workspace is not None:
        if requested_workspace_id is not None:
            if str(default_workspace.id) != str(requested_workspace_id):
                return False, None, False
        if not user.can_access_workspace(default_workspace):
            return False, None, False
        return True, str(default_workspace.id), False

    if requested_workspace_id is not None:
        return False, None, False
    if user.has_global_workspace_access(environment.organization):
        return True, None, True
    return False, None, False
