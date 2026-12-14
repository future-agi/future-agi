import asyncio
import base64
import threading
import time
import uuid
import weakref
from collections.abc import Awaitable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs

import structlog
from asgiref.sync import sync_to_async
from channels.db import database_sync_to_async
from channels.exceptions import StopConsumer
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.core.exceptions import ValidationError

from ai_tools.base import ToolContext
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.stream_buffer import StreamBuffer
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.schemas.events import UsageEvent
from ee.usage.services.config import BillingConfig
from ee.usage.services.emitter import emit
from ee.usage.services.metering import check_usage
from sockets.membership import (
    MEMBERSHIP_CLOSE_CODE,
    MembershipSocketGuard,
    user_socket_group,
)
from sockets.org_scope import membership_organization
from sockets.saml_guard import SamlSocketGuard
from tfc.ee_gating import (
    EEFeature,
    FeatureUnavailable,
    check_ee_feature,
    entitlements_unavailable,
)

logger = structlog.get_logger(__name__)
_URL_FETCH_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="falcon-url")

# Attachment limits for one chat message.
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_IMAGES_PER_MESSAGE = 10
MAX_IMAGE_BYTES_PER_MESSAGE = 20 * 1024 * 1024
# Seconds one image read may take once started, and the whole attachment load.
ATTACHMENT_READ_TIMEOUT_SECONDS = 10
ATTACHMENT_LOAD_DEADLINE_SECONDS = 20
_ATTACHMENT_READ_CHUNK_BYTES = 64 * 1024
# Bounded global pool plus per-organization concurrency cap so slow reads for
# one organization cannot exhaust the pool for other organizations.
ATTACHMENT_READ_MAX_WORKERS = 16
MAX_CONCURRENT_ATTACHMENT_READS_PER_ORG = 4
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

_INVALID_FRAME_ERROR = {"type": "error", "data": {"error": "Invalid message"}}


class FalconAIConsumer(AsyncJsonWebsocketConsumer):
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
        self.organization_id = None
        self._message_timestamps = []  # For rate limiting
        self._rate_limit = 10  # max messages per window
        self._rate_window = 60  # seconds
        self.user_group_name = None
        # Set once a close has been sent, so the error guard does not send a
        # second one.
        self._close_sent = False
        # Set when connect() refuses the socket. A refused socket is accepted
        # only to deliver its close code; no frame on it is processed.
        self._refused = False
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
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            await self._refuse(UNAUTHENTICATED_CLOSE_CODE, "unauthenticated")
            return

        self.user = user
        if not await self._guard.ensure_live(inbound=True):
            return

        # Parse workspace_id from query string FIRST — it determines the org
        params = parse_qs(
            self.scope.get("query_string", b"").decode("utf-8", errors="replace")
        )
        self.workspace_id = params.get("workspace_id", [None])[0]

        # Resolve organization: prefer workspace_id (accurate), fall back to membership
        resolved_at = time.monotonic()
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
        auth_scope = self.scope.get("auth_scope")
        if auth_scope is not None and str(self.organization.id) != str(
            auth_scope.org_id
        ):
            await self._refuse(
                ORGANIZATION_SCOPE_CLOSE_CODE, "organization_scope_mismatch"
            )
            return
        self.organization_id = str(self.organization.id)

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
        self.workspace = await self._get_workspace()
        if self.workspace is None and not await self._has_global_workspace_access():
            await self._refuse(WORKSPACE_ACCESS_CLOSE_CODE, "no_workspace_access")
            return

        # The per-user group lets membership changes close this socket.
        self.user_group_name = user_socket_group(self.user.id)
        await self.channel_layer.group_add(self.user_group_name, self.channel_name)
        self._membership.mark_validated(resolved_at)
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
        if not await self._ensure_member():
            return
        msg_type = content.get("type")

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
            await self._handle_stop()
        elif msg_type == "feedback":
            await self._handle_feedback(content)
        elif msg_type == "reconnect":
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

    async def _handle_chat(self, content):
        # Workspace access was checked at connect; it can be revoked since.
        # Check it again before any lookup, fetch, write or agent run.
        if await self._close_if_workspace_unavailable():
            return

        conversation_id = content.get("conversation_id")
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
        file_ids = content.get("file_ids", [])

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
                    logger.warning("unknown_slash_command", slug=slug)

        # Every error below carries conversation_id: clients route inbound frames
        # by it, so an untagged error matches no handler and is dropped. The run
        # then sits in its loading state forever instead of reporting what went
        # wrong — the failure is delivered to nobody.
        # The attachment list is checked before any lookup or storage read.
        file_ids, file_ids_error = _normalize_file_ids(file_ids)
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

        # Load attached file contents — kept separate from visible message
        file_context = ""
        file_images = []
        files_metadata = []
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

        # Fetch URLs from message
        url_context = ""
        if message_content:
            try:
                from ee.falcon_ai.url_fetcher import (
                    extract_urls,
                    fetch_urls_from_message,
                )

                # This path does DNS/HTTP and in-memory text parsing only, not
                # ORM work. Keep it off both the database and model-stream pools.
                if extract_urls(message_content):
                    url_context = await sync_to_async(
                        fetch_urls_from_message,
                        thread_sensitive=False,
                        executor=_URL_FETCH_EXECUTOR,
                    )(message_content)
            except Exception as e:
                logger.warning("url_fetch_error", error=str(e))

        # Combine file context and URL context
        combined_context = "\n\n".join(filter(None, [file_context, url_context]))

        # Save user message to DB (clean message + file metadata, no file content dump)
        user_message = await self._save_user_message(
            conversation_id, message_content, files_metadata
        )
        if user_message is None:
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
        task = asyncio.create_task(coroutine)
        self._agent_task = task
        self._agent_runs.add(task)
        task.add_done_callback(self._agent_run_finished)
        return task

    def _agent_run_finished(self, task):
        self._agent_runs.discard(task)
        if self._agent_task is task:
            self._agent_task = None

    async def _handle_stop(self):
        if self._agent_task and not self._agent_task.done():
            await self._cancel_agent_task()
            await self.send_json({"type": "stopped"})

    @staticmethod
    def _request_agent_cancel(task):
        """Ask a run to stop; return whether it was still running."""

        if task is None or task.done():
            return False
        # Request cancellation once: a second request would interrupt the
        # run's own cleanup (partial save, usage, stream status).
        if not task.cancelling():
            # A cluster-RCA run executes in a non-cancellable worker thread that
            # keeps calling the LLM after the coroutine unwinds. The bridge stashes
            # a threading.Event on the task; set it so the agent loop stops
            # cooperatively and returns its partial result (with accumulated cost,
            # which the bridge then bills from the thread). Set before cancel so the
            # worker observes it; harmless no-op for non-RCA runs.
            rca_stop_event = getattr(task, "_rca_stop_event", None)
            if rca_stop_event is not None:
                rca_stop_event.set()
            task.cancel()
        return True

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

    async def _ensure_member(self, *, force=False):
        """Whether this socket may still act for its organization.

        A socket whose membership ended is closed and its agent run stopped.
        """

        if await self._membership.ensure_member(force=force):
            return True
        if self._membership.closed:
            await self._stop_all_agent_runs()
        return False

    async def _stop_all_agent_runs(self):
        current = asyncio.current_task()
        runs = [
            task
            for task in self._agent_runs
            if task is not current and self._request_agent_cancel(task)
        ]
        if current in self._agent_runs:
            # The calling run stops at its next await.
            self._request_agent_cancel(current)
        if runs:
            # Every run is asked to stop before any cleanup is awaited, so none
            # keeps working while another saves its partial result. wait() does
            # not cancel the runs again if this caller is itself cancelled.
            await asyncio.wait(runs)

    async def _ensure_live(self, *, inbound):
        """Whether the sign-in behind this socket is still valid.

        A refused sign-in also stops the socket's agent runs: once the socket
        is closed they would no longer hear about membership changes.
        """

        if await self._guard.ensure_live(inbound=inbound):
            return True
        if self._guard.revoked:
            await self._stop_all_agent_runs()
        return False

    async def _on_saml_revoked(self):
        """The guard refused the sign-in, possibly from its window timer with
        no frame in flight: stop every run now, as ``_ensure_live`` does."""

        await self._stop_all_agent_runs()

    async def membership_changed(self, event):
        """Revalidate now; one of this user's memberships has changed."""

        organization_id = event.get("organization_id")
        if organization_id is not None and organization_id != self.organization_id:
            return
        self._guard.expire()
        await self._ensure_member(force=True)

    async def _handle_feedback(self, content):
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
        conversation_id = content.get("conversation_id")
        if not conversation_id:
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

        stream_buffer = StreamBuffer(conversation_id)
        status = await database_sync_to_async(stream_buffer.get_status)()

        if not status:
            # No active or recent stream — nothing to replay
            await self.send_json(
                {"type": "reconnect_status", "data": {"status": "none"}}
            )
            return

        # Get all buffered events for replay
        events = await database_sync_to_async(stream_buffer.get_all_events)()

        await self.send_json(
            {
                "type": "reconnect_status",
                "data": {"status": status, "event_count": len(events)},
            }
        )

        # Replay every event — the frontend handlers (text_delta, tool_call_start, etc.)
        # work identically for replayed events
        for event in events:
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
    ):
        # Set up Redis stream buffer for reconnection support
        stream_buffer = StreamBuffer(conversation_id)
        await database_sync_to_async(stream_buffer.clear)()
        await database_sync_to_async(stream_buffer.set_status)("running")

        async def buffered_send(event):
            """Send to WebSocket AND buffer in Redis for reconnection."""
            # Tag every event with conversation_id so frontend can filter
            if (
                isinstance(event, dict)
                and "data" in event
                and isinstance(event["data"], dict)
            ):
                event["data"]["conversation_id"] = str(conversation_id)
            await self.send_json(event)
            await database_sync_to_async(stream_buffer.append_event)(event)

        async def live_only_send(event):
            """Send to this WebSocket only; never buffered for replay."""
            if (
                isinstance(event, dict)
                and "data" in event
                and isinstance(event["data"], dict)
            ):
                event["data"]["conversation_id"] = str(conversation_id)
            await self.send_json(event)

        agent = None
        try:
            # Build ToolContext
            tool_context = ToolContext(
                user=self.user,
                organization=self.organization,
                workspace=self.workspace,
            )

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
                )
                # Same workspace scope as the skills REST endpoints.
                if self.workspace:
                    skills = skills.filter(models_workspace_filter(self.workspace))
                skill = await database_sync_to_async(skills.first)()

            # If files attached, combine user message + file content for the agent
            # (file content goes to LLM but is NOT saved in the message DB)
            agent_message = user_message_content
            if file_context:
                agent_message = f"{user_message_content}\n\n{file_context}"

            # Get conversation and history
            conversation, history = await self._get_conversation_and_history(
                conversation_id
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

            # Create AgentLoop instance. Each tool call re-checks the socket's
            # workspace: it can be deleted, or access lost, during a turn.
            agent = AgentLoop(
                tool_context=tool_context,
                conversation=conversation,
                workspace_check=self._workspace_still_allowed,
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
                            "conversation_id": conversation_id,
                        },
                    }
                )
                await database_sync_to_async(stream_buffer.set_status)("error")
                return

            # Run agent with buffered_send so events go to both WS and Redis.
            # One-time tool output (a new credential) goes to this socket only.
            result = await agent.run(
                user_message=agent_message,
                history_messages=history,
                send_callback=buffered_send,
                context_page=context_page,
                context_info=context_info or {},
                file_images=file_images or [],
                skill=skill,
                one_time_callback=live_only_send,
            )

            # Save assistant message to DB (includes mode update in same transaction)
            mode = result.get("mode", "")
            await self._save_assistant_message(conversation_id, result, mode=mode)

            # Emit usage event for AI credit billing.
            # The cluster-RCA agent tracks cost directly from gateway headers
            # (no per-token pricing model); use the pre-computed cost_usd when
            # present, otherwise fall through to the token-based path.
            raw_cost_usd = result.get("cost_usd", 0)
            if raw_cost_usd and raw_cost_usd > 0:
                await database_sync_to_async(self._emit_chat_usage_from_cost)(
                    raw_cost_usd,
                    result.get("model_used", ""),
                    str(conversation_id),
                )
            else:
                await database_sync_to_async(self._emit_chat_usage)(
                    result.get("input_tokens", 0),
                    result.get("output_tokens", 0),
                    result.get("model_used", ""),
                    str(conversation_id),
                    getattr(agent.llm_client, "_gateway_cost", 0),
                )

            # Update conversation total_tokens for compaction tracking
            turn_tokens = result.get("input_tokens", 0) + result.get("output_tokens", 0)
            if turn_tokens > 0:
                await self._update_conversation_tokens(conversation_id, turn_tokens)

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
            if agent.workspace_ended is True:
                await self._close_for_unavailable_workspace_from_run()

        except asyncio.CancelledError:
            # User clicked Stop — save partial response if any
            logger.info("falcon_ai_agent_cancelled", conversation_id=conversation_id)
            if agent and agent.partial_content:
                partial_result = {
                    "id": agent.assistant_message_id or str(uuid.uuid4()),
                    "content": agent.partial_content,
                    "tool_calls": agent.partial_tool_calls or [],
                    "completion_card": None,
                    "model_used": "",
                    "mode": agent.mode,
                    "input_tokens": agent.total_input_tokens,
                    "output_tokens": agent.total_output_tokens,
                }
                try:
                    await self._save_assistant_message(
                        conversation_id, partial_result, mode=agent.mode
                    )
                except Exception:
                    logger.warning("Failed to save partial response on cancel")
                # Emit usage for tokens consumed before cancellation
                if agent.total_input_tokens or agent.total_output_tokens:
                    await database_sync_to_async(self._emit_chat_usage)(
                        agent.total_input_tokens,
                        agent.total_output_tokens,
                        "",
                        str(conversation_id),
                        getattr(agent.llm_client, "_gateway_cost", 0),
                    )
            await database_sync_to_async(stream_buffer.set_status)("cancelled")
            return
        except Exception as e:
            logger.exception("falcon_ai_agent_error", error=str(e))
            await database_sync_to_async(stream_buffer.set_status)("error")
            try:
                await self.send_json(
                    {
                        "type": "error",
                        "data": {
                            "error": f"Agent error: {str(e)}",
                            "conversation_id": conversation_id,
                        },
                    }
                )
            except Exception:
                pass

    async def disconnect(self, close_code):
        self._guard.stop()
        logger.info(
            "falcon_ai_ws_disconnected",
            user_id=str(self.user.id) if self.user else None,
            close_code=close_code,
        )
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

    async def send_json(self, content, close=False):
        if not await self._ensure_live(inbound=False):
            return
        if not await self._ensure_member():
            return
        try:
            await super().send_json(content, close=close)
        except Exception as e:
            logger.warning(
                f"Failed to send WebSocket message (connection likely closed): {e}"
            )

    # ---- Database helpers (all use @database_sync_to_async) ----

    @database_sync_to_async
    def _get_organization(self):
        try:
            # A removed member's retained legacy FK must not reopen the
            # former organization; see sockets.org_scope.
            return membership_organization(self.user)
        except Exception:
            return None

    @database_sync_to_async
    def _get_organization_from_workspace(self, workspace_id):
        """Resolve organization from workspace_id, verifying user membership."""
        from accounts.models import Workspace
        from accounts.models.organization_membership import OrganizationMembership

        try:
            workspace = Workspace.objects.select_related("organization").get(
                id=workspace_id, is_active=True
            )
            has_access = OrganizationMembership.objects.filter(
                user=self.user,
                organization=workspace.organization,
                is_active=True,
            ).exists()
            if has_access:
                return workspace.organization
            return None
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
        from accounts.models.workspace import WorkspaceMembership

        user = self.user
        if user is None or not self.organization_id:
            return None

        # Prefer workspace_id from query params
        if self.workspace_id:
            try:
                workspace = Workspace.objects.get(
                    id=self.workspace_id,
                    organization_id=self.organization_id,
                    is_active=True,
                )
                if user.can_access_workspace(workspace):
                    return workspace
            except (Workspace.DoesNotExist, ValueError, ValidationError):
                pass

        # Fallback to user.config
        user_config = getattr(user, "config", {}) or {}
        preferred_workspace_id = user_config.get(
            "currentWorkspaceId"
        ) or user_config.get("defaultWorkspaceId")

        if preferred_workspace_id:
            try:
                workspace = Workspace.objects.get(
                    id=preferred_workspace_id,
                    organization_id=self.organization_id,
                    is_active=True,
                )
                if user.can_access_workspace(workspace):
                    return workspace
            except (Workspace.DoesNotExist, ValueError, ValidationError):
                pass

        # Fallback to the default workspace, when the user can access it
        default_workspace = Workspace.objects.filter(
            organization_id=self.organization_id, is_default=True, is_active=True
        ).first()
        if default_workspace and user.can_access_workspace(default_workspace):
            return default_workspace

        # Fallback to a workspace the user is a member of in this organization
        membership = (
            WorkspaceMembership.no_workspace_objects.filter(
                user=user,
                workspace__organization_id=self.organization_id,
                workspace__is_active=True,
                workspace__deleted=False,
                is_active=True,
            )
            .select_related("workspace")
            .order_by("created_at", "id")
            .first()
        )
        if membership and user.can_access_workspace(membership.workspace):
            return membership.workspace
        return None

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
        """Whether the user can still use this socket's workspace.

        The workspace is read again: the socket holds the row loaded at
        connect, and deleting a workspace only marks it inactive. An
        organization-wide role would still pass ``can_access_workspace`` on
        that stale row, so a deleted workspace is refused here, as the REST
        workspace resolver refuses it.
        """
        from accounts.models import Workspace

        user = self.user
        if user is None or self.organization is None:
            return False
        if self.workspace is None:
            allowed: bool = user.has_global_workspace_access(self.organization)
            return allowed
        try:
            live = Workspace.no_workspace_objects.filter(
                id=self.workspace.id,
                organization_id=self.organization.id,
                is_active=True,
            ).first()
        except (ValueError, ValidationError):
            return False
        if live is None:
            return False
        allowed = user.can_access_workspace(live)
        return allowed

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

    @database_sync_to_async
    def _owns_conversation(self, conversation_id):
        """Whether this socket's user owns the conversation.

        Matches the stream-status endpoint: same user and organization, and
        the socket's workspace when one was resolved.
        """
        from ee.falcon_ai.models import Conversation

        filters = self._conversation_filters(conversation_id)
        try:
            return Conversation.no_workspace_objects.filter(**filters).exists()
        except (ValueError, ValidationError):
            return False

    @database_sync_to_async
    def _save_user_message(self, conversation_id, content, files_metadata=None):
        from ee.falcon_ai.models import Conversation, Message

        filters = self._conversation_filters(conversation_id)
        try:
            conversation = Conversation.no_workspace_objects.get(**filters)
            message = Message(
                conversation=conversation,
                role="user",
                content=content,
                files=files_metadata or [],
            )
            message.save()
            return message
        # A malformed id is answered like an unknown conversation.
        except (Conversation.DoesNotExist, ValueError, ValidationError):
            return None

    @database_sync_to_async
    def _save_assistant_message(self, conversation_id, result, mode=""):
        from django.db import transaction

        from ee.falcon_ai.models import Conversation, Message

        filters = self._conversation_filters(conversation_id)
        try:
            with transaction.atomic():
                conversation = Conversation.no_workspace_objects.get(**filters)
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
                if mode:
                    conversation.mode = mode
                    conversation.save(update_fields=["mode", "updated_at"])
                return message
        except Conversation.DoesNotExist:
            return None

    @database_sync_to_async
    def _get_conversation_and_history(self, conversation_id):
        from ee.falcon_ai.models import Conversation

        filters = self._conversation_filters(conversation_id)
        try:
            conversation = Conversation.no_workspace_objects.get(**filters)
            # Get recent messages for context (last 30), include tool_calls
            # so the agent remembers what tools it used in previous turns
            messages = list(
                conversation.messages.order_by("created_at").values(
                    "role", "content", "tool_calls"
                )[:30]
            )
            return conversation, messages
        except Conversation.DoesNotExist:
            return None, []

    @database_sync_to_async
    def _update_conversation_tokens(self, conversation_id, turn_tokens):
        """Accumulate token usage on the conversation for compaction tracking."""
        from django.db.models import F

        from ee.falcon_ai.models import Conversation

        filters = self._conversation_filters(conversation_id)
        Conversation.no_workspace_objects.filter(**filters).update(
            total_tokens=F("total_tokens") + turn_tokens
        )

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
        from ee.falcon_ai.models import FalconFile

        files = FalconFile.objects.filter(**self._file_filters(file_ids))
        return [
            {
                "id": str(f.id),
                "name": f.name,
                "size": f.size,
                "content_type": f.content_type,
                "url": f.storage_url,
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
        from tfc.settings.settings import UPLOAD_BUCKET_NAME

        def check_deadline():
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("attachment read deadline passed")

        response = None
        try:
            check_deadline()
            response = _get_attachment_storage_client().get_object(
                UPLOAD_BUCKET_NAME, falcon_file.storage_key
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

    async def _await_attachment_read(self, falcon_file, deadline):
        """The image as base64 text, or None when the read fails or runs late.

        The read gets ATTACHMENT_READ_TIMEOUT_SECONDS once it starts, within
        the batch deadline. A read not started by the deadline never runs; one
        still running when its time is up finishes in the background, closes
        its response, and its result is discarded.
        """
        loop = asyncio.get_running_loop()
        org = getattr(self, "organization", None)
        org_key = str(
            getattr(org, "id", None)
            or getattr(falcon_file, "organization_id", "default")
        )
        org_sem = _get_org_attachment_semaphore(loop, org_key)
        try:
            await asyncio.wait_for(org_sem.acquire(), max(0.0, deadline - loop.time()))
        except TimeoutError as exc:
            self._log_unreadable_attachment(falcon_file, exc)
            return None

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

        def _release_slot(_done_future):
            try:
                loop.call_soon_threadsafe(org_sem.release)
            except RuntimeError:
                pass

        try:
            future = _ATTACHMENT_READ_EXECUTOR.submit(read)
        except Exception:
            org_sem.release()
            raise
        future.add_done_callback(_release_slot)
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
        from ee.falcon_ai.models import FalconFile

        return list(FalconFile.objects.filter(**self._file_filters(file_ids)))

    async def _load_file_contents(self, file_ids):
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
        encoded = dict(zip(reads, await asyncio.gather(*reads.values()), strict=True))

        text_parts = []
        images = []
        file_notices: dict[str, dict[str, bool]] = {}

        for f in files:
            if f.text_content:
                text_parts.append(
                    f"[Attached file: {f.name} ({f.content_type}, {f.size} bytes)]\n"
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
                    f"[Attached file: {f.name} ({f.content_type}, {f.size} bytes)] "
                    f"— Binary file, content not readable as text. URL: {f.storage_url}"
                )

        result: dict[str, object] = {"text": "\n\n".join(text_parts), "images": images}
        if file_notices:
            result["file_notices"] = file_notices
        return result

    @database_sync_to_async
    def _update_conversation_mode(self, conversation_id, mode):
        from ee.falcon_ai.models import Conversation

        filters = self._conversation_filters(conversation_id)
        try:
            conversation = Conversation.no_workspace_objects.get(**filters)
            conversation.mode = mode
            conversation.save(update_fields=["mode", "updated_at"])
        except Conversation.DoesNotExist:
            pass

    def _emit_chat_usage(
        self,
        input_tokens: int,
        output_tokens: int,
        model_used: str,
        conversation_id: str,
        gateway_cost_usd: float = 0,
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

            cost_result = calculate_total_cost(
                model_used,
                {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
            )
            gateway_cost_usd = float(gateway_cost_usd or 0)
            actual_cost_usd = (
                gateway_cost_usd if gateway_cost_usd > 0 else cost_result["total_cost"]
            )
            pricing_source = (
                "gateway"
                if gateway_cost_usd > 0
                else cost_result.get("pricing_source", "")
            )

            config = BillingConfig.get()
            credits = config.calculate_ai_credits(actual_cost_usd)
            total_tokens = input_tokens + output_tokens

            emit(
                UsageEvent(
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

            emit(
                UsageEvent(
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
        from ee.falcon_ai.models import Message

        filters = {
            "id": message_id,
            "conversation__user": self.user,
            "conversation__organization": self.organization,
        }
        if self.workspace:
            filters["conversation__workspace"] = self.workspace
        try:
            message = Message.no_workspace_objects.select_related("conversation").get(
                **filters
            )
            message.feedback = feedback
            message.save(update_fields=["feedback", "updated_at"])
            return True
        # A malformed id is answered like an unknown message.
        except (Message.DoesNotExist, ValueError, ValidationError):
            return False
