import asyncio
import base64
import threading
import time
import uuid
import weakref
from collections.abc import Awaitable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast
from urllib.parse import parse_qs

import structlog
from channels.db import database_sync_to_async
from channels.exceptions import StopConsumer
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction

from accounts.waitlist.gate import org_is_gated, waitlist_env_enabled
from ai_tools.base import ToolContext
from ee.agenthub.untrusted_content import outside_content_block
from ee.falcon_ai._compat import MemberSocketMixin, align_legacy_organization
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.snapshot_results import scrub_snapshot_result_event
from ee.falcon_ai.stream_buffer import StreamBuffer
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.schemas.events import UsageEvent
from ee.usage.services.config import BillingConfig
from ee.usage.services.emitter import emit
from ee.usage.services.metering import check_usage
from sockets.membership import (
    MEMBERSHIP_CLOSE_CODE,
    TOKEN_REVOKED_CLOSE_CODE,
    MembershipSocketGuard,
    user_socket_group,
)
from sockets.org_scope import (  # noqa: F401
    membership_organization,
    organization_membership_is_active,
)
from sockets.saml_guard import SamlSocketGuard
from tfc.ee_gating import (
    EEFeature,
    FeatureUnavailable,
    check_ee_feature,
    entitlements_unavailable,
)

logger = structlog.get_logger(__name__)
# Frames a run sends as it starts work: a Falcon tool batch, or a
# cluster-analysis step. Each is sent only once the run's access check
# (FalconAIConsumer._run_may_continue) passes; otherwise the run stops.
_RUN_STEP_FRAMES = frozenset({"tool_call_start", "rca_step_start"})
# Frames that deliver tool output, widgets, or synthesis to the client.
# Each requires live session and workspace access before delivery or buffering.
_RUN_DELIVERY_FRAMES = frozenset(
    {
        "tool_call_result",
        "rca_step_result",
        "widget_render",
        "completion",
        "rca_synthesis",
    }
)

# Attachment limits for one chat message.
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_IMAGES_PER_MESSAGE = 10
MAX_IMAGE_BYTES_PER_MESSAGE = 20 * 1024 * 1024
# Seconds one image read may take once started, and the whole attachment load.
ATTACHMENT_READ_TIMEOUT_SECONDS = 10
ATTACHMENT_LOAD_DEADLINE_SECONDS = 20
_ATTACHMENT_READ_CHUNK_BYTES = 64 * 1024
_REPLAY_WORKSPACE_RECHECK_INTERVAL_S = 1.0
# Bounded global pool plus per-organization and per-socket concurrency caps so
# slow reads for one socket or organization cannot exhaust the pool for others.
ATTACHMENT_READ_MAX_WORKERS = 16
MAX_CONCURRENT_ATTACHMENT_READS_PER_ORG = 4
MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET = 2
_ATTACHMENT_READ_EXECUTOR = ThreadPoolExecutor(
    max_workers=ATTACHMENT_READ_MAX_WORKERS, thread_name_prefix="falcon-attachment"
)
_ORG_ATTACHMENT_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[str, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


def _get_org_attachment_semaphore(
    loop: asyncio.AbstractEventLoop, org_key: str
) -> asyncio.Semaphore:
    by_org = _ORG_ATTACHMENT_SEMAPHORES.get(loop)
    if by_org is None:
        by_org = weakref.WeakValueDictionary()
        _ORG_ATTACHMENT_SEMAPHORES[loop] = by_org
    sem = by_org.get(org_key)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_ATTACHMENT_READS_PER_ORG)
        by_org[org_key] = sem
    return sem


# Transport limits for the storage client attachment reads use, so a read the
# chat has given up on frees its thread soon. The socket read timeout is
# ATTACHMENT_READ_TIMEOUT_SECONDS. The retry ignores a Retry-After header: a
# storage server asking for minutes would otherwise hold one of the few read
# threads for that long. The image is noted as not loaded and the next message
# reads it again.
ATTACHMENT_STORAGE_CONNECT_TIMEOUT_SECONDS = 3
ATTACHMENT_STORAGE_RETRIES = 1
_attachment_storage_client = None
_attachment_storage_client_lock = threading.Lock()


def _get_attachment_storage_client():
    """The storage client for attachment reads, built once per process.

    Same backend, endpoint and credentials as the shared storage client, with
    short timeouts and one retry. The shared client is left unchanged.
    """
    global _attachment_storage_client  # noqa: PLW0603 - one client per process, built once under the lock
    with _attachment_storage_client_lock:
        if _attachment_storage_client is None:
            import urllib3

            from tfc.utils import storage_client

            http_client = storage_client.storage_http_client(
                timeout=urllib3.Timeout(
                    connect=ATTACHMENT_STORAGE_CONNECT_TIMEOUT_SECONDS,
                    read=ATTACHMENT_READ_TIMEOUT_SECONDS,
                ),
                retries=urllib3.Retry(
                    total=ATTACHMENT_STORAGE_RETRIES,
                    backoff_factor=0.2,
                    status_forcelist=[500, 502, 503, 504],
                    respect_retry_after_header=False,
                ),
            )
            _attachment_storage_client = storage_client.build_storage_client(
                http_client
            )
        return _attachment_storage_client


class AttachmentTooLarge(Exception):
    """The stored object is larger than its recorded upload size."""


def _normalize_file_ids(raw_file_ids):
    """Attachment ids from a chat frame as (ids, error).

    The ids are a list of at most MAX_ATTACHMENTS_PER_MESSAGE UUID strings;
    repeats are dropped. Anything else gives an error message instead.
    """
    if raw_file_ids is None:
        return [], None
    if not isinstance(raw_file_ids, list):
        return None, "Invalid attachments"
    if len(raw_file_ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        return (
            None,
            f"At most {MAX_ATTACHMENTS_PER_MESSAGE} files can be attached "
            "to one message",
        )
    file_ids = []
    for raw_id in raw_file_ids:
        if not isinstance(raw_id, str):
            return None, "Invalid attachments"
        try:
            file_id = str(uuid.UUID(raw_id))
        except ValueError:
            return None, "Invalid attachments"
        if file_id not in file_ids:
            file_ids.append(file_id)
    return file_ids, None


def _mark_started(started):
    if not started.done():
        started.set_result(None)


# Close codes for a refused connection. A refusal is delivered after accepting
# the handshake: a browser reports a close before acceptance as a dropped
# connection without a code, so the client could not tell a refusal from an
# outage and would keep reconnecting. The client does not reconnect after
# these codes.
UNAUTHENTICATED_CLOSE_CODE = 4001
NO_ORGANIZATION_CLOSE_CODE = MEMBERSHIP_CLOSE_CODE
# The same code the OSS stub consumer sends when the feature is not available.
FEATURE_UNAVAILABLE_CLOSE_CODE = 4402
# The access token is scoped to a different organization than the one the
# connection resolved to.
ORGANIZATION_SCOPE_CLOSE_CODE = 4403
# The user has no access to the requested workspace, or lost it while
# connected.
WORKSPACE_ACCESS_CLOSE_CODE = 4404
# An unexpected server error. Not a refusal: the client may reconnect with
# back-off.
UNEXPECTED_ERROR_CLOSE_CODE = 1011
CHECK_UNAVAILABLE_CLOSE_CODE = 1013

_INVALID_FRAME_ERROR = {"type": "error", "data": {"error": "Invalid message"}}


# Same-worker active run registry: conversation_id -> (owner_user_id, task).
# Enables instant owner-verified Stop after reconnect even when the original
# WebSocket has disconnected and exited its ASGI message loop.
_ACTIVE_CONVERSATION_RUNS: dict[str, tuple[str, asyncio.Task[Any]]] = {}


def _conversation_group_name(conversation_id: Any) -> str:
    return f"falcon_conv_{conversation_id}"


class FalconAIConsumer(MemberSocketMixin, AsyncJsonWebsocketConsumer):
    """
    WebSocket consumer for Falcon AI chat.

    Frontend connects with workspace_id query param. The consumer verifies the
    user's organization, resolves the workspace, and handles the agent loop.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._agent_task = None
        # Every run started on this socket, including ones a later chat replaced.
        self._agent_runs = set()
        self.user = None
        self.organization = None
        self.workspace = None
        self.workspace_id = None
        self._explicit_workspace_unavailable = False
        self.organization_id = None
        self._message_timestamps = []  # For rate limiting
        self._rate_limit = 10  # max messages per window
        self._rate_window = 60  # seconds
        self.user_group_name = None
        self._watched_conversation_groups: set[str] = set()
        self._last_delivered_seq: dict[str, int] = {}
        self._reconnected_conversation_id: str | None = None
        # Set once a close has been sent, so the error guard does not send a
        # second one.
        self._close_sent = False
        # Set when connect() refuses the socket. A refused socket is accepted
        # only to deliver its close code; no frame on it is processed.
        self._refused = False
        self._workspace_closed = False
        self._detached_access_ended = False
        self._guard = SamlSocketGuard(self)
        self._membership = MembershipSocketGuard(self)

    async def dispatch(self, message):
        """Close cleanly when a handler raises an unexpected error.

        An exception that escapes a handler reaches the ASGI server, which
        then drops the TCP connection without a close frame; during the
        handshake a proxy in front of it sees a partial response. Log the
        error and close with 1011 instead. Before acceptance this rejects the
        handshake; after it the client sees a close code it may retry.
        """

        try:
            await super().dispatch(message)
        except StopConsumer:
            raise
        except Exception as exc:
            message_type = message.get("type")
            logger.exception(
                "falcon_ai_ws_unexpected_error",
                message_type=message_type,
                error_type=type(exc).__name__,
            )
            if message_type == "websocket.disconnect":
                # The socket is already gone; end the consumer as the
                # disconnect handler would have.
                raise StopConsumer() from exc
            await self._close_after_error()

    async def close(self, *args, **kwargs):
        self._close_sent = True
        await super().close(*args, **kwargs)

    async def _close_after_error(self):
        if self._close_sent:
            return
        try:
            await self.close(code=UNEXPECTED_ERROR_CLOSE_CODE)
        except Exception as exc:  # noqa: BLE001 - the connection may be gone
            logger.warning(
                "falcon_ai_ws_close_failed",
                error_type=type(exc).__name__,
            )

    async def websocket_receive(self, message):
        # A client can send a frame right after the handshake, before it
        # reads the close: a refused or closing socket must not act on it.
        if self._refused or self._close_sent:
            return
        await super().websocket_receive(message)

    async def _refuse(self, code, reason):
        """Accept only to deliver ``code``, then close.

        No group is joined and no frame is sent; accepting just lets the
        browser report the code. Marked refused first, so a frame the client
        sends before it reads the close is dropped (see websocket_receive).
        """

        self._refused = True
        logger.warning(
            "falcon_ai_ws_refused",
            close_code=code,
            reason=reason,
            user_id=str(self.user.id) if self.user else None,
        )
        await self.accept()
        await self.close(code=code)

    async def connect(self):
        user = getattr(self, "scope", {}).get("user")
        if not user or not user.is_authenticated:
            await self._refuse(UNAUTHENTICATED_CLOSE_CODE, "unauthenticated")
            return

        self.user = user
        if not await self._guard.ensure_live(inbound=True):
            return

        # Parse workspace_id from query string FIRST — it determines the org
        params = parse_qs(
            getattr(self, "scope", {})
            .get("query_string", b"")
            .decode("utf-8", errors="replace")
        )
        self.workspace_id = params.get("workspace_id", [None])[0]

        # Resolve organization: prefer workspace_id (accurate), fall back to membership
        if self.workspace_id:
            org = await self._get_organization_from_workspace(self.workspace_id)
            if org is None:
                # workspace_id invalid or user has no access — fall back
                org = await self._get_organization()
            self.organization = org
        else:
            self.organization = await self._get_organization()

        if self.organization is None:
            await self._refuse(NO_ORGANIZATION_CLOSE_CODE, "no_organization")
            return
        if waitlist_env_enabled() and await database_sync_to_async(org_is_gated)(
            self.organization
        ):
            await self._refuse(NO_ORGANIZATION_CLOSE_CODE, "waitlisted")
            return
        auth_scope = getattr(self, "scope", {}).get("auth_scope")
        if auth_scope is not None and str(self.organization.id) != str(
            auth_scope.org_id
        ):
            await self._refuse(
                ORGANIZATION_SCOPE_CLOSE_CODE, "organization_scope_mismatch"
            )
            return
        self.organization_id = str(self.organization.id)
        # The chat's tools read the organization on the account object. Where
        # the account does not act in the stored one, the object names this
        # connection's organization instead; nothing is saved.
        await database_sync_to_async(align_legacy_organization)(
            self.user, self.organization
        )

        try:
            await database_sync_to_async(check_ee_feature)(
                EEFeature.FALCON_AI,
                org_id=self.organization_id,
            )
        except FeatureUnavailable as exc:
            if entitlements_unavailable(exc):
                # The entitlement service could not answer: not a refusal,
                # so close as an error and let the client retry.
                logger.warning("falcon_ai_ws_entitlements_unavailable")
                await self._close_after_error()
                return
            await self._refuse(FEATURE_UNAVAILABLE_CLOSE_CODE, "feature_unavailable")
            return

        # Resolve workspace. Without one, only organization-wide roles may chat:
        # tools treat a missing workspace as covering the whole organization.
        # An explicit selector that was unavailable can still land for reads, but
        # never perform writes.
        try:
            self.workspace = await self._get_workspace()
        except ValidationError:
            from ee.falcon_ai._compat import resolve_user_workspace

            self.workspace = await database_sync_to_async(resolve_user_workspace)(
                self.user, self.organization
            )
            self._explicit_workspace_unavailable = False
        if (
            self.workspace is None
            and not self._explicit_workspace_unavailable
            and not await self._has_global_workspace_access()
        ):
            await self._refuse(WORKSPACE_ACCESS_CLOSE_CODE, "no_workspace_access")
            return
        self.user_group_name = user_socket_group(self.user.id)
        await self.channel_layer.group_add(self.user_group_name, self.channel_name)
        await self.join_member_group(self.organization_id)
        await self.accept()
        logger.info(
            "falcon_ai_ws_connected",
            user_id=str(self.user.id),
            organization_id=self.organization_id,
            workspace_id=str(self.workspace.id) if self.workspace else None,
        )

    async def receive(self, text_data=None, bytes_data=None, **kwargs):
        # The base class raises on a binary or non-JSON frame, and
        # receive_json expects an object; answer those with an error frame.
        content = None
        if text_data is not None:
            try:
                content = await self.decode_json(text_data)
            except ValueError:
                content = None
        if isinstance(content, dict):
            await self.receive_json(content, **kwargs)
            return
        # Any inbound frame is answered only after the same checks as
        # receive_json.
        if not await self._ensure_live(inbound=True):
            return
        if not await self._ensure_member():
            return
        await self.send_json(_INVALID_FRAME_ERROR)

    async def receive_json(self, content, **kwargs):
        if not await self._ensure_live(inbound=True):
            return
        msg_type = content.get("type")
        if msg_type not in ("chat", "stop", "feedback", "reconnect"):
            if not await self._ensure_member():
                return

        # Always allow cancellation, but count stops that have nothing to cancel.
        if msg_type in ("chat", "feedback") or (
            msg_type == "stop" and (self._agent_task is None or self._agent_task.done())
        ):
            now = time.time()
            self._message_timestamps = [
                t for t in self._message_timestamps if now - t < self._rate_window
            ]
            if len(self._message_timestamps) >= self._rate_limit:
                await self.send_json(
                    {
                        "type": "error",
                        "data": {
                            "error": "Rate limit exceeded. Please wait before sending more messages.",
                            "conversation_id": content.get("conversation_id"),
                        },
                    }
                )
                return
            self._message_timestamps.append(now)

        if msg_type == "chat":
            await self._handle_chat(content)
        elif msg_type == "stop":
            # A stop frame answers to the same account check as a feedback frame.
            if not await self._chat_access_allowed():
                await self._refuse_workspace_unavailable(content)
                return
            await self._handle_stop(content)
        elif msg_type == "feedback":
            if not await self._write_destination_available(content):
                return
            if not await self._chat_access_allowed():
                await self._refuse_workspace_unavailable(content)
                return
            await self._handle_feedback(content)
        elif msg_type == "reconnect":
            if not await self._chat_access_allowed():
                await self._refuse_workspace_unavailable(content)
                return
            await self._handle_reconnect(content)
        elif msg_type == "ping":
            await self.send_json({"type": "pong"})
        else:
            await self.send_json(
                {
                    "type": "error",
                    "data": {"error": f"Unknown message type: {msg_type}"},
                }
            )

    @database_sync_to_async
    def _chat_access_allowed(self):
        return self._has_live_chat_access(self.workspace)

    def _has_live_chat_access(self, workspace):
        """Revalidate the persisted principal and a concrete resource's workspace."""
        from accounts.models.user import User
        from ee.falcon_ai._compat import acts_in_organization
        from ee.falcon_ai.tool_scope import (
            authenticated_tool_scope,
            workspace_access_allowed,
        )

        context = ToolContext(self.user, self.organization, workspace)
        try:
            with authenticated_tool_scope(context):
                # Socket principals are cached; deactivation can leave every
                # membership active, so check the persisted user before either
                # workspace or empty-landing authorization.
                if (
                    context.user is None
                    or not User.objects.filter(
                        pk=context.user.pk, is_active=True
                    ).exists()
                ):
                    return False
                return (
                    workspace_access_allowed(context, context.workspace)
                    if context.workspace is not None
                    else acts_in_organization(context.user, context.organization)
                )
        except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
            # Database/authorization failures are not permission to use a cached
            # membership. Do not expose credentials or context in a new log.
            return False

    async def _write_destination_available(self, content):
        if not self._explicit_workspace_unavailable:
            return True
        await self._refuse_workspace_unavailable(content)
        return False

    async def _refuse_workspace_unavailable(self, content):
        payload = {
            "type": "error",
            "data": {
                "code": "workspace_unavailable",
                "error": "The selected workspace is unavailable. Select an accessible workspace and retry.",
                "conversation_id": content.get("conversation_id"),
                # A pre-turn refusal has no persisted assistant message yet.
                "client_message_id": content.get("client_message_id"),
            },
        }
        if "send_json" in self.__dict__:
            await self.send_json(payload)
        elif hasattr(self, "base_send"):
            await super().send_json(scrub_snapshot_result_event(payload))
        self._workspace_closed = True
        await self.close(code=4003)

    @database_sync_to_async
    def _workspace_is_deactivated(self) -> bool:
        from accounts.models import Workspace

        if self.workspace is None or self.organization is None:
            return False
        try:
            live = Workspace.no_workspace_objects.filter(
                id=self.workspace.id,
                organization_id=self.organization.id,
                is_active=True,
                deleted=False,
            ).first()
        except (ValueError, ValidationError):
            return False
        return live is None

    async def _handle_chat(self, content):
        if not await self._write_destination_available(content):
            return
        if (
            await self._workspace_is_deactivated()
            and not await self._workspace_still_allowed()
        ):
            await self._ensure_workspace()
            return
        # This is the interactive turn entry, before slash skills, files, URL
        # fetching, message saves, AgentLoop memories and all usage/billing.
        # Background AgentLoops are untouched; native tools still recheck live.
        if not await self._chat_access_allowed():
            await self._refuse_workspace_unavailable(content)
            return
        conversation_id = content.get("conversation_id")
        # The attachment list is checked in memory before any DB lookup or storage read.
        file_ids, file_ids_error = _normalize_file_ids(content.get("file_ids", []))
        if file_ids_error:
            await self.send_json(
                {
                    "type": "error",
                    "data": {
                        "error": file_ids_error,
                        "conversation_id": conversation_id,
                    },
                }
            )
            return
        # Recovery can reconnect to a new landing while a client still names
        # the old chat. Authorize that target before skills, files or URL work.
        if conversation_id and not await self._owns_conversation(conversation_id):
            await self._refuse_workspace_unavailable(content)
            return
        message_content = content.get("message", "")
        # Context can be a string or an object {page: "...", path: "...", entity_type: "...", entity_id: "..."}
        raw_context = content.get("context", content.get("context_page", ""))
        if isinstance(raw_context, dict):
            context_page = raw_context.get("page", "")
            context_info = raw_context  # full context dict with entity_id etc.
        else:
            context_page = raw_context or ""
            context_info = {"page": context_page}
        skill_id = content.get("skill_id")

        # Parse inline slash command: "/skill-slug rest of message"
        if not skill_id and message_content.startswith("/"):
            parts = message_content.split(" ", 1)
            slug = parts[0][1:]  # strip leading "/"
            if slug:
                from django.db.models import Q

                from ee.falcon_ai.models import Skill
                from ee.falcon_ai.views_skills import models_workspace_filter

                skills = Skill.no_workspace_objects.filter(
                    Q(organization=self.organization)
                    | Q(organization__isnull=True, is_builtin=True),
                    slug=slug,
                    is_active=True,
                )
                # Same workspace scope as the skills REST endpoints.
                if self.workspace:
                    skills = skills.filter(models_workspace_filter(self.workspace))
                slash_skill = await database_sync_to_async(skills.first)()
                if slash_skill:
                    skill_id = str(slash_skill.id)
                    # Strip the slash command from the message, keep the rest
                    rest = parts[1].strip() if len(parts) > 1 else ""
                    message_content = rest or f"Help me with: {slash_skill.name}"
                else:
                    # An unresolved slug silently downgrades the turn to a plain
                    # chat, so a skill that failed to seed looks like a feature
                    # that quietly does nothing. Debug hides that in prod.
                    # Never log the raw token after "/": it is user-controlled
                    # input and can carry URL credentials or tokens.
                    logger.warning(
                        "unknown_slash_command",
                        slug="[REDACTED]",
                        slug_len=len(slug),
                    )

        # Every error below carries conversation_id: clients route inbound frames
        # by it, so an untagged error matches no handler and is dropped. The run
        # then sits in its loading state forever instead of reporting what went
        # wrong — the failure is delivered to nobody.
        if not message_content and not file_ids:
            await self.send_json(
                {
                    "type": "error",
                    "data": {
                        "error": "Message is required",
                        "conversation_id": conversation_id,
                    },
                }
            )
            return

        if not conversation_id:
            await self.send_json(
                {"type": "error", "data": {"error": "conversation_id is required"}}
            )
            return

        # The gate above covers the socket's workspace only. The conversation
        # must belong to that workspace too, as for reconnect and REST; anything
        # else gets the reply for an unknown id, before file or URL work, any
        # write and any run.
        if not await self._owns_conversation(conversation_id):
            await self.send_json(
                {
                    "type": "error",
                    "data": {
                        "error": "Conversation not found",
                        "conversation_id": conversation_id,
                    },
                }
            )
            return

        # Load attached file contents — kept separate from visible message.
        # Include previously attached files from this authorized conversation
        # (rechecking current file access) so follow-up turns do not lose
        # attachment content when the composer clears staged uploads.
        file_context = ""
        file_images = []
        files_metadata = []
        prior_file_ids = await self._load_conversation_prior_file_ids(
            conversation_id, exclude_ids=file_ids
        )
        if file_ids:
            file_data = await self._load_file_contents(file_ids)
            file_context = (
                file_data.get("text", "") if isinstance(file_data, dict) else file_data
            )
            file_images = (
                file_data.get("images", []) if isinstance(file_data, dict) else []
            )
            file_notices = (
                file_data.get("file_notices", {}) if isinstance(file_data, dict) else {}
            )
            files_metadata = await self._get_files_metadata(file_ids)
            if file_notices:
                files_metadata = self._apply_file_notices(files_metadata, file_notices)
                # The chip on screen is the browser's own copy of the
                # attachment, so send the flags now; otherwise "Could not
                # load" / "Skipped" only shows after a reload. No message_id:
                # the client would take it for the reply's id.
                await self.send_json(
                    {
                        "type": "file_notices",
                        "data": {
                            "conversation_id": conversation_id,
                            "files": file_notices,
                        },
                    }
                )
        if prior_file_ids:
            prior_file_data = await self._load_file_contents(
                prior_file_ids, include_images=False, prior=True
            )
            prior_text = (
                prior_file_data.get("text", "")
                if isinstance(prior_file_data, dict)
                else prior_file_data
            )
            if prior_text:
                file_context = "\n\n".join(filter(None, [prior_text, file_context]))

        # Fetch URLs from message
        url_context = ""
        if message_content:
            try:
                from ee.falcon_ai.url_fetcher import fetch_urls_for_chat

                url_context = await fetch_urls_for_chat(message_content)
            except Exception as e:
                logger.warning("url_fetch_error", error=str(e))

        # Combine file context and URL context
        combined_context = "\n\n".join(filter(None, [file_context, url_context]))

        # Save user message to DB (clean message + file metadata, no file content dump)
        user_message = await self._save_user_message(
            conversation_id, message_content, files_metadata
        )
        if user_message is None:
            await self._refuse_workspace_unavailable(content)
            return

        pending_ids = getattr(self, "_pending_user_message_ids", None)
        if pending_ids is None:
            pending_ids = {}
            self._pending_user_message_ids = pending_ids
        pending_ids[str(conversation_id)] = getattr(user_message, "id", None)

        # Launch agent loop — pass full context + file context + images
        self._start_agent_run(
            self._run_agent(
                conversation_id,
                message_content,
                context_page,
                combined_context,
                context_info,
                file_images,
                skill_id=skill_id,
            )
        )

    async def _close_if_workspace_unavailable(self):
        """Close the socket with 4404 when its workspace can no longer be used.

        Stops the socket's agent runs first. Returns whether it closed.
        """
        if await self._workspace_still_allowed():
            return False
        await self._stop_all_agent_runs()
        await self.close(code=WORKSPACE_ACCESS_CLOSE_CODE)
        return True

    async def _close_for_unavailable_workspace_from_run(self):
        """Close with 4404 from inside a run that has finished its reply.

        The calling run is not cancelled: its result is already saved and
        billed, and cancelling it would run the cancel path a second time.
        Other runs on this socket are asked to stop.
        """
        current = asyncio.current_task()
        for task in list(self._agent_runs):
            if task is not current:
                self._request_agent_cancel(task)
        # The client may already be gone, since runs outlive a disconnect. A
        # failed close must not reach the run's error path, which would mark
        # the finished stream as an error.
        try:
            await self.close(code=WORKSPACE_ACCESS_CLOSE_CODE)
        except Exception as exc:  # noqa: BLE001 - best-effort close; the client may be gone
            logger.warning(
                "falcon_ai_close_after_run_failed",
                workspace_id=self.workspace_id,
                error_type=type(exc).__name__,
            )

    def _start_agent_run(self, coroutine):
        task: Any = asyncio.create_task(coroutine)
        # A cluster-analysis run keeps this as it starts and calls it from its
        # worker thread right before each write, also once the task has ended.
        task._run_access_refused = self._worker_access_refused
        self._agent_task = task
        self._agent_runs.add(task)
        task.add_done_callback(self._agent_run_finished)
        return task

    def _agent_run_finished(self, task):
        self._agent_runs.discard(task)
        if self._agent_task is task:
            self._agent_task = None

    async def _join_conversation_group(self, conversation_id):
        group_name = _conversation_group_name(conversation_id)
        if (
            self.channel_layer is not None
            and getattr(self, "channel_name", None)
            and group_name not in self._watched_conversation_groups
        ):
            await self.channel_layer.group_add(group_name, self.channel_name)
            self._watched_conversation_groups.add(group_name)
        return group_name

    async def falcon_stream_event(self, message):
        """Deliver a live stream event broadcast from another socket's active run."""
        if message.get("sender_channel") == getattr(self, "channel_name", None):
            return
        if (
            self.user is None
            or str(self.user.id) != message.get("owner_user_id")
            or self._access_refused()
            or self._socket_closed()
        ):
            return
        event = message.get("event")
        if not isinstance(event, dict):
            return
        conv_id = str(message.get("conversation_id") or "")
        seq = event.get("seq")
        if isinstance(seq, int) and seq > 0 and conv_id:
            if seq <= self._last_delivered_seq.get(conv_id, 0):
                return
            self._last_delivered_seq[conv_id] = seq
        await self.send_json(event)

    async def falcon_run_stopped(self, message):
        """Deliver cancellation acknowledgement once a stopped run finishes cleanup."""
        if message.get("skip_channel") == getattr(self, "channel_name", None):
            return
        if (
            self.user is None
            or str(self.user.id) != message.get("owner_user_id")
            or self._access_refused()
            or self._socket_closed()
        ):
            return
        conv_id = message.get("conversation_id")
        payload: dict[str, Any] = {"type": "stopped"}
        if conv_id:
            payload["data"] = {"conversation_id": str(conv_id)}
        await self.send_json(payload)

    async def _handle_stop(self, content=None):
        requested_conv_id = (
            (content or {}).get("conversation_id")
            if isinstance(content, dict)
            else None
        )
        if self._agent_task and not self._agent_task.done():
            conv_id = getattr(self._agent_task, "_run_source_id", None)
            if not requested_conv_id or str(conv_id) == str(requested_conv_id):
                await self._cancel_agent_task()
                payload: dict[str, Any] = {"type": "stopped"}
                if conv_id:
                    payload["data"] = {"conversation_id": str(conv_id)}
                await self.send_json(payload)
                return

        target_conv_id = requested_conv_id or self._reconnected_conversation_id
        if not target_conv_id or self._explicit_workspace_unavailable:
            return
        if not await self._ensure_workspace():
            return
        if not await self._owns_conversation(target_conv_id):
            return
        if await self._close_if_workspace_unavailable():
            return

        if self.user is None:
            return
        conv_key = str(target_conv_id)
        owner_id = str(self.user.id)
        entry = _ACTIVE_CONVERSATION_RUNS.get(conv_key)
        if entry is not None:
            run_owner_id, run_task = entry
            if run_owner_id == owner_id and not run_task.done():
                run_task._stop_requester_channel = getattr(  # type: ignore[attr-defined]
                    self, "channel_name", None
                )
                await self._cancel_agent_task(run_task)
                await self.send_json(
                    {"type": "stopped", "data": {"conversation_id": conv_key}}
                )
                return

        # Cross-worker fallback: signal stop via Redis and join the conversation
        # group so the remote run's cancellation cleanup delivers ``stopped``.
        stream_buffer = StreamBuffer(conv_key)
        status = await database_sync_to_async(stream_buffer.get_status)()
        if status == "running":
            await self._join_conversation_group(conv_key)
            await database_sync_to_async(stream_buffer.request_stop)()
        else:
            await self.send_json(
                {"type": "stopped", "data": {"conversation_id": conv_key}}
            )

    @staticmethod
    def _request_agent_cancel(task, *, access_ended=False):
        """Ask a run to stop; return whether it was still running.

        ``access_ended`` marks a stop because the user's access ended or could
        not be confirmed, as opposed to an explicit Stop: the run then saves no
        answer and no partial text, and a cluster-analysis run stores no
        diagnosis. It is marked even when the run is already stopping.
        """
        if task is None or task.done():
            return False
        if access_ended:
            task._run_access_ended = True
            rca_access_ended = getattr(task, "_rca_access_ended", None)
            if rca_access_ended is not None:
                rca_access_ended.set()
        rca_stop_event = getattr(task, "_rca_stop_event", None)
        if rca_stop_event is not None:
            rca_stop_event.set()
        if not task.cancelling():
            task.cancel()
        return True

    @staticmethod
    def _tell_worker_access_ended(task):
        """Tell a cluster-analysis run's worker thread that access ended."""
        rca_access_ended = getattr(task, "_rca_access_ended", None)
        if rca_access_ended is not None:
            rca_access_ended.set()
        rca_stop_event = getattr(task, "_rca_stop_event", None)
        if rca_stop_event is not None:
            rca_stop_event.set()

    async def _cancel_agent_task(self, task=None):
        task = self._agent_task if task is None else task
        if not self._request_agent_cancel(task):
            return
        if task is asyncio.current_task():
            # Called from the run itself; it unwinds at its next await.
            return
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _ensure_member(self, *, force=False, fresh=False):
        """Whether this socket may still act for its organization.

        A socket whose membership ended is closed and its agent run stopped.
        """
        if await self._membership.ensure_member(force=force, fresh=fresh):
            return True
        if self._membership.closed:
            await self._stop_all_agent_runs()
        return False

    async def _stop_all_agent_runs(self):
        """Stop every run of the socket: the user's access has ended."""
        current = asyncio.current_task()
        runs = []
        for task in list(self._agent_runs):
            if task is current:
                continue
            if self._request_agent_cancel(task, access_ended=True):
                runs.append(task)
        if current in self._agent_runs:
            # The calling run stops at its next await.
            self._request_agent_cancel(current, access_ended=True)
        if runs:
            await asyncio.wait(runs)

    async def _ensure_workspace(self) -> bool:
        """Whether the user may still use this socket's workspace, read afresh.

        Once the user can no longer use it, or it is no longer active, the
        refusal is recorded, the socket closes and every run on it stops.
        """
        allowed = await self._workspace_still_allowed()
        if self._workspace_closed:
            return False
        if allowed:
            return True
        self._workspace_closed = True
        for task in list(self._agent_runs):
            self._tell_worker_access_ended(task)
        logger.info(
            "falcon_ai_workspace_access_ended",
            user_id=str(self.user.id) if self.user else None,
            workspace_id=str(self.workspace.id) if self.workspace else None,
        )
        try:
            if not self._close_sent:
                await self.close(code=WORKSPACE_ACCESS_CLOSE_CODE)
        finally:
            await self._stop_all_agent_runs()
        return False

    def _access_refused(self) -> bool:
        """Whether a check on this socket has found the user's access ended."""
        refused: bool = (
            self._workspace_closed
            or self._membership.closed
            or self._guard.revoked
            or self._detached_access_ended
        )
        return refused

    def _socket_closed(self) -> bool:
        """Whether the socket has closed; its runs go on (see _run_may_continue)."""
        closed: bool = self._guard.closed
        return closed

    def _worker_access_refused(self) -> bool:
        """Whether a run's worker thread may no longer store its result."""
        if self._access_refused():
            return True
        try:
            if transaction.get_connection().in_atomic_block:
                self._lock_run_access_rows()
            allowed = self._detached_access_allowed_now()
        except DatabaseError as exc:
            logger.warning(
                "falcon_ai_run_access_check_failed", error_type=type(exc).__name__
            )
            return True
        return not allowed

    def _lock_run_access_rows(self):
        """Lock the rows that authorize the run until the caller's transaction ends."""
        from django.db.models import QuerySet

        from accounts.models.auth_token import AuthToken
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from saml2_auth.models import SAMLMetadataModel

        if self.user is None:
            return
        rows: list[QuerySet[Any]] = []
        token: QuerySet[Any] | None = None
        scope = getattr(self, "scope", {}) or {}
        # The ASGI scope is untyped; the lookup takes whatever id it carries.
        auth_token_id: Any = scope.get("auth_token_id")
        if auth_token_id is not None:
            token = AuthToken.objects.filter(pk=auth_token_id)
            if scope.get("auth_scope") is not None:
                idp_id = token.values_list("origin_idp_id", flat=True).first()
                rows.append(SAMLMetadataModel.no_workspace_objects.filter(pk=idp_id))
        org_id = self.organization_id or (
            str(self.organization.pk) if self.organization is not None else None
        )
        rows.extend(
            [
                User.objects.filter(pk=self.user.pk),
                OrganizationMembership._base_manager.filter(
                    user=self.user, organization_id=cast(str, org_id)
                ),
            ]
        )
        if self.workspace is not None:
            rows.extend(
                [
                    Workspace.no_workspace_objects.filter(pk=self.workspace.pk),
                    WorkspaceMembership.no_workspace_objects.filter(
                        user=self.user, workspace=self.workspace
                    ),
                ]
            )
        if token is not None:
            rows.append(token)
        for qs in rows:
            list(
                qs.select_for_update(no_key=True)
                .order_by("pk")
                .values_list("pk", flat=True)
            )

    async def _run_may_continue(self) -> bool:
        """Whether a run may start its next tool batch or step, or save its answer."""
        if self._access_refused():
            return False
        try:
            if not self._socket_closed():
                if await self._socket_checks_pass():
                    return True
                if self._access_refused() or not self._socket_closed():
                    return False
            return await self._detached_run_may_continue()
        except Exception as exc:  # noqa: BLE001 - unchecked is not allowed here
            logger.warning(
                "falcon_ai_run_access_check_failed", error_type=type(exc).__name__
            )
            return False

    async def _socket_checks_pass(self) -> bool:
        """The open socket's own checks, as ``_run_may_continue`` runs them."""
        if not await self._ensure_live(inbound=True):
            return False
        if not await self._ensure_member(fresh=True):
            return False
        return await self._ensure_workspace()

    async def _detached_run_may_continue(self) -> bool:
        """``_run_may_continue`` for a run whose socket has closed."""
        allowed = await self._detached_access_allowed()
        if allowed:
            return True
        if not self._detached_access_ended:
            self._detached_access_ended = True
            logger.info(
                "falcon_ai_run_access_ended",
                user_id=str(self.user.id) if self.user else None,
                workspace_id=str(self.workspace.id) if self.workspace else None,
            )
        await self._stop_all_agent_runs()
        return False

    async def _stop_run_unless_allowed(self) -> None:
        """Stop the calling run unless ``_run_may_continue`` passes."""
        if await self._run_may_continue():
            return
        self._request_agent_cancel(asyncio.current_task(), access_ended=True)
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    def _run_was_refused(self) -> bool:
        """Whether the calling run stopped because access ended."""
        task = asyncio.current_task()
        if getattr(task, "_run_access_ended", False):
            return True
        worker_refused = getattr(task, "_rca_access_ended", None)
        if worker_refused is not None and worker_refused.is_set():
            return True
        return self._access_refused()

    async def _ensure_live(self, *, inbound):
        """Whether the sign-in behind this socket is still valid.

        A refused sign-in also stops the socket's agent runs: once the socket
        is closed they would no longer hear about membership changes.
        """

        if not hasattr(self, "scope"):
            return True
        if await self._guard.ensure_live(inbound=inbound):
            return True
        if self._guard.revoked:
            await self._stop_all_agent_runs()
        return False

    async def _on_saml_revoked(self):
        """The guard refused the sign-in (a SAML credential or a retired access
        token), possibly with no frame in flight: stop every run now, as
        ``_ensure_live`` does."""

        await self._stop_all_agent_runs()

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
                # Logout retired this token before the notice was sent: the
                # guard's recheck marks the sign-in refused, closes the socket
                # and stops its runs, which outlive a plain disconnect.
                self._guard.expire()
                await self._guard.ensure_token_live()
                if not self._access_refused():
                    # The recheck could not confirm it; the notice is enough.
                    if not self._socket_closed():
                        await self.close(code=TOKEN_REVOKED_CLOSE_CODE)
                    self._detached_access_ended = True
                    await self._stop_all_agent_runs()
            return

        organization_id = event.get("organization_id")
        self._guard.expire()
        # Membership first for this socket's organization: a removal that
        # retired the user's tokens still closes as a membership change.
        if organization_id in (None, self.organization_id):
            if not await self._ensure_member(force=True):
                return
        # The notification may also mean the sign-in ended (logout, password
        # reset, a removal from another organization, or a SAML IdP change); a
        # refusal stops the runs through ``_on_saml_revoked``.
        await self._guard.ensure_token_live()

    async def _handle_feedback(self, content):
        if not await self._ensure_workspace():
            return
        message_id = content.get("message_id")
        feedback = content.get("feedback", "")

        if not message_id:
            await self.send_json(
                {"type": "error", "data": {"error": "message_id is required"}}
            )
            return

        # Same workspace check as a chat message, before the write.
        if await self._close_if_workspace_unavailable():
            return

        updated = await self._update_message_feedback(message_id, feedback)
        if updated:
            await self.send_json({"type": "feedback_updated", "message_id": message_id})
        else:
            await self.send_json(
                {"type": "error", "data": {"error": "Message not found"}}
            )

    async def _handle_reconnect(self, content):
        """Replay buffered events for a conversation when a client reconnects."""
        if not await self._ensure_workspace():
            return
        conversation_id = content.get("conversation_id")
        if not conversation_id or self._explicit_workspace_unavailable:
            await self.send_json(
                {"type": "reconnect_status", "data": {"status": "none"}}
            )
            return

        # Only the conversation's owner may see its buffered stream. Anyone
        # else gets the same not-found reply as for an unknown id, and the
        # buffer is not read at all.
        if not await self._owns_conversation(conversation_id):
            await self.send_json(
                {
                    "type": "error",
                    "data": {
                        "error": "Conversation not found",
                        "conversation_id": conversation_id,
                    },
                }
            )
            return

        # Same workspace check as a chat message, before the buffer is read.
        if await self._close_if_workspace_unavailable():
            return

        raw_last_seq = content.get("last_seq", 0)
        try:
            last_seq = max(0, int(raw_last_seq))
        except (TypeError, ValueError):
            last_seq = 0

        stream_buffer = StreamBuffer(conversation_id)
        status = await database_sync_to_async(stream_buffer.get_status)()

        if not status:
            # No active or recent stream — nothing to replay
            await self.send_json(
                {"type": "reconnect_status", "data": {"status": "none"}}
            )
            return

        conv_key = str(conversation_id)
        if status == "running":
            # Subscribe before reading the snapshot so live events emitted
            # during replay are never lost; sequence numbers deduplicate overlap.
            await self._join_conversation_group(conv_key)
            self._reconnected_conversation_id = conv_key

        # Get buffered events strictly after last_seq for replay
        events = None
        if last_seq > 0:
            get_after = getattr(stream_buffer, "get_events_after", None)
            if callable(get_after):
                candidate = await database_sync_to_async(get_after)(last_seq)
                if isinstance(candidate, (list, tuple)):
                    events = list(candidate)
        if events is None:
            all_events = await database_sync_to_async(stream_buffer.get_all_events)()
            events = list(all_events[last_seq:])
        max_seq = last_seq
        for event in events:
            seq = event.get("seq")
            if isinstance(seq, int) and seq > max_seq:
                max_seq = seq
        self._last_delivered_seq[conv_key] = max(
            self._last_delivered_seq.get(conv_key, 0), max_seq
        )

        if await self._close_if_workspace_unavailable():
            return
        last_workspace_check = time.monotonic()
        await self.send_json(
            {
                "type": "reconnect_status",
                "data": {"status": status, "event_count": len(events)},
            }
        )

        # Replay every unseen event — the frontend handlers (text_delta, tool_call_start, etc.)
        # work identically for replayed events. Re-check live workspace access
        # from the server on a bounded interval so mid-replay revocations stop
        # delivery without issuing per-frame DB queries on large replays.
        for event in events:
            if self._access_refused():
                return
            now = time.monotonic()
            if now - last_workspace_check >= _REPLAY_WORKSPACE_RECHECK_INTERVAL_S:
                if await self._close_if_workspace_unavailable():
                    return
                last_workspace_check = now
            await self.send_json(event)

        logger.info(
            "falcon_ai_reconnect_replay",
            conversation_id=conversation_id,
            status=status,
            event_count=len(events),
        )

    async def _run_agent(
        self,
        conversation_id,
        user_message_content,
        context_page,
        file_context="",
        context_info=None,
        file_images=None,
        skill_id=None,
        user_message_id=None,
    ):
        # A cluster-analysis run bills its spend from its worker thread, under
        # this conversation (see ee.agenthub.cluster_rca.falcon_bridge).
        conv_key = str(conversation_id)
        if user_message_id is None:
            pending_ids = getattr(self, "_pending_user_message_ids", None)
            if isinstance(pending_ids, dict):
                user_message_id = pending_ids.pop(conv_key, None)
        run_task: Any = asyncio.current_task()
        if run_task is not None:
            run_task._run_source_id = conv_key
            if self.user is not None:
                _ACTIVE_CONVERSATION_RUNS[conv_key] = (str(self.user.id), run_task)

        # Set up Redis stream buffer for reconnection support
        stream_buffer = StreamBuffer(conversation_id)
        await database_sync_to_async(stream_buffer.clear)()
        await database_sync_to_async(stream_buffer.set_status)("running")
        conv_group = _conversation_group_name(conv_key)
        local_seq = 0

        async def _watch_remote_stop():
            while True:
                await asyncio.sleep(0.25)
                if (
                    await database_sync_to_async(stream_buffer.is_stop_requested)()
                    is True
                ):
                    self._request_agent_cancel(run_task)
                    return

        stop_watcher = asyncio.create_task(_watch_remote_stop())

        async def buffered_send(event):
            """Send to WebSocket, buffer in Redis, and fan out to reconnected watchers."""
            nonlocal local_seq
            if isinstance(event, dict) and event.get("type") in (
                _RUN_STEP_FRAMES | _RUN_DELIVERY_FRAMES
            ):
                # Re-check session and workspace access before starting a step
                # or delivering tool results, widgets, or synthesis frames.
                await self._stop_run_unless_allowed()
            # Tag every event with conversation_id so frontend can filter
            if (
                isinstance(event, dict)
                and "data" in event
                and isinstance(event["data"], dict)
            ):
                event["data"]["conversation_id"] = conv_key
            local_seq += 1
            if isinstance(event, dict):
                event["seq"] = local_seq
            seq = await database_sync_to_async(stream_buffer.append_event)(event)
            if (
                isinstance(seq, int)
                and not isinstance(seq, bool)
                # Shorter than what was sent: Redis did not keep every piece. The
                # page drops a number that it has seen, so they only go up.
                and seq >= local_seq
                and isinstance(event, dict)
            ):
                event["seq"] = seq
                local_seq = seq
            await self.send_json(event)
            if self.channel_layer is not None and self.user is not None:
                try:
                    await self.channel_layer.group_send(
                        conv_group,
                        {
                            "type": "falcon_stream_event",
                            "conversation_id": conv_key,
                            "event": event,
                            "sender_channel": getattr(self, "channel_name", None),
                            "owner_user_id": str(self.user.id),
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "falcon_ai_stream_broadcast_failed",
                        conversation_id=conv_key,
                        error_type=type(exc).__name__,
                    )

        async def live_only_send(event):
            """Send to this WebSocket only; never buffered for replay."""
            # One-time credentials and live-only output require live access right
            # before delivery so revoking access after issuance withholds them.
            await self._stop_run_unless_allowed()
            if (
                isinstance(event, dict)
                and "data" in event
                and isinstance(event["data"], dict)
            ):
                event["data"]["conversation_id"] = str(conversation_id)
            await self.send_json(event)

        agent = None
        result = None
        save_task = None
        usage_task = None
        pending_updates: dict[str, Any] = {}

        async def bill_once(turn):
            nonlocal usage_task
            if usage_task is None:
                usage_task = asyncio.create_task(
                    self._emit_turn_usage(turn, conversation_id, agent)
                )
            # Stop may arrive during emission. Cleanup joins the same task.
            await asyncio.shield(usage_task)

        async def save_answer(turn):
            # A summary made when the history was compacted is stored with any
            # reply that is saved, a partial one too. A title is generated only
            # once the run has finished, so a partial reply never carries one.
            return await self._save_assistant_message(
                conversation_id,
                turn,
                mode=turn.get("mode", ""),
                pending_updates=pending_updates,
            )

        try:
            # Build ToolContext. Only the organization id of a bound
            # credential is passed on, never the credential.
            auth_scope = (getattr(self, "scope", None) or {}).get("auth_scope")
            organization_wide = (
                self.workspace is None and await self._has_global_workspace_access()
            )
            tool_context = ToolContext(
                user=self.user,
                organization=self.organization,
                workspace=self.workspace,
                scoped_organization_id=(
                    auth_scope.org_id if auth_scope is not None else None
                ),
                support_session=bool(getattr(self, "scope", {}).get("support_session")),
                organization_wide=organization_wide,
            )
            cast(Any, tool_context).interactive_falcon_socket = True

            # Resolve skill from DB if skill_id provided
            skill = None
            if skill_id:
                from django.db.models import Q

                from ee.falcon_ai.models import Skill
                from ee.falcon_ai.views_skills import models_workspace_filter

                skills = Skill.no_workspace_objects.filter(
                    Q(organization=self.organization)
                    | Q(organization__isnull=True, is_builtin=True),
                    id=skill_id,
                    is_active=True,
                )
                # Same workspace scope as the skills REST endpoints.
                if self.workspace:
                    skills = skills.filter(models_workspace_filter(self.workspace))
                skill = await database_sync_to_async(skills.first)()

            # If files attached or links fetched, enclose external content in a
            # per-turn random nonce block (sent to the LLM, not saved in DB).
            agent_message = user_message_content
            has_outside_context = bool(file_context)
            if has_outside_context:
                framed_outside = outside_content_block(file_context)
                agent_message = (
                    f"{user_message_content}\n\n{framed_outside}"
                    if user_message_content
                    else framed_outside
                )

            # Get conversation and history (turn access & ownership already checked).
            # Keep calling _get_conversation_and_history when a caller/test
            # wraps or patches it; otherwise use the run-scoped lookup so
            # mid-turn access checks inside AgentLoop/step frames still execute.
            class_descriptor = next(
                (
                    cls.__dict__["_get_conversation_and_history"]
                    for cls in type(self).__mro__
                    if "_get_conversation_and_history" in cls.__dict__
                ),
                None,
            )
            use_overridden_history = (
                "_get_conversation_and_history" in self.__dict__
                or class_descriptor is not _DEFAULT_GET_CONVERSATION_AND_HISTORY
            )
            if use_overridden_history:
                conversation, history = await self._get_conversation_and_history(
                    conversation_id
                )
            else:
                conversation, history = await self._get_run_conversation_and_history(
                    conversation_id, user_message_id=user_message_id
                )
            if conversation is None:
                await self.send_json(
                    {
                        "type": "error",
                        "data": {
                            "error": "Conversation not found",
                            "conversation_id": conversation_id,
                        },
                    }
                )
                await database_sync_to_async(stream_buffer.set_status)("error")
                return

            async def _recheck_usage():
                return await database_sync_to_async(check_usage)(
                    self.organization_id, BillingEventType.FALCON_AI_CHAT
                )

            # Create AgentLoop instance. Each tool call re-checks the socket's
            # workspace: it can be deleted, or access lost, during a turn.
            agent = AgentLoop(
                tool_context=tool_context,
                conversation=conversation,
                workspace_check=self._workspace_still_allowed,
                usage_check=_recheck_usage,
            )

            # Pre-check usage before the LLM call
            usage_check = await database_sync_to_async(check_usage)(
                self.organization_id, BillingEventType.FALCON_AI_CHAT
            )
            if not usage_check.allowed:
                # Deterministic for any org at its limit: untagged, this denial
                # was dropped and the user watched a loader forever instead of
                # being told they were out of credit.
                await self.send_json(
                    {
                        "type": "error",
                        "data": {
                            "error": usage_check.reason or "Usage limit exceeded",
                            # Lets the client offer the matching fix (e.g. a
                            # budget link for BUDGET_PAUSED).
                            "error_code": getattr(usage_check, "error_code", ""),
                            "conversation_id": conversation_id,
                        },
                    }
                )
                await database_sync_to_async(stream_buffer.set_status)("error")
                return

            # Run agent with buffered_send so events go to both WS and Redis.
            # One-time tool output (a new credential) goes to this socket only.
            try:
                run_kwargs: dict[str, Any] = {
                    "user_message": agent_message,
                    "history_messages": history,
                    "send_callback": buffered_send,
                    "context_page": context_page,
                    "context_info": context_info or {},
                    "file_images": file_images or [],
                    "skill": skill,
                    "one_time_callback": live_only_send,
                    "pending_updates": pending_updates,
                }
                if has_outside_context:
                    run_kwargs["initial_outside_content"] = True
                result = await agent.run(**run_kwargs)
            except asyncio.CancelledError:
                if (
                    run_task is not None
                    and not run_task.cancelling()
                    and self._run_was_refused()
                ):
                    # The worker declined its write. A confirmed removal still
                    # stops sibling runs; a recovered read cannot revive this one.
                    await self._stop_run_unless_allowed()
                raise

            # The run may have gone on after its socket closed: the answer is
            # saved only while the user still has access. It is held back from
            # before the check, as a refusal found elsewhere can stop this run
            # while the check runs.
            await self._stop_run_unless_allowed()
            mode = result.get("mode", "")
            save_task = asyncio.create_task(save_answer(result))
            if await asyncio.shield(save_task) is None:
                if run_task is not None:
                    run_task._run_access_ended = True
                raise asyncio.CancelledError

            await bill_once(result)
            await self._stop_run_unless_allowed()
            if title := pending_updates.get("title"):
                await buffered_send(
                    {"type": "title_generated", "data": {"title": title}}
                )

            # Send "done" message via both channels
            done_event = {
                "type": "done",
                "data": {
                    "message_id": result["id"],
                    "model_used": result.get("model_used", ""),
                    "mode": mode,
                    "input_tokens": result.get("input_tokens", 0),
                    "output_tokens": result.get("output_tokens", 0),
                },
            }
            await buffered_send(done_event)

            # Mark stream as done in Redis (sets TTL for cleanup)
            await database_sync_to_async(stream_buffer.cleanup_after_done)()

            # The workspace check refused a tool call, which ended the reply.
            # Close with 4404, as for a chat message in that workspace.
            if getattr(agent, "workspace_ended", False) is True:
                await self._close_for_unavailable_workspace_from_run()

        except asyncio.CancelledError:
            # User clicked Stop — save partial response if any, with the
            # summary of a compacted history. Once the user's access ended or
            # could not be confirmed, nothing is saved; the spend is still
            # billed.
            logger.info("falcon_ai_agent_cancelled", conversation_id=conversation_id)
            if agent is not None:
                turn = result
                if turn is None:
                    turn = {
                        "id": getattr(agent, "assistant_message_id", None)
                        or str(uuid.uuid4()),
                        "content": getattr(agent, "partial_content", ""),
                        "tool_calls": getattr(agent, "partial_tool_calls", None) or [],
                        "model_used": getattr(agent, "model_used", ""),
                        "mode": getattr(agent, "mode", ""),
                        "input_tokens": getattr(agent, "total_input_tokens", 0),
                        "output_tokens": getattr(agent, "total_output_tokens", 0),
                    }
                if save_task is not None:
                    await save_task
                elif not self._run_was_refused() and (result or turn["content"]):
                    await save_answer(turn)
                while True:
                    try:
                        await bill_once(turn)
                        break
                    except asyncio.CancelledError:
                        if usage_task is not None and usage_task.done():
                            break
            await database_sync_to_async(stream_buffer.set_status)("cancelled")
            if (
                not self._run_was_refused()
                and self.channel_layer is not None
                and self.user is not None
            ):
                try:
                    await self.channel_layer.group_send(
                        conv_group,
                        {
                            "type": "falcon_run_stopped",
                            "conversation_id": conv_key,
                            "owner_user_id": str(self.user.id),
                            "skip_channel": getattr(
                                run_task, "_stop_requester_channel", None
                            ),
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "falcon_ai_stop_broadcast_failed",
                        conversation_id=conv_key,
                        error_type=type(exc).__name__,
                    )
            if (
                self._run_was_refused()
                and not self._access_refused()
                and not self._socket_closed()
            ):
                delivered = await self._deliver_json(
                    {"type": "cancelled", "data": {"conversation_id": conversation_id}}
                )
                if not (
                    delivered
                    or self._access_refused()
                    or self._socket_closed()
                    or self._close_sent
                ):
                    await self.close(code=CHECK_UNAVAILABLE_CLOSE_CODE)
            return
        except Exception as e:
            logger.exception("falcon_ai_agent_error", error=str(e))
            if agent is not None:
                reported_in = int(getattr(agent, "total_input_tokens", 0) or 0)
                reported_out = int(getattr(agent, "total_output_tokens", 0) or 0)
                reported_cost = float(
                    getattr(getattr(agent, "llm_client", None), "_gateway_cost", 0.0)
                    or 0.0
                )
                if reported_in > 0 or reported_out > 0 or reported_cost > 0:
                    failed_turn = {
                        "id": getattr(agent, "assistant_message_id", None)
                        or str(uuid.uuid4()),
                        "model_used": getattr(agent, "model_used", ""),
                        "input_tokens": reported_in,
                        "output_tokens": reported_out,
                    }
                    try:
                        await bill_once(failed_turn)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "falcon_ai_failed_turn_usage_emit_error",
                            conversation_id=conversation_id,
                        )
            await database_sync_to_async(stream_buffer.set_status)("error")
            try:
                await buffered_send(
                    {
                        "type": "error",
                        "data": {
                            "error": (
                                "An internal error occurred and the response could not be completed. "
                                "Any text shown is partial. Please retry."
                            ),
                            "conversation_id": conversation_id,
                        },
                    }
                )
            except Exception:
                pass
        finally:
            stop_watcher.cancel()
            try:
                await stop_watcher
            except asyncio.CancelledError:
                pass
            active_entry = _ACTIVE_CONVERSATION_RUNS.get(conv_key)
            if active_entry is not None and active_entry[1] is run_task:
                _ACTIVE_CONVERSATION_RUNS.pop(conv_key, None)

    async def disconnect(self, close_code):
        self._guard.stop()
        logger.info(
            "falcon_ai_ws_disconnected",
            user_id=str(self.user.id) if self.user else None,
            close_code=close_code,
        )
        await self.leave_member_group()
        # DON'T cancel the agent task on disconnect — let it finish and save the result.
        # The send_json wrapper handles disconnected sockets gracefully (logs warning, no crash).
        # When the user reconnects and loads the conversation, they'll see the completed response.
        # Only cancel if the user explicitly clicked "Stop" (handled in _handle_stop)
        # or the membership ended (handled in _ensure_member).
        if self.user_group_name:
            try:
                await self.channel_layer.group_discard(
                    self.user_group_name, self.channel_name
                )
            except Exception as exc:  # noqa: BLE001 - the socket is gone either way
                # The channel layer expires stale group entries on its own.
                logger.warning(
                    "falcon_ai_ws_group_discard_failed",
                    error_type=type(exc).__name__,
                )
        for group_name in list(self._watched_conversation_groups):
            self._watched_conversation_groups.discard(group_name)
            if self.channel_layer is not None and getattr(self, "channel_name", None):
                try:
                    await self.channel_layer.group_discard(
                        group_name, self.channel_name
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "falcon_ai_conv_group_discard_failed",
                        error_type=type(exc).__name__,
                    )

    async def _emit_turn_usage(self, result, conversation_id, agent):
        """Emit the AI credit usage event for a finished turn."""
        raw_cost_usd = result.get("cost_usd", 0)
        if raw_cost_usd and raw_cost_usd > 0:
            await database_sync_to_async(self._emit_chat_usage_from_cost)(
                raw_cost_usd,
                result.get("model_used", ""),
                str(conversation_id),
                event_id=result["id"],
            )
        else:
            await database_sync_to_async(self._emit_chat_usage)(
                result.get("input_tokens", 0),
                result.get("output_tokens", 0),
                result.get("model_used", ""),
                str(conversation_id),
                getattr(agent.llm_client, "_gateway_cost", 0),
                event_id=result["id"],
            )

    async def _deliver_json(self, content, close=False) -> bool:
        if self._access_refused():
            return False
        if not await self._ensure_live(inbound=False):
            return False
        if not await self._ensure_member():
            return False
        try:
            await super().send_json(scrub_snapshot_result_event(content), close=close)
            return True
        except Exception as e:
            logger.warning(
                f"Failed to send WebSocket message (connection likely closed): {e}"
            )
            return False

    async def send_json(self, content, close=False):
        await self._deliver_json(content, close=close)

    # ---- Database helpers (all use @database_sync_to_async) ----

    @database_sync_to_async
    def _get_organization(self):
        from accounts.models.organization_membership import OrganizationMembership

        try:
            membership = (
                OrganizationMembership.objects.filter(user=self.user, is_active=True)
                .select_related("organization")
                .first()
            )
            if membership:
                return membership.organization
            # The legacy field counts only for an account with no membership
            # rows at all; an inactive membership grants nothing.
            from ee.falcon_ai._compat import user_organization

            return user_organization(self.user)
        except Exception:
            return None

    @database_sync_to_async
    def _get_organization_from_workspace(self, workspace_id):
        """Only an accessible selector may choose the socket's organization."""
        from accounts.models import Workspace
        from ee.falcon_ai._compat import (
            accessible_workspace_selections,
        )

        try:
            workspace = accessible_workspace_selections(self.user).get(id=workspace_id)
            return workspace.organization
        except (Workspace.DoesNotExist, ValueError, ValidationError):
            return None

    @database_sync_to_async
    def _get_workspace(self):
        """Resolve a workspace in the organization that the user can access.

        Every step checks ``can_access_workspace``, as the REST workspace
        resolver does. The organization's default workspace is used only when
        the user can access it; with no accessible workspace this is None.
        """
        from accounts.models import Workspace

        user = self.user
        if user is None or not self.organization_id:
            return None

        # A failed explicit selector can still land for reads, never for writes.
        if self.workspace_id:
            self._explicit_workspace_unavailable = True
            try:
                from ee.falcon_ai._compat import (
                    accessible_workspace_selections,
                )

                workspace = accessible_workspace_selections(self.user).get(
                    id=self.workspace_id, organization_id=self.organization_id
                )
                self._explicit_workspace_unavailable = False
                return workspace
            except (Workspace.DoesNotExist, ValueError):
                pass

        from ee.falcon_ai._compat import resolve_user_workspace

        return resolve_user_workspace(self.user, self.organization)

    @database_sync_to_async
    def _has_global_workspace_access(self) -> bool:
        """Whether the user's organization role covers every workspace."""
        user = self.user
        if user is None or self.organization is None:
            return False
        has_access: bool = user.has_global_workspace_access(self.organization)
        return has_access

    @database_sync_to_async
    def _workspace_still_allowed(self) -> bool:
        """Whether the user can still use this socket's workspace."""
        return self._workspace_allowed_now()

    def _workspace_allowed_now(self) -> bool:
        """``_workspace_still_allowed``, read synchronously."""
        from accounts.models import Workspace
        from accounts.models.user import User

        if self.user is None or self.organization is None:
            return False
        user = User.objects.filter(pk=self.user.pk, is_active=True).first()
        if user is None:
            return False
        if self.workspace is None:
            allowed: bool = user.has_global_workspace_access(self.organization)
            return allowed
        try:
            live = Workspace.no_workspace_objects.filter(
                id=self.workspace.id,
                organization_id=self.organization.id,
                is_active=True,
                deleted=False,
            ).first()
        except (ValueError, ValidationError):
            return False
        if live is None:
            return False
        allowed = user.can_access_workspace(live)
        return allowed

    @database_sync_to_async
    def _detached_access_allowed(self) -> bool:
        """``_detached_access_allowed_now``, read on a database thread."""
        return self._detached_access_allowed_now()

    def _detached_access_allowed_now(self) -> bool:
        """Read the run's access independently of socket state, without writes."""
        user = self.user
        org_id = self.organization_id or (
            str(self.organization.pk) if self.organization is not None else None
        )
        if user is None or org_id is None:
            return False
        if not organization_membership_is_active(user.id, org_id):
            return False
        scope = getattr(self, "scope", {}) or {}
        if scope.get("auth_scope") is not None:
            if not self._saml_sign_in_valid_now():
                return False
        elif scope.get("auth_token_id") is not None:
            if not self._ordinary_sign_in_valid_now():
                return False
        return self._workspace_allowed_now()

    def _ordinary_sign_in_valid_now(self) -> bool:
        """Whether a non-SAML socket's AuthToken row is still active for this user."""
        from accounts.models.auth_token import AuthToken

        user = self.user
        if user is None:
            return False
        auth_token_id: Any = getattr(self, "scope", {}).get("auth_token_id")
        if auth_token_id is None:
            return True
        try:
            return AuthToken.objects.filter(
                id=auth_token_id,
                user_id=user.id,
                is_active=True,
            ).exists()
        except (TypeError, ValueError):
            return False

    def _saml_sign_in_valid_now(self) -> bool:
        """Whether the socket's SAML credential still passes the socket's rules."""
        from django.utils import timezone

        from accounts.models.auth_token import AuthToken
        from accounts.saml_credential import (
            SamlCredentialInvalid,
            validate_saml_credential,
        )

        user = self.user
        if user is None:
            return False
        # The ASGI scope is untyped; the lookup takes whatever id it carries.
        auth_token_id: Any = getattr(self, "scope", {}).get("auth_token_id")
        if auth_token_id is None:
            return False
        token_row = (
            AuthToken.objects.filter(id=auth_token_id)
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
        try:
            validate_saml_credential(
                dict(token_row) if token_row is not None else None,
                str(user.id),
                now=timezone.now(),
                transport="websocket",
            )
        except SamlCredentialInvalid:
            return False
        return True

    def _conversation_filters(self, conversation_id):
        """Lookup filters for a conversation this socket may use.

        Same user and organization, and the socket's workspace when one was
        resolved. Without one (an organization-wide role), any workspace.
        """
        filters = {
            "id": conversation_id,
            "user": self.user,
            "organization": self.organization,
        }
        if self.workspace:
            filters["workspace"] = self.workspace
        return filters

    def _get_chat_conversation(self, conversation_id):
        """One scoped, live-authorized lookup for every socket chat operation."""
        from ee.falcon_ai._compat import workspace_scope_q
        from ee.falcon_ai.models import Conversation

        # workspace_scope_q(None) is unscoped, not an empty-landing capability.
        if self.workspace is None:
            return None
        try:
            conversation = Conversation.no_workspace_objects.select_related(
                "workspace"
            ).get(
                workspace_scope_q(self.workspace),
                id=conversation_id,
                user=self.user,
                organization=self.organization,
            )
            if not self._has_live_chat_access(conversation.workspace or self.workspace):
                return None
            return conversation
        except (Conversation.DoesNotExist, ValidationError, ValueError, TypeError):
            return None

    @database_sync_to_async
    def _save_user_message(self, conversation_id, content, files_metadata=None):
        from ee.falcon_ai.models import Message

        conversation = self._get_chat_conversation(conversation_id)
        if conversation is None:
            return None
        message = Message(
            conversation=conversation,
            role="user",
            content=content,
            files=files_metadata or [],
        )
        message.save()
        if files_metadata:
            from ee.falcon_ai.models import FalconFile

            attached_ids = [
                entry["id"]
                for entry in files_metadata
                if isinstance(entry, dict) and entry.get("id")
            ]
            if attached_ids:
                file_filters = {
                    "id__in": attached_ids,
                    "user": self.user,
                    "organization": conversation.organization,
                    "conversation__isnull": True,
                }
                if self.workspace is not None:
                    file_filters["workspace"] = self.workspace
                FalconFile.objects.filter(**file_filters).update(
                    conversation=conversation,
                    message=message,
                )
        return message

    @database_sync_to_async
    def _save_assistant_message(
        self, conversation_id, result, mode="", *, pending_updates=None
    ):
        from ee.falcon_ai.models import Message

        # Nothing is saved once a check on this socket has found the user's
        # access ended, also when that happened after the run's own check.
        if self._access_refused():
            return None
        from ee.falcon_ai.models import Conversation

        filters = self._conversation_filters(conversation_id)
        try:
            with transaction.atomic():
                # Locked so a rename cannot land between this read and the save.
                locked = Conversation.no_workspace_objects.select_for_update()
                conversation = locked.get(**filters)
                # Held until the answer commits: a change to the user's access
                # either committed before the read below or waits for it.
                self._lock_run_access_rows()
                if not self._detached_access_allowed_now() or self._access_refused():
                    return None
                message = Message(
                    id=result["id"],
                    conversation=conversation,
                    role="assistant",
                    content=result.get("content", ""),
                    thoughts=[],  # deprecated — tool calls are now first-class
                    tool_calls=result.get("tool_calls", []),
                    completion_card=result.get("completion_card"),
                    model_used=result.get("model_used", ""),
                    input_tokens=result.get("input_tokens", 0),
                    output_tokens=result.get("output_tokens", 0),
                )
                message.save()
                updates = dict(pending_updates or {})
                if "title" in updates and conversation.title != "New conversation":
                    # A rename made during the reply wins; the caller reads
                    # pending_updates to announce the title, so drop it there too.
                    updates.pop("title")
                    pending_updates.pop("title", None)
                if mode:
                    updates["mode"] = mode
                turn_tokens = result.get("input_tokens", 0) + result.get(
                    "output_tokens", 0
                )
                if turn_tokens > 0:
                    from django.db.models import F

                    updates["total_tokens"] = F("total_tokens") + turn_tokens
                if updates:
                    for field, value in updates.items():
                        setattr(conversation, field, value)
                    conversation.save(update_fields=[*updates, "updated_at"])
                return message
        except (Conversation.DoesNotExist, ValueError, ValidationError):
            return None
        except DatabaseError:
            logger.exception("falcon_ai_checked_answer_save_failed")
            return None

    @database_sync_to_async
    def _owns_conversation(self, conversation_id):
        """Whether this socket can still operate on the requested conversation."""
        return self._get_chat_conversation(conversation_id) is not None

    @database_sync_to_async
    def _get_conversation_and_history(self, conversation_id, user_message_id=None):
        conversation = self._get_chat_conversation(conversation_id)
        if conversation is None:
            return None, []
        return self._conversation_and_recent_messages(
            conversation, user_message_id=user_message_id
        )

    @database_sync_to_async
    def _get_run_conversation_and_history(self, conversation_id, user_message_id=None):
        from ee.falcon_ai.models import Conversation

        try:
            conversation = Conversation.no_workspace_objects.get(
                **self._conversation_filters(conversation_id)
            )
        except (Conversation.DoesNotExist, ValidationError, ValueError, TypeError):
            return None, []
        return self._conversation_and_recent_messages(
            conversation, user_message_id=user_message_id
        )

    @staticmethod
    def _conversation_and_recent_messages(conversation, user_message_id=None):
        # Get recent messages for context (last 30), include tool_calls and
        # attachment metadata so the agent remembers prior tools and files.
        prior_messages = conversation.messages.all()
        if user_message_id is not None:
            # The agent appends the current message with its attachment context.
            prior_messages = prior_messages.exclude(id=user_message_id)
        messages = list(
            prior_messages.order_by("-created_at", "-id").values(
                "role", "content", "tool_calls", "files"
            )[:30]
        )
        messages.reverse()  # Present the recent window in chronological order.
        return conversation, messages

    def _authorized_falcon_files(self, file_ids):
        """Return FalconFile rows the current user may access in this org/workspace."""
        from ee.falcon_ai.models import FalconFile

        org_id = getattr(self, "organization_id", None) or getattr(
            getattr(self, "organization", None), "id", None
        )
        if not file_ids or org_id is None:
            return FalconFile.objects.none()

        qs = FalconFile.objects.select_related("workspace").filter(
            id__in=file_ids,
            user=self.user,
            organization_id=org_id,
        )
        ws_id = getattr(self, "workspace_id", None) or getattr(
            getattr(self, "workspace", None), "id", None
        )
        if ws_id is not None:
            qs = qs.filter(workspace_id=ws_id)
        return qs

    @database_sync_to_async
    def _load_conversation_prior_file_ids(self, conversation_id, exclude_ids=None):
        """Collect file IDs referenced by earlier messages in this authorized conversation."""
        if not conversation_id:
            return []
        conversation = self._get_chat_conversation(conversation_id)
        if conversation is None:
            return []
        excluded = {str(fid) for fid in (exclude_ids or [])}
        seen = set()
        ordered_ids = []
        recent_files = (
            conversation.messages.filter(role="user")
            .order_by("-created_at")
            .values_list("files", flat=True)[:30]
        )
        for files_list in recent_files:
            if not isinstance(files_list, list):
                continue
            for entry in files_list:
                fid = entry.get("id") if isinstance(entry, dict) else None
                if fid and str(fid) not in excluded and str(fid) not in seen:
                    seen.add(str(fid))
                    ordered_ids.append(str(fid))
        return ordered_ids

    @database_sync_to_async
    def _update_conversation_tokens(self, conversation_id, turn_tokens):
        """Accumulate token usage on the conversation for compaction tracking."""
        from django.db.models import F

        conversation = self._get_chat_conversation(conversation_id)
        if conversation is not None:
            conversation.total_tokens = F("total_tokens") + turn_tokens
            conversation.save(update_fields=["total_tokens"])

    def _file_filters(self, file_ids):
        """Lookup filters for uploads this socket may attach.

        Same scope as a conversation: the socket's user and organization, and
        the socket's workspace when one was resolved. Any other id is skipped
        exactly like an unknown one.
        """
        filters = {
            "id__in": file_ids,
            "user": self.user,
            "organization": self.organization,
        }
        if self.workspace:
            filters["workspace"] = self.workspace
        return filters

    @staticmethod
    def _apply_file_notices(files_metadata, file_notices):
        """Attach per-file user-facing notice flags (skipped / load_error) to metadata."""
        if not file_notices:
            return files_metadata
        return [
            {**entry, **file_notices[entry["id"]]}
            if entry.get("id") in file_notices
            else entry
            for entry in files_metadata
        ]

    @database_sync_to_async
    def _get_files_metadata(self, file_ids):
        """Get file metadata for storing on messages (not content, just display info)."""
        files = [
            f
            for f in self._authorized_falcon_files(file_ids)
            if f.workspace is None or self.user.can_access_workspace(f.workspace)
        ]
        return [
            {
                "id": str(f.id),
                "name": f.name,
                "size": f.size,
                "content_type": f.content_type,
                "url": f"/falcon-ai/files/{f.id}/",
            }
            for f in files
        ]

    @staticmethod
    def _log_unreadable_attachment(falcon_file, exc):
        logger.warning(
            "falcon_attachment_unreadable",
            file_id=str(falcon_file.id),
            error_type=type(exc).__name__,
        )

    @staticmethod
    def _read_attachment(falcon_file, max_bytes, deadline=None):
        """The uploaded object as base64 text, or None when it cannot be read.

        Reads with the attachment storage client by the stored object key. The
        stored URL is the browser-facing one, which the server may not reach.
        At most max_bytes are read; a larger object counts as unreadable. When
        deadline (a time.monotonic() value) has passed, the read stops before
        the next request or chunk, so a slow body cannot keep the thread past
        its time; the socket timeout bounds the step in progress. Runs on the
        attachment executor and writes no shared state.
        """
        from tfc.utils.private_storage import get_private_object
        from tfc.utils.redaction import http_client_span_url_scope

        def check_deadline():
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("attachment read deadline passed")

        response = None
        try:
            check_deadline()
            # The object key is in the request path; keep it out of spans.
            with http_client_span_url_scope(redact_path=True):
                # Private bucket first, then the upload bucket for attachments
                # stored before the private bucket existed.
                response = get_private_object(
                    falcon_file.storage_key, client=_get_attachment_storage_client()
                )
            chunks = []
            total = 0
            while True:
                check_deadline()
                chunk = response.read(
                    min(_ATTACHMENT_READ_CHUNK_BYTES, max_bytes + 1 - total)
                )
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    raise AttachmentTooLarge()
            return base64.b64encode(b"".join(chunks)).decode("utf-8")
        except Exception as exc:  # noqa: BLE001 - any read failure is noted as an unreadable attachment
            FalconAIConsumer._log_unreadable_attachment(falcon_file, exc)
            return None
        finally:
            if response is not None:
                # Cleanup must not turn a finished read into a failed turn.
                try:
                    response.close()
                    response.release_conn()
                except Exception as exc:  # noqa: BLE001 - cleanup must not fail the turn
                    logger.debug(
                        "falcon_attachment_cleanup_failed",
                        file_id=str(falcon_file.id),
                        error_type=type(exc).__name__,
                    )

    def _get_socket_attachment_semaphore(
        self, loop: asyncio.AbstractEventLoop
    ) -> asyncio.Semaphore:
        sem_map: (
            weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]
            | None
        ) = getattr(self, "_socket_attachment_semaphores", None)
        if sem_map is None:
            sem_map = weakref.WeakKeyDictionary()
            self._socket_attachment_semaphores = sem_map
        sem = sem_map.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET)
            sem_map[loop] = sem
        return sem

    async def _await_attachment_read(self, falcon_file, deadline):
        """The image as base64 text, or None when the read fails or runs late.

        The read gets ATTACHMENT_READ_TIMEOUT_SECONDS once it starts, within
        the batch deadline. A read not started by the deadline never runs; one
        still running when its time is up finishes in the background, closes
        its response, and its result is discarded.
        """
        loop = asyncio.get_running_loop()
        socket_sem = self._get_socket_attachment_semaphore(loop)
        try:
            await asyncio.wait_for(
                socket_sem.acquire(), max(0.0, deadline - loop.time())
            )
        except TimeoutError as exc:
            self._log_unreadable_attachment(falcon_file, exc)
            return None

        org = getattr(self, "organization", None)
        org_key = str(
            getattr(org, "id", None)
            or getattr(falcon_file, "organization_id", "default")
        )
        org_sem = _get_org_attachment_semaphore(loop, org_key)
        try:
            await asyncio.wait_for(org_sem.acquire(), max(0.0, deadline - loop.time()))
        except TimeoutError as exc:
            socket_sem.release()
            self._log_unreadable_attachment(falcon_file, exc)
            return None
        except BaseException:
            socket_sem.release()
            raise

        started = loop.create_future()

        def read():
            try:
                loop.call_soon_threadsafe(_mark_started, started)
            except RuntimeError:
                # The waiting loop is gone; nobody will use this result.
                return None
            return self._read_attachment(
                falcon_file,
                falcon_file.size,
                deadline=time.monotonic() + ATTACHMENT_READ_TIMEOUT_SECONDS,
            )

        def _release_slots(_done_future):
            def _release():
                org_sem.release()
                socket_sem.release()

            try:
                loop.call_soon_threadsafe(_release)
            except RuntimeError:
                pass

        try:
            future = _ATTACHMENT_READ_EXECUTOR.submit(read)
        except BaseException:
            org_sem.release()
            socket_sem.release()
            raise
        future.add_done_callback(_release_slots)
        try:
            await asyncio.wait_for(started, max(0.0, deadline - loop.time()))
            timeout = min(
                ATTACHMENT_READ_TIMEOUT_SECONDS, max(0.0, deadline - loop.time())
            )
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout)
        except TimeoutError as exc:
            future.cancel()
            self._log_unreadable_attachment(falcon_file, exc)
            return None

    @database_sync_to_async
    def _get_attached_files(self, file_ids):
        """The attached uploads this socket may use."""
        return [
            f
            for f in self._authorized_falcon_files(file_ids)
            if f.workspace is None or self.user.can_access_workspace(f.workspace)
        ]

    async def _load_file_contents(self, file_ids, include_images=True, prior=False):
        """Load attached file contents for inclusion in LLM context.

        Returns a dict with 'text' (str) and 'images' (list of image content blocks).
        The lookup runs on the database executor. Images are read on the
        attachment executor within the per-message caps and deadlines.
        """
        if not file_ids:
            return {"text": "", "images": []}

        files = await self._get_attached_files(file_ids)

        # Pick the images to read, in order, within the per-message caps.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ATTACHMENT_LOAD_DEADLINE_SECONDS
        reads: dict[uuid.UUID, Awaitable[str | None]] = {}
        over_limit = set()
        image_bytes = 0
        if include_images:
            for f in files:
                if f.text_content or not (f.content_type or "").startswith("image/"):
                    continue
                if (
                    len(reads) >= MAX_IMAGES_PER_MESSAGE
                    or image_bytes + f.size > MAX_IMAGE_BYTES_PER_MESSAGE
                ):
                    over_limit.add(f.id)
                    continue
                image_bytes += f.size
                reads[f.id] = self._await_attachment_read(f, deadline)
        encoded = (
            dict(zip(reads, await asyncio.gather(*reads.values()), strict=True))
            if reads
            else {}
        )

        text_parts = []
        images = []
        file_notices: dict[str, dict[str, bool]] = {}
        label = (
            "Previously attached file in this conversation"
            if prior
            else "Attached file"
        )

        for f in files:
            if f.text_content:
                text_parts.append(
                    f"[{label}: {f.name} ({f.content_type}, {f.size} bytes)]\n"
                    f"```\n{f.text_content[:20000]}\n```"
                )
            elif f.id in over_limit:
                file_notices[str(f.id)] = {"skipped": True}
                text_parts.append(
                    f"[Attachment {f.name} skipped: over the attachment limit "
                    "for one message]"
                )
            elif f.id in encoded:
                img_b64 = encoded[f.id]
                if img_b64 is None:
                    file_notices[str(f.id)] = {"load_error": True}
                    text_parts.append(f"[Attachment {f.name} could not be loaded]")
                else:
                    images.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": f.content_type,
                                "data": img_b64,
                            },
                        }
                    )
                    text_parts.append(f"[Attached image: {f.name}]")
            else:
                text_parts.append(
                    f"[{label}: {f.name} ({f.content_type}, {f.size} bytes)] "
                    f"— Binary file, content not readable as text. URL: /falcon-ai/files/{f.id}/"
                )

        result: dict[str, object] = {"text": "\n\n".join(text_parts), "images": images}
        if file_notices:
            result["file_notices"] = file_notices
        return result

    @database_sync_to_async
    def _update_conversation_mode(self, conversation_id, mode):
        conversation = self._get_chat_conversation(conversation_id)
        if conversation is not None:
            conversation.mode = mode
            conversation.save(update_fields=["mode", "updated_at"])

    def _emit_chat_usage(
        self,
        input_tokens: int,
        output_tokens: int,
        model_used: str,
        conversation_id: str,
        gateway_cost_usd: float = 0,
        *,
        event_id: str | None = None,
    ) -> None:
        """Calculate and emit an AI credit usage event for a Falcon AI turn.

        Looks up per-token pricing from AVAILABLE_MODELS via calculate_total_cost(),
        then applies the platform markup via calculate_ai_credits().
        """
        if not self.organization_id:
            return
        if not (input_tokens or output_tokens or gateway_cost_usd):
            return
        try:
            from agentic_eval.core_evals.fi_utils.token_count_helper import (
                calculate_total_cost,
            )
            from agentic_eval.core_evals.run_prompt.model_pricing import (
                platform_model_cost,
            )

            cost_result = calculate_total_cost(
                model_used,
                {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
            )
            gateway_cost_usd = float(gateway_cost_usd or 0)
            catalog_cost = cost_result.get("total_cost")
            if gateway_cost_usd > 0:
                actual_cost_usd = gateway_cost_usd
                pricing_source = "gateway"
            elif catalog_cost is not None:
                actual_cost_usd = float(catalog_cost)
                pricing_source = cost_result.get("pricing_source", "")
            else:
                # Fail-closed conservative ceiling for unknown models so Falcon AI
                # turns are never silently dropped on InvalidOperation(Decimal(None)).
                actual_cost_usd = (
                    input_tokens * 5.0 + output_tokens * 15.0
                ) / 1_000_000.0
                pricing_source = "unknown_ceiling"
                logger.warning(
                    "falcon_ai_unknown_model_pricing_fallback",
                    model=model_used,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    fallback_cost_usd=actual_cost_usd,
                )
            # Gateway and catalogue give today's price; PLATFORM_AI_PRICES_AT may
            # hold ours.
            actual_cost_usd = platform_model_cost(model_used, actual_cost_usd)

            config = BillingConfig.get()
            credits = config.calculate_ai_credits(actual_cost_usd)
            total_tokens = input_tokens + output_tokens

            event_kwargs: dict[str, Any] = {}
            if event_id is not None:
                event_kwargs["event_id"] = str(event_id)
            emit(
                UsageEvent(
                    **event_kwargs,
                    org_id=self.organization_id,
                    event_type=BillingEventType.FALCON_AI_CHAT,
                    amount=credits,
                    properties={
                        "source": "falcon_ai",
                        "source_id": conversation_id,
                        "model_used": model_used,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "prompt_tokens": input_tokens,
                        "completion_tokens": output_tokens,
                        "total_tokens": total_tokens,
                        "raw_cost_usd": str(actual_cost_usd),
                        "gateway_cost_usd": str(gateway_cost_usd),
                        "pricing_source": pricing_source,
                    },
                )
            )
        except Exception:
            logger.exception(
                "falcon_ai_usage_emit_failed",
                org_id=self.organization_id,
                conversation_id=conversation_id,
            )

    def _emit_chat_usage_from_cost(
        self,
        cost_usd: float,
        model_used: str,
        conversation_id: str,
        *,
        event_id: str | None = None,
    ) -> None:
        """Emit an AI credit usage event from a pre-computed USD cost.

        Used by the cluster-RCA agent which accumulates cost from gateway
        headers directly rather than tracking per-token counts.
        """
        if not self.organization_id or cost_usd <= 0:
            return
        try:
            config = BillingConfig.get()
            credits = config.calculate_ai_credits(cost_usd)

            event_kwargs: dict[str, Any] = {}
            if event_id is not None:
                event_kwargs["event_id"] = str(event_id)
            emit(
                UsageEvent(
                    **event_kwargs,
                    org_id=self.organization_id,
                    event_type=BillingEventType.FALCON_AI_CHAT,
                    amount=credits,
                    properties={
                        "source": "falcon_ai",
                        "source_id": conversation_id,
                        "model_used": model_used,
                        "raw_cost_usd": str(cost_usd),
                        "pricing_source": "gateway_header",
                    },
                )
            )
        except Exception:
            logger.exception(
                "falcon_ai_usage_from_cost_emit_failed",
                org_id=self.organization_id,
                conversation_id=conversation_id,
            )

    @database_sync_to_async
    def _update_message_feedback(self, message_id, feedback):
        """Set feedback on one of this user's messages.

        Same scope as the REST feedback endpoint: the user's own conversation
        in this organization, and in the socket's workspace when one was
        resolved.
        """
        from ee.falcon_ai._compat import workspace_scope_q
        from ee.falcon_ai.models import Message

        # An empty landing is not an unscoped feedback capability.
        if self.workspace is None:
            return False
        try:
            message = Message.no_workspace_objects.select_related(
                "conversation__workspace"
            ).get(
                workspace_scope_q(self.workspace, "conversation__workspace"),
                id=message_id,
                conversation__user=self.user,
                conversation__organization=self.organization,
            )
            # The socket gate ran before this lookup; membership or the target
            # workspace may have changed since. Revalidate the resource itself.
            if not self._has_live_chat_access(
                message.conversation.workspace or self.workspace
            ):
                return False
            message.feedback = feedback
            message.save(update_fields=["feedback", "updated_at"])
            return True
        except (Message.DoesNotExist, ValidationError, ValueError, TypeError):
            return False


_DEFAULT_GET_CONVERSATION_AND_HISTORY = FalconAIConsumer.__dict__[
    "_get_conversation_and_history"
]
