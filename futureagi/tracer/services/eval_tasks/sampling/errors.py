"""Typed, sanitized sampling failures.

Deterministic contract failures subclass ``EvalTaskSelectionRejected`` so the
task activity fails fast with the message below instead of retrying a read
that cannot succeed. Transient read pressure and concurrent writers subclass
``EvalTaskReadBudgetExceeded`` so the bounded retry/deferral policy applies.
No message carries SQL, parameters or attribute values.
"""

from __future__ import annotations

from tracer.selectors.eval_tasks.row_resolver import (
    EvalTaskReadBudgetExceeded,
    EvalTaskSelectionRejected,
)
from tracer.services.trajectdb.errors import is_read_budget_error

MAX_UNIT_ID_BYTES = 2048
MAX_GROUP_VALUE_BYTES = 1024


class SamplingFilterRejected(EvalTaskSelectionRejected):
    """Task filters cannot be compiled into a sampling population."""


class SamplingValueTooLarge(EvalTaskSelectionRejected):
    """A unit identity or group-by value exceeds its documented byte bound."""


class SamplingReadCeilingExceeded(EvalTaskSelectionRejected):
    """A sampling read would exceed its configured row ceiling."""


class SamplingProofBoundExceeded(SamplingReadCeilingExceeded):
    """A live first-admission proof exceeds its configured bound."""


class SamplingReadPressure(EvalTaskReadBudgetExceeded):
    """A bounded read timed out or hit its memory budget; retry later."""


class SamplingReconcileBusy(EvalTaskReadBudgetExceeded):
    """Another reconcile holds this cohort's lease."""


class SamplingLeaseLost(EvalTaskReadBudgetExceeded):
    """This reconcile's lease or task revision changed; nothing more is written."""


def oversized_unit_message(policy: dict) -> str:
    """Name the bound a value broke, using only the policy's own keys. Values are
    never truncated, hashed or silently dropped from the population."""

    unit = policy.get("sampling_unit", "sampling")
    detail = ""
    if unit == "attribute":
        key = (policy.get("unit_attribute") or {}).get("key", "")
        detail = f" (contact attribute {key!r})"
    return (
        f"One {unit} sampling unit ID{detail} exceeds {MAX_UNIT_ID_BYTES} "
        "bytes in this window. Exclude those rows with a task filter or "
        "choose another sampling unit."
    )


def oversized_group_message(policy: dict, index: int) -> str:
    groups = policy.get("group_by") or []
    key = groups[index]["key"] if index < len(groups) else f"#{index + 1}"
    return (
        f"Group-by attribute {key!r} has a value longer than "
        f"{MAX_GROUP_VALUE_BYTES} bytes in this window. Remove it from group-by "
        "or exclude those rows with a task filter."
    )


def ceiling_exceeded(*, proof: bool) -> SamplingReadCeilingExceeded:
    if proof:
        return SamplingProofBoundExceeded(
            "The live first-admission proof for new contacts exceeds its read "
            "ceiling. Start a new live policy with a later start or narrow the "
            "task filters; no partial decision was saved."
        )
    return SamplingReadCeilingExceeded(
        "This sampling read exceeds its row ceiling. Narrow the window, "
        "task filters or group-by attributes."
    )


def read_pressure(exc: BaseException) -> SamplingReadPressure | None:
    """The typed error of a read that ran out of time or of the server's limits,
    or ``None`` to raise ``exc`` itself."""

    if isinstance(exc, EvalTaskReadBudgetExceeded):
        return None
    if isinstance(exc, TimeoutError) or is_read_budget_error(exc):
        return SamplingReadPressure(
            "The sampling read exceeded its time or memory budget. Retry later or "
            "narrow the window."
        )
    return None
