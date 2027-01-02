import asyncio
import json
import time
from urllib.parse import parse_qs
from uuid import UUID

import structlog
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.db import DatabaseError

from sockets.exceptions import WebsocketSendAfterClose, live_update_send
from sockets.member_sockets import MemberSocketMixin
from sockets.membership import (
    TOKEN_REVOKED_CLOSE_CODE,
    MembershipSocketGuard,
    user_socket_group,
)
from sockets.no_workspace import mark_socket, refuse_marked_socket
from sockets.org_scope import (
    refuse_org_2fa_socket,
    resolve_socket_organization,
)
from sockets.saml_guard import SamlSocketGuard
from sockets.targets import relay_group
from sockets.template_scope import template_workspace_access
from sockets.workspace_access import (
    NOT_FOUND,
    WorkspaceAccessGate,
    user_can_access_workspace_scope,
)

logger = structlog.get_logger(__name__)

# Subscription frames that arrive while a credential or membership check is
# pending are kept, in order, and answered once a check succeeds. They are
# coalesced to what can still change the socket's one subscription (see
# DataConsumer._keep_subscription_frame), and at most this many are kept.
SUBSCRIPTION_FRAME_TYPES = frozenset({"subscribe", "unsubscribe"})
MAX_PENDING_SUBSCRIPTION_FRAMES = 16


class DataConsumer(MemberSocketMixin, AsyncJsonWebsocketConsumer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_subscription = None
        # A vanished template must not become an organization-scoped UUID.
        self._known_templates: set[UUID] = set()
        self.user = None
        self.organization_id = None
        self.workspace_id: str | None = None
        self.user_group_name = None
        self.room_group_name = None
        self._guard = SamlSocketGuard(self)
        self._membership = MembershipSocketGuard(self)
        self._pending_subscription_frames: list[dict] = []
        # Unsubscribe frames left unanswered because the queue was full.
        self._unanswered_subscription_frames = 0
        # Kept frames are answered from receive(), send_data() and the SAML
        # window check; one at a time, so they are answered in order.
        self._answer_lock = asyncio.Lock()
        # Recovery can change groups concurrently with normal channel events.
        self._subscription_lock = asyncio.Lock()
        # The kept frame being answered now; it is no longer in the queue.
        self._answering_frame: dict | None = None

    async def connect(self):
        self.user = self.scope["user"]

        if not await self._guard.ensure_live(inbound=True):
            return

        try:
            resolved_at = time.monotonic()
            # Get room group name asynchronously
            self.room_group_name = await self.get_room_group_name()

            if self.room_group_name is None:
                logger.warning(
                    "websocket_connect_failed",
                    reason="user_has_no_organization",
                    user_id=str(self.user.id) if self.user else None,
                )
                await self.close(code=4002)
                return
            if await refuse_org_2fa_socket(self, self.organization_id):
                self.room_group_name = None
                return
            if await refuse_marked_socket(self):
                self.room_group_name = None
                return

            ws_valid, requested_workspace_id = self._requested_workspace_id()
            if not ws_valid:
                self.room_group_name = None
                self._membership.closed = True
                await self.accept()
                await self.close(code=4403)
                return
            if requested_workspace_id is not None:
                access = await WorkspaceAccessGate(
                    user=self.user,
                    workspace_id=requested_workspace_id,
                    auth_scope=self.scope.get("auth_scope"),
                ).resolve(require_write=False)
                if not access.ok or str(access.org_id) != str(self.organization_id):
                    close_code = 4404 if access.reason == NOT_FOUND else 4403
                    self.room_group_name = None
                    self._membership.closed = True
                    await self.accept()
                    await self.close(code=close_code)
                    return
                if access.workspace is not None:
                    self.workspace_id = str(access.workspace.id)
                    self._membership.set_workspace(self.workspace_id)

            # The per-user group lets membership changes close this socket.
            self.user_group_name = user_socket_group(self.user.id)
            await self.channel_layer.group_add(self.user_group_name, self.channel_name)
            await self.channel_layer.group_add(self.room_group_name, self.channel_name)
            await self.join_member_group(self.organization_id)
            self._membership.mark_validated(resolved_at)
            await self.accept()

        except Exception as e:
            logger.error(
                "websocket_connect_error",
                reason=str(e),
                error_type=type(e).__name__,
                user_id=str(self.user.id) if self.user else None,
            )
            await self.close(code=4000)

    async def receive(self, text_data=None, bytes_data=None):
        """Guard raw frames so subclasses cannot skip SAML or membership
        revalidation before answering a client request."""

        if not await self._may_answer():
            if not self._socket_closed():
                self._keep_subscription_frame(text_data)
            return
        await self._answer_pending_subscription_frames()
        if self._pending_subscription_frames:
            # A new check started while kept frames were answered; keep this
            # one behind them so frames are still answered in order.
            if not self._socket_closed():
                self._keep_subscription_frame(text_data)
            return
        await super().receive(text_data=text_data, bytes_data=bytes_data)

    async def _may_answer(self) -> bool:
        if self._membership.closed:
            return False
        if not await self._guard.ensure_live(inbound=True):
            return False
        return await self._membership.ensure_member()

    def _socket_closed(self) -> bool:
        return (
            getattr(self._guard, "revoked", False) is True
            or getattr(self._guard, "closed", False) is True
            or getattr(self._membership, "closed", False) is True
        )

    def _keep_subscription_frame(self, text_data) -> None:
        """Keep a subscription frame that arrived while a check was pending.

        Keep the latest subscribe, but do not assume it will succeed: an
        earlier unsubscribe may still need to leave the current group.
        Under pressure, drop unsubscribes for unrelated targets first.
        """

        if not text_data:
            return
        if type(self).receive_json is not DataConsumer.receive_json:
            # A subclass answers frames its own way; keep none for it.
            return
        try:
            content = json.loads(text_data)
        except ValueError:
            return
        if not isinstance(content, dict):
            return
        frame_type = content.get("type")
        if not (isinstance(frame_type, str) and frame_type in SUBSCRIPTION_FRAME_TYPES):
            return
        kept = self._pending_subscription_frames
        if frame_type == "subscribe" and content.get("uuid"):
            wanted = self._active_subscription_groups()
            kept[:] = [
                frame
                for frame in kept
                if frame.get("type") == "unsubscribe"
                and frame.get("uuid")
                and self._subscription_frame_key(frame)[1] in wanted
            ]
            self._unanswered_subscription_frames = 0
        else:
            # Spellings of one target (for example in another letter case)
            # name the same group, so they count as one target.
            key = self._subscription_frame_key(content)
            kept[:] = [
                frame for frame in kept if self._subscription_frame_key(frame) != key
            ]
        kept.append(content)
        while len(kept) > MAX_PENDING_SUBSCRIPTION_FRAMES:
            self._drop_kept_frame()

    def _subscription_frame_key(self, frame: dict) -> tuple:
        target = frame.get("uuid")
        return (frame.get("type"), self._uuid_group_name(target) if target else None)

    def _active_subscription_groups(self):
        wanted = {self.current_subscription}
        # Replay may be partway through joining a replacement.
        answering = self._answering_frame
        if answering and answering.get("type") == "subscribe" and answering.get("uuid"):
            wanted.add(self._uuid_group_name(answering["uuid"]))
        return wanted

    def _drop_kept_frame(self) -> None:
        """Drop one kept frame, preferring one whose answer changes nothing."""

        kept = self._pending_subscription_frames
        subscribe = next(
            (frame for frame in kept if frame.get("type") == "subscribe"), None
        )
        wanted = self._active_subscription_groups()
        if subscribe is not None and subscribe.get("uuid"):
            wanted.add(self._uuid_group_name(subscribe["uuid"]))
        unsubscribes = [
            index
            for index, frame in enumerate(kept)
            if frame.get("type") == "unsubscribe" and frame.get("uuid")
        ]
        unneeded = [
            index
            for index in unsubscribes
            if self._subscription_frame_key(kept[index])[1] not in wanted
        ]
        # Coalescing leaves at most one frame per target, so an unneeded
        # unsubscribe always exists once the bound is exceeded; the fallbacks
        # only keep the bound if that ever stops being true.
        candidates = (
            unneeded
            or unsubscribes
            or [index for index, frame in enumerate(kept) if frame is not subscribe]
        )
        del kept[candidates[0]]
        self._unanswered_subscription_frames += 1

    async def _answer_pending_subscription_frames(self) -> None:
        """Answer kept subscription frames; call only after a check succeeded."""

        async with self._answer_lock:
            checks = self._check_generations()
            while self._pending_subscription_frames:
                if self._answering_must_stop(checks):
                    # The rest stays kept until the new check succeeds.
                    return
                content = self._pending_subscription_frames.pop(0)
                self._answering_frame = content
                try:
                    await self.receive_json(content)
                finally:
                    self._answering_frame = None
            unanswered = self._unanswered_subscription_frames
            if unanswered and not self._answering_must_stop(checks):
                self._unanswered_subscription_frames = 0
                await self.send_json(
                    {
                        "type": "info",
                        "message": (
                            f"{unanswered} unsubscribe requests for targets this "
                            "socket was not subscribed to were not answered"
                        ),
                    }
                )

    async def _on_saml_check_recovered(self) -> None:
        """The SAML window check succeeded with no frame to carry the replay:
        answer the kept subscription frames now, so a stream sent to a target
        subscribed while pending is delivered."""

        if self._socket_closed() or not self._pending_subscription_frames:
            return
        if not await self._membership.ensure_member():
            return
        await self._answer_pending_subscription_frames()

    def _check_generations(self) -> tuple[int, int]:
        return (self._guard.generation, self._membership.generation)

    def _answering_must_stop(self, checks: tuple[int, int]) -> bool:
        """Whether kept frames may no longer be answered: the socket closed,
        or a check started after answering began and has not succeeded."""

        return (
            self._socket_closed()
            or self._guard.pending
            or self._membership.revalidation_pending
            or self._check_generations() != checks
        )

    async def receive_json(self, content):
        """
        Handle subscription/unsubscription requests and other messages
        """
        try:
            message_type = content.get("type")

            if message_type == "subscribe":
                await self.handle_subscribe(content)
            elif message_type == "unsubscribe":
                await self.handle_unsubscribe(content)
            else:
                await self.handle_message(content)

        except Exception as e:
            logger.exception(
                f"websocket: Error handling message from user {self.user.id}: {str(e)}"
            )

            await self.send_json({"type": "error", "message": str(e)})

    async def _deny_subscription(
        self, template_id, *, version, reason="workspace_access_denied", reopen=None
    ) -> bool:
        """Revoke only the subscription checked by this authorization lookup."""
        async with self._subscription_lock:
            if self._socket_closed() or self._membership.check_version != version:
                return False
            group = self.current_subscription
            self.current_subscription = None
            self._membership.set_template(None)
            cleared_version = self._membership.check_version
            if group is not None:
                await self._leave_group(group)
            if self._socket_closed():
                return False
            denial = {
                "type": "subscription_denied",
                "uuid": str(template_id),
                "reason": reason,
                "message": "Subscription unavailable",
            }
            if reopen is not None:
                denial["reopen"] = reopen
            await self.send_json(denial)
            return (
                not self._socket_closed()
                and self._membership.check_version == cleared_version
            )

    async def handle_subscribe(self, content):
        async with self._subscription_lock:
            await self._subscribe(content)

    async def _subscribe(self, content):
        if self.user is None:
            await self.close(code=4001)
            return
        uuid = content.get("uuid")
        if not uuid:
            logger.error(
                f"websocket: User {self.user.id} attempted to subscribe without providing UUID"
            )

            await self.send_json(
                {"type": "error", "message": "UUID is required for subscription"}
            )
            return

        # Job and legacy string targets are not template IDs. Bare UUIDs
        # may identify a template; authorize before changing group membership.
        try:
            template_id = UUID(str(uuid))
        except ValueError:
            template_id = None
        if template_id is not None:
            try:
                access = await template_workspace_access(
                    self.user.id, self.organization_id, template_id
                )
            except DatabaseError as exc:
                logger.warning(
                    "socket_template_check_failed", error_type=type(exc).__name__
                )
                await self.send_json(
                    {"type": "error", "message": "Subscription unavailable"}
                )
                return
            if access is not None:
                self._known_templates.add(template_id)
            if template_id in self._known_templates and access is not True:
                await self.send_json(
                    {"type": "error", "message": "Subscription unavailable"}
                )
                return
            if access is None:
                # An unknown bare UUID is not a target this caller may join;
                # refuse it before any group change so the current stream stays.
                await self.send_json(
                    {
                        "type": "subscription_denied",
                        "uuid": str(template_id),
                        "reason": "unknown_target",
                        "message": "Subscription unavailable",
                    }
                )
                return

        previous = self.current_subscription
        channel_name = self._uuid_group_name(uuid)

        # Kept frames may be answered outside the consumer's own message
        # handling (the SAML window check), so the socket may have
        # disconnected meanwhile; it must not join a group after that.
        if self._socket_closed():
            return
        try:
            await self.channel_layer.group_add(channel_name, self.channel_name)
            if self._socket_closed():
                return
            if previous and previous != channel_name:
                await self.channel_layer.group_discard(previous, self.channel_name)
                if self._socket_closed():
                    return
            self.current_subscription = channel_name
            self._membership.set_template(template_id)
        finally:
            # Even a failed add may have installed the new membership.
            if self._socket_closed() or self.current_subscription != channel_name:
                await self._leave_group(channel_name)

        await self.send_json(
            {
                "type": "subscription_confirmed",
                "uuid": uuid,
                "current_subscription": self.current_subscription,
            }
        )

    async def handle_unsubscribe(self, content):
        async with self._subscription_lock:
            await self._unsubscribe(content)

    async def _unsubscribe(self, content):
        uuid = content.get("uuid")
        if not uuid:
            logger.error(
                f"websocket: User {self.user.id} attempted to unsubscribe without providing UUID"
            )

            await self.send_json(
                {"type": "error", "message": "UUID is required for unsubscription"}
            )
            return

        channel_name = self._uuid_group_name(uuid)
        if channel_name == self.current_subscription:
            await self.channel_layer.group_discard(channel_name, self.channel_name)
            self.current_subscription = None
            self._membership.set_template(None)

            await self.send_json(
                {
                    "type": "unsubscription_confirmed",
                    "uuid": uuid,
                    "current_subscription": None,
                }
            )

        else:
            await self.send_json(
                {"type": "info", "message": f"Not subscribed to {uuid}"}
            )

    async def handle_message(self, content):
        # Clients only keep the connection alive; stream frames come from the
        # server-side relay, never from other clients.
        if content.get("type") == "ping":
            await self.send_json({"type": "pong"})
            return
        await self.send_json({"type": "error", "message": "Unsupported message type."})

    async def disconnect(self, close_code):
        self._membership.stop()
        self._guard.stop()
        await self.leave_member_group()
        if self.user_group_name:
            await self.channel_layer.group_discard(
                self.user_group_name, self.channel_name
            )

        # Cleanup base group
        if getattr(self, "room_group_name", None):
            await self.channel_layer.group_discard(
                self.room_group_name, self.channel_name
            )

        # Cleanup current subscription
        if self.current_subscription:
            await self.channel_layer.group_discard(
                self.current_subscription, self.channel_name
            )

    async def _leave_group(self, group_name: str) -> None:
        """Leave a group joined while the socket was disconnecting."""

        try:
            await self.channel_layer.group_discard(group_name, self.channel_name)
        except Exception:
            logger.exception("websocket_group_discard_failed")

    async def send_data(self, event):
        """
        Send data to the WebSocket, checking if we're subscribed to the channel
        """
        if self._socket_closed():
            return
        data = event.get("data", {})

        if not await self._guard.ensure_live(inbound=False):
            return
        if self._pending_subscription_frames:
            # A kept subscription may be for this frame's target.
            if not await self._membership.ensure_member():
                return
            await self._answer_pending_subscription_frames()
        if not await self._membership.ensure_member():
            return
        # Group membership can change while an event sits in the queue.
        # Only the publisher's resolved destination has routing significance.
        target = event.get("target")
        if not isinstance(target, dict) or not isinstance(target.get("id"), str):
            return
        if target.get("kind") == "organization":
            if target["id"] != self.organization_id:
                return
        elif target.get("kind") == "subscription":
            if self._uuid_group_name(target["id"]) != self.current_subscription:
                return
        else:
            return
        if "workspace_id" in target:
            if not await self._can_receive_workspace_event(target["workspace_id"]):
                return
        if self._socket_closed():
            return
        token = live_update_send.set(True)
        try:
            await self.send_json(data)
        except WebsocketSendAfterClose:
            logger.warning("websocket_send_after_close")
        except Exception:  # noqa: BLE001 - keep send failures local to this event
            logger.exception("websocket_send_failed")
        finally:
            live_update_send.reset(token)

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
            return

        organization_id = event.get("organization_id")
        this_organization = organization_id in (None, self.organization_id)
        # A SAML socket must not reuse its cached credential check either.
        self._guard.expire()
        # Membership first for this socket's organization: a removal that
        # retired the user's tokens still closes as a membership change.
        if this_organization and not await self._membership.ensure_member(force=True):
            return
        # The notification may also mean the sign-in ended (logout, password
        # reset, a removal from another organization, or a SAML IdP change).
        if not await self._guard.ensure_token_live():
            return
        if not this_organization:
            return
        if self._pending_subscription_frames and await self._guard.ensure_live(
            inbound=False
        ):
            # Answering kept frames stops when a check starts; this one
            # succeeded, so answer the rest now rather than at the next frame.
            await self._answer_pending_subscription_frames()

    def _requested_workspace_id(self) -> tuple[bool, str | None]:
        raw_query = self.scope.get("query_string", b"")
        if not raw_query:
            return True, None
        try:
            values = parse_qs(raw_query.decode(), keep_blank_values=True).get(
                "workspace_id"
            )
        except UnicodeError:
            return False, None
        if values is None:
            return True, None
        if len(values) != 1:
            return False, None
        return True, values[0] or None

    async def _can_receive_workspace_event(self, event_workspace_id) -> bool:
        user = self.user
        if user is None or self.organization_id is None:
            return False
        try:
            check = database_sync_to_async(user_can_access_workspace_scope)
            allowed = await check(
                user.id,
                self.organization_id,
                event_workspace_id,
                socket_workspace_id=self.workspace_id,
            )
            return bool(allowed)
        except Exception as exc:  # noqa: BLE001 - fail closed on workspace checks
            logger.warning(
                "websocket_workspace_event_check_failed",
                error_type=type(exc).__name__,
            )
            return False

    def _uuid_group_name(self, uuid):
        return relay_group(self.organization_id, uuid)

    async def get_room_group_name(self):
        org_id = await resolve_socket_organization(self.scope, self.user)
        if org_id is None:
            return None
        self.organization_id = str(org_id)
        await mark_socket(self.scope, self.user, org_id)
        return relay_group(org_id)
