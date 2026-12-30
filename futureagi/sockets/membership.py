"""Keep open sockets in step with organization membership.

Each organization-bound socket (``DataConsumer``, ``SimulationUpdateConsumer``,
``FalconAIConsumer``) joins a per-user group when it connects. When one of the
user's memberships ends, ``close_sockets_for_membership`` asks those sockets to
revalidate; a socket that no longer belongs to its organization closes itself.
``MembershipSocketGuard`` also revalidates before delivery on a short interval,
which covers changes made without a notification (bulk updates, other
processes).

The same notification makes each socket recheck the access token it was opened
with (see ``SamlSocketGuard``), whichever organization it names, so
``revalidate_user_sockets`` closes the sockets of a session that ended, for
example at logout or a password reset, and a removal from one organization
closes the user's sockets in the others once their tokens are retired.
``PromptStreamConsumer`` joins the per-user group for that check only.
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

from sockets.org_scope import (
    ORG_2FA_CLOSE_CODE,
    ORG_2FA_CLOSE_REASON,
    check_socket_org_2fa,
    organization_membership_is_active,
)
from sockets.template_scope import template_workspace_access
from sockets.workspace_access import (
    has_global_workspace_access,
    workspace_membership_is_active,
)

logger = structlog.get_logger(__name__)

# Close code for a socket whose access token was retired; matches the
# token revalidation close code so clients handle retired tokens uniformly.
TOKEN_REVOKED_CLOSE_CODE = 4003
# Close code for a socket whose organization no longer authorizes the user.
# Shared with the connect refusal and the frontend's no-reconnect list.
MEMBERSHIP_CLOSE_CODE = 4002
WORKSPACE_ACCESS_CLOSE_CODE = 4403
MEMBERSHIP_CHANGED_EVENT = "membership.changed"
DEFAULT_REVALIDATE_SECONDS = 10
TEMPLATE_REVALIDATE_SECONDS = 1
TEMPLATE_REVALIDATE_FRAMES = 64


def user_socket_group(user_id) -> str:
    """Return the group every relay socket of this user joins."""

    return f"socket_user_{user_id}"


def close_sockets_for_membership(user_id, organization_id=None) -> None:
    """After commit, close the user's open sockets that lost their organization.

    ``organization_id`` limits the membership check to sockets bound to that
    organization; ``None`` asks every socket of the user to revalidate. Every
    socket of the user rechecks its access token either way: ending a
    membership also retires the user's access tokens, and sockets bound to
    other organizations may hold them. Each socket re-reads the membership and
    the token before closing, so a call for a membership that is still active
    changes nothing. Never raises into the caller.
    """

    if user_id is None:
        return
    organization_id = str(organization_id) if organization_id is not None else None
    try:
        transaction.on_commit(
            partial(_notify_user_sockets, str(user_id), organization_id), robust=True
        )
    except Exception as exc:  # noqa: BLE001 - membership changes must not fail on this
        logger.warning("socket_membership_notify_failed", error_type=type(exc).__name__)

    from accounts.key_cache import schedule_user_key_revocations

    schedule_user_key_revocations(user_id, organization_id=organization_id)


def close_sockets_for_tokens(user_id, token_ids) -> None:
    """After commit, close open sockets authenticated by any token in ``token_ids``."""

    if user_id is None or not token_ids:
        return
    revoked = sorted({str(tid) for tid in token_ids if tid is not None})
    if not revoked:
        return
    try:
        transaction.on_commit(
            partial(_notify_revoked_tokens, str(user_id), revoked), robust=True
        )
    except Exception as exc:  # noqa: BLE001 - logout must not fail on this
        logger.warning("socket_token_notify_failed", error_type=type(exc).__name__)


def _notify_revoked_tokens(user_id: str, revoked_token_ids: list[str]) -> None:
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(
            user_socket_group(user_id),
            {
                "type": MEMBERSHIP_CHANGED_EVENT,
                "organization_id": None,
                "revoked_token_ids": revoked_token_ids,
            },
        )
    except Exception as exc:  # noqa: BLE001 - delivery revalidation still applies
        logger.warning("socket_token_notify_failed", error_type=type(exc).__name__)


def revalidate_user_sockets(user_id) -> None:
    """After commit, ask every open socket of the user to recheck its sign-in.

    A socket whose access token is inactive closes; the others stay open.
    Logout, password reset, ``clear_user_redis_cache`` and the token
    management commands call this after the write that retires the tokens.
    Never raises into the caller.
    """

    close_sockets_for_membership(user_id)


def _notify_user_sockets(user_id: str, organization_id: str | None) -> None:
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(
            user_socket_group(user_id),
            {"type": MEMBERSHIP_CHANGED_EVENT, "organization_id": organization_id},
        )
    except Exception as exc:  # noqa: BLE001 - delivery revalidation still applies
        logger.warning("socket_membership_notify_failed", error_type=type(exc).__name__)


class MembershipSocketGuard:
    """Revalidate a relay socket's organization membership before delivery.

    Mirrors ``SamlSocketGuard.ensure_live``: deliveries reuse a recent result
    for a short interval, and a notification forces a fresh check. SAML
    sockets are revalidated by their own guard, and forced checks and fresh
    run-boundary checks read the membership here too.

    Any check that does not complete (for example a database error)
    leaves the socket pending: every delivery, SAML or not, then checks again
    and nothing is delivered until a check succeeds.
    """

    def __init__(
        self,
        consumer,
        *,
        close_code: int = MEMBERSHIP_CLOSE_CODE,
        org_2fa_close_code: int = ORG_2FA_CLOSE_CODE,
    ):
        self.consumer = consumer
        self._close_code = close_code
        self._org_2fa_close_code = org_2fa_close_code
        self.closed = False
        self.template_id: UUID | None = None
        self.workspace_id: str | None = None
        self.require_global_workspace_access = False
        self._subscription_revision = 0
        self._cached_template_frames = 0
        self._last_validated_at: float | None = None
        self._revalidation_pending = False
        # Advanced by every forced check. Only a check that started at the
        # current generation may clear a pending revalidation, so a check that
        # was already running when the membership changed cannot.
        self._generation = 0
        self._org_2fa_allowed: bool | None = None
        self._org_2fa_checked_at: float | None = None

    def cache_org_2fa(self, allowed: bool, at: float | None = None) -> None:
        self._org_2fa_allowed = bool(allowed)
        self._org_2fa_checked_at = time.monotonic() if at is None else at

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

    def set_global_workspace_access(self, required: bool) -> None:
        self.require_global_workspace_access = bool(required)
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

    async def _check_org_2fa(
        self, user, organization_id, now: float, *, force: bool = False
    ) -> tuple[bool, float]:
        interval = getattr(
            settings,
            "SOCKET_MEMBERSHIP_REVALIDATE_SECONDS",
            DEFAULT_REVALIDATE_SECONDS,
        )
        if (
            self._org_2fa_allowed is not None
            and self._org_2fa_checked_at is not None
            and now - self._org_2fa_checked_at < interval
            and not force
        ):
            return bool(self._org_2fa_allowed), self._org_2fa_checked_at
        allowed = bool(await check_socket_org_2fa(user, organization_id))
        return allowed, now

    async def ensure_member(self, *, force: bool = False, fresh: bool = False) -> bool:
        """Check access. A fresh read skips the cache; a change notification
        (force) also invalidates checks that were already running.
        """

        if self.closed:
            return False
        organization_id = getattr(self.consumer, "organization_id", None)
        user = getattr(self.consumer, "user", None)
        if organization_id is None or user is None:
            if organization_id is None and not getattr(
                self, "_warned_missing_org", False
            ):
                self._warned_missing_org = True
                logger.warning(
                    "socket_membership_missing_organization",
                    consumer=type(self.consumer).__name__,
                    has_user=user is not None,
                )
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
        org_2fa_allowed = True
        org_2fa_checked_at: float | None = None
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
            global_allowed = True
            if member and self.require_global_workspace_access:
                if self.closed or version != self.check_version:
                    return False
                global_allowed = bool(
                    await has_global_workspace_access(user, organization_id)
                )
            if member:
                if self.closed or version != self.check_version:
                    return False
                org_2fa_allowed, org_2fa_checked_at = await self._check_org_2fa(
                    user, organization_id, now, force=force or fresh
                )
        except Exception as exc:  # noqa: BLE001 - skip delivery until a check succeeds
            self._last_validated_at = None
            self._revalidation_pending = True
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
        if org_2fa_checked_at is not None:
            self.cache_org_2fa(org_2fa_allowed, org_2fa_checked_at)
        if not org_2fa_allowed:
            await self._close(
                code=self._org_2fa_close_code, reason=ORG_2FA_CLOSE_REASON
            )
            return False
        if (workspace_id is not None and not workspace_allowed) or (
            self.require_global_workspace_access and not global_allowed
        ):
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
        interval = getattr(
            settings,
            "SOCKET_MEMBERSHIP_REVALIDATE_SECONDS",
            DEFAULT_REVALIDATE_SECONDS,
        )
        return (
            self._last_validated_at is not None
            and now - self._last_validated_at < interval
        )

    def stop(self) -> None:
        self.closed = True

    async def _close(
        self, *, code: int | None = None, reason: str | None = None
    ) -> None:
        if self.closed:
            return
        self.closed = True
        close_code = self._close_code if code is None else code
        logger.info(
            "socket_membership_closed",
            organization_id=str(self.consumer.organization_id),
            user_id=str(self.consumer.user.id),
            close_code=close_code,
        )
        if reason:
            await self.consumer.close(code=close_code, reason=reason)
        else:
            await self.consumer.close(code=close_code)
