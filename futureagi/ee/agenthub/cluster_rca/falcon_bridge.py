"""Bridge that runs the cluster-RCA agent inside Falcon's async chat loop.

Falcon's ``AgentLoop.run`` delegates here when the active skill is ``cluster-rca``
on the first turn of a conversation. We run the (synchronous) ``ClusterAnalysisAgent``
in a thread, marshal its ``on_event`` callbacks back onto the event loop, and emit
them as WebSocket frames the Analyze tab understands. When the run finishes we
persist the synthesis onto the cluster (the cached headline) and return an
assistant-message dict whose ``content`` is the synthesis — that becomes the seed
context Falcon answers follow-ups against.

This is the ONLY new code in Falcon's agent path: a thin adapter, not a second
agent loop. The investigation logic, tools, and prompt all stay in
``ee.agenthub.cluster_rca``.
"""

from __future__ import annotations

import asyncio
import threading
import uuid as _uuid
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, cast

import structlog
from asgiref.sync import sync_to_async
from django.db import DatabaseError, close_old_connections, transaction

from ee.agenthub.cluster_rca.tools import TERMINAL_TOOL_NAME
from ee.agenthub.cluster_rca.types import (
    RcaErrorEvent,
    RcaReasoningEvent,
    RcaStatusEvent,
    RcaStepResultEvent,
    RcaStepStartEvent,
    RcaSynthesisEvent,
)
from evaluations.usage_step import single_run_event_id

logger = structlog.get_logger(__name__)

SendCallback = Callable[[dict], Awaitable[None]]
# Whether the run may no longer store its result. Called from the worker
# thread; the consumer registers one on each run's task (see
# ``FalconAIConsumer._worker_access_refused``).
AccessRefused = Callable[[], bool]

# Sentinel pushed onto the event queue when the worker thread is done.
_DONE = object()

# How often a worker waiting for its step's check looks again at whether the
# run was stopped or its stream ended. The check's own result wakes it at once.
_STEP_CHECK_POLL_SECONDS = 0.2

# Same text Falcon's own loop gives a tool call once the workspace can no
# longer be used.
_WORKSPACE_REFUSAL = "Access denied to this workspace"
_WORKSPACE_CHECK_FAILED = "Could not verify workspace access. Please try again."
_WRITE_REFUSAL = "You need edit access to this workspace to analyse this issue."
# How long the worker thread waits for the socket's workspace check.
_WORKSPACE_CHECK_TIMEOUT_S = 30.0


def _resolve_cluster(
    organization: Any, workspace: Any, label: str, project_id: str | None
):
    """Resolve a cluster CharField label (e.g. "C01") to (uuid, project_uuid,
    error_count) within the caller's org/workspace scope. Returns None if the
    label can't be resolved — caller falls through to normal Falcon."""
    from tracer.models.project import Project
    from tracer.models.trace_error_analysis import TraceErrorGroup

    if not organization:
        return None
    proj_qs = Project.objects.filter(organization_id=organization.id)
    if workspace is not None:
        proj_qs = proj_qs.filter(workspace_id=workspace.id)
    accessible = list(proj_qs.values_list("id", flat=True))
    if not accessible:
        return None

    qs = TraceErrorGroup.objects.filter(
        cluster_id=label, project_id__in=accessible, deleted=False
    )
    if project_id:
        qs = qs.filter(project_id=project_id)
    cluster = qs.only("id", "project_id", "error_count").first()
    if cluster is None:
        return None
    return str(cluster.id), str(cluster.project_id), int(cluster.error_count or 0)


def _access_has_ended(
    access_ended: threading.Event | None,
    access_refused: AccessRefused | None,
) -> bool:
    """Whether the run may no longer store its result.

    True once the consumer has stopped the run because access ended or could
    not be confirmed (``access_ended``), or once ``access_refused`` reports a
    refusal: one the consumer has recorded for the socket, also after an
    explicit Stop ended the run's task and before the refusal stopped the run,
    or one found by reading access afresh. A check that fails counts as a
    refusal and is retained for the coroutine even if a later read succeeds.
    """
    if access_ended is not None and access_ended.is_set():
        return True
    if access_refused is None:
        return False
    try:
        refused = access_refused()
    except Exception:
        logger.exception("cluster_rca_bridge_access_check_failed")
        refused = True
    if refused and access_ended is not None:
        access_ended.set()
    return refused


def _allows_linked_issue_comment(tool_context: Any) -> bool:
    """Whether this run may post its RCA to a linked Linear issue.

    Support sessions may investigate a cluster, but must not trigger external
    Linear writes. A ``ToolContext`` whose ``support_session`` flag is left
    ``None`` (unknown) also fails closed, matching ``refuse_support_session``.
    """
    return getattr(tool_context, "support_session", False) is False


def _org_wide_access(user: Any, organization: Any) -> bool:
    """Active org membership with Admin/Owner reach over every workspace."""
    from ee.falcon_ai._compat import acts_in_organization

    if user is None:
        return False
    if not acts_in_organization(user, organization):
        return False
    has_global = getattr(user, "has_global_workspace_access", None)
    return bool(callable(has_global) and has_global(organization))


def _can_write_cluster(tool_context: Any, project_uuid: str) -> bool:
    """Whether the caller may change this cluster's saved analysis. Fails closed."""
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from tracer.models.project import Project

    actor_pk = getattr(getattr(tool_context, "user", None), "pk", None)
    org_id = getattr(getattr(tool_context, "organization", None), "pk", None)
    if actor_pk is None or org_id is None:
        return False
    try:
        user = User.objects.filter(pk=actor_pk, is_active=True).first()
        project = (
            Project.no_workspace_objects.filter(id=project_uuid, organization_id=org_id)
            .only("workspace_id")
            .first()
        )
        if user is None or project is None:
            return False
        if project.workspace_id is None:
            return _org_wide_access(user, tool_context.organization)
        workspace = Workspace.no_workspace_objects.filter(
            pk=project.workspace_id, organization_id=org_id, is_active=True
        ).first()
        return bool(workspace and user.can_write_to_workspace(workspace))
    except Exception:  # noqa: BLE001 - fail closed; billing still runs
        logger.exception("cluster_rca_bridge_write_check_failed")
        return False


def _persist_synthesis(
    cluster_uuid: str,
    synthesis: Any,
    error_count_at_run: int,
    trace: list[dict] | None,
    *,
    access_ended: threading.Event | None = None,
    access_refused: AccessRefused | None = None,
    post_linked_issue: bool = True,
) -> bool:
    """Cache the synthesis + investigation trail onto the cluster row (the
    headline card reads the synthesis; the Analyze tab replays the trail).

    The run's access is checked right before each write (see
    ``_access_has_ended``), so a run whose access ends while it is being
    stored writes nothing further; a write already made stays. When
    ``post_linked_issue`` is False (for example, a support session), the
    synthesis is still stored locally without posting to a linked Linear
    issue. Returns True when the cluster row was written.
    """
    from django.utils import timezone

    from tracer.models.trace_error_analysis import TraceErrorGroup

    try:
        with transaction.atomic():
            if _access_has_ended(access_ended, access_refused):
                return False
            confidence = getattr(synthesis.confidence, "value", synthesis.confidence)
            TraceErrorGroup.objects.filter(id=cluster_uuid).update(
                rca_synthesis=synthesis.synthesis,
                rca_fix=synthesis.fix,
                rca_confidence=confidence,
                rca_evidence_trace_ids=list(synthesis.evidence_trace_ids or []),
                rca_at=timezone.now(),
                rca_failures_at_run=error_count_at_run,
                rca_trace=trace or None,
            )
    except DatabaseError:
        # This includes failing to open the transaction for the checked write.
        if access_ended is not None and access_refused is not None:
            access_ended.set()
        raise

    if _access_has_ended(access_ended, access_refused):
        logger.info("cluster_rca_bridge_access_ended_post", cluster_id=cluster_uuid)
        return True
    if not post_linked_issue:
        logger.info(
            "cluster_rca_bridge_skipped_linked_issue_post",
            cluster_id=cluster_uuid,
        )
        return True

    # A Linear ticket filed before this run would stay bare forever — post
    # the fresh RCA as a comment on it (no-op when nothing is linked).
    from tracer.utils.feed import post_rca_comment_to_linked_issue

    post_rca_comment_to_linked_issue(cluster_uuid)
    return True


def persist_run_result(
    cluster_uuid: str,
    result: Any,
    error_count_at_run: int,
    trace: list[dict] | None,
    *,
    access_ended: threading.Event | None = None,
    access_refused: AccessRefused | None = None,
    post_linked_issue: bool = True,
) -> bool:
    """The post-run persist step, lifted out of ``run_agent`` so a test can
    drive the same call the worker thread makes rather than reaching for the
    gate directly.

    ``close_old_connections`` is not part of this function: the thread owns its
    connection lifetime, and a test has no thread to clean up after.

    When ``access_ended`` is set, or ``access_refused`` reports a refusal, the
    run stores and posts nothing.

    Returns True when the run was persisted.
    """
    if getattr(result, "synthesis", None) is None:
        return False
    return persist_result_if_diagnosis(
        cluster_uuid,
        result,
        error_count_at_run,
        trace,
        access_ended=access_ended,
        access_refused=access_refused,
        post_linked_issue=post_linked_issue,
    )


def persist_result_if_diagnosis(
    cluster_uuid: str,
    result: Any,
    error_count_at_run: int,
    trace: list[dict] | None,
    *,
    access_ended: threading.Event | None = None,
    access_refused: AccessRefused | None = None,
    post_linked_issue: bool = True,
) -> bool:
    """Store a run's synthesis unless the run never reasoned one out.

    The single thing refused here is ``synthesis_is_last_resort``: the
    deterministic text ``_fallback_synthesis`` writes when the loop died
    without any conclusion. That text restates the evidence instead of
    concluding it, so it must not replace an earlier completed diagnosis and
    must not be posted to a linked issue as a finished result.

    Everything else persists, including a synthesis the model wrote *after* a
    resource exit pushed it to conclude: that is still the model's own text,
    its own confidence and its own evidence, which is what a diagnosis is.
    Confidence is not the gate — a completed run that only came out LOW
    persists exactly as it always has.

    A run whose access ended (``access_ended`` set, or a refusal reported by
    ``access_refused``) stores and posts nothing either.

    Returns True when the run was persisted.
    """
    synthesis = getattr(result, "synthesis", None)
    if synthesis is None:
        return False
    if getattr(result, "synthesis_is_last_resort", False):
        logger.info(
            "cluster_rca_bridge_skipped_last_resort_persist",
            cluster_id=cluster_uuid,
            terminated_reason=getattr(result, "terminated_reason", None),
        )
        return False
    return _persist_synthesis(
        cluster_uuid,
        synthesis,
        error_count_at_run,
        trace,
        access_ended=access_ended,
        access_refused=access_refused,
        post_linked_issue=post_linked_issue,
    )


def _bill_cost_from_thread(
    organization: Any,
    cost_usd: float,
    *,
    source_id: str | None = None,
    stopped: bool = False,
    workspace_id: Any = None,
) -> None:
    """Emit the AI-credit usage event for a cluster-analysis run's spend.

    The worker thread bills every run here, once, after its result has been
    stored or held back, whether or not the run was stopped. The consumer can
    stop the run's coroutine (an explicit Stop, or access that ended or could
    not be confirmed) at any point before the result reaches it, and the LLM
    spend was real either way. ``run_cluster_rca`` therefore hands the
    consumer a cost of 0, so the run is never billed twice.

    The event carries what the consumer's own cost-based event carries
    (``source_id`` is the conversation, when the consumer named one), plus
    ``stopped`` for a run that was stopped.
    """
    org_id = getattr(organization, "id", None)
    if not org_id or cost_usd <= 0:
        return
    from ee.usage.schemas.event_types import BillingEventType
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.config import BillingConfig
    from ee.usage.services.emitter import emit

    properties = {
        "source": "falcon_ai",
        "workspace_id": str(workspace_id or ""),
        "model_used": "cluster-rca",
        "raw_cost_usd": str(cost_usd),
        "pricing_source": "gateway_header",
    }
    if source_id:
        properties["source_id"] = source_id
    if stopped:
        properties["stopped"] = "true"
    try:
        credits = BillingConfig.get().calculate_ai_credits(cost_usd)
        emit(
            UsageEvent(
                event_id=single_run_event_id(),
                org_id=str(org_id),
                event_type=BillingEventType.FALCON_AI_CHAT,
                amount=credits,
                properties=properties,
            )
        )
    except Exception:
        logger.exception("cluster_rca_bridge_bill_failed", org_id=str(org_id))


def _format_synthesis_message(synthesis: Any) -> str:
    """Render the synthesis as the assistant message body — this is the seed
    context Falcon answers follow-ups against, so it must read on its own."""
    conf = getattr(synthesis.confidence, "value", synthesis.confidence)
    conf_label = {"H": "High", "M": "Medium", "L": "Low"}.get(conf, conf)
    parts = [synthesis.synthesis.strip()]
    if synthesis.fix:
        parts.append(f"\n\n**Fix:** {synthesis.fix.strip()}")
    parts.append(f"\n\n_Confidence: {conf_label}_")
    return "".join(parts)


async def run_cluster_rca(
    *,
    tool_context,
    context_info: dict | None,
    user_message: str,
    send_callback: SendCallback,
    workspace_check: Callable[[], Coroutine[Any, Any, bool]] | None = None,
) -> dict | None:
    """Run the cluster-RCA agent and stream it over Falcon's socket.

    Returns an assistant-message result dict (same shape as ``AgentLoop.run``)
    on success, or ``None`` if no cluster could be resolved from context — in
    which case the caller should fall through to the normal Falcon loop.

    ``workspace_check`` is the chat socket's workspace check. The agent runs
    it before every tool call and before a forced or fallback synthesis. The
    worker checks again before sending the synthesis, persisting it, or posting
    to a linked issue. A refusal closes the socket; an inconclusive check ends
    the turn without declaring the workspace unavailable.
    """
    ctx = context_info or {}
    label = ctx.get("entity_id") or ctx.get("cluster_id")
    project_id = ctx.get("project_id")
    is_cluster_request = ctx.get("entity_type") == "error_cluster"

    async def _fail(reason: str) -> dict:
        """End the turn instead of handing it to the general Falcon loop.

        Falling through looks harmless but is not: the general loop answers
        "Help me with: Cluster RCA" into a hidden conversation nobody reads, so
        the user is billed for a chat they never see, and it streams frames the
        Fix tab's handler ignores. The run then ends with an empty thread, which
        renders as the pre-run empty state — the cluster looks like it was never
        analysed, and the failure is reported to nobody.
        """
        message_id = str(_uuid.uuid4())
        await send_callback(
            RcaErrorEvent(message_id=message_id, error=reason).to_frame()
        )
        return {
            "id": message_id,
            "content": "",
            "tool_calls": [],
            "completion_card": None,
            "model_used": "cluster-rca",
            "mode": "cluster_rca",
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "title": None,
        }

    if not label:
        if is_cluster_request:
            logger.warning("cluster_rca_bridge_no_entity_id", context=ctx)
            return await _fail("No cluster was supplied to analyse.")
        return None

    if hasattr(tool_context, "user"):
        actor = tool_context.user
        if (
            actor is None
            or not getattr(actor, "is_authenticated", True)
            or not getattr(actor, "is_active", True)
        ):
            if is_cluster_request:
                return await _fail(
                    "Authentication is required to analyse this cluster."
                )
            return None

    def _empty_landing_allowed() -> bool:
        return _org_wide_access(
            getattr(tool_context, "user", None), tool_context.organization
        )

    if (
        tool_context.workspace is None
        and not await sync_to_async(_empty_landing_allowed, thread_sensitive=False)()
    ):
        if is_cluster_request:
            return await _fail(
                "That cluster isn't available in this workspace, so it can't be analysed."
            )
        return None

    resolved = await sync_to_async(_resolve_cluster, thread_sensitive=False)(
        tool_context.organization, tool_context.workspace, str(label), project_id
    )
    if resolved is None:
        # Resolution is workspace-scoped, so a cluster whose project sits
        # outside this socket's workspace fails here every time — reproducibly,
        # for that cluster only, which reads as "this one can't be analysed".
        logger.warning(
            "cluster_rca_bridge_unresolved", label=label, project_id=project_id
        )
        if is_cluster_request:
            return await _fail(
                "That cluster isn't available in this workspace, so it can't be analysed."
            )
        return None

    cluster_uuid, project_uuid, error_count = resolved

    if not await sync_to_async(_can_write_cluster, thread_sensitive=False)(
        tool_context, project_uuid
    ):
        return await _fail(_WRITE_REFUSAL)

    assistant_message_id = str(_uuid.uuid4())
    loop = asyncio.get_running_loop()
    events_q: asyncio.Queue = asyncio.Queue()

    # Cooperative-cancel hook. The agent loop polls this Event at the top of each
    # turn and returns its partial result (with accumulated cost) when it is set.
    # We stash it on the running asyncio Task — the same handle the consumer's
    # Stop handler already tracks (``self._agent_task``) — so the handler can set
    # it without any new signatures threaded through AgentLoop.run. The consumer
    # sets it whenever it stops the run: an explicit Stop, or access that ended
    # or could not be confirmed (checked as each step's start frame is sent). A
    # client disconnect leaves the run untouched.
    #
    # ``access_ended`` is set beside it only for the latter, never for an
    # explicit Stop: such a run stores no diagnosis and posts nothing to a
    # linked issue, even when the worker finishes its last turn after the stop.
    #
    # ``access_refused`` is the consumer's own record of a refusal for the
    # socket. It is taken as the run starts, so the worker keeps it after the
    # task has ended (an explicit Stop ends the task while the worker finishes
    # its last turn), and it reports a refusal before the consumer has stopped
    # the run. None when no consumer registered one.
    #
    # ``source_id`` is the conversation the consumer bills this run under.
    stop_event = threading.Event()
    access_ended = threading.Event()
    _task = asyncio.current_task()
    access_refused: AccessRefused | None = getattr(_task, "_run_access_refused", None)
    source_id: str | None = getattr(_task, "_run_source_id", None)
    if _task is not None:
        _task._rca_stop_event = stop_event
        _task._rca_access_ended = access_ended  # type: ignore[attr-defined]

    # Each step waits until its start frame has been checked and sent (see
    # _await_step_check), so a refusal at a step is recorded before the step
    # runs and before anything is stored. ``stream_ended`` is set once this
    # coroutine stops reading the worker's events, so the worker never waits
    # for a check that will not come.
    stream_ended = threading.Event()

    def _await_step_check(step_checked: threading.Event) -> bool:
        """Only an acknowledged start frame releases a step for dispatch.

        Another check on the socket can find access ended while that frame is
        being sent, after the frame's own check passed, so the worker reads
        the run's access itself before it releases the step. A refusal, or a
        read that fails, ends the run.
        """
        while not stop_event.is_set():
            if step_checked.is_set():
                if access_refused is not None:
                    close_old_connections()
                if _access_has_ended(access_ended, access_refused):
                    stop_event.set()
                    break
                return True
            if stream_ended.is_set() or loop.is_closed() or not loop.is_running():
                access_ended.set()
                stop_event.set()
                break
            step_checked.wait(_STEP_CHECK_POLL_SECONDS)
        return False

    def _deferred_step_allowed() -> bool:
        """Release a step whose start frame is queued until the run ends.

        That frame is not checked as it is sent, so the worker reads the run's
        access itself before the step is dispatched. A refusal, a read that
        fails, or a stream that has already ended stops the run.
        """
        if stop_event.is_set():
            return False
        if stream_ended.is_set() or loop.is_closed() or not loop.is_running():
            access_ended.set()
            stop_event.set()
            return False
        if access_refused is not None:
            close_old_connections()
        if _access_has_ended(access_ended, access_refused):
            stop_event.set()
            return False
        return True

    # Ordered investigation trail, persisted to rca_trace so the Analyze tab can
    # replay the full run (reasoning + steps + synthesis) on reload. Reasoning is
    # capped to bound storage; tool results are already token-budgeted upstream.
    #
    # Built and persisted in the WORKER THREAD, not the consumer coroutine: the
    # consumer can cancel the coroutine mid-run (an explicit Stop), but the
    # thread always finishes the run — without thread-side persistence that run
    # would burn the full LLM spend and then discard the result. A client
    # disconnect cancels neither; the run goes on.
    trace: list[dict] = []
    pending_events: list[tuple[str, dict]] = []
    call_counter = 0
    open_call_id: str | None = None

    def on_event(event_type: str, payload: dict) -> bool | None:
        # Called from the worker thread. Record the trail here, assign call
        # ids, then hop onto the loop thread-safely for live streaming. A step
        # (``tool_call``) then waits for its start frame's check.
        nonlocal call_counter, open_call_id
        step_checked: threading.Event | None = None
        if event_type == "reasoning":
            _rsn = payload.get("reasoning") or payload.get("content")
            if _rsn:
                trace.append({"type": "reasoning", "text": str(_rsn)[:4000]})
        elif event_type == "tool_call":
            call_counter += 1
            open_call_id = f"rca-{call_counter}"
            step_checked = threading.Event()
            payload = {
                **payload,
                "_call_id": open_call_id,
                "_step_checked": step_checked,
            }
            trace.append(
                {
                    "type": "step_start",
                    "call_id": open_call_id,
                    "tool": payload.get("tool"),
                    "args": payload.get("args"),
                }
            )
        elif event_type == "tool_result":
            payload = {**payload, "_call_id": open_call_id}
            trace.append(
                {
                    "type": "step_result",
                    "call_id": open_call_id,
                    "tool": payload.get("tool"),
                    "result": payload.get("result"),
                }
            )
            open_call_id = None
        elif event_type == "synthesis":
            trace.append(
                {
                    "type": "synthesis",
                    "synthesis": payload.get("synthesis"),
                    "fix": payload.get("fix"),
                    "confidence": payload.get("confidence"),
                    "suggested_questions": payload.get("suggested_questions", []),
                }
            )
        # The terminal tool's *arguments* contain the diagnosis too. Hold the
        # stream from the first synthesis-bearing event to preserve its order
        # and to keep refused arguments out of both frames and the chat log.
        event = (event_type, payload)
        if workspace_check is not None and (
            pending_events
            or event_type == "synthesis"
            or (event_type == "tool_call" and payload.get("tool") == TERMINAL_TOOL_NAME)
        ):
            pending_events.append(event)
            if step_checked is not None:
                return _deferred_step_allowed()
            return None
        loop.call_soon_threadsafe(events_q.put_nowait, event)
        if step_checked is not None:
            return _await_step_check(step_checked)
        return None

    workspace_error: str | None = None

    def workspace_allows() -> bool:
        """Fail closed on lookup errors, but only a negative check revokes access."""
        nonlocal workspace_error
        if _access_has_ended(access_ended, access_refused):
            workspace_error = _WORKSPACE_REFUSAL
            return False
        if workspace_check is None:
            return True
        pending = None
        try:
            pending = asyncio.run_coroutine_threadsafe(workspace_check(), loop)
            allowed = pending.result(timeout=_WORKSPACE_CHECK_TIMEOUT_S)
        except Exception:
            if pending is not None:
                pending.cancel()
            logger.exception(
                "cluster_rca_bridge_workspace_check_failed", cluster_id=cluster_uuid
            )
            workspace_error = _WORKSPACE_CHECK_FAILED
            return False
        if not allowed:
            workspace_error = _WORKSPACE_REFUSAL
        return bool(allowed)

    def run_agent() -> Any:
        from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent

        nonlocal workspace_error
        try:
            agent = ClusterAnalysisAgent(
                cluster_id=cluster_uuid,
                project_id=project_uuid,
                question=user_message or None,
                on_event=on_event,
                stop_event=stop_event,
                workspace_check=workspace_allows,
            )
            cast(Any, agent)._falcon_tool_context = tool_context
            result = agent.run()
            # The workspace can go away during the run. A run the agent ended
            # on the workspace check, or one whose workspace is gone by now,
            # writes nothing to the cluster and posts nothing.
            if (
                workspace_error is not None
                or getattr(result, "terminated_reason", None) == "workspace_unavailable"
                or not workspace_allows()
            ):
                workspace_error = workspace_error or _WORKSPACE_REFUSAL
                logger.info(
                    "cluster_rca_bridge_skipped_persist_workspace_check",
                    cluster_id=cluster_uuid,
                )
            else:
                # Persist from the thread so the result outlives a consumer
                # coroutine cancelled mid-run by an explicit Stop.
                #
                # A run whose access ended stores and posts nothing, even when
                # its last turn finished after the stop. Neither does a run
                # whose socket has recorded a refusal, also after an explicit
                # Stop ended the task and before the refusal stopped the run.
                # Both are read right before each write (see
                # _persist_synthesis).
                #
                # The gate inside refuses only a run whose synthesis is the
                # deterministic last-resort text: that restates the evidence
                # rather than concluding it, so writing it here would overwrite
                # an earlier completed diagnosis and posting it would hand a
                # linked ticket a finished-looking result the run never reached.
                # A synthesis the model wrote itself — even one a budget pushed
                # it to write — is a diagnosis and persists as it always has.
                try:
                    close_old_connections()
                    if not _can_write_cluster(tool_context, project_uuid):
                        # Read access that ended too keeps the run on the
                        # access-ended path.
                        _access_has_ended(access_ended, access_refused)
                        workspace_error = _WRITE_REFUSAL
                        logger.info(
                            "cluster_rca_bridge_skipped_persist_write_access",
                            cluster_id=cluster_uuid,
                        )
                    else:
                        persist_run_result(
                            cluster_uuid,
                            result,
                            error_count,
                            trace,
                            access_ended=access_ended,
                            access_refused=access_refused,
                            post_linked_issue=_allows_linked_issue_comment(
                                tool_context
                            ),
                        )
                        # Frames kept back for the workspace check go out only
                        # after the persist when the stream is still open and
                        # a fresh access check finds the access still in place
                        # (see _access_has_ended). Access that ends or is
                        # refused at any point before the flush keeps them off
                        # the socket and out of the replay buffer.
                        if (
                            pending_events
                            and not stream_ended.is_set()
                            and not _access_has_ended(access_ended, access_refused)
                        ):
                            for event in pending_events:
                                loop.call_soon_threadsafe(events_q.put_nowait, event)
                except Exception:
                    logger.exception(
                        "cluster_rca_bridge_persist_failed", cluster_id=cluster_uuid
                    )
            # Billed here, once, for every run: also one that was stopped or
            # stored nothing. The consumer may stop this coroutine before the
            # result reaches it, so it bills none of this spend (the result
            # handed back below carries a cost of 0).
            _bill_cost_from_thread(
                tool_context.organization,
                getattr(result, "cost_usd", 0.0) or 0.0,
                source_id=source_id,
                stopped=stop_event.is_set() or access_ended.is_set(),
                workspace_id=getattr(
                    getattr(tool_context, "workspace", None), "id", None
                ),
            )
            return result
        finally:
            # The thread's database connection ends with the run (CONN_MAX_AGE
            # is 0); the coroutine hears that the run is done either way.
            try:
                close_old_connections()
            finally:
                loop.call_soon_threadsafe(events_q.put_nowait, _DONE)

    fut = loop.run_in_executor(None, run_agent)

    synthesis_obj = None
    tool_calls_log: list[dict] = []

    try:
        while True:
            item = await events_q.get()
            if item is _DONE:
                break
            event_type, payload = item

            if event_type == "reasoning":
                await send_callback(
                    RcaReasoningEvent(
                        message_id=assistant_message_id,
                        turn=payload.get("turn"),
                        reasoning=payload.get("reasoning"),
                        content=payload.get("content"),
                    ).to_frame()
                )
                # Trail append happens in on_event (worker thread) — not here.
            elif event_type == "status":
                # Lightweight progress pings emitted during setup (before the
                # first LLM round-trip) so the Analyze loader shows real
                # activity instead of dead-air. Not persisted — purely a live
                # UX signal.
                await send_callback(
                    RcaStatusEvent(
                        message_id=assistant_message_id,
                        phase=payload.get("phase"),
                        detail=payload.get("detail"),
                    ).to_frame()
                )
            elif event_type == "tool_call":
                tool_calls_log.append(
                    {"tool_name": payload.get("tool"), "params": payload.get("args")}
                )
                # The consumer checks the run's access before it sends a
                # step's start frame, and stops the run instead when that
                # check does not pass.
                await send_callback(
                    RcaStepStartEvent(
                        message_id=assistant_message_id,
                        call_id=payload.get("_call_id"),
                        tool=payload.get("tool"),
                        args=payload.get("args"),
                        turn=payload.get("turn"),
                    ).to_frame()
                )
                # Sent: the worker may run the step.
                step_checked = payload.get("_step_checked")
                if step_checked is not None:
                    step_checked.set()
            elif event_type == "tool_result":
                await send_callback(
                    RcaStepResultEvent(
                        message_id=assistant_message_id,
                        call_id=payload.get("_call_id"),
                        tool=payload.get("tool"),
                        result=payload.get("result"),
                        turn=payload.get("turn"),
                    ).to_frame()
                )
            elif event_type == "synthesis":
                # payload is asdict(ClusterSynthesis)
                await send_callback(
                    RcaSynthesisEvent(
                        message_id=assistant_message_id,
                        synthesis=payload.get("synthesis"),
                        fix=payload.get("fix"),
                        confidence=payload.get("confidence"),
                        evidence_trace_ids=payload.get("evidence_trace_ids", []),
                        suggested_questions=payload.get("suggested_questions", []),
                    ).to_frame()
                )
            elif event_type == "error":
                await send_callback(
                    RcaErrorEvent(
                        message_id=assistant_message_id,
                        error=payload.get("message", "Cluster analysis failed"),
                    ).to_frame()
                )
    finally:
        # Also when this coroutine is stopped or fails: a worker waiting for
        # a step's check stops waiting (see _await_step_check).
        stream_ended.set()

    # Worker finished — collect the typed result.
    try:
        result = await fut
    except Exception:
        logger.exception("cluster_rca_bridge_run_failed", cluster_id=cluster_uuid)
        await send_callback(RcaErrorEvent(message_id=assistant_message_id).to_frame())
        return {
            "id": assistant_message_id,
            "content": "",
            "tool_calls": tool_calls_log,
            "completion_card": None,
            "model_used": "cluster-rca",
            "mode": "cluster_rca",
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "title": None,
        }

    # A run whose access ended hands back no result (see _access_has_ended).
    if access_ended.is_set():
        raise asyncio.CancelledError

    if workspace_error is not None:
        await send_callback(
            RcaErrorEvent(
                message_id=assistant_message_id, error=workspace_error
            ).to_frame()
        )
        return {
            "id": assistant_message_id,
            "content": "",
            "tool_calls": tool_calls_log,
            "completion_card": None,
            "model_used": "cluster-rca",
            "mode": "cluster_rca",
            "input_tokens": 0,
            "output_tokens": 0,
            # The worker thread has billed the run's spend (see run_agent).
            "cost_usd": 0.0,
            "title": None,
            # Only a confirmed refusal tells AgentLoop to close the socket.
            "workspace_unavailable": workspace_error == _WORKSPACE_REFUSAL,
        }

    # Persistence already happened in the worker thread (run_agent) — the
    # coroutine only formats the chat message and closes the stream.
    synthesis_obj = result.synthesis
    content = ""
    if synthesis_obj is not None:
        content = _format_synthesis_message(synthesis_obj)

    # Don't send our own 'done' — the consumer sends the canonical one with
    # mode/model/token fields that the FE expects.

    return {
        "id": assistant_message_id,
        "content": content,
        "tool_calls": tool_calls_log,
        "completion_card": None,
        "model_used": "cluster-rca",
        "mode": "cluster_rca",
        "input_tokens": 0,
        "output_tokens": 0,
        # The worker thread has billed the run's spend (see run_agent).
        "cost_usd": 0.0,
        "title": None,
    }
