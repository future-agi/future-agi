from __future__ import annotations

from typing import Any

# The status strings a row can carry that mean "not a real verdict yet (or
# not one any more)". Compared exactly as written -- case is not normalized.
#
# ``_FAILED_STATUS`` is a literal, not an import of
# ``model_hub.models.choices.StatusType``: that import pulls in the whole
# model_hub model layer (pandas, PIL, django.db.models, ...), and this module
# is imported at module scope by both ``simulate.services.test_executor`` and
# ``simulate.temporal.activities.xl``, so it must stay free of any
# model-layer import. The value matches ``StatusType.FAILED.value``.
_PENDING_STATUS = "pending"
_SKIPPED_STATUS = "skipped"
_FAILED_STATUS = "Failed"
# Written by the scoring sweeper when a job never delivered; a later grading
# must be free to replace it.
_TIMED_OUT_STATUS = "timed_out"
_NON_SEALING_STATUSES = {
    _PENDING_STATUS,
    _SKIPPED_STATUS,
    _FAILED_STATUS,
    _TIMED_OUT_STATUS,
}


def has_stored_verdict(call_execution, eval_config_id) -> bool:
    """True when the call already holds a sealed verdict row for this config.

    Shared by every sealed-verdict guard: the per-eval loop skip and the
    "skipped" payload write in ``TestExecutor._run_simulate_evaluations``,
    and the matching loop-skip and no-transcript guards in
    ``xl.py::_run_evaluations_standalone``.

    Only a pending placeholder, a skipped payload, a ``Failed`` grading, or a
    ``timed_out`` entry counts as unsealed -- any other non-empty row seals, not only a
    ``"Completed"`` one. That's deliberate: ``xl.py::_run_single_evaluation``
    writes no ``status`` key at all on a successful grade, so requiring an
    exact ``"Completed"`` match would treat a real verdict as unsealed and
    let ``skip_existing=True`` silently overwrite it.
    """
    return is_sealed_verdict(
        (call_execution.eval_outputs or {}).get(str(eval_config_id))
    )


def is_sealed_verdict(row) -> bool:
    """``has_stored_verdict`` for one stored row, when the call itself is not at hand."""
    if not row:
        return False
    if isinstance(row, dict) and row.get("status") in _NON_SEALING_STATUSES:
        return False
    return True


def is_pending_placeholder(row) -> bool:
    """A row a grading job holds open until its verdict lands."""
    return isinstance(row, dict) and row.get("status") == _PENDING_STATUS


# What the hosted harness itself filed for a call (its sub-goal verdicts, and results it graded under a result
# column), ingested from the run's receipt. The platform's evals never write this marker.
_HARNESS_SOURCE = "harness"


def is_harness_result(row: Any) -> bool:
    """A row the hosted harness filed, not one the platform graded."""
    return isinstance(row, dict) and row.get("source") == _HARNESS_SOURCE


def store_eval_row(outputs: dict[str, Any], key: str, row: dict[str, Any]) -> bool:
    """Write ``row`` into a call's ``eval_outputs`` under ``key``, unless that would put a skipped, not-run,
    failed or pending row over the harness's own result: a harness result is replaced only by a sealed platform
    verdict. Returns whether it was written.

    Every platform writer of a per-config row goes through this, so an evaluations-only rerun that re-grades a
    harness result column keeps the harness verdict when the regrade does not produce one of its own."""
    if is_harness_result(outputs.get(key)) and not is_sealed_verdict(row):
        return False
    outputs[key] = row
    return True
