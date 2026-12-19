"""Human calibration of a finished run's graders.

A reviewer sets their own verdict (pass, fail or not applicable) on a grader's
result for a call. Agreement between each grader and those verdicts is read per
grader, and a revised grader can be graded again over only the calls people
labelled, without running the agent again.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import structlog
from django.db import transaction

from model_hub.utils import agreement
from model_hub.utils.judge_agreement import PASS_FAIL_LABELS, normalize_judge
from simulate.models import (
    CallExecution,
    RunVerdictOverride,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.utils.verdicts import is_sealed_verdict

logger = structlog.get_logger(__name__)

# Runs whose calls are graded and will not change underneath a reviewer. A
# cancelled run is left out: its calls are never graded again.
FINISHED_RUN_STATUSES = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
    }
)
# A re-grade runs in the request, one call after another, so it is kept small
# enough to finish well inside a request's time.
MAX_REGRADE_CALLS = 25
DEFAULT_PASS_THRESHOLD = 0.5
REVISION_FIELDS = ("template_id", "config", "mapping", "model")


class CalibrationRefused(Exception):
    """The calibration request cannot be applied; nothing was changed."""

    def __init__(
        self, message: str, status_code: int = 400, *, code: str | None = None
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def require_finished(test_execution: TestExecution) -> None:
    if test_execution.status not in FINISHED_RUN_STATUSES:
        raise CalibrationRefused(
            "Verdicts can only be reviewed on a finished run.", status_code=409
        )


def _run_eval_configs(test_execution: TestExecution) -> list[SimulateEvalConfig]:
    return list(
        SimulateEvalConfig.objects.filter(
            run_test_id=test_execution.run_test_id, deleted=False
        )
        .select_related("eval_template")
        .order_by("created_at")
    )


def _run_call(test_execution: TestExecution, call_execution_id) -> CallExecution:
    call = CallExecution.objects.filter(
        id=call_execution_id, test_execution=test_execution
    ).first()
    if call is None:
        raise CalibrationRefused("Call not found in this run.", status_code=404)
    return call


def _grader_config(test_execution: TestExecution, grader_key: str):
    return next(
        (
            config
            for config in _run_eval_configs(test_execution)
            if str(config.id) == str(grader_key)
        ),
        None,
    )


def set_override(
    *,
    test_execution: TestExecution,
    call_execution_id,
    grader_key: str,
    verdict: str,
    note: str = "",
    reviewer,
) -> RunVerdictOverride:
    """Set the reviewer's verdict on one grader for one call; setting again updates it."""
    require_finished(test_execution)
    call = _run_call(test_execution, call_execution_id)
    grader_key = str(grader_key)
    config = _grader_config(test_execution, grader_key)
    if config is None and grader_key not in (call.eval_outputs or {}):
        raise CalibrationRefused("This grader has no result on this call.", 404)
    run_test = test_execution.run_test
    override, _ = RunVerdictOverride.no_workspace_objects.update_or_create(
        call_execution=call,
        grader_key=grader_key,
        reviewer=reviewer,
        defaults={
            "organization_id": run_test.organization_id,
            "workspace_id": run_test.workspace_id,
            "test_execution": test_execution,
            "eval_config": config,
            "verdict": verdict,
            "note": note or "",
        },
    )
    return override


def clear_override(
    *, test_execution: TestExecution, call_execution_id, grader_key: str, reviewer
) -> bool:
    """Remove the reviewer's verdict; True when one was there."""
    require_finished(test_execution)
    call = _run_call(test_execution, call_execution_id)
    deleted, _ = RunVerdictOverride.no_workspace_objects.filter(
        call_execution=call, grader_key=str(grader_key), reviewer=reviewer
    ).delete()
    return bool(deleted)


def list_overrides(test_execution: TestExecution, grader_key: str | None = None):
    overrides = RunVerdictOverride.no_workspace_objects.filter(
        test_execution=test_execution
    ).select_related("reviewer")
    if grader_key:
        overrides = overrides.filter(grader_key=str(grader_key))
    return list(overrides.order_by("call_execution_id", "grader_key", "created_at"))


def grader_label(row: object, threshold: float) -> str | None:
    """A stored grader result as ``pass`` or ``fail``; None when it is not a readable verdict."""
    if not is_sealed_verdict(row):
        return None
    raw = row.get("output") if isinstance(row, dict) else row
    label = normalize_judge(raw, "score", threshold)
    return label if isinstance(label, str) else None


def _threshold(config) -> float:
    template = getattr(config, "eval_template", None)
    value = getattr(template, "pass_threshold", None)
    return DEFAULT_PASS_THRESHOLD if value is None else value


@dataclass
class _GraderPairs:
    pairs: list
    not_applicable: int
    unscored: int
    labelled_calls: set


def _grader_pairs(overrides, outputs_by_call, threshold) -> _GraderPairs:
    pairs = []
    not_applicable = 0
    unscored = 0
    calls = set()
    for override in overrides:
        if override.verdict == RunVerdictOverride.Verdict.NOT_APPLICABLE:
            not_applicable += 1
            continue
        calls.add(override.call_execution_id)
        row = (outputs_by_call.get(override.call_execution_id) or {}).get(
            override.grader_key
        )
        judge = grader_label(row, threshold)
        if judge is None:
            unscored += 1
            continue
        pairs.append((judge, override.verdict))
    return _GraderPairs(pairs, not_applicable, unscored, calls)


def run_agreement(
    test_execution: TestExecution, grader_key: str | None = None
) -> list[dict[str, Any]]:
    """Per grader: labelled count, agreement rate, Cohen's kappa and the constant-answer baseline.

    Each reviewer's pass or fail verdict on a call is one labelled pair with the
    grader's stored verdict on that call. Not-applicable verdicts are counted
    apart, and so are labels on calls the grader holds no readable verdict for.
    """
    from simulate.services.eval_config_edit import (
        harness_column_refusal,
        is_harness_managed,
    )
    from simulate.services.harness_evals import is_harness_run_test

    overrides = list_overrides(test_execution, grader_key)
    by_grader: dict[str, list[RunVerdictOverride]] = defaultdict(list)
    for override in overrides:
        by_grader[override.grader_key].append(override)
    configs = {str(config.id): config for config in _run_eval_configs(test_execution)}
    keys = list(configs) + [key for key in by_grader if key not in configs]
    if grader_key:
        keys = [key for key in keys if key == str(grader_key)]
    outputs_by_call = dict(
        CallExecution.objects.filter(
            id__in={override.call_execution_id for override in overrides}
        ).values_list("id", "eval_outputs")
    )
    harness_run: bool | None = None
    report = []
    for key in keys:
        config = configs.get(key)
        threshold = _threshold(config)
        grouped = _grader_pairs(by_grader.get(key, []), outputs_by_call, threshold)
        name = getattr(config, "name", None)
        if not name:
            sample = next(
                (
                    (outputs_by_call.get(o.call_execution_id) or {}).get(key)
                    for o in by_grader.get(key, [])
                ),
                None,
            )
            name = sample.get("name") if isinstance(sample, dict) else None
        regradable = config is not None
        if regradable and is_harness_managed(config):
            if harness_run is None:
                harness_run = is_harness_run_test(test_execution.run_test_id)
            regradable = (
                harness_column_refusal(
                    config, harness_run=harness_run, bare_rerun=True
                )
                is None
            )
        report.append(
            {
                "grader_key": key,
                "name": name or key,
                "eval_config_id": str(config.id) if config else None,
                "regradable": regradable,
                "labelled_calls": len(grouped.labelled_calls),
                "not_applicable": grouped.not_applicable,
                "unscored": grouped.unscored,
                **agreement.agreement_summary(grouped.pairs, PASS_FAIL_LABELS),
            }
        )
    return report


def labelled_call_ids(test_execution: TestExecution, grader_key: str) -> list:
    """The calls with a pass or fail verdict for this grader, in a stable order."""
    return list(
        RunVerdictOverride.no_workspace_objects.filter(
            test_execution=test_execution, grader_key=str(grader_key)
        )
        .exclude(verdict=RunVerdictOverride.Verdict.NOT_APPLICABLE)
        .values_list("call_execution_id", flat=True)
        .distinct()
        .order_by("call_execution_id")
    )


def _grade_call(call_execution_id, eval_config_id) -> None:
    """Grade one call with one config through the run's own grading path (and its billing)."""
    from simulate.services.test_executor import TestExecutor

    call = CallExecution.objects.select_related(
        "test_execution", "test_execution__run_test"
    ).get(id=call_execution_id)
    TestExecutor(initialize_voice_service=False)._run_simulate_evaluations(
        call,
        eval_config_ids=[str(eval_config_id)],
        skip_existing=False,
        skip_status_update=True,
    )


def _put_back(pended, call_id, eval_config_id) -> None:
    """Return a call whose re-grade raised to the verdict it held before, so its
    slot is not left pending. The kept copy of that verdict stays, as it does
    when a queued re-grade fails to dispatch."""
    from simulate.services.harness_run_evals import EVAL_QUEUED_KEY
    from simulate.services.run_regrade import NO_OUTPUT

    key = str(eval_config_id)
    with transaction.atomic():
        call = CallExecution.objects.select_for_update().filter(id=call_id).first()
        if call is None:
            return
        metadata = call.call_metadata or {}
        for name, previous in (
            ("eval_completed", pended.previous_eval_completed.get(call.id, NO_OUTPUT)),
            (EVAL_QUEUED_KEY, pended.previous_eval_queued.get(call.id, NO_OUTPUT)),
        ):
            if previous is NO_OUTPUT:
                metadata.pop(name, None)
            else:
                metadata[name] = previous
        metadata["eval_started"] = False
        call.call_metadata = metadata
        outputs = call.eval_outputs or {}
        previous = pended.previous_outputs.get(call.id, {}).get(key, NO_OUTPUT)
        if previous is NO_OUTPUT:
            outputs.pop(key, None)
        else:
            outputs[key] = previous
        call.eval_outputs = outputs
        call.save(update_fields=["call_metadata", "eval_outputs", "updated_at"])


def regrade_labelled_calls(
    *,
    test_execution: TestExecution,
    grader_key: str,
    revision: dict[str, Any] | None,
    user,
    organization,
    workspace,
) -> dict[str, Any]:
    """Grade the labelled calls of a run again with a (revised) grader and return the new agreement.

    Only calls a reviewer labelled pass or fail are graded; the agent is not run
    again and no other call is touched. ``revision`` optionally edits the grader
    first (template, config, mapping or model), the same edit the evaluation
    config endpoint applies. Every verdict replaced is kept, as other re-grades keep them.
    """
    from simulate.services.eval_config_edit import (
        HARNESS_RESULT_COLUMN,
        EvalConfigEditRefused,
        harness_column_refusal,
        is_harness_managed,
        update_eval_config,
    )
    from simulate.services.eval_result_store import question_definition
    from simulate.services.harness_evals import (
        EvalSelectionRefused,
        harness_artifact_level,
        is_harness_run_test,
        require_recording_if_mapped,
    )
    from simulate.services.run_regrade import pend_evals

    require_finished(test_execution)
    config = _grader_config(test_execution, grader_key)
    if config is None:
        raise CalibrationRefused(
            "Only an evaluation of this run can be graded again.", 404
        )
    call_ids = labelled_call_ids(test_execution, grader_key)
    if not call_ids:
        raise CalibrationRefused("Label at least one call for this grader first.")
    if len(call_ids) > MAX_REGRADE_CALLS:
        raise CalibrationRefused(
            f"At most {MAX_REGRADE_CALLS} labelled calls can be graded again at once."
        )

    before = run_agreement(test_execution, grader_key)
    definition_before_edit = question_definition(config)
    requested = revision or {}
    edits = {key: requested[key] for key in REVISION_FIELDS if key in requested}
    if is_harness_managed(config):
        harness_run = (
            False if edits else is_harness_run_test(test_execution.run_test_id)
        )
        refusal = harness_column_refusal(
            config, harness_run=harness_run, bare_rerun=not edits
        )
        if refusal is not None:
            raise CalibrationRefused(refusal, 409, code=HARNESS_RESULT_COLUMN)
    if edits:
        artifact_level = harness_artifact_level(test_execution.run_test_id)

        def keeps_what_it_reads(edited):
            require_recording_if_mapped(
                edited.name or "This evaluation", edited.mapping, artifact_level
            )

        try:
            update_eval_config(
                config,
                edits,
                organization=organization,
                workspace=workspace,
                before_save=keeps_what_it_reads,
            )
        except (EvalConfigEditRefused, EvalSelectionRefused) as refused:
            raise CalibrationRefused(str(refused)) from refused

    run_test = test_execution.run_test
    with transaction.atomic():
        pended = pend_evals(
            [str(call_id) for call_id in call_ids],
            [config],
            organization_id=run_test.organization_id,
            workspace_id=run_test.workspace_id,
            replaced_by=user,
            definitions={str(config.id): definition_before_edit},
        )
    failed = []
    for call_id in call_ids:
        try:
            _grade_call(call_id, config.id)
        except Exception:
            logger.exception(
                "run_calibration_regrade_call_failed",
                test_execution_id=str(test_execution.id),
                call_execution_id=str(call_id),
                eval_config_id=str(config.id),
            )
            failed.append(str(call_id))
            try:
                _put_back(pended, call_id, config.id)
            except Exception:
                logger.exception(
                    "run_calibration_regrade_put_back_failed",
                    call_execution_id=str(call_id),
                    eval_config_id=str(config.id),
                )
    after = run_agreement(test_execution, grader_key)
    return {
        "grader_key": str(config.id),
        "regraded_calls": [str(call_id) for call_id in call_ids],
        "failed_calls": failed,
        "before": before[0] if before else None,
        "after": after[0] if after else None,
    }
