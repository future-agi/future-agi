"""Keep open sockets in step with organization membership.

Each organization-bound socket (``DataConsumer``, ``SimulationUpdateConsumer``,
``FalconAIConsumer``) joins a per-user group when it connects. When one of the
user's memberships ends, ``close_sockets_for_membership`` asks those sockets to
revalidate; a socket that no longer belongs to its organization closes itself.
``MembershipSocketGuard`` also revalidates before delivery on a short interval,
which covers changes made without a notification (bulk updates, other
processes).

The same group carries sign-in notices (``recheck_sign_ins``): when one or all
of a user's sign-ins end, every socket of the user checks its own sign-in at
once, even with no traffic.
"""

from __future__ import annotations

import time
from functools import partial
from uuid import UUID

import structlog
from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from django.conf import settings
from django.db import transaction

from sockets.org_scope import organization_membership_is_active
from sockets.template_scope import template_workspace_access
from sockets.workspace_access import workspace_membership_is_active

logger = structlog.get_logger(__name__)

# Close code for a socket whose organization no longer authorizes the user.
# Shared with the connect refusal and the frontend's no-reconnect list.
MEMBERSHIP_CLOSE_CODE = 4002
WORKSPACE_ACCESS_CLOSE_CODE = 4403
MEMBERSHIP_CHANGED_EVENT = "membership.changed"
# Set on a membership notice that is about the user's sign-ins. Such a notice
# names no organization, so every socket of the user handles it; a consumer
# that predates this field rechecks its membership instead, which is harmless.
SIGN_IN_CHANGED_FIELD = "session_changed"
DEFAULT_REVALIDATE_SECONDS = 10
TEMPLATE_REVALIDATE_SECONDS = 1
TEMPLATE_REVALIDATE_FRAMES = 64


def user_socket_group(user_id) -> str:
    """Return the group every relay socket of this user joins."""

    return f"socket_user_{user_id}"


def close_sockets_for_membership(user_id, organization_id=None) -> None:
    """After commit, close the user's open sockets that lost their organization.

    ``organization_id`` limits the check to sockets bound to that organization;
    ``None`` asks every socket of the user to revalidate. Each socket re-reads
    the membership before closing, so a call for a membership that is still
    active changes nothing. Never raises into the caller.
    """

    organization_id = str(organization_id) if organization_id is not None else None
    _notify_after_commit(user_id, {"organization_id": organization_id})


def recheck_sign_ins(user_id) -> None:
    """After commit, ask every socket of the user to check its own sign-in.

    One or all of the user's sign-ins have ended. A socket whose sign-in still
    stands stays open; the others close with 4001. Never raises into the
    caller.
    """

    _notify_after_commit(
        user_id, {"organization_id": None, SIGN_IN_CHANGED_FIELD: True}
    )


def _notify_after_commit(user_id, fields: dict) -> None:
    if user_id is None:
        return
    event = {"type": MEMBERSHIP_CHANGED_EVENT, **fields}
    try:
        transaction.on_commit(
            partial(_notify_user_sockets, str(user_id), event), robust=True
        )
    except Exception as exc:  # noqa: BLE001 - membership changes must not fail on this
        logger.warning("socket_membership_notify_failed", error_type=type(exc).__name__)


def _notify_user_sockets(user_id: str, event: dict) -> None:
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(user_socket_group(user_id), event)
    except Exception as exc:  # noqa: BLE001 - delivery revalidation still applies
        logger.warning("socket_membership_notify_failed", error_type=type(exc).__name__)


class MembershipSocketGuard:
    """Revalidate a relay socket's organization membership before delivery.

    Mirrors ``SamlSocketGuard.ensure_live``: deliveries reuse a recent result
    for a short interval, and a notification forces a fresh check. SAML
    sockets are revalidated by their own guard, which already requires an
    active membership, so deliveries on them reuse the last result here;
    forced checks and fresh run-boundary checks read the membership for
    them too.

    A forced check that does not complete (for example a database error)
    leaves the socket pending: every delivery, SAML or not, then checks again
    and nothing is delivered until a check succeeds.
    """

    def __init__(self, consumer):
        self.consumer = consumer
        self.closed = False
        self.template_id: UUID | None = None
        self.workspace_id: str | None = None
        self._subscription_revision = 0
        self._cached_template_frames = 0
        self._last_validated_at: float | None = None
        self._revalidation_pending = False
        # Advanced by every forced check. Only a check that started at the
        # current generation may clear a pending revalidation, so a check that
        # was already running when the membership changed cannot.
        self._generation = 0

    @property
    def revalidation_pending(self) -> bool:
        return self._revalidation_pending

    @property
    def generation(self) -> int:
        """Advanced by every forced check."""

        return self._generation

    def set_template(self, template_id: UUID | None) -> None:
        self.template_id = template_id
        self._cached_template_frames = 0
        # Even resubscribing to the same UUID invalidates an in-flight lookup.
        self._subscription_revision += 1

    def set_workspace(self, workspace_id: str | None) -> None:
        self.workspace_id = str(workspace_id) if workspace_id else None
        self._subscription_revision += 1

    def _resolved_workspace_id(self) -> str | None:
        if self.workspace_id is not None:
            return self.workspace_id
        if getattr(self.consumer, "scope_mode", None) == "epochs":
            ws_id = getattr(self.consumer, "workspace_id", None)
            return str(ws_id) if ws_id else None
        return None

    @property
    def check_version(self) -> tuple[int, int]:
        return self._generation, self._subscription_revision

    def mark_validated(self, at: float | None = None) -> None:
        self._last_validated_at = time.monotonic() if at is None else at

    async def ensure_member(self, *, force: bool = False, fresh: bool = False) -> bool:
        """Check access. A fresh read skips the cache; a change notification
        (force) also invalidates checks that were already running.
        """

        if self.closed:
            return False
        organization_id = getattr(self.consumer, "organization_id", None)
        user = getattr(self.consumer, "user", None)
        if organization_id is None or user is None:
            return False

        now = time.monotonic()
        if force or fresh:
            # A fresh run boundary must read even while delivery may reuse a
            # positive. Concurrent boundaries do not invalidate one another.
            self._revalidation_pending = True
            if force:
                self._generation += 1
        elif not self._revalidation_pending and self._can_reuse_validation(now):
            return True

        version = self.check_version
        template_id = self.template_id
        workspace_id = self._resolved_workspace_id()
        try:
            # A positive template lookup includes organization membership. A
            # negative (including a vanished template) does not distinguish
            # losing a subscription from losing the entire organization.
            template_allowed = template_id is not None and (
                await template_workspace_access(user.id, organization_id, template_id)
                is True
            )
            member = template_allowed
            if not member:
                if self.closed or version != self.check_version:
                    return False
                member = await database_sync_to_async(
                    organization_membership_is_active
                )(user.id, organization_id)
            workspace_allowed = True
            if member and workspace_id is not None:
                if self.closed or version != self.check_version:
                    return False
                workspace_allowed = await database_sync_to_async(
                    workspace_membership_is_active
                )(user.id, organization_id, workspace_id)
        except Exception as exc:  # noqa: BLE001 - skip delivery until a check succeeds
            self._last_validated_at = None
            logger.warning(
                "socket_membership_check_failed", error_type=type(exc).__name__
            )
            return False

        if self.closed or version != self.check_version:
            # The socket closed or membership changed while this check ran.
            # A stale result must not deliver, close or clear revalidation.
            return False
        if not member:
            await self._close()
            return False
        if workspace_id is not None and not workspace_allowed:
            await self._close(code=WORKSPACE_ACCESS_CLOSE_CODE)
            return False
        if template_id is not None and not template_allowed:
            if not await self.consumer._deny_subscription(template_id, version=version):
                return False
        if template_allowed:
            self._cached_template_frames = TEMPLATE_REVALIDATE_FRAMES - 1
        self._last_validated_at = now
        self._revalidation_pending = False
        return True

    def _can_reuse_validation(self, now: float) -> bool:
        if self.template_id is not None:
            if (
                self._last_validated_at is None
                or now - self._last_validated_at >= TEMPLATE_REVALIDATE_SECONDS
                or not self._cached_template_frames
            ):
                return False
            self._cached_template_frames -= 1
            return True
        if (
            self._resolved_workspace_id() is None
            and self.consumer.scope.get("auth_scope") is not None
        ):
            return True
        interval = getattr(
            settings, "SOCKET_MEMBERSHIP_REVALIDATE_SECONDS", DEFAULT_REVALIDATE_SECONDS
        )
        return (
            self._last_validated_at is not None
            and now - self._last_validated_at < interval
        )

    def stop(self) -> None:
        self.closed = True

    async def _close(self, *, code: int = MEMBERSHIP_CLOSE_CODE) -> None:
        if self.closed:
            return
        self.closed = True
        logger.info(
            "socket_membership_closed",
            organization_id=str(self.consumer.organization_id),
            user_id=str(self.consumer.user.id),
            close_code=code,
        )
        await self.consumer.close(code=code)
