import asyncio
import json
import time
from typing import Any
from urllib.parse import parse_qs

import redis.asyncio as aioredis
import structlog
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.conf import settings

from sockets.member_sockets import MemberSocketMixin
from sockets.membership import (
    TOKEN_REVOKED_CLOSE_CODE,
    MembershipSocketGuard,
    user_socket_group,
)
from sockets.no_workspace import mark_socket, refuse_marked_socket
from sockets.org_scope import (
    environment_updates_group,
    epoch_updates_environment_group,
    epoch_updates_group,
    refuse_org_2fa_socket,
    resolve_socket_organization,
)
from sockets.saml_guard import SamlSocketGuard
from sockets.workspace_access import (
    NOT_FOUND,
    WorkspaceAccessGate,
    environment_workspace_access,
    has_global_workspace_access,
    run_test_workspace_access,
)
from tfc.middleware.jwt_auth import AUTH_PROTOCOL

logger = structlog.get_logger(__name__)

SCOPED_GROUP_MODES = frozenset({"epochs", "environments"})


class SimulationUpdateConsumer(MemberSocketMixin, AsyncJsonWebsocketConsumer):
    """
    WebSocket consumer for simulation grid, Epoch, and Environment status updates.

    - Legacy simulation mode: ``?test_id=<uuid>`` subscribes to the org-scoped
      Redis pub/sub channel for a simulation run.
    - Scoped group mode: ``?scope=epochs|environments[&workspace_id=<uuid>][&fix_run_id=<uuid>]``
      joins shared Django Channels groups (no per-socket Redis TCP connection):
      ``epoch_updates_{org_id}`` for Epoch events and workspace/org-scoped
      ``env_updates_{org_id}[_{workspace_id}]`` groups for Environment status updates.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._subscriber_task = None
        self._redis = None
        self._pubsub = None
        self.test_id: str | None = None
        self.scope_mode: str | None = None
        self.workspace_id: str | None = None
        self.workspace_is_default: bool = False
        self.environment_id: str | None = None
        self.fix_run_id: str | None = None
        self.user = None
        self.organization_id: str | None = None
        self.user_group_name: str | None = None
        self.epoch_group_name: str | None = None
        self.environment_group_names: list[str] = []
        self._rejected = False
        self._guard = SamlSocketGuard(self)
        self._membership = MembershipSocketGuard(self)

    def _accepted_subprotocol(self) -> str | None:
        protocols = self.scope.get("subprotocols") or ()
        return AUTH_PROTOCOL if AUTH_PROTOCOL in protocols else None

    async def _reject(self, code: int) -> None:
        """Accept solely to deliver ``code`` to the browser without joining groups."""
        self._rejected = True
        await self.accept(subprotocol=self._accepted_subprotocol())
        await self.close(code=code)

    async def connect(self):
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            await self.close(code=4001)
            return
        if not await self._guard.ensure_live(inbound=True):
            return
        self.user = user

        # Verify user has an organization (prevents cross-org data leaks)
        resolved_at = time.monotonic()
        org_id = await self._get_organization_id()
        if org_id is None:
            await self._reject(4002)
            return
        if await refuse_marked_socket(self):
            return
        self.organization_id = str(org_id)
        if await refuse_org_2fa_socket(self, self.organization_id):
            return

        # Parse query string using parse_qs for proper URL-decoding
        params = parse_qs(self.scope.get("query_string", b"").decode())
        self.test_id = params.get("test_id", [None])[0]
        self.scope_mode = params.get("scope", [None])[0]
        workspace_values = params.get("workspace_id")
        if workspace_values and len(workspace_values) > 1:
            await self._reject(4403)
            return
        self.workspace_id = workspace_values[0] if workspace_values else None
        environment_values = params.get("environment_id")
        if environment_values and len(environment_values) > 1:
            await self._reject(4403)
            return
        self.environment_id = (
            environment_values[0] or None if environment_values else None
        )
        self.fix_run_id = params.get("fix_run_id", [None])[0] or None

        if not self.test_id and self.scope_mode not in SCOPED_GROUP_MODES:
            await self._reject(4003)
            return

        if self.workspace_id:
            access = await WorkspaceAccessGate(
                user=user,
                workspace_id=self.workspace_id,
                auth_scope=self.scope.get("auth_scope"),
            ).resolve(require_write=False)
            if not access.ok:
                await self._reject(4404 if access.reason == NOT_FOUND else 4403)
                return
            if str(access.org_id) != str(self.organization_id):
                await self._reject(4403)
                return
            self.workspace_is_default = bool(
                getattr(access.workspace, "is_default", False)
            )
            self._membership.set_workspace(self.workspace_id)
        elif self.scope_mode in SCOPED_GROUP_MODES and not (
            self.scope_mode == "epochs" and self.environment_id
        ):
            # An environment-scoped Epoch socket is authorized below instead.
            if not await self._has_global_workspace_access():
                await self._reject(4403)
                return
            self._membership.set_global_workspace_access(True)

        if self.scope_mode == "epochs" and self.environment_id:
            env_access = await self._authorize_environment_subscription()
            allowed, bound_workspace_id, require_global_access = env_access
            if not allowed:
                await self._reject(4403)
                return
            if bound_workspace_id is not None:
                self._membership.set_workspace(bound_workspace_id)
            elif require_global_access:
                self._membership.set_global_workspace_access(True)

        if self.test_id:
            test_access = await self._authorize_test_subscription()
            allowed, bound_workspace_id, require_global_access = test_access
            if not allowed:
                await self._reject(4403)
                return
            if bound_workspace_id is not None:
                self._membership.set_workspace(bound_workspace_id)
            elif require_global_access:
                self._membership.set_global_workspace_access(True)

        # The per-user group lets membership changes close this socket.
        self.user_group_name = user_socket_group(user.id)
        await self.channel_layer.group_add(self.user_group_name, self.channel_name)
        if self.scope_mode == "epochs":
            if self.environment_id:
                self.epoch_group_name = epoch_updates_environment_group(
                    self.organization_id, self.environment_id
                )
            else:
                self.epoch_group_name = epoch_updates_group(self.organization_id)
            await self.channel_layer.group_add(self.epoch_group_name, self.channel_name)
        if (
            self.scope_mode in SCOPED_GROUP_MODES
            and not self.fix_run_id
            and not self.environment_id
        ):
            if self.workspace_id:
                env_groups = [
                    environment_updates_group(self.organization_id, self.workspace_id)
                ]
                if self.workspace_is_default:
                    env_groups.append(environment_updates_group(self.organization_id))
            else:
                env_groups = [environment_updates_group(self.organization_id)]
            self.environment_group_names = env_groups
            for group_name in self.environment_group_names:
                await self.channel_layer.group_add(group_name, self.channel_name)
        await self.join_member_group(self.organization_id)
        self._membership.mark_validated(resolved_at)
        await self.accept(subprotocol=self._accepted_subprotocol())
        logger.info(
            "simulation_ws_connected",
            test_id=self.test_id,
            scope=self.scope_mode,
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
        )
        if self.test_id:
            self._subscriber_task = asyncio.create_task(self._subscribe_redis())

    async def _get_organization_id(self):
        user = self.scope.get("user")
        org_id = await resolve_socket_organization(self.scope, user)
        await mark_socket(self.scope, user, org_id)
        return org_id

    async def _has_global_workspace_access(self) -> bool:
        return bool(await has_global_workspace_access(self.user, self.organization_id))

    async def _authorize_environment_subscription(
        self,
    ) -> tuple[bool, str | None, bool]:
        check = database_sync_to_async(environment_workspace_access)
        allowed, bound_ws, require_global = await check(
            self.user,
            self.organization_id,
            self.environment_id,
            requested_workspace_id=self.workspace_id,
        )
        return (
            bool(allowed),
            str(bound_ws) if bound_ws is not None else None,
            bool(require_global),
        )

    async def _authorize_test_subscription(self) -> tuple[bool, str | None, bool]:
        check = database_sync_to_async(run_test_workspace_access)
        allowed, bound_ws, require_global = await check(
            self.user,
            self.organization_id,
            self.test_id,
            requested_workspace_id=self.workspace_id,
        )
        return (
            bool(allowed),
            str(bound_ws) if bound_ws is not None else None,
            bool(require_global),
        )

    async def membership_changed(self, event):
        """Revalidate now; one of this user's memberships has changed.

        The access token is rechecked for every notification, whichever
        organization it names: ending a membership in one organization retires
        the user's access tokens, which sockets bound to other organizations
        may hold.
        """

        revoked_token_ids = event.get("revoked_token_ids")
        if revoked_token_ids is not None:
            token_id = self.scope.get("auth_token_id")
            if token_id is not None and str(token_id) in revoked_token_ids:
                self._guard.closed = True
                await self.close(code=TOKEN_REVOKED_CLOSE_CODE)
                await self._stop_subscriber()
            return

        organization_id = event.get("organization_id")
        self._guard.expire()
        # Membership first for this socket's organization: a removal that
        # retired the user's tokens still closes as a membership change.
        if organization_id in (None, self.organization_id):
            if not await self._membership.ensure_member(force=True):
                if self._membership.closed:
                    await self._stop_subscriber()
                return
        # The notification may also mean the sign-in ended (logout, password
        # reset, a removal from another organization, or a SAML IdP change).
        # A SAML check that cannot complete leaves the socket open but pending;
        # only a closed socket stops forwarding.
        if not await self._guard.ensure_token_live() and (
            self._guard.revoked or self._guard.closed
        ):
            await self._stop_subscriber()

    def _socket_closed(self) -> bool:
        return (
            self._rejected is True
            or getattr(self._guard, "revoked", False) is True
            or getattr(self._guard, "closed", False) is True
            or getattr(self._membership, "closed", False) is True
        )

    async def receive_json(self, content: Any, **kwargs: Any) -> None:
        """Answer keepalive pings without dropping idle long-lived Epoch sockets."""
        if self._socket_closed():
            return
        if isinstance(content, dict) and content.get("type") == "ping":
            if not await self._guard.ensure_live(inbound=True):
                return
            if not await self._membership.ensure_member():
                return
            await self.send_json({"type": "pong"})

    async def epoch_update(self, event: dict[str, Any]) -> None:
        """Forward committed Epoch state/stage updates after live SAML & membership checks."""
        await self._forward_epoch_event(event)

    async def epoch_queue_changed(self, event: dict[str, Any]) -> None:
        """Forward coalesced Epoch queue-rank shifts after live SAML & membership checks."""
        await self._forward_epoch_event(event)

    async def issue_epoch_update(self, event: dict[str, Any]) -> None:
        """Forward committed issue-to-Epoch updates after live SAML & membership checks."""
        await self._forward_epoch_event(event)

    async def environment_update(self, event: dict[str, Any]) -> None:
        """Forward committed Environment status updates after live SAML & membership checks."""
        await self._forward_environment_event(event)

    async def _forward_environment_event(self, event: dict[str, Any]) -> None:
        if self._socket_closed() or self.fix_run_id or self.environment_id:
            return
        if not await self._guard.ensure_live(inbound=False):
            return
        if not await self._membership.ensure_member():
            return
        payload = event["payload"]
        data = payload.get("data") or {}
        event_org = data.get("organization_id")
        if event_org and str(event_org) != self.organization_id:
            return
        if self.workspace_id:
            event_ws = data.get("workspace_id")
            if event_ws:
                if str(event_ws) != self.workspace_id:
                    return
            elif not self.workspace_is_default:
                return
        if self._socket_closed():
            return
        try:
            await self.send_json(payload)
        except Exception:
            logger.exception("Error forwarding Environment update to WebSocket")

    async def _forward_epoch_event(self, event: dict[str, Any]) -> None:
        if self._socket_closed():
            return
        if not await self._guard.ensure_live(inbound=False):
            return
        if not await self._membership.ensure_member():
            return
        payload = event["payload"]
        data = payload.get("data") or {}
        if self.workspace_id:
            event_ws = data.get("workspace_id")
            if not event_ws or str(event_ws) != self.workspace_id:
                return
        if self.environment_id:
            event_env = data.get("environment_id")
            if payload.get("type") == "epoch_queue_changed":
                if event_env and str(event_env) != self.environment_id:
                    return
            elif not event_env or str(event_env) != self.environment_id:
                return
        if self.fix_run_id:
            if payload.get("type") == "epoch_queue_changed":
                affected = data.get("affected_fix_run_ids") or []
                if self.fix_run_id not in affected:
                    return
            elif data.get("fix_run_id") != self.fix_run_id:
                return
        if self._socket_closed():
            return
        try:
            await self.send_json(payload)
        except Exception:
            logger.exception("Error forwarding Epoch update to WebSocket")

    async def disconnect(self, close_code):
        self._membership.stop()
        self._guard.stop()
        logger.info(
            "simulation_ws_disconnected",
            test_id=self.test_id,
            scope=self.scope_mode,
            close_code=close_code,
        )
        try:
            if self.channel_layer is not None:
                await self.leave_member_group()
                if self.user_group_name:
                    await self.channel_layer.group_discard(
                        self.user_group_name, self.channel_name
                    )
                if self.epoch_group_name:
                    await self.channel_layer.group_discard(
                        self.epoch_group_name, self.channel_name
                    )
                for group_name in self.environment_group_names:
                    await self.channel_layer.group_discard(
                        group_name, self.channel_name
                    )
        finally:
            await self._stop_subscriber()
            if self._pubsub:
                await self._pubsub.unsubscribe()
                await self._pubsub.close()
            if self._redis:
                await self._redis.close()

    async def _stop_subscriber(self):
        """Stop forwarding simulation updates to this socket."""

        task = self._subscriber_task
        if task is None:
            return
        self._subscriber_task = None
        if task is asyncio.current_task():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _subscribe_redis(self):
        channel = f"simulation_updates:{self.organization_id}:{self.test_id}"
        try:
            self._redis = aioredis.from_url(
                settings.REDIS_URL,
                socket_connect_timeout=5,
                socket_timeout=5,
                retry_on_timeout=True,
            )
            self._pubsub = self._redis.pubsub()
            await self._pubsub.subscribe(channel)
            logger.info("simulation_ws_subscribed", channel=channel)

            async for message in self._pubsub.listen():
                if message["type"] == "message":
                    if not await self._guard.ensure_live(inbound=False):
                        if self._guard.revoked or self._guard.closed:
                            return
                        # Deliver nothing until a credential check succeeds.
                        continue
                    if not await self._membership.ensure_member():
                        if self._membership.closed:
                            return
                        # Deliver nothing until a membership check succeeds.
                        continue
                    try:
                        data = json.loads(message["data"])
                        await self.send_json(data)
                    except Exception:
                        logger.exception("Error forwarding Redis message to WebSocket")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Redis subscription error", channel=channel)
            try:
                await self.send_json(
                    {"type": "error", "message": "Subscription failed"}
                )
                await self.close(code=4500)
            except Exception:
                pass
