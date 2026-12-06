"""Database-authoritative liveness checks for WebSocket sign-ins."""

from __future__ import annotations

import asyncio
import time

import structlog
from channels.db import database_sync_to_async
from django.conf import settings
from django.utils import timezone

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.saml_credential import SamlCredentialInvalid, validate_saml_credential
from tfc.middleware.jwt_auth import INVALID_TOKEN_CLOSE_CODE

security_logger = structlog.get_logger("saml2_auth.security")


# An unavailable first check closes immediately with 1011; after a prior success,
# the same code is sent when the unavailable window expires. The credential was
# not refused: retry is possible, according to the client's policy.
UNAVAILABLE_CLOSE_CODE = 1011
DEFAULT_UNAVAILABLE_CLOSE_SECONDS = 60
# A refused SAML credential. Clients do not reconnect after it.
SAML_REVOKED_CLOSE_CODE = 4001
DEFAULT_TOKEN_REVALIDATE_SECONDS = 30


class SamlSocketGuard:
    """Revalidate the sign-in before inbound frames and periodic pushes.

    SAML sockets: a refused credential closes the socket with 4001. A check that
    cannot complete (for example a database error) refuses nothing. Before the
    first successful check, the transport is accepted and immediately closed
    with 1011; no group is joined and no application frame is sent. After a
    prior success, the socket stays open but pending, so no frame is delivered
    or answered until a check succeeds. If that outage lasts longer than
    ``SAML_SOCKET_UNAVAILABLE_CLOSE_SECONDS``, the socket closes with 1011.

    Other sockets opened with an access token: once that token's row is no
    longer active (logout, password reset, deactivation), the socket closes
    with 4003, the code clients answer by refreshing and reconnecting. Inbound
    frames always check; pushes reuse a check for
    ``SOCKET_TOKEN_REVALIDATE_SECONDS``. The check only reads the row, so an
    open socket never extends the session. A check that cannot complete keeps
    the socket open and records nothing. A scope without a token id is not
    checked.
    """

    def __init__(self, consumer):
        self.consumer = consumer
        self.revoked = False
        self.closed = False
        self._last_validated_at: float | None = None
        self._validated_once = False
        self._unavailable_since: float | None = None
        self._generation = 0
        # Checks again once the window ends, so a pending socket that
        # receives no traffic still closes.
        self._window_timer: asyncio.TimerHandle | None = None
        self._window_task: asyncio.Task | None = None
        # The window check that succeeded and is now letting the consumer
        # answer what it kept; a disconnect cancels it.
        self._recovery_task: asyncio.Task | None = None

    @property
    def pending(self) -> bool:
        """Whether the last check could not complete."""

        return self._unavailable_since is not None

    @property
    def generation(self) -> int:
        """Advanced by ``expire``; a check started before then is stale."""

        return self._generation

    def stop(self) -> None:
        """Cancel the scheduled window check and a running recovery; the
        socket has disconnected."""

        self.closed = True
        self._cancel_window_check()
        task = self._recovery_task
        self._recovery_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def expire(self) -> None:
        """Make the next push revalidate instead of reusing a recent result."""

        self._last_validated_at = None
        # A check already running started before this call; it must not
        # record its result as recent.
        self._generation += 1

    def _is_inactive(self) -> bool:
        return self.revoked or self.closed

    async def ensure_live(self, *, inbound: bool) -> bool:
        """Return whether the socket remains usable, closing revoked sessions."""

        auth_scope = self.consumer.scope.get("auth_scope")
        if auth_scope is None:
            return await self._ensure_token_active(inbound=inbound)
        if self._is_inactive():
            return False

        now_monotonic = time.monotonic()
        interval = getattr(settings, "SAML_SOCKET_REVALIDATE_SECONDS", 30)
        if (
            not inbound
            and self._last_validated_at is not None
            and now_monotonic - self._last_validated_at < interval
        ):
            return True

        generation = self._generation
        try:
            await self._validate()
        except SamlCredentialInvalid as exc:
            await self._revoke(exc.reason)
            return False
        except Exception as exc:  # noqa: BLE001 - unchecked is not refused
            await self._check_unavailable(type(exc).__name__)
            return False

        if self._is_inactive():
            return False
        self._validated_once = True
        self._unavailable_since = None
        self._cancel_window_check()
        if generation == self._generation:
            self._last_validated_at = now_monotonic
        return True

    async def ensure_token_live(self) -> bool:
        """Recheck a non-SAML socket's access token now, closing it if retired.

        Called when the user's sessions may have ended. SAML sockets keep their
        own checks, so this returns True for them.
        """

        if self.consumer.scope.get("auth_scope") is not None:
            return True
        return await self._ensure_token_active(inbound=True)

    async def _ensure_token_active(self, *, inbound: bool) -> bool:
        token_id = self.consumer.scope.get("auth_token_id")
        if token_id is None:
            return True
        if self._is_inactive() or self._closed_for_membership():
            return False

        now_monotonic = time.monotonic()
        interval = getattr(
            settings,
            "SOCKET_TOKEN_REVALIDATE_SECONDS",
            DEFAULT_TOKEN_REVALIDATE_SECONDS,
        )
        if (
            not inbound
            and self._last_validated_at is not None
            and now_monotonic - self._last_validated_at < interval
        ):
            return True

        generation = self._generation
        try:
            active = await self._token_is_active(token_id)
        except Exception as exc:  # noqa: BLE001 - an unchecked token is not refused
            security_logger.warning(
                "socket_token_check_unavailable",
                error_type=type(exc).__name__,
                transport="websocket",
            )
            return True

        # The socket may have closed while the row was read.
        if self._is_inactive() or self._closed_for_membership():
            return False
        if not active:
            await self._revoke(
                "token_inactive",
                code=INVALID_TOKEN_CLOSE_CODE,
                event="socket_token_revoked",
            )
            return False
        if generation == self._generation:
            self._last_validated_at = now_monotonic
        return True

    def _closed_for_membership(self) -> bool:
        """Whether the consumer's membership guard already closed the socket.

        Ending an organization membership also retires the user's tokens; a
        socket closed for membership must not be closed again here.
        """

        membership = getattr(self.consumer, "_membership", None)
        return getattr(membership, "closed", False) is True

    @database_sync_to_async
    def _token_is_active(self, token_id) -> bool:
        # Read only: an open socket must not extend the session's inactivity
        # window, so ``last_used_at`` is neither checked nor moved.
        return AuthToken.objects.filter(
            id=token_id,
            user_id=self.consumer.scope["user"].id,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            user__is_active=True,
        ).exists()

    async def _check_unavailable(self, error_type: str) -> None:
        """Close with 1011 at connect; allow a recovery window after admission."""

        # Nothing may reuse an earlier result while the credential is unchecked.
        self._last_validated_at = None
        now = time.monotonic()
        if self._unavailable_since is None:
            self._unavailable_since = now
        window = getattr(
            settings,
            "SAML_SOCKET_UNAVAILABLE_CLOSE_SECONDS",
            DEFAULT_UNAVAILABLE_CLOSE_SECONDS,
        )
        # Before the first successful check the handshake is still waiting,
        # so there is nothing to keep open.
        connecting = not self._validated_once
        security_logger.warning(
            "saml_socket_check_unavailable",
            error_type=error_type,
            transport="websocket",
        )
        elapsed = now - self._unavailable_since
        if not connecting and elapsed < window:
            self._schedule_window_check(window - elapsed)
            return
        if self._is_inactive():
            return
        self.closed = True
        self._cancel_window_check()
        if connecting:
            # Accept only to deliver 1011; this does not admit the socket.
            await self.consumer.accept()
        await self.consumer.close(code=UNAVAILABLE_CLOSE_CODE)

    @database_sync_to_async
    def _validate(self):
        token_id = self.consumer.scope.get("auth_token_id")
        token_row = (
            AuthToken.objects.filter(id=token_id)
            .values(
                "id",
                "user_id",
                "auth_type",
                "is_active",
                "last_used_at",
                "scoped_organization_id",
                "origin_idp_id",
                "origin_idp_generation",
            )
            .first()
        )
        now = timezone.now()
        validate_saml_credential(
            token_row,
            str(self.consumer.scope["user"].id),
            now=now,
            transport="websocket",
        )
        AuthToken.objects.filter(id=token_id, is_active=True).update(last_used_at=now)

    def _schedule_window_check(self, delay: float) -> None:
        if self._window_timer is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._window_timer = loop.call_later(max(delay, 0.05), self._start_window_check)

    def _start_window_check(self) -> None:
        self._window_timer = None
        if self.pending and not self._is_inactive():
            self._window_task = asyncio.ensure_future(self._window_check())

    async def _window_check(self) -> None:
        try:
            if await self.ensure_live(inbound=True):
                # No client frame or push may follow the recovery, so let the
                # consumer answer what it kept while the check was pending.
                # The success above already released this task as the window
                # check, so keep it where stop() can cancel it.
                self._recovery_task = asyncio.current_task()
                try:
                    await self._notify_consumer("_on_saml_check_recovered")
                finally:
                    if self._recovery_task is asyncio.current_task():
                        self._recovery_task = None
        except Exception as exc:  # noqa: BLE001 - the socket may be gone
            security_logger.warning(
                "saml_socket_window_check_failed",
                error_type=type(exc).__name__,
                transport="websocket",
            )

    def _cancel_window_check(self) -> None:
        if self._window_timer is not None:
            self._window_timer.cancel()
            self._window_timer = None
        task = self._window_task
        self._window_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _revoke(
        self,
        reason: str,
        *,
        code: int = SAML_REVOKED_CLOSE_CODE,
        event: str = "saml_socket_revoked",
    ) -> None:
        if self._is_inactive():
            return
        self.revoked = True
        self._cancel_window_check()
        security_logger.warning(event, reason=reason, transport="websocket")
        await self.consumer.close(code=code)
        # Whichever path found the refusal (a frame, a push or the window
        # timer), the consumer stops its work for this sign-in now.
        await self._notify_consumer("_on_saml_revoked")

    async def _notify_consumer(self, hook_name: str) -> None:
        """Await the consumer's optional hook; a failing hook is logged."""

        hook = getattr(self.consumer, hook_name, None)
        if hook is None:
            return
        try:
            await hook()
        except Exception as exc:  # noqa: BLE001 - the guard's state is already final
            security_logger.warning(
                "saml_socket_hook_failed",
                hook=hook_name,
                error_type=type(exc).__name__,
                transport="websocket",
            )
