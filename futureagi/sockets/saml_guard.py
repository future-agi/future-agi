"""Database-authoritative liveness checks for WebSocket sign-ins."""

from __future__ import annotations

import asyncio
import time

import structlog
from channels.db import database_sync_to_async
from django.conf import settings
from django.utils import timezone

from accounts.models.auth_token import AuthToken
from accounts.saml_credential import SamlCredentialInvalid, validate_saml_credential
from accounts.services.credential_generation import (
    CREDENTIAL_GENERATION_SCOPE_KEY,
    generation_is_current,
    ordinary_sign_in_is_current,
)

security_logger = structlog.get_logger("saml2_auth.security")


# An unavailable first check closes immediately with 1011; after a prior success,
# the same code is sent when the unavailable window expires. The credential was
# not refused: retry is possible, according to the client's policy.
UNAVAILABLE_CLOSE_CODE = 1011
DEFAULT_UNAVAILABLE_CLOSE_SECONDS = 60


class SamlSocketGuard:
    """Revalidate sign-ins before inbound frames and pushes.

    A socket opened through ``JWTAuthMiddleware`` carries the sign-in row it
    was opened with and the user's credential generation. Every inbound frame
    and every push reads them again, for SAML and ordinary sign-ins alike,
    with no reuse of an earlier answer. Once an event that ends all of the
    user's sessions has advanced the generation, or an ordinary sign-in's row
    has been retired or its account turned off, the socket closes with 4001
    and the consumer ends its work for that sign-in. A SAML row is checked by
    the SAML credential check below.

    SAML credentials are revalidated before inbound frames and periodic
    pushes. A refused credential closes the socket with 4001. A check that cannot
    complete (for example a database error) refuses nothing. Before the first
    successful check, the transport is accepted and immediately closed with
    1011; no group is joined and no application frame is sent. After a prior
    success, the socket stays open but pending, so no frame is delivered or
    answered until a check succeeds. If that outage lasts longer than
    ``SAML_SOCKET_UNAVAILABLE_CLOSE_SECONDS``, the socket closes with 1011.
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

    async def ensure_live(self, *, inbound: bool, connecting: bool = False) -> bool:
        """Return whether the socket remains usable, closing ended sign-ins.

        ``connecting``: the socket is not accepted yet, so a check that cannot
        complete closes it with 1011 (see ``ensure_session``).
        """

        scope = self.consumer.scope
        auth_scope = scope.get("auth_scope")
        bound = CREDENTIAL_GENERATION_SCOPE_KEY in scope
        if auth_scope is None and not bound:
            return True
        if self._is_inactive():
            return False
        if bound and not await self._sign_in_is_current(connecting=connecting):
            return False
        if auth_scope is None:
            return True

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
            await self._check_unavailable(type(exc).__name__, connecting=connecting)
            return False

        if self._is_inactive():
            return False
        self._mark_checked()
        if generation == self._generation:
            self._last_validated_at = now_monotonic
        return True

    async def ensure_session(self, *, connecting: bool = False) -> bool:
        """Read the socket's sign-in again and close the socket if it ended.

        A consumer calls this after joining the user's group: a sign-in that
        ended before the join is seen here, and one that ends later sends its
        notice to the socket. An ordinary sign-in reads its row and credential
        generation, as every frame does. A SAML sign-in can end without a new
        generation (signing out, an IdP change or removal, the revoke
        command), and the notice for that reached no socket that had not
        joined yet, so its SAML credential is checked in full here; the check
        made before the join is not reused for later pushes. ``connecting``:
        the socket is not accepted yet, so a read that cannot complete closes
        it with 1011, as a first check does. A scope without a generation (a
        consumer built directly rather than through ``JWTAuthMiddleware``) has
        no sign-in to read.
        """

        if self._is_inactive():
            return False
        scope = self.consumer.scope
        if CREDENTIAL_GENERATION_SCOPE_KEY not in scope:
            return True
        if scope.get("auth_scope") is None:
            return await self._sign_in_is_current(connecting=connecting)
        self.expire()
        return await self.ensure_live(inbound=True, connecting=connecting)

    async def _sign_in_is_current(self, *, connecting: bool = False) -> bool:
        """One read-only query; close the socket if its sign-in has ended."""

        scope = self.consumer.scope
        ordinary = scope.get("auth_scope") is None
        user_id = scope["user"].pk
        generation = scope[CREDENTIAL_GENERATION_SCOPE_KEY]
        try:
            if ordinary:
                current = await database_sync_to_async(ordinary_sign_in_is_current)(
                    scope.get("auth_token_id"), user_id, generation
                )
            else:
                current = await database_sync_to_async(generation_is_current)(
                    user_id, generation
                )
        except Exception as exc:  # noqa: BLE001 - unchecked is not refused
            await self._check_unavailable(
                type(exc).__name__,
                connecting=connecting,
                event="socket_sign_in_check_unavailable",
            )
            return False
        if self._is_inactive():
            return False
        if not current:
            await self._revoke("sign_in_ended", event="socket_sign_in_ended")
            return False
        if ordinary:
            # The SAML check that follows records its own success.
            self._mark_checked()
        return True

    def _mark_checked(self) -> None:
        self._validated_once = True
        self._unavailable_since = None
        self._cancel_window_check()

    async def _check_unavailable(
        self,
        error_type: str,
        *,
        connecting: bool = False,
        event: str = "saml_socket_check_unavailable",
    ) -> None:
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
        # Before the first successful check, or while the consumer has not
        # accepted the socket yet, the handshake is still waiting, so there
        # is nothing to keep open.
        connecting = connecting or not self._validated_once
        security_logger.warning(
            event,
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

    async def _revoke(self, reason: str, *, event: str = "saml_socket_revoked") -> None:
        if self._is_inactive():
            return
        self.revoked = True
        self._cancel_window_check()
        security_logger.warning(
            event,
            reason=reason,
            transport="websocket",
        )
        await self.consumer.close(code=4001)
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
