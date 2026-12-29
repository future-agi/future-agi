"""A run's verdict and pass rate: the one rule every run and summary payload reports, so no client re-derives it."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, TypedDict

from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce

from simulate.constants.run_outcome import OutcomeStatus
from simulate.models import (
    CallExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services.run_results_v3_scoring import (
    CANCELLED_CALL_STATUSES,
    ERRORED_EVAL_STATUSES,
    HARNESS_ERROR,
    SKIPPED_EVAL_STATUSES,
    SKIPPED_HARNESS_STATUSES,
    EvalScoringSpec,
    LiveEvals,
    judge_stored_eval,
    judged_by_required_evals,
    live_eval_specs_by_run_test,
)
from simulate.types import is_worker_subject
from simulate.utils.processing_outcomes import (
    HARNESS_VERDICT_WITHHELD_KEY,
    REASON_INPUT_MISSING,
)

_TERMINAL = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)
# A call's own outcome when it ran with no pass or fail, whatever its receipt's status.
NO_SCORE = "no_score"


class OutcomeCounts(TypedDict):
    """A run's calls by outcome. Passed is scored passes only: a call with no score is counted apart."""

    passed: int
    failed: int
    errored: int
    skipped: int
    no_score: int


class ReceiptTally(TypedDict):
    """A hosted run's receipts: by receipt status, and how many of each status are calls with no score."""

    by_status: dict[str, int]
    no_score_by_status: dict[str, int]


class RunOutcome(TypedDict):
    # None for a run with no counts: no verdict was computed.
    outcome_status: OutcomeStatus | None
    # Passed over scored calls (passed, failed, skipped); infrastructure errors are reported separately and excluded.
    pass_rate: int | None
    # The pass rate's base; None for a run with no counts.
    scored: int | None


class OutcomeFields(TypedDict):
    """The outcome counts a run payload carries (None for a run without receipts) and its verdict."""

    outcome_passed: int | None
    outcome_failed: int | None
    outcome_errored: int | None
    outcome_skipped: int | None
    # Calls the user stopped: neither errored nor failed, and outside the pass rate.
    outcome_cancelled: int | None
    outcome_no_score: int | None
    outcome_status: OutcomeStatus | None
    pass_rate: int | None
    scored: int | None


class CallStatusCounts(TypedDict):
    """A run's calls by lifecycle: completed, and failed or cancelled."""

    completed: int
    failed: int


_ZERO: OutcomeCounts = {
    "passed": 0,
    "failed": 0,
    "errored": 0,
    "skipped": 0,
    "no_score": 0,
}


def pass_rate(*, passed: int, base: int) -> int | None:
    """Passed over ``base``, rounded half up to a whole percent; None when the base is empty."""
    if not base:
        return None
    return (200 * passed + base) // (2 * base)


def run_outcome(*, status: str, counts: OutcomeCounts | None) -> RunOutcome:
    """A run's verdict and pass rate from its lifecycle status and its calls' outcomes.

    Infrastructure errors are outside the pass-rate denominator; ``counts`` None gives no verdict and no rate."""
    if counts is None:
        return {"outcome_status": None, "pass_rate": None, "scored": None}
    lifecycle = status.lower()
    passed = counts["passed"]
    not_passed = counts["failed"] + counts["skipped"]
    completed = lifecycle == TestExecution.ExecutionStatus.COMPLETED
    verdict: OutcomeStatus
    if lifecycle not in _TERMINAL:
        verdict = "running"
    elif lifecycle == TestExecution.ExecutionStatus.CANCELLED:
        verdict = "cancelled"
    elif (
        completed
        and not_passed == 0
        and not passed
        and (counts["no_score"] or counts["errored"])
    ):
        verdict = "no_score"
    elif completed and not_passed == 0:
        verdict = "passed"
    else:
        verdict = "failed"
    base = passed + not_passed
    return {
        "outcome_status": verdict,
        "pass_rate": pass_rate(passed=passed, base=base),
        "scored": base,
    }


def call_counts(calls: CallStatusCounts) -> OutcomeCounts:
    """The counts of a run without receipts on the runs list: its completed calls as passed and its failed or
    cancelled calls as failed."""
    return {**_ZERO, "passed": calls["completed"], "failed": calls["failed"]}


def call_outcome_counts(
    outcomes: dict[str, int], *, environment_errors: int = 0
) -> OutcomeCounts:
    """Count ordinary call errors against the run; only hosted environment errors stay unscored."""
    return {
        "passed": outcomes.get("passed", 0),
        "failed": outcomes.get("failed", 0)
        + outcomes.get("error", 0)
        - environment_errors,
        "errored": environment_errors,
        "skipped": outcomes.get("inconclusive", 0),
        "no_score": outcomes.get(NO_SCORE, 0),
    }


def receipt_counts(tally: ReceiptTally) -> OutcomeCounts:
    """The counts a hosted run is judged by: each receipt by its graded outcome (`receipt_outcome_expressions`
    already counts a passed or failed receipt whose call has no score as no score)."""
    by_status = tally["by_status"]
    no_score = tally["no_score_by_status"]
    return {
        "passed": by_status.get("passed", 0),
        "failed": by_status.get("failed", 0),
        "errored": by_status.get("errored", 0),
        "skipped": by_status.get("skipped", 0),
        "no_score": sum(no_score.values()),
    }


def outcome_fields(
    *,
    status: str,
    receipts: ReceiptTally | None,
    calls: CallStatusCounts | None,
) -> OutcomeFields:
    """A run payload's outcome counts and verdict.

    Infrastructure errored receipts are reported separately and excluded from failure counts and scoring."""
    if receipts is not None:
        counts: OutcomeCounts | None = receipt_counts(receipts)
    elif calls is not None:
        counts = call_counts(calls)
    else:
        counts = None
    by_status = receipts["by_status"] if receipts is not None else None
    return {
        "outcome_passed": (
            by_status.get("passed", 0) if by_status is not None else None
        ),
        "outcome_failed": (
            by_status.get("failed", 0) if by_status is not None else None
        ),
        "outcome_errored": (
            by_status.get("errored", 0) if by_status is not None else None
        ),
        "outcome_skipped": (
            by_status.get("skipped", 0) if by_status is not None else None
        ),
        "outcome_cancelled": (
            by_status.get("cancelled", 0) if by_status is not None else None
        ),
        "outcome_no_score": (
            sum(receipts["no_score_by_status"].values())
            if receipts is not None
            else None
        ),
        **run_outcome(status=status, counts=counts),
    }


def _withheld_receipt_q() -> Q:
    return Q(
        **{
            f"execution__call_execution__call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True
        }
    ) | Q(
        execution__isnull=True,
        **{
            f"scenario__call_execution__call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True
        },
    )


def receipt_outcome_expressions() -> tuple[Coalesce, Case]:
    """Each receipt's call outcome and graded outcome, as run tallies read them.

    Annotate both by name, in this order (``outcome`` reads ``call_outcome``):
    ``.annotate(call_outcome=call_outcome, outcome=outcome)``. Named keywords let
    the type checker see the annotated fields.
    """
    withheld_q = _withheld_receipt_q()
    return (
        # A receipt with no execution (a registration's own call) reads its
        # registration's call.
        Coalesce(
            KeyTextTransform(
                "harness_outcome_status", "execution__call_execution__call_metadata"
            ),
            KeyTextTransform(
                "harness_outcome_status", "scenario__call_execution__call_metadata"
            ),
            Value(""),
            output_field=CharField(),
        ),
        # A call the user stopped is its own count, never an error; a skipped
        # scenario stays skipped.
        Case(
            When(
                (
                    Q(execution__call_execution__status__in=CANCELLED_CALL_STATUSES)
                    | Q(
                        execution__isnull=True,
                        scenario__call_execution__status__in=CANCELLED_CALL_STATUSES,
                    )
                )
                & ~Q(status__in=SKIPPED_HARNESS_STATUSES),
                then=Value("cancelled"),
            ),
            # An errored receipt explicitly attributed to the agent is a failed
            # verdict. Other errors are infrastructure health data and remain
            # errored, outside the pass-rate base.
            When(
                status="errored",
                body__failure__domain="agent",
                then=Value("failed"),
            ),
            # Ingestion keeps the sealed status even when grading the call finds an
            # environment fault.
            When(
                Q(status__in=("passed", "failed"), call_outcome__in=HARNESS_ERROR)
                & (
                    Q(body__failure__domain__isnull=True)
                    | ~Q(body__failure__domain="agent")
                ),
                then=Value("errored"),
            ),
            # A passed or failed receipt whose call has no score is not a scored
            # verdict: counted with the no-score calls, outside the pass rate.
            When(
                Q(status__in=("passed", "failed")) & Q(call_outcome=NO_SCORE),
                then=Value(NO_SCORE),
            ),
            When(
                Q(status="passed") & withheld_q,
                then=Value("skipped"),
            ),
            default=F("status"),
            output_field=CharField(),
        ),
    )


def _configured_eval_verdict(eval_data: Any, spec: EvalScoringSpec) -> str | None:
    """One configured eval's verdict on a stored call output, matching ``call_outcome``."""
    if not isinstance(eval_data, dict):
        return None
    if eval_data.get("reason_code") == REASON_INPUT_MISSING:
        return "error"
    status = str(eval_data.get("status") or "").strip().lower()
    if status in ERRORED_EVAL_STATUSES:
        return "error"
    if status in SKIPPED_EVAL_STATUSES:
        return "skipped"
    if status == "pending":
        return None
    return judge_stored_eval(eval_data, spec).outcome


def _receipt_outcome_with_evals(
    *,
    outcome: str,
    call_outcome: str,
    call_status: str | None,
    eval_outputs: Any,
    live_evals: LiveEvals,
    required_ids: frozenset[str],
    by_required: bool,
    withheld: bool = False,
) -> tuple[str, bool]:
    """Adjust a current receipt's graded outcome for configured evaluation verdicts.

    Mirrors ``call_outcome`` / ``_outcome_by_required`` so ``outcome_passed``,
    ``outcome_failed``, ``outcome_skipped``, ``outcome_no_score``, ``outcome_status``,
    and ``pass_rate`` reflect required (and active) evaluation failures consistently
    with ``graded_passed`` / ``graded_measured`` / ``graded_pass_rate``.
    """
    is_no_score = call_outcome == NO_SCORE
    if (
        outcome in ("cancelled", "errored", "failed")
        or call_status != CallExecution.CallStatus.COMPLETED
        or not isinstance(eval_outputs, dict)
        or not eval_outputs
    ):
        return outcome, is_no_score

    if by_required:
        required_verdicts = {
            _configured_eval_verdict(data, live_evals[eval_id].spec)
            for eval_id in required_ids
            if isinstance((data := eval_outputs.get(eval_id)), dict)
            and not is_worker_subject(data.get("subject"))
        }
        if "failed" in required_verdicts:
            return "failed", False
        if withheld:
            return "skipped", False
        if outcome == "passed" and (
            "error" in required_verdicts or "skipped" in required_verdicts
        ):
            return "skipped", False
        return outcome, is_no_score

    verdicts = {
        _configured_eval_verdict(data, live.spec)
        for eval_id, live in live_evals.items()
        if isinstance((data := eval_outputs.get(eval_id)), dict)
        and not is_worker_subject(data.get("subject"))
    }
    if "failed" in verdicts:
        return "failed", False
    if withheld:
        return "skipped", False
    if outcome == NO_SCORE and "passed" in verdicts:
        return ("skipped", False) if "error" in verdicts else ("passed", False)
    if outcome == "passed" and "error" in verdicts:
        return "skipped", False
    return outcome, is_no_score


def receipt_outcome_counts(
    job_ids: Iterable[uuid.UUID],
    *,
    jobs: Iterable[HostedHarnessJob] | None = None,
) -> dict[uuid.UUID, ReceiptTally]:
    """Each job's receipts counted by status, and how many of each belong to a call with no score.

    A call the user stopped counts as cancelled, receipt or not. Soft-deleted calls are not counted.
    Configured evaluation verdicts (including required-evaluation failures, errors, and skips) adjust
    each current receipt's graded outcome so run summaries agree with ``graded_passed`` /
    ``graded_measured``. ``job_ids`` must already be scoped to the caller."""
    job_list = list(jobs) if jobs is not None else None
    job_ids = [job.pk for job in job_list] if job_list is not None else list(job_ids)
    tallies: dict[uuid.UUID, ReceiptTally] = {}
    if not job_ids:
        return tallies
    from simulate.services.hosted_harness import (
        RERUN_EXECUTION_KEYS,
        current_receipt_filter,
    )

    current = Q(pk__in=[])
    selected_reruns = Q(pk__in=[])
    if job_list is not None:
        job_rows = job_list
        eval_run_test_ids = {job.run_test_id for job in job_rows if job.run_test_id}
    else:
        job_rows = list(
            HostedHarnessJob.no_workspace_objects.filter(pk__in=job_ids)
            .annotate(
                _has_evals=Exists(
                    SimulateEvalConfig.objects.filter(
                        run_test_id=OuterRef("run_test_id"), deleted=False
                    )
                )
            )
            .only("id", "current_attempt_number", "payload", "run_test_id")
        )
        eval_run_test_ids = {
            job.run_test_id
            for job in job_rows
            if job.run_test_id and getattr(job, "_has_evals", False)
        }
    for job in job_rows:
        current |= Q(job_id=job.pk) & current_receipt_filter(job)
        rerun_keys = (job.payload.get("metadata") or {}).get(RERUN_EXECUTION_KEYS)
        if rerun_keys:
            selected_reruns |= Q(
                test_execution__hosted_harness_job__id=job.pk,
                hosted_harness_execution__job_id=job.pk,
                hosted_harness_execution__execution_key__in=rerun_keys,
            )
    receipt_of_deleted_call = Q(execution__call_execution__deleted=True) | Q(
        execution__isnull=True, scenario__call_execution__deleted=True
    )
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(current).exclude(
        receipt_of_deleted_call
    )
    call_outcome, outcome = receipt_outcome_expressions()

    eval_context_by_job: dict[uuid.UUID, tuple[LiveEvals, frozenset[str], bool]] = {}
    if eval_run_test_ids:
        specs = live_eval_specs_by_run_test(eval_run_test_ids)
        for job in job_rows:
            live = specs.get(job.run_test_id) if job.run_test_id else None
            if live:
                required = live.required_ids()
                eval_context_by_job[job.pk] = (
                    live,
                    required,
                    judged_by_required_evals(required),
                )

    plain_job_ids = [job.pk for job in job_rows if job.pk not in eval_context_by_job]
    if plain_job_ids:
        plain_receipts = (
            receipts.filter(job_id__in=plain_job_ids)
            if eval_context_by_job
            else receipts
        )
        for row in (
            plain_receipts.annotate(call_outcome=call_outcome, outcome=outcome)
            .values("job_id", "outcome", "call_outcome")
            .annotate(count=Count("id"))
            .order_by()
        ):
            tally = tallies.setdefault(
                row["job_id"], {"by_status": {}, "no_score_by_status": {}}
            )
            status = row["outcome"]
            tally["by_status"][status] = (
                tally["by_status"].get(status, 0) + row["count"]
            )
            if row["call_outcome"] == NO_SCORE:
                tally["no_score_by_status"][status] = (
                    tally["no_score_by_status"].get(status, 0) + row["count"]
                )

    if eval_context_by_job:
        withheld_expr = Case(
            When(_withheld_receipt_q(), then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
        for (
            job_id,
            receipt_outcome,
            receipt_call_outcome,
            receipt_withheld,
            execution_id,
            exec_call_status,
            scen_call_status,
            exec_eval_outputs,
            scen_eval_outputs,
        ) in (
            receipts.filter(job_id__in=eval_context_by_job)
            .annotate(
                call_outcome=call_outcome,
                outcome=outcome,
                withheld=withheld_expr,
            )
            .values_list(
                "job_id",
                "outcome",
                "call_outcome",
                "withheld",
                "execution_id",
                "execution__call_execution__status",
                "scenario__call_execution__status",
                "execution__call_execution__eval_outputs",
                "scenario__call_execution__eval_outputs",
            )
            .order_by()
        ):
            live_evals, required_ids, by_required = eval_context_by_job[job_id]
            call_status = (
                exec_call_status if execution_id is not None else scen_call_status
            )
            eval_outputs = (
                exec_eval_outputs if execution_id is not None else scen_eval_outputs
            )
            final_status, is_no_score = _receipt_outcome_with_evals(
                outcome=receipt_outcome,
                call_outcome=receipt_call_outcome,
                call_status=call_status,
                eval_outputs=eval_outputs,
                live_evals=live_evals,
                required_ids=required_ids,
                by_required=by_required,
                withheld=bool(receipt_withheld),
            )
            tally = tallies.setdefault(
                job_id, {"by_status": {}, "no_score_by_status": {}}
            )
            tally["by_status"][final_status] = (
                tally["by_status"].get(final_status, 0) + 1
            )
            if is_no_score:
                tally["no_score_by_status"][final_status] = (
                    tally["no_score_by_status"].get(final_status, 0) + 1
                )
    # A rerun can stop or fail before replacing its old receipt. Only a current
    # receipt for this job and call takes precedence over the terminal call status.
    call_receipts = receipts.filter(
        Q(execution__call_execution_id=OuterRef("pk"))
        | Q(execution__isnull=True, scenario__call_execution_id=OuterRef("pk")),
        job_id=OuterRef("test_execution__hosted_harness_job__id"),
    )
    for row in (
        CallExecution.no_workspace_objects.filter(
            Q(status__in=CANCELLED_CALL_STATUSES)
            | (selected_reruns & Q(status=CallExecution.CallStatus.FAILED)),
            ~Exists(call_receipts),
            test_execution__hosted_harness_job__id__in=job_ids,
            deleted=False,
        )
        .annotate(
            harness_status=Coalesce(
                KeyTextTransform("harness_outcome_status", "call_metadata"),
                Value(""),
                output_field=CharField(),
            ),
            outcome=Case(
                When(status__in=CANCELLED_CALL_STATUSES, then=Value("cancelled")),
                When(
                    test_execution__hosted_harness_job__failure__domain="agent",
                    then=Value("failed"),
                ),
                default=Value("errored"),
            ),
        )
        .exclude(harness_status__in=SKIPPED_HARNESS_STATUSES)
        .values("test_execution__hosted_harness_job__id", "outcome")
        .annotate(count=Count("id"))
        .order_by()
    ):
        tally = tallies.setdefault(
            row["test_execution__hosted_harness_job__id"],
            {"by_status": {}, "no_score_by_status": {}},
        )
        status = row["outcome"]
        tally["by_status"][status] = tally["by_status"].get(status, 0) + row["count"]
    return tallies


def hosted_receipt_outcomes(
    execution_ids: Iterable[uuid.UUID], *, organization_id: uuid.UUID
) -> dict[uuid.UUID, ReceiptTally]:
    """Each hosted run's receipt tally by its execution id; a run with no hosted job of the caller's organisation is
    absent. ``execution_ids`` must already be scoped to the caller's workspace."""
    jobs = dict(
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id__in=list(execution_ids), organization_id=organization_id
        ).values_list("test_execution_id", "id")
    )
    tallies = receipt_outcome_counts(jobs.values())
    empty: ReceiptTally = {"by_status": {}, "no_score_by_status": {}}
    return {
        execution_id: tallies.get(job_id, empty)
        for execution_id, job_id in jobs.items()
    }
