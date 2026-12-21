"""Run-level spend cap validation, accounting, and typed stop reason."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

RUN_WRITE_METADATA_KEY = "_futureagi_run_write"
SPEND_CAP_LIMIT_KEY = "max_cost_usd"
SPEND_CAP_STOP_REASON_TYPE = "spend_cap"
SPEND_CAP_STOP_REASON_CODE = "spend_cap_reached"
SPEND_CAP_MIN_USD = Decimal("0.000001")
SPEND_CAP_MAX_USD = Decimal("100000")


class SpendCapReached(ValueError):
    """Typed stop raised when an experiment run reaches its configured spend cap."""

    code = SPEND_CAP_STOP_REASON_CODE
    error_code = SPEND_CAP_STOP_REASON_CODE

    def __init__(
        self,
        *,
        cap_usd: Decimal | float | int | str,
        spent_usd: Decimal | float | int | str,
        run_id: Any = None,
        message: str | None = None,
    ) -> None:
        self.cap_usd = _to_decimal(cap_usd, name="cap_usd")
        self.spent_usd = _to_decimal(spent_usd, name="spent_usd")
        self.run_id = str(run_id) if run_id is not None else None
        self.message = message or _default_message(self.cap_usd, self.spent_usd)
        super().__init__(self.message)

    def to_stop_reason(self) -> dict[str, Any]:
        return build_spend_cap_stop_reason(
            cap_usd=self.cap_usd,
            spent_usd=self.spent_usd,
            message=self.message,
        )


def _to_decimal(value: Any, *, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite number.")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, float, str)):
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"{name} must be a finite number.") from exc
    else:
        raise ValueError(f"{name} must be a finite number.")
    if not dec.is_finite():
        raise ValueError(f"{name} must be a finite number.")
    return dec


def _default_message(cap: Decimal, spent: Decimal) -> str:
    return (
        f"Experiment run stopped: spend cap of ${cap.normalize()} reached "
        f"(spent ${spent.normalize()})."
    )


def parse_spend_cap_usd(value: Any) -> Decimal | None:
    """Validate and normalize a run-level spend cap in USD, or None when unset."""
    if value is None:
        return None
    cap = _to_decimal(value, name=SPEND_CAP_LIMIT_KEY)
    if cap < SPEND_CAP_MIN_USD or cap > SPEND_CAP_MAX_USD:
        raise ValueError(
            f"Run spend cap must be between {SPEND_CAP_MIN_USD} and {SPEND_CAP_MAX_USD} USD."
        )
    return cap


def experiment_spend_cap_usd(experiment: Any) -> Decimal | None:
    """Read the experiment's configured run-level spend cap from run_policy."""
    policy = getattr(experiment, "run_policy", None)
    if not isinstance(policy, Mapping):
        return None
    limits = policy.get("limits")
    raw = (
        limits.get(SPEND_CAP_LIMIT_KEY)
        if isinstance(limits, Mapping) and SPEND_CAP_LIMIT_KEY in limits
        else policy.get(SPEND_CAP_LIMIT_KEY)
    )
    return parse_spend_cap_usd(raw)


def pinned_run_spend_cap_usd(run: Any) -> Decimal | None:
    """Resolve the immutable run-level spend cap pinned on a run."""
    metadata = getattr(run, "metadata", None)
    if isinstance(metadata, Mapping):
        envelope = metadata.get(RUN_WRITE_METADATA_KEY)
        if isinstance(envelope, Mapping) and envelope.get("spend_cap_usd") is not None:
            return parse_spend_cap_usd(envelope.get("spend_cap_usd"))
    binding = getattr(run, "native_binding", None)
    if binding is not None:
        settings = getattr(binding, "effective_settings", None)
        if (
            isinstance(settings, Mapping)
            and settings.get(SPEND_CAP_LIMIT_KEY) is not None
        ):
            return parse_spend_cap_usd(settings.get(SPEND_CAP_LIMIT_KEY))
    experiment = getattr(run, "experiment", None)
    if experiment is not None:
        return experiment_spend_cap_usd(experiment)
    return None


def build_spend_cap_stop_reason(
    *,
    cap_usd: Decimal | float | int | str,
    spent_usd: Decimal | float | int | str,
    message: str | None = None,
) -> dict[str, Any]:
    """Build the canonical typed stop_reason payload for a spend-cap stop."""
    cap = _to_decimal(cap_usd, name="cap_usd")
    spent = _to_decimal(spent_usd, name="spent_usd")
    return {
        "type": SPEND_CAP_STOP_REASON_TYPE,
        "code": SPEND_CAP_STOP_REASON_CODE,
        "cap_usd": float(cap),
        "spent_usd": float(spent),
        "message": message or _default_message(cap, spent),
    }


def evaluate_spend_cap(
    *,
    cap_usd: Decimal | float | int | str | None,
    spent_usd: Decimal | float | int | str = 0,
    added_cost_usd: Decimal | float | int | str = 0,
) -> dict[str, Any] | None:
    """Return a typed stop_reason dict when cumulative spend reaches cap_usd."""
    cap = parse_spend_cap_usd(cap_usd)
    if cap is None:
        return None
    spent = _to_decimal(spent_usd, name="spent_usd")
    added = _to_decimal(added_cost_usd, name="added_cost_usd")
    if spent < 0 or added < 0:
        raise ValueError("Spend values must be non-negative.")
    total = spent + added
    if total >= cap:
        return build_spend_cap_stop_reason(cap_usd=cap, spent_usd=total)
    return None


def sum_item_costs(costs: Iterable[Any]) -> Decimal:
    """Sum non-null recorded item costs in exact Decimal arithmetic."""
    total = Decimal("0")
    for cost in costs:
        if cost is None:
            continue
        amount = _to_decimal(cost, name="cost")
        if amount < 0:
            raise ValueError("Recorded item cost must be non-negative.")
        total += amount
    return total


def run_stop_reason(run: Any) -> dict[str, Any] | None:
    """Read the persisted typed stop_reason from run metadata, if present."""
    metadata = getattr(run, "metadata", None)
    if not isinstance(metadata, Mapping):
        return None
    envelope = metadata.get(RUN_WRITE_METADATA_KEY)
    if isinstance(envelope, Mapping):
        reason = envelope.get("stop_reason")
        if isinstance(reason, Mapping) and isinstance(reason.get("code"), str):
            return dict(reason)
    reason = metadata.get("stop_reason")
    if isinstance(reason, Mapping) and isinstance(reason.get("code"), str):
        return dict(reason)
    return None


def apply_spend_cap_stop(
    run: Any,
    *,
    cap_usd: Decimal | float | int | str,
    spent_usd: Decimal | float | int | str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Mutate run state in-place to record a terminal spend-cap stop."""
    reason = build_spend_cap_stop_reason(cap_usd=cap_usd, spent_usd=spent_usd)
    metadata = dict(getattr(run, "metadata", None) or {})
    envelope = dict(metadata.get(RUN_WRITE_METADATA_KEY) or {})
    envelope["stop_reason"] = reason
    metadata[RUN_WRITE_METADATA_KEY] = envelope
    run.metadata = metadata
    if getattr(run, "status", None) not in {"completed", "failed", "cancelled"}:
        run.status = "cancelled"
    if getattr(run, "completed_at", None) is None:
        run.completed_at = now or datetime.now(UTC)
    return reason


def check_or_stop_run_spend_cap(
    run: Any,
    *,
    item_costs: Iterable[Any],
    added_cost_usd: Decimal | float | int | str = 0,
    cap_usd: Decimal | float | int | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Evaluate cumulative run costs and stop the run when its cap is reached."""
    existing = run_stop_reason(run)
    if existing and existing.get("code") == SPEND_CAP_STOP_REASON_CODE:
        return existing
    resolved_cap = (
        parse_spend_cap_usd(cap_usd)
        if cap_usd is not None
        else pinned_run_spend_cap_usd(run)
    )
    if resolved_cap is None:
        return None
    spent = sum_item_costs(item_costs)
    reason = evaluate_spend_cap(
        cap_usd=resolved_cap,
        spent_usd=spent,
        added_cost_usd=added_cost_usd,
    )
    if reason is None:
        return None
    return apply_spend_cap_stop(
        run,
        cap_usd=resolved_cap,
        spent_usd=spent + _to_decimal(added_cost_usd, name="added_cost_usd"),
        now=now,
    )


def assert_run_within_spend_cap(
    run: Any,
    *,
    item_costs: Iterable[Any] = (),
    cap_usd: Decimal | float | int | str | None = None,
    now: datetime | None = None,
) -> None:
    """Raise SpendCapReached if the run already hit or now hits its spend cap."""
    reason = check_or_stop_run_spend_cap(
        run,
        item_costs=item_costs,
        cap_usd=cap_usd,
        now=now,
    )
    if reason is not None:
        raise SpendCapReached(
            cap_usd=reason["cap_usd"],
            spent_usd=reason["spent_usd"],
            run_id=getattr(run, "id", None),
            message=reason.get("message"),
        )
