from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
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


def pending_placeholder(replaced: Any, *, bill_to: str | None = None) -> dict[str, Any]:
    """The ``pending`` row a regrade writes over ``replaced`` while it grades. A harness result is held inside it,
    so a regrade that ends without a sealed verdict of its own puts the harness result back (``store_eval_row``).
    A placeholder written over another placeholder keeps the harness result that one holds, never its payer.

    ``bill_to`` is the fix that pays for this grading when it is not the run's own: a later winner's top-up of a
    check run another fix claimed. The eval task reads it from the row (``top_up_payer``), so no argument is added
    to what crosses the queue."""
    row: dict[str, Any] = {"status": _PENDING_STATUS}
    held = replaced if is_harness_result(replaced) else held_harness_result(replaced)
    if held is not None:
        row["held"] = held
    if bill_to:
        row["bill_to"] = bill_to
    return row


def top_up_payer(row: Any) -> str | None:
    """The fix a pending row's grading is billed to, when it is not the run's own."""
    payer = row.get("bill_to") if is_pending_placeholder(row) else None
    return payer if isinstance(payer, str) else None


def held_harness_result(row: Any) -> dict[str, Any] | None:
    """The harness result a pending placeholder holds, or None."""
    held = row.get("held") if is_pending_placeholder(row) else None
    return held if is_harness_result(held) else None


def store_eval_row(outputs: dict[str, Any], key: str, row: dict[str, Any]) -> bool:
    """Write ``row`` into a call's ``eval_outputs`` under ``key``, unless that would put a skipped, not-run,
    failed or pending row over the harness's own result: a harness result is replaced only by a sealed platform
    verdict. A harness result a regrade's placeholder holds is put back instead. Returns whether anything was
    written.

    Every platform writer of a per-config row goes through this, and every writer of a pending row uses
    ``pending_placeholder``, so an evaluations-only rerun, an edit-and-rerun or a regrade that re-grades a harness
    result column keeps the harness verdict when it does not produce one of its own. The only direct writes left
    are rollbacks that put back exactly the row a failed dispatch replaced."""
    current = outputs.get(key)
    if not is_sealed_verdict(row):
        if is_harness_result(current):
            return False
        held = held_harness_result(current)
        if held is not None:
            outputs[key] = held
            return True
    outputs[key] = row
    return True


def _str_or_none(value: Any) -> str | None:
    return str(value) if value is not None else None


def eval_config_revision(eval_config: Any) -> str:
    """Deterministic digest of the evaluator definition that produced a verdict.

    Captures the attachment's grading configuration and its template's grading
    fields (never ``status``, ``updated_at``, or the live ``config["required"]``
    gate flag). Pure attribute reads so this module stays free of model imports.
    """
    template = getattr(eval_config, "eval_template", None)
    raw_config = getattr(eval_config, "config", None)
    grading_config = (
        {k: v for k, v in raw_config.items() if k != "required"}
        if isinstance(raw_config, Mapping)
        else {}
    )
    payload: dict[str, Any] = {
        "eval_template_id": _str_or_none(
            getattr(eval_config, "eval_template_id", None)
        ),
        "config": grading_config,
        "mapping": getattr(eval_config, "mapping", None),
        "model": getattr(eval_config, "model", None),
        "kb_id": _str_or_none(getattr(eval_config, "kb_id_id", None)),
        "filters": getattr(eval_config, "filters", None),
    }
    if template is not None:
        payload["template"] = {
            "config": getattr(template, "config", None),
            "criteria": getattr(template, "criteria", None),
            "choices": getattr(template, "choices", None),
            "multi_choice": getattr(template, "multi_choice", None),
            "model": getattr(template, "model", None),
            "eval_type": getattr(template, "eval_type", None),
            "output_type_normalized": getattr(template, "output_type_normalized", None),
            "pass_threshold": getattr(template, "pass_threshold", None),
            "choice_scores": getattr(template, "choice_scores", None),
            "aggregation_enabled": getattr(template, "aggregation_enabled", None),
            "aggregation_function": getattr(template, "aggregation_function", None),
        }
    encoded = json.dumps(
        payload, sort_keys=True, default=str, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def stored_eval_revision(row: Any) -> str | None:
    """The evaluator revision digest recorded on a stored verdict row, if any."""
    if not isinstance(row, Mapping):
        return None
    rev = row.get("eval_revision")
    return rev if isinstance(rev, str) and rev else None


def is_current_verdict(row: Any, expected_revision: str | None = None) -> bool:
    """True when ``row`` is a sealed verdict and does not carry a different
    evaluator revision than ``expected_revision``."""
    if not is_sealed_verdict(row):
        return False
    if expected_revision is None:
        return True
    row_rev = stored_eval_revision(row)
    return row_rev is None or row_rev == expected_revision
