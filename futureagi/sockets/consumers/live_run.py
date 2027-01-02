"""Django Channels WebSocket consumer for Simulation Live View push streams."""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from collections.abc import Mapping
from enum import IntEnum
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID

import structlog
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.conf import settings
from django.db import DatabaseError, models

from simulate.constants.live_view import LiveWsFrameType
from simulate.services.live_run_realtime import (
    build_live_run_event_frame,
    build_live_run_resync_frame,
    live_run_group_name,
)
from simulate.services.live_view_flag import live_view_enabled
from sockets.membership import (
    DEFAULT_REVALIDATE_SECONDS,
    MembershipSocketGuard,
    user_socket_group,
)
from sockets.no_workspace import mark_socket, refuse_marked_socket
from sockets.org_scope import (
    refuse_org_2fa_socket,
    resolve_socket_organization,
)
from sockets.saml_guard import SamlSocketGuard
from tfc.constants.levels import Level
from tfc.constants.roles import RolePermissions

logger = structlog.get_logger(__name__)

# Process-local cache so N subscribers on the same ASGI worker receiving the
# same channel-layer broadcast (including per-channel Redis msgpack copies)
# sanitize and JSON-encode once instead of repeating per subscriber.
_ENCODED_BROADCAST_CACHE_MAX = 64
_BroadcastCacheKey = (
    tuple[str, bool, int, int | None, int | None] | tuple[int, bool, int]
)
_encoded_broadcast_cache: OrderedDict[
    _BroadcastCacheKey, tuple[object | None, tuple[str, ...]]
] = OrderedDict()


class LiveRunCloseCode(IntEnum):
    UNAUTHORIZED = 4401
    FORBIDDEN = 4403
    POLICY_VIOLATION = 1008
    INTERNAL_ERROR = 1011


# Close codes that browsers must observe in onclose (no-retry auth/policy set);
# browsers only surface these after websocket.accept, whereas transient 1011
# stays unaccepted so clients fall back and retry.
_BROWSER_VISIBLE_CLOSE_CODES: frozenset[int] = frozenset(
    {
        4001,
        LiveRunCloseCode.UNAUTHORIZED,
        LiveRunCloseCode.FORBIDDEN,
        LiveRunCloseCode.POLICY_VIOLATION,
    }
)


class LiveRunClientFrameType(models.TextChoices):
    PING = "ping", "Ping"
    PONG = "pong", "Pong"


def _resolve_active_organization_access(
    user_id: Any, organization_id: str | UUID
) -> tuple[bool, bool]:
    """Return ``(is_member, has_global_workspace_access)`` from current DB rows."""
    if user_id is None or organization_id is None:
        return False, False

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User

    user_row = (
        User.objects.filter(pk=user_id, is_active=True)
        .values("organization_id", "organization_role")
        .first()
    )
    if user_row is None:
        return False, False

    memberships = OrganizationMembership._base_manager.filter(user_id=user_id)
    active_membership = (
        memberships.filter(
            organization_id=organization_id,
            is_active=True,
            deleted=False,
        )
        .values("level", "role")
        .first()
    )
    if active_membership is not None:
        level = active_membership["level"]
        role = active_membership["role"]
        if level is not None:
            return True, level >= Level.ADMIN
        return True, role in RolePermissions.GLOBAL_ACCESS_ROLES

    if (
        user_row["organization_id"] is not None
        and str(user_row["organization_id"]) == str(organization_id)
        and not memberships.exists()
    ):
        return (
            True,
            user_row["organization_role"] in RolePermissions.GLOBAL_ACCESS_ROLES,
        )

    return False, False


def _workspace_matches_request(
    workspace_id: UUID | None,
    workspace_is_default: bool,
    requested_workspace_id: UUID,
    requested_is_default: bool,
) -> bool:
    if requested_is_default:
        return (
            workspace_id is None
            or workspace_id == requested_workspace_id
            or workspace_is_default
        )
    return workspace_id == requested_workspace_id


def can_access_live_run(
    user_id: Any,
    organization_id: str | UUID,
    execution_id: UUID,
    requested_workspace_id: UUID | None = None,
) -> bool:
    """Verify active org membership, run ownership, and workspace access via no_workspace_objects."""
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from simulate.models import TestExecution

    is_member, has_global_workspace_access = _resolve_active_organization_access(
        user_id, organization_id
    )
    if not is_member:
        return False

    execution_row = (
        TestExecution.no_workspace_objects.filter(
            id=execution_id,
            run_test__deleted=False,
            run_test__organization_id=organization_id,
        )
        .values(
            "run_test__workspace_id",
            "run_test__workspace__is_active",
            "run_test__workspace__is_default",
            "run_test__workspace__organization_id",
            "hosted_harness_job__id",
            "hosted_harness_job__deleted",
            "hosted_harness_job__organization_id",
            "hosted_harness_job__workspace_id",
            "hosted_harness_job__workspace__is_active",
            "hosted_harness_job__workspace__is_default",
            "hosted_harness_job__workspace__organization_id",
        )
        .first()
    )
    if execution_row is None:
        return False

    has_harness_job = execution_row["hosted_harness_job__id"] is not None
    if has_harness_job and (
        execution_row["hosted_harness_job__deleted"]
        or str(execution_row["hosted_harness_job__organization_id"])
        != str(organization_id)
    ):
        return False

    run_workspace_id: UUID | None = execution_row["run_test__workspace_id"]
    if run_workspace_id is not None and (
        not execution_row["run_test__workspace__is_active"]
        or str(execution_row["run_test__workspace__organization_id"])
        != str(organization_id)
    ):
        return False

    job_workspace_id: UUID | None = (
        execution_row["hosted_harness_job__workspace_id"] if has_harness_job else None
    )
    if job_workspace_id is not None and (
        not execution_row["hosted_harness_job__workspace__is_active"]
        or str(execution_row["hosted_harness_job__workspace__organization_id"])
        != str(organization_id)
    ):
        return False

    attached_workspace_ids: set[UUID] = set()
    if run_workspace_id is not None:
        attached_workspace_ids.add(run_workspace_id)
    if job_workspace_id is not None:
        attached_workspace_ids.add(job_workspace_id)

    required_workspace_ids: set[UUID]
    if requested_workspace_id is not None:
        requested_workspace = (
            Workspace.no_workspace_objects.filter(
                id=requested_workspace_id,
                organization_id=organization_id,
                is_active=True,
            )
            .values("id", "is_default")
            .first()
        )
        if requested_workspace is None:
            return False
        requested_is_default = bool(requested_workspace["is_default"])
        if not _workspace_matches_request(
            run_workspace_id,
            bool(execution_row["run_test__workspace__is_default"]),
            requested_workspace_id,
            requested_is_default,
        ):
            return False
        if has_harness_job and not _workspace_matches_request(
            job_workspace_id,
            bool(execution_row["hosted_harness_job__workspace__is_default"]),
            requested_workspace_id,
            requested_is_default,
        ):
            return False
        required_workspace_ids = {requested_workspace_id} | attached_workspace_ids
    elif attached_workspace_ids:
        required_workspace_ids = attached_workspace_ids
    else:
        default_workspace_id = (
            Workspace.no_workspace_objects.filter(
                organization_id=organization_id,
                is_default=True,
                is_active=True,
            )
            .values_list("id", flat=True)
            .first()
        )
        required_workspace_ids = (
            {default_workspace_id} if default_workspace_id is not None else set()
        )

    if not required_workspace_ids or has_global_workspace_access:
        return True

    granted_count = (
        WorkspaceMembership.no_workspace_objects.filter(
            user_id=user_id,
            workspace_id__in=required_workspace_ids,
            is_active=True,
        )
        .values("workspace_id")
        .distinct()
        .count()
    )
    return granted_count == len(required_workspace_ids)


def _parse_optional_workspace_id(query_string: bytes) -> tuple[bool, UUID | None]:
    try:
        values = parse_qs(query_string.decode(), keep_blank_values=True).get(
            "workspace_id"
        )
    except UnicodeError:
        return False, None
    if values is None:
        return True, None
    if len(values) != 1 or not values[0]:
        return False, None
    try:
        return True, UUID(values[0])
    except ValueError:
        return False, None


class LiveRunConsumer(AsyncJsonWebsocketConsumer):
    """Server-to-client push WebSocket consumer for ``ws/simulate/runs/<test_execution_id>/``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.user: Any = None
        self.organization_id: str | None = None
        self.test_execution_id: str | None = None
        self.execution_uuid: UUID | None = None
        self.requested_workspace_id: UUID | None = None
        self.user_group_name: str | None = None
        self.run_group_name: str | None = None
        self._accepted = False
        self._closed = False
        self._last_access_validated_at: float | None = None
        self._access_generation = 0
        self._guard = SamlSocketGuard(self)
        self._membership = MembershipSocketGuard(
            self,
            close_code=LiveRunCloseCode.FORBIDDEN,
            org_2fa_close_code=LiveRunCloseCode.FORBIDDEN,
        )

    async def accept(self, subprotocol: str | None = None, headers: Any = None) -> None:
        self._accepted = True
        await super().accept(subprotocol=subprotocol, headers=headers)

    async def close(self, code: int | None = None, reason: str | None = None) -> None:
        if not self._accepted and code in _BROWSER_VISIBLE_CLOSE_CODES:
            await self.accept()
        await super().close(code=code, reason=reason)

    async def _refuse_connect(self, code: LiveRunCloseCode) -> None:
        """Close a rejected handshake without joining groups or sending data."""
        self._closed = True
        self._membership.stop()
        if not self._accepted and code in _BROWSER_VISIBLE_CLOSE_CODES:
            await self.accept()
        await self.close(code=code)

    async def connect(self) -> None:
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            await self._refuse_connect(LiveRunCloseCode.UNAUTHORIZED)
            return
        if not await self._guard.ensure_live(inbound=True):
            return
        self.user = user

        resolved_at = time.monotonic()
        organization_id = await self._get_organization_id()
        if organization_id is None:
            await self._refuse_connect(LiveRunCloseCode.FORBIDDEN)
            return
        if await refuse_marked_socket(self):
            self._closed = True
            self._membership.stop()
            return
        self.organization_id = str(organization_id)
        if await refuse_org_2fa_socket(
            self, self.organization_id, close_code=LiveRunCloseCode.FORBIDDEN
        ):
            self._closed = True
            self._membership.stop()
            return

        if not live_view_enabled(org=self.organization_id):
            await self._refuse_connect(LiveRunCloseCode.POLICY_VIOLATION)
            return

        raw_execution_id = (
            self.scope.get("url_route", {}).get("kwargs", {}).get("test_execution_id")
        )
        if not raw_execution_id:
            await self._refuse_connect(LiveRunCloseCode.POLICY_VIOLATION)
            return
        try:
            self.execution_uuid = UUID(str(raw_execution_id))
        except ValueError:
            await self._refuse_connect(LiveRunCloseCode.POLICY_VIOLATION)
            return
        self.test_execution_id = str(self.execution_uuid)

        workspace_valid, requested_workspace_id = _parse_optional_workspace_id(
            self.scope.get("query_string", b"")
        )
        if not workspace_valid:
            await self._refuse_connect(LiveRunCloseCode.POLICY_VIOLATION)
            return
        self.requested_workspace_id = requested_workspace_id

        try:
            allowed = await self._check_run_access()
        except DatabaseError as exc:
            logger.warning(
                "live_run_ws_connect_access_check_failed",
                test_execution_id=self.test_execution_id,
                error_type=type(exc).__name__,
            )
            await self._refuse_connect(LiveRunCloseCode.INTERNAL_ERROR)
            return
        if not allowed:
            await self._refuse_connect(LiveRunCloseCode.FORBIDDEN)
            return

        self._membership.mark_validated(resolved_at)
        self._last_access_validated_at = resolved_at

        user_group = user_socket_group(self.user.id)
        run_group = live_run_group_name(self.execution_uuid)
        if self.channel_layer is not None:
            try:
                await self.channel_layer.group_add(user_group, self.channel_name)
                self.user_group_name = user_group
                await self.channel_layer.group_add(run_group, self.channel_name)
                self.run_group_name = run_group
            except Exception as exc:  # noqa: BLE001 - fail closed with retryable 1011
                logger.warning(
                    "live_run_ws_group_join_failed",
                    test_execution_id=self.test_execution_id,
                    error_type=type(exc).__name__,
                )
                await self._leave_all_groups()
                await self._refuse_connect(LiveRunCloseCode.INTERNAL_ERROR)
                return

        await self.accept()
        logger.info(
            "live_run_ws_connected",
            test_execution_id=self.test_execution_id,
            organization_id=self.organization_id,
        )

    async def disconnect(self, close_code: int) -> None:
        self._closed = True
        self._guard.stop()
        self._membership.stop()
        logger.info(
            "live_run_ws_disconnected",
            test_execution_id=self.test_execution_id,
            close_code=close_code,
        )
        await self._leave_all_groups()

    async def receive(
        self, text_data: str | None = None, bytes_data: bytes | None = None
    ) -> None:
        # Server-to-client push only: ignore client data frames except explicit pings.
        if bytes_data is not None or not text_data:
            return
        if not self._is_ping_frame(text_data):
            return
        if not await self._ensure_authorized(inbound=True):
            return
        await self.send_json({"type": LiveRunClientFrameType.PONG.value})

    async def membership_changed(self, event: dict[str, Any]) -> None:
        """Revalidate immediately when one of this user's memberships changes."""
        if self._is_closed():
            return
        organization_id = event.get("organization_id")
        if organization_id is not None and str(organization_id) != self.organization_id:
            return
        self._guard.expire()
        self._last_access_validated_at = None
        self._access_generation += 1
        if not await self._ensure_authorized(
            inbound=False, force=True, check_saml=False
        ):
            if self._is_closed():
                await self._leave_run_group()

    @staticmethod
    def _sanitize_channel_event_frame(raw_frame: Any) -> dict[str, Any] | None:
        if not isinstance(raw_frame, Mapping):
            return None
        if raw_frame.get("type") != LiveWsFrameType.EVENT.value:
            return None
        raw_event = raw_frame.get("event")
        raw_seq = raw_frame.get("seq")
        if not isinstance(raw_event, Mapping) or not isinstance(raw_seq, int):
            return None
        return build_live_run_event_frame(raw_seq, raw_event)

    @staticmethod
    def _frame_seq_hint(raw_frame: Any) -> int | None:
        if isinstance(raw_frame, Mapping):
            raw_seq = raw_frame.get("seq")
            if isinstance(raw_seq, int) and not isinstance(raw_seq, bool):
                return raw_seq
        return None

    @classmethod
    def _encoded_frames_for_event(
        cls,
        event: dict[str, Any],
        *,
        is_batch: bool,
    ) -> tuple[str, ...]:
        raw_items: list[Any]
        if is_batch:
            raw_frames = event.get("frames")
            raw_items = raw_frames if isinstance(raw_frames, list) else []
        else:
            raw_items = [event.get("frame")]

        raw_broadcast_id = event.get("broadcast_id")
        use_broadcast_id = False
        cache_key: _BroadcastCacheKey
        if isinstance(raw_broadcast_id, str) and len(raw_broadcast_id) >= 16:
            use_broadcast_id = True
            first_seq = cls._frame_seq_hint(raw_items[0]) if raw_items else None
            last_seq = cls._frame_seq_hint(raw_items[-1]) if raw_items else None
            cache_key = (
                raw_broadcast_id,
                is_batch,
                len(raw_items),
                first_seq,
                last_seq,
            )
            cached = _encoded_broadcast_cache.get(cache_key)
            if cached is not None:
                _encoded_broadcast_cache.move_to_end(cache_key)
                return cached[1]
        else:
            cache_key = (id(event), is_batch, len(raw_items))
            cached = _encoded_broadcast_cache.get(cache_key)
            if cached is not None and cached[0] is event:
                _encoded_broadcast_cache.move_to_end(cache_key)
                return cached[1]

        encoded_frames: list[str] = []
        for raw_frame in raw_items:
            safe_frame = cls._sanitize_channel_event_frame(raw_frame)
            if safe_frame is not None:
                encoded_frames.append(json.dumps(safe_frame))
        result = tuple(encoded_frames)
        _encoded_broadcast_cache[cache_key] = (
            None if use_broadcast_id else event,
            result,
        )
        if len(_encoded_broadcast_cache) > _ENCODED_BROADCAST_CACHE_MAX:
            _encoded_broadcast_cache.popitem(last=False)
        return result

    async def live_run_event(self, event: dict[str, Any]) -> None:
        """Forward a sanitized live-view event frame to the subscriber."""
        if self._is_closed():
            return
        if not await self._ensure_authorized(inbound=False):
            return
        for encoded_frame in self._encoded_frames_for_event(event, is_batch=False):
            if self._is_closed():
                return
            await self.send(text_data=encoded_frame)

    async def live_run_event_batch(self, event: dict[str, Any]) -> None:
        """Forward a batched internal channel message as individual WS event frames."""
        if self._is_closed():
            return
        if not await self._ensure_authorized(inbound=False):
            return
        for encoded_frame in self._encoded_frames_for_event(event, is_batch=True):
            if self._is_closed():
                return
            await self.send(text_data=encoded_frame)

    async def live_run_resync(self, event: dict[str, Any]) -> None:
        """Forward a resync frame instructing the client to catch up via REST."""
        if self._is_closed():
            return
        if not await self._ensure_authorized(inbound=False):
            return
        await self.send_json(build_live_run_resync_frame())

    async def _on_saml_revoked(self) -> None:
        self._closed = True
        self._membership.stop()
        await self._leave_run_group()

    async def _get_organization_id(self) -> Any:
        user = self.scope.get("user")
        organization_id = await resolve_socket_organization(self.scope, user)
        await mark_socket(self.scope, user, organization_id)
        return organization_id

    async def _check_run_access(self) -> bool:
        if (
            self.user is None
            or self.organization_id is None
            or self.execution_uuid is None
        ):
            return False
        return bool(
            await database_sync_to_async(can_access_live_run)(
                self.user.id,
                self.organization_id,
                self.execution_uuid,
                self.requested_workspace_id,
            )
        )

    def _is_closed(self) -> bool:
        return (
            self._closed
            or self._guard.revoked
            or self._guard.closed
            or self._membership.closed
        )

    async def _leave_run_group(self) -> None:
        if self.channel_layer is None or not self.run_group_name:
            return
        group_name = self.run_group_name
        self.run_group_name = None
        try:
            await self.channel_layer.group_discard(group_name, self.channel_name)
        except Exception as exc:  # noqa: BLE001 - teardown must not fail
            logger.warning(
                "live_run_ws_group_discard_failed",
                group_name=group_name,
                error_type=type(exc).__name__,
            )

    async def _leave_all_groups(self) -> None:
        try:
            await self._leave_run_group()
        finally:
            if self.channel_layer is not None and self.user_group_name:
                user_group = self.user_group_name
                self.user_group_name = None
                try:
                    await self.channel_layer.group_discard(
                        user_group, self.channel_name
                    )
                except Exception as exc:  # noqa: BLE001 - teardown must not fail
                    logger.warning(
                        "live_run_ws_group_discard_failed",
                        group_name=user_group,
                        error_type=type(exc).__name__,
                    )

    async def _close_revoked(self, code: LiveRunCloseCode) -> None:
        if self._is_closed():
            return
        self._closed = True
        self._membership.stop()
        await self._leave_run_group()
        await self.close(code=code)

    async def _ensure_authorized(
        self, *, inbound: bool, force: bool = False, check_saml: bool = True
    ) -> bool:
        if self._is_closed():
            return False
        if check_saml and not await self._guard.ensure_live(inbound=inbound):
            if self._is_closed():
                await self._leave_run_group()
            return False
        if not await self._membership.ensure_member(force=force):
            if self._is_closed():
                await self._leave_run_group()
            return False
        if self.organization_id is None or not live_view_enabled(
            org=self.organization_id
        ):
            await self._close_revoked(LiveRunCloseCode.POLICY_VIOLATION)
            return False

        now = time.monotonic()
        interval = getattr(
            settings,
            "SOCKET_MEMBERSHIP_REVALIDATE_SECONDS",
            DEFAULT_REVALIDATE_SECONDS,
        )
        if (
            not force
            and self._last_access_validated_at is not None
            and now - self._last_access_validated_at < interval
        ):
            return True

        generation = self._access_generation
        try:
            allowed = await self._check_run_access()
        except Exception as exc:  # noqa: BLE001 - fail closed on delivery until check succeeds
            self._last_access_validated_at = None
            logger.warning(
                "live_run_ws_access_recheck_failed",
                test_execution_id=self.test_execution_id,
                error_type=type(exc).__name__,
            )
            return False

        if self._is_closed() or generation != self._access_generation:
            return False
        if not allowed:
            await self._close_revoked(LiveRunCloseCode.FORBIDDEN)
            return False
        self._last_access_validated_at = now
        return True

    @staticmethod
    def _is_ping_frame(text_data: str) -> bool:
        if text_data.strip() == LiveRunClientFrameType.PING.value:
            return True
        try:
            parsed = json.loads(text_data)
        except ValueError:
            return False
        return (
            isinstance(parsed, dict)
            and parsed.get("type") == LiveRunClientFrameType.PING.value
        )


__all__ = [
    "LiveRunClientFrameType",
    "LiveRunCloseCode",
    "LiveRunConsumer",
    "can_access_live_run",
]
