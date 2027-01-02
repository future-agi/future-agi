"""run_entry — execute one claimed entry's eval and record its terminal state.

Reuses the existing per-target_type evaluation core (the same inner functions
the old ``evaluate_*_observe`` wrappers call), minus their existence-check, so
the result lands on the already-materialized entry rather than creating a new
row. Maps the outcome to a terminal status and stamps the config hash;
the temporary overlap with the wrappers goes away when they're retired at
cutover.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from agentic_eval.core_evals.fi_utils.code_sandbox_cause import code_sandbox_cause
from tfc.utils.evaluation_denials import record_usage_limit_denial
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.services.clickhouse.v2.eval_loader import EvalTelemetryReadError
from tracer.services.eval_tasks.config_hash import resolved_config_hash
from tracer.services.eval_tasks.entries import (
    mark_terminal,
    running_entry_epoch,
    writing_onto_entry,
)
from tracer.services.eval_tasks.webhook import notify_eval_task_result

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# The run produced nothing for this entry: the row left RUNNING, or the claim
# the run was writing under is no longer the row's, so every write it made was
# refused. Distinct from a terminal status because it is not one -- the entry
# belongs to whoever holds it now, and the drain must not report a verdict, a
# spent attempt or a clustering seed for a row it does not own.
RECLAIMED = "reclaimed"

# The task's run condition reads a result that is not there yet: the entry is
# pending again and is claimed after a pause (``entries.hand_back_to_wait``).
WAITING = "waiting"

# Prefix of the skip reason recorded when billing refuses an entry's evaluator
# call; billing's error code and its own message follow it.
USAGE_LIMIT_SKIP = "usage_limit"


def usage_limit_refusal_message(skipped_reason: str | None) -> str | None:
    """Extract billing's refusal message from a ``USAGE_LIMIT_SKIP`` reason."""
    if not skipped_reason:
        return None
    prefix = f"{USAGE_LIMIT_SKIP}:"
    if not skipped_reason.startswith(prefix):
        return None
    rest = skipped_reason[len(prefix) :].strip()
    if not rest:
        return None
    if ":" in rest:
        _, message = rest.split(":", 1)
        message = message.strip()
        return message or None
    return rest


def run_entry(entry: EvalLogger, *, feedback_id: str | None = None) -> str:
    """Run the eval for one entry and record its terminal status; returns it.

    No-op (returns ``"deleted"``) if the entry was soft-deleted mid-run — a
    Delete & rerun landing while it ran, or ``"reclaimed"`` if the row is no
    longer under the claim this run took: refused before the eval when the row
    has left RUNNING, and after it when the terminal write is fenced out by a
    claim taken in the meantime. Eval/data failures converge to a terminal
    state; infrastructure read failures propagate to the activity's bounded
    retry policy. An entry whose evaluator call billing refuses is recorded
    ``"skipped"`` with the refusal as its reason, and nothing is evaluated.
    So is an entry of a task whose weekly spend limit is reached, or whose
    recorded spend this week includes an unknown cost, and one the task's run
    condition leaves out. While that condition has no answer for the row yet,
    the entry goes back to pending (``"waiting"``).

    ``feedback_id`` is set when a user's feedback asked for the recompute
    (Recalculate on a task result): the eval is then billed and logged as a
    feedback run, as the per-span activity does for results without a task.
    """
    # Primary throughout: the entry was claimed moments ago and its claim
    # stamp fences every write below.
    fresh = EvalLogger.objects.using("default").filter(id=entry.id).first()
    if fresh is None:
        return "deleted"

    # Open a write fence before doing anything that costs money, and re-stamp
    # the claim so staleness means "running for this long" rather than "claimed
    # this long ago": ``claim_pending_batch`` marks a whole batch RUNNING at
    # once and the drain runs it a few at a time, so a batch tail can sit
    # claimed for hours before its run starts. Every write this run makes is
    # then fenced on the new stamp, and a run whose entry was requeued and
    # re-claimed while it worked has its result refused rather than landing on
    # somebody else's claim.
    #
    # What this cannot see is a claim that was superseded *before* the run
    # began: the activity is handed an entry id and nothing else, so a row that
    # is RUNNING again under a newer claim is indistinguishable from one still
    # under ours, and the compare-and-set takes it. The "reclaimed" branch below
    # catches only a row that has left RUNNING. Reaching the blind case needs a
    # reaper to requeue an entry whose activity is still queued, which is why
    # the scheduled sweep asks Temporal before it reaps and leaves a progressing
    # workflow alone (``tracer.services.eval_tasks.recovery.recover_task``).
    # Carrying the claim epoch through ClaimBatchOutput -> RunEntryInput would
    # close it at the fence itself; that is a wire-format change and its own
    # decision.
    if fresh.status != EvalEntryStatus.RUNNING:
        return RECLAIMED
    run_epoch = timezone.now()
    if not EvalLogger.objects.filter(
        id=fresh.id,
        status=EvalEntryStatus.RUNNING,
        updated_at=fresh.updated_at,
    ).update(updated_at=run_epoch):
        return RECLAIMED
    fresh.updated_at = run_epoch

    # Primary: the config may have been created or edited just before this
    # run. The eval cores re-read it by id from the primary too, so the eval
    # runs the config whose hash is stamped below.
    config = (
        CustomEvalConfig.objects.using("default")
        .select_related("project")
        .get(id=fresh.custom_eval_config_id)
    )
    # Infrastructure reads happen before the terminalizing evaluator boundary:
    # a transient PG failure loading task ownership must be retried by Temporal,
    # not recorded as a permanent eval-entry error on its first attempt.
    task = EvalTask.objects.select_related("project").get(id=fresh.eval_task_id)
    task_project = task.project
    config_hash = resolved_config_hash(config)

    # The task's run condition: the result another task gave this row. First,
    # so a row it leaves out is recorded as left out, not as held back by the
    # spend limit.
    held = _held_by_condition(task, fresh, config_hash)
    if held is not None:
        return held

    # The task's own weekly spend limit, read from the costs recorded for its
    # earlier entries (primary), before anything is billed. Task-level, so a
    # composite is gated too. A database error propagates to the activity's
    # retry rather than letting the entry run unchecked.
    from tracer.services.eval_tasks.gates import running_spend, spend_gate

    over_limit = spend_gate(task, reader=running_spend)
    if over_limit:
        landed = mark_terminal(
            fresh,
            EvalEntryStatus.SKIPPED,
            config_hash=config_hash,
            error=False,
            skipped_reason=over_limit,
            epoch=run_epoch,
        )
        return EvalEntryStatus.SKIPPED if landed else RECLAIMED

    # Billing's pre-check, before anything is billed. It reads Redis and the
    # database, so like the reads above a billing outage propagates to the
    # activity's retry rather than letting the entry run unchecked. A refusal
    # is a skip, not a failure: nothing was evaluated and nothing was billed.
    refusal = _usage_refusal(config, task_project)
    if refusal is not None:
        landed = mark_terminal(
            fresh,
            EvalEntryStatus.SKIPPED,
            config_hash=config_hash,
            error=False,
            skipped_reason=refusal,
            epoch=run_epoch,
        )
        return EvalEntryStatus.SKIPPED if landed else RECLAIMED

    # Nothing here bounds how long the evaluation itself may take. The only
    # bound on one entry is the run-entry activity's start-to-close ceiling,
    # applied by Temporal outside this process; see
    # ``tfc.temporal.eval_tasks.workflows._RUN_ENTRY_TIMEOUT`` for what that
    # does and does not stop.
    with running_entry_epoch(run_epoch):
        try:
            with _engine_group(fresh.eval_task_id):
                _run_for_target(
                    fresh, config, task_project=task_project, feedback_id=feedback_id
                )
        except EvalTelemetryReadError:
            # CH transport/query pressure is infrastructure, not an eval result.
            # Bubble it to the activity so its bounded retry policy can retry the
            # same still-RUNNING entry instead of freezing a transient miss.
            raise
        except Exception as e:  # noqa: BLE001 - every failure becomes a terminal state
            skipped_reason = getattr(e, "skipped_reason", None)
            if skipped_reason:
                landed = mark_terminal(
                    fresh,
                    EvalEntryStatus.SKIPPED,
                    config_hash=config_hash,
                    error=False,
                    skipped_reason=skipped_reason,
                    epoch=run_epoch,
                )
                return EvalEntryStatus.SKIPPED if landed else RECLAIMED
            from django.core.exceptions import ObjectDoesNotExist

            from tfc.utils.safe_traceback import sanitized_exception_traceback
            from tracer.utils.eval import (
                _denial_metadata,
                _engine_failure_metadata,
                _run_failure_text,
            )

            # The class and frame locations only: the text can quote a judge's
            # reply. A row the run could not find keeps its own text, which
            # names only ids (the ClickHouse miss included).
            logger.warning(
                "run_entry failed for %s: %s",
                fresh.id,
                type(e).__name__,
                extra={"exception_traceback": sanitized_exception_traceback(e)},
            )
            sandbox_cause = code_sandbox_cause(e)
            reason = (
                sandbox_cause["reason"]
                if sandbox_cause
                else (
                    str(e)
                    if isinstance(e, ObjectDoesNotExist)
                    else _run_failure_text(e)
                )
            )
            recorded = {**_denial_metadata(e), **_engine_failure_metadata(e)}
            metadata = None
            if recorded:
                current = fresh.output_metadata
                metadata = {
                    **(current if isinstance(current, dict) else {}),
                    **recorded,
                }
            landed = mark_terminal(
                fresh,
                EvalEntryStatus.ERRORED,
                config_hash=config_hash,
                error=True,
                error_message=reason,
                output_metadata=metadata,
                epoch=run_epoch,
            )
            return EvalEntryStatus.ERRORED if landed else RECLAIMED

    # The evaluator wrote the result onto the entry; read its error flag to pick
    # the terminal status, then stamp status + hash.
    fresh.refresh_from_db(using="default")
    status = EvalEntryStatus.ERRORED if fresh.error else EvalEntryStatus.COMPLETED
    if not fresh.error and fresh.skipped_reason:
        status = EvalEntryStatus.SKIPPED
    # Explicit rather than scoped: this call is outside ``running_entry_epoch``,
    # and the refresh above has already replaced ``fresh.updated_at`` with
    # whatever the row now carries — which, after a reclaim, is someone else's.
    if not mark_terminal(fresh, status, config_hash=config_hash, epoch=run_epoch):
        # The status was read off a row this run no longer owns, and the
        # refreshed instance carries the re-claimer's state — so it is not this
        # run's verdict to report, and seeding clustering from it would cluster
        # another claim's result.
        return RECLAIMED
    if status == EvalEntryStatus.COMPLETED:
        fresh.status = status
        notify_eval_task_result(task, fresh, config)
        # The clustering gate reads the entry's config: hand it the one loaded
        # above from the primary, not a lazy load from a replica that may not
        # have a config created moments ago.
        fresh.custom_eval_config = config
        _reseed_eval_clustering(fresh, config.project_id)
    return status


@contextmanager
def _engine_group(eval_task_id: str | None) -> Iterator[None]:
    """Everything run in here belongs to one stored group of evals: this task.

    Its rows are graded over days by many workers, and a setting can change in
    between: the group keeps them on one kind of grading
    (``model_hub.services.agent_engine_groups``).
    """
    try:
        from ee.agent_runtime.contracts import ENGINE_GROUP
    except ImportError:
        # No agent evaluator in this build.
        yield
        return
    token = ENGINE_GROUP.set(("eval_task", str(eval_task_id)))
    try:
        yield
    finally:
        ENGINE_GROUP.reset(token)


def _held_by_condition(
    task: EvalTask, entry: EvalLogger, config_hash: str
) -> str | None:
    """What the task's run condition makes of this entry instead of a run, or
    None when it runs.

    ``"waiting"``: the task it reads has not decided this row yet, so the entry
    goes back to pending and is claimed again later. ``"skipped"``: the row
    does not meet the condition, or its result is not coming.
    """
    # Task-like callers predating this optional field have no condition.
    if not getattr(task, "run_condition", None):
        return None
    from tracer.models.observation_span import EvalRecalculation
    from tracer.services.eval_tasks.entries import hand_back_to_wait
    from tracer.services.eval_tasks.gates import (
        UPSTREAM_IN_FLIGHT,
        upstream_backoff,
        upstream_gate,
    )

    # Recalculate replaces a result the condition already let through, and its
    # person is waiting for the answer.
    if EvalRecalculation.objects.filter(replacement_id=entry.id).exists():
        return None
    now = timezone.now()
    wait = entry.upstream_wait if isinstance(entry.upstream_wait, dict) else {}
    since = parse_datetime(str(wait.get("since") or "")) or now
    reason = upstream_gate(task, entry, waited=now - since)
    if reason == UPSTREAM_IN_FLIGHT:
        waits = int(wait.get("waits") or 0)
        handed_back = hand_back_to_wait(
            entry,
            after=upstream_backoff(waits),
            wait={"since": since.isoformat(), "waits": waits + 1},
        )
        return WAITING if handed_back else RECLAIMED
    if wait:
        # Decided: a later requeue of this entry starts its own wait.
        EvalLogger.objects.filter(
            id=entry.id, status=EvalEntryStatus.RUNNING, updated_at=entry.updated_at
        ).update(upstream_wait=None)
    if reason is None:
        return None
    landed = mark_terminal(
        entry,
        EvalEntryStatus.SKIPPED,
        config_hash=config_hash,
        error=False,
        skipped_reason=reason,
        epoch=entry.updated_at,
    )
    return EvalEntryStatus.SKIPPED if landed else RECLAIMED


def _usage_refusal(config: CustomEvalConfig, task_project) -> str | None:
    """Billing's refusal of this entry's evaluator call, as the skip reason to
    record, or None when the call may go ahead.

    The same pre-check the dataset, playground and SDK evaluator paths make
    before they log a billed call: an unpaid subscription, the free tier's
    hard cap and a paused budget each refuse. It checks the event the eval
    core hands the cost log. A composite is not checked here: each of its
    children is checked as it runs, through the shared evaluator, so checking
    the composite as well would check the same calls twice. Without the
    billing module nothing is checked. A billing error raises.
    """
    if config.eval_template.template_type == "composite":
        return None
    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        return None
    from tracer.utils.eval import _tracer_eval_api_call_type

    api_call_type = _tracer_eval_api_call_type(
        config.model or "",
        template=config.eval_template,
        runtime_config=config.config,
    )
    check = check_usage(str(task_project.organization_id), api_call_type)
    if check.allowed:
        return None
    record_usage_limit_denial(task_project.organization_id, check)
    code = getattr(check, "error_code", None) or "USAGE_LIMIT"
    reason = getattr(check, "reason", None) or "Usage limit exceeded"
    return f"{USAGE_LIMIT_SKIP}: {code}: {reason}"


def _reseed_eval_clustering(entry: EvalLogger, project_id) -> None:
    """Re-trigger eval-result clustering for a completed *failing* eval-task eval.

    Clustering used to be seeded inside the ``evaluate_*_observe`` wrappers, which
    the (now-retired) eval-task cron drove. The per-task workflows that replaced
    the cron call the inner eval cores directly and bypass those wrappers, so the
    trigger has to live here or eval-task failures never cluster — the exact gap
    the cutover opened. ``run_entry`` is the single activity core both the
    historical AND continuous workflows drain every entry through, so hooking it
    covers both (a per-task-completion hook would miss continuous tasks, which
    never finalize).

    The dispatch itself (per-project coalescing, fail-open logging) lives in
    ``dispatch_eval_clustering`` — shared with the span-eval wrapper, which is
    the trigger for feedback-driven re-evals that never reach ``run_entry``.
    A coalesced trigger is dropped by design; the drain it folds into keeps
    re-fetching until empty, so the rows behind that trigger are still picked up.
    """
    # Keep the trigger gate aligned with the fetch query. This also handles
    # choice-scored templates whose score is stored in output_str/list and
    # resolved through the template config.
    from tracer.queries.eval_clustering import (
        is_clusterable_eval_failure,
        is_instant_eval_task,
    )

    if not is_clusterable_eval_failure(entry):
        return
    # An Instant eval run asks ad-hoc questions: its "No" answers (and Jev's
    # own errors) aren't failures anyone signed up to monitor, and one question
    # over 100k rows would flood Error Feed. Saved evaluators run by regular
    # eval tasks still cluster.
    if is_instant_eval_task(entry.eval_task_id):
        return
    # Lazy import: the tasks module pulls the tracer task graph, so importing at
    # module top risks a cycle (mirrors eval.py).
    from tracer.tasks.eval_clustering import dispatch_eval_clustering

    dispatch_eval_clustering(project_id)


def _run_for_target(
    entry: EvalLogger,
    config: CustomEvalConfig,
    *,
    task_project,
    feedback_id: str | None = None,
) -> None:
    """Dispatch to the per-target_type evaluation core (reused from eval.py),
    forcing eval input to load from ClickHouse for the duration."""
    from tracer.services.clickhouse.v2.eval_loader import (
        eval_read_source,
        get_observation_span,
        get_trace,
        get_trace_session,
    )
    from tracer.utils.eval import (
        OBSERVE,
        _execute_evaluation,
        _execute_evaluation_for_session,
        _execute_evaluation_for_trace,
        _find_anchor_span,
        _mapping_template_for,
        _process_mapping,
        _write_eval_logger,
        resolve_session_mapping_lean_first,
        resolve_trace_mapping_lean_first,
    )

    task_id = entry.eval_task_id

    with (
        eval_read_source("clickhouse"),
        writing_onto_entry(
            entry.id,
            task_id=entry.eval_task_id,
            output_metadata=entry.output_metadata,
        ),
    ):
        # The template id, or for a pinned run the template as its version
        # saw it, so the mapping reads the optional keys of the version that runs.
        template_id = _mapping_template_for(config)
        if entry.target_type == EvalTargetType.SPAN:
            span = get_observation_span(
                entry.observation_span_id,
                select_related=(
                    "project",
                    "project__organization",
                    "project__workspace",
                ),
                project_id=task_project.id,
            )
            run_params = _process_mapping(config.mapping, span, template_id)
            result = _execute_evaluation(
                observation_span_id=entry.observation_span_id,
                custom_eval_config_id=config.id,
                eval_task_id=task_id,
                run_params=run_params,
                type=OBSERVE,
                observation_span=span,
                project_id=task_project.id,
                feedback_id=feedback_id,
            )
            # Single evals write inside _execute_evaluation; composites return the
            # logger kwargs for the caller to persist (mirrors the span wrapper).
            # Strict: a failed write must end the entry ERRORED, not COMPLETED
            # with no result (which would also retire a Recalculate's previous
            # result).
            if isinstance(result, dict) and "trace" in result:
                _write_eval_logger(result, span, config, task_id, strict=True)
        elif entry.target_type == EvalTargetType.TRACE:
            trace = get_trace(
                entry.trace_id,
                select_related=(
                    "project",
                    "project__organization",
                    "project__workspace",
                ),
                project_id=task_project.id,
            )
            task_selection = (
                entry.output_metadata.get("_task_selection")
                if isinstance(entry.output_metadata, dict)
                else None
            )
            filter_witnesses = (
                task_selection.get("filter_witnesses")
                if isinstance(task_selection, dict)
                else None
            )
            run_params = resolve_trace_mapping_lean_first(
                config.mapping,
                trace,
                template_id,
                filter_witnesses=filter_witnesses,
            )
            _execute_evaluation_for_trace(
                trace=trace,
                anchor_span=_find_anchor_span(trace),
                custom_eval_config=config,
                eval_task_id=task_id,
                run_params=run_params,
                feedback_id=feedback_id,
            )
        elif entry.target_type == EvalTargetType.SESSION:
            session = get_trace_session(entry.trace_session_id, project=task_project)
            run_params = resolve_session_mapping_lean_first(
                config.mapping, session, template_id
            )
            _execute_evaluation_for_session(
                trace_session=session,
                custom_eval_config=config,
                eval_task_id=task_id,
                run_params=run_params,
                feedback_id=feedback_id,
            )
        else:
            raise ValueError(f"Unsupported target_type: {entry.target_type!r}")
