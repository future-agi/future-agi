"""Variable Data Retention Policy & Incremental Extension Rating Service.

Implements Pricing V2 variable trace, gateway log, eval result, and simulation
recording retention policies with:
- Plan-enforced tier-included floors and allowed retention windows
- Custom Enterprise day windows (1–3650 days)
- Transparent incremental GB-month & per-day overage pricing (Decimal precision)
- Gateway log storage mode pricing (Off $0, Raw $0.50/GB, Full Observe $1.00/GB)
- 7-day deletion grace window + explicit confirmation on window shortening
- Immediate Entitlements cache invalidation
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, TypeVar

import structlog
from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from tfc.retention_switch import retention_deletes, runs_cloud

try:
    from ee.usage.models.retention_policy import (
        CANONICAL_RETENTION_DATA_TYPES,
        GatewayLogStorageModeChoices,
        OrganizationRetentionPolicy,
        RetentionDataTypeChoices,
        normalize_gateway_log_storage_mode,
        normalize_retention_data_type,
    )
except ModuleNotFoundError:

    class GatewayLogStorageModeChoices:  # type: ignore[no-redef]
        OFF = "off"
        RAW_050 = "raw_050"
        OBSERVE_100 = "observe_100"

    class RetentionDataTypeChoices:  # type: ignore[no-redef]
        TRACES = "traces"
        GATEWAY_LOGS = "gateway_logs"
        EVAL_RESULTS = "eval_results"
        SIMULATION_RECORDINGS = "simulation_recordings"

    CANONICAL_RETENTION_DATA_TYPES = (
        RetentionDataTypeChoices.TRACES,
        RetentionDataTypeChoices.GATEWAY_LOGS,
        RetentionDataTypeChoices.EVAL_RESULTS,
        RetentionDataTypeChoices.SIMULATION_RECORDINGS,
    )
    OrganizationRetentionPolicy = None  # type: ignore[misc, assignment]

    def normalize_gateway_log_storage_mode(value: str | None) -> str | None:
        if value is None:
            return None
        val = str(value).strip().lower()
        return (
            val
            if val in ("off", "raw_050", "observe_100")
            else GatewayLogStorageModeChoices.RAW_050
        )

    def normalize_retention_data_type(value: str | None) -> str | None:
        if value is None:
            return None
        return str(value).strip().lower()


logger = structlog.get_logger(__name__)

SHORTENING_GRACE_DAYS = 7
MAX_ENTERPRISE_CUSTOM_DAYS = 3650
# retention_days of a row that holds no window anyone chose: it was saved for its
# gateway log storage mode, or its first window still waits out the grace. The
# page shows the plan's included days for it, and nothing expires.
NO_CHOSEN_WINDOW = 0

TWO_DP = Decimal("0.01")
FOUR_DP = Decimal("0.0001")
THIRTY_DAYS = Decimal("30")


class RecordingStorageDeleteError(RuntimeError):
    """Raised when deleting a managed recording object from storage fails."""


class RetentionPolicyError(ValueError):
    """Domain validation error raised on invalid retention policy requests."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_retention_policy",
        status_code: int = 400,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class PlanRetentionConfig:
    plan_key: str
    plan_label: str
    included_days: int
    allowed_windows: tuple[int, ...]
    extension_rate_usd_per_gb_month: Decimal
    plan_minimum_usd: Decimal
    counts_toward_minimum: bool
    allow_custom_days: bool = False


PLAN_RETENTION_CONFIGS: dict[str, PlanRetentionConfig] = {
    "developer": PlanRetentionConfig(
        plan_key="developer",
        plan_label="Developer",
        included_days=14,
        allowed_windows=(14,),
        extension_rate_usd_per_gb_month=Decimal("0.20"),
        plan_minimum_usd=Decimal("0.00"),
        counts_toward_minimum=False,
        allow_custom_days=False,
    ),
    "team": PlanRetentionConfig(
        plan_key="team",
        plan_label="Team",
        included_days=30,
        allowed_windows=(30, 90),
        extension_rate_usd_per_gb_month=Decimal("0.20"),
        plan_minimum_usd=Decimal("29.00"),
        counts_toward_minimum=True,
        allow_custom_days=False,
    ),
    "business": PlanRetentionConfig(
        plan_key="business",
        plan_label="Business",
        included_days=90,
        allowed_windows=(90, 180, 365),
        extension_rate_usd_per_gb_month=Decimal("0.20"),
        plan_minimum_usd=Decimal("150.00"),
        counts_toward_minimum=True,
        allow_custom_days=False,
    ),
    "enterprise": PlanRetentionConfig(
        plan_key="enterprise",
        plan_label="Enterprise",
        included_days=365,
        allowed_windows=(90, 180, 365, 730),
        extension_rate_usd_per_gb_month=Decimal("0.20"),
        plan_minimum_usd=Decimal("0.00"),
        counts_toward_minimum=True,
        allow_custom_days=True,
    ),
}

# Map internal DB PlanChoices / ContractPlanKeyChoices -> Pricing V2 retention tier.
# Matches Cloud billing.yaml legacy_plan_aliases exactly so self-hosted and Cloud
# retention previews never diverge on legacy aliases (payg/startup -> team, boost/scale -> business).
PLAN_TO_RETENTION_TIER: dict[str, str] = {
    "free": "developer",
    "developer": "developer",
    "payg": "team",
    "startup": "team",
    "team": "team",
    "boost": "business",
    "scale": "business",
    "business": "business",
    "enterprise": "enterprise",
    "custom": "enterprise",
}

GATEWAY_LOG_STORAGE_RATES_USD_PER_GB: dict[str, Decimal] = {
    GatewayLogStorageModeChoices.OFF: Decimal("0.00"),
    GatewayLogStorageModeChoices.RAW_050: Decimal("0.50"),
    GatewayLogStorageModeChoices.OBSERVE_100: Decimal("1.00"),
}

DATA_TYPE_LABELS: dict[str, str] = {
    RetentionDataTypeChoices.TRACES: "Traces & spans",
    RetentionDataTypeChoices.GATEWAY_LOGS: "Gateway logs",
    RetentionDataTypeChoices.EVAL_RESULTS: "Eval results",
    RetentionDataTypeChoices.SIMULATION_RECORDINGS: "Simulation recordings",
}

# Canonical Stripe V2 Billing Meter event names for retention & variable metering.
STRIPE_V2_RETENTION_METERS: dict[str, str] = {
    RetentionDataTypeChoices.TRACES: "fagi_trace_retention_gb_days",
    RetentionDataTypeChoices.GATEWAY_LOGS: "fagi_gateway_log_retention_gb_days",
    RetentionDataTypeChoices.EVAL_RESULTS: "fagi_eval_runs",
    RetentionDataTypeChoices.SIMULATION_RECORDINGS: "fagi_trace_retention_gb_days",
}


def plan_windows_enforced() -> bool:
    """Whether the retention jobs may apply windows that come from the plan.

    Plan windows are grandfathered and per-organization ``PlanEntitlement`` rows,
    contract windows and a plan's included days. The per-organization rows can
    hold a window a Cloud customer chose, but plan and contract syncs write the
    same rows and nothing tells them apart. So all of them expire data only on
    the Cloud deployment with ``RETENTION_ENFORCE_PLAN_WINDOWS`` on. Any doubt
    answers False. The setting governs the two daily jobs of this app
    (``org-data-retention-enforcement`` and ``agentcc-log-retention``), not the
    ``retention-soft-delete`` job of ``ee.cloud``.
    """
    if getattr(settings, "RETENTION_ENFORCE_PLAN_WINDOWS", False) is not True:
        return False
    try:
        from ee.usage.deployment import DeploymentMode

        return DeploymentMode.is_cloud()
    except Exception:  # noqa: BLE001 - an unknown deployment never expires by plan
        logger.warning("retention_deployment_check_failed", exc_info=True)
        return False


def _default_gateway_log_storage_mode(*, self_hosted: bool) -> str:
    """Mode of an organization with no gateway_logs row (it never chose one).

    Cloud bills stored gateway logs, so nothing is stored until the
    organization turns storage on. A self-hosted install never bills storage
    and keeps storing, as agentcc's ingestion does
    (``agentcc.services.log_ingestion._default_log_storage_mode``). Changing
    the retention window of a stream never turns paid storage on.
    """
    if self_hosted:
        return GatewayLogStorageModeChoices.RAW_050
    return GatewayLogStorageModeChoices.OFF


def _current_gateway_log_storage_mode(organization, policy, *, self_hosted: bool):
    """The mode that is used now, saved here or not.

    A self-hosted organization that saved none here can have one in its gateway
    config. That one is used, so it is shown, and new days do not replace it.
    """
    if policy is not None:
        return policy.gateway_log_storage_mode
    if not self_hosted:
        from agentcc.services.log_ingestion import stored_logs_before_the_price
        from ee.usage.deployment import DeploymentMode

        if DeploymentMode.is_cloud() and stored_logs_before_the_price(organization.pk):
            return GatewayLogStorageModeChoices.RAW_050
        return _default_gateway_log_storage_mode(self_hosted=False)
    from agentcc.services.config_push import resolve_org_log_storage_mode

    return resolve_org_log_storage_mode(str(organization.pk))


# Stores the same as raw_050 until its requests reach Observe. An organization that
# has it keeps it; nobody can choose it anew.
LOG_STORAGE_MODES_NOT_OFFERED = frozenset({GatewayLogStorageModeChoices.OBSERVE_100})


def _require_offered_log_storage_mode(
    organization, proposed: str | None, current: str
) -> None:
    """Nobody is refused the mode that is saved, or that the gateway runs with."""
    if proposed not in LOG_STORAGE_MODES_NOT_OFFERED or proposed == current:
        return
    from agentcc.services.config_push import resolve_org_log_storage_mode

    if proposed != resolve_org_log_storage_mode(str(organization.pk)):
        raise RetentionPolicyError(
            "This log storage mode cannot be chosen at the moment. It stores the "
            "same as Raw gateway logs. Nothing was changed.",
            code="mode_not_offered",
        )


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _q4(val: Decimal) -> Decimal:
    return val.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


_T = TypeVar("_T")


def _call_with_strict(
    fn: Callable[..., _T], *args: Any, strict: bool, **kwargs: Any
) -> _T:
    """Pass ``strict=True`` when ``fn`` accepts it, preserving compatibility with patched helpers."""
    if strict:
        try:
            params: Mapping[str, inspect.Parameter] = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "strict" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return fn(*args, strict=True, **kwargs)
    return fn(*args, **kwargs)


def _an_older_plan_stands_in(sub, state: Mapping[str, Any]) -> bool:
    """Whether ``state`` names the stored older plan of an organization that holds a new
    one. ``state_for`` answers so, without a mark, where the payment provider is not set
    up, as in a worker that lacks its settings."""
    if state.get("is_v2_subscription") or not getattr(
        sub, "stripe_subscription_id", None
    ):
        return False
    from ee.usage.models.usage import PlanEntitlement

    return PlanEntitlement.objects.filter(
        organization_id=sub.organization_id,
        feature="pricing_v2_subscription",
        value_bool=True,
        deleted=False,
    ).exists()


def resolve_org_plan_config(
    organization, *, strict: bool = False
) -> PlanRetentionConfig:
    """Resolve the Pricing V2 retention tier for an organization.

    Precedence:
    1. Active, non-expired ``OrganizationBillingContract.plan_key``
       (with optional ``observe_retention_days`` override; ``PENDING_PAYMENT``
       contracts are NEVER granted contract retention windows before payment)
    2. ``OrganizationSubscription.plan``
    3. Fallback to ``developer``
    """
    raw_plan: str | None = None
    custom_included_days: int | None = None

    try:
        from django.db.models import Q

        from ee.usage.models.custom_billing import (
            ContractStatusChoices,
            OrganizationBillingContract,
        )

        today = timezone.now().date()
        contract = (
            OrganizationBillingContract.objects.filter(
                organization=organization,
                deleted=False,
                status=ContractStatusChoices.ACTIVE,
            )
            .filter(Q(contract_end_date__isnull=True) | Q(contract_end_date__gte=today))
            .order_by("-contract_start_date", "-created_at")
            .only(
                "plan_key",
                "contract_start_date",
                "contract_end_date",
                "observe_retention_days",
                "extra_limits",
            )
            .first()
        )
        if contract is not None:
            raw_plan = contract.plan_key
            raw_days = contract.observe_retention_days
            if raw_days is None and isinstance(contract.extra_limits, dict):
                raw_days = contract.extra_limits.get("observe_retention_days")
            if raw_days is not None:
                try:
                    parsed = int(raw_days)
                    if 1 <= parsed <= MAX_ENTERPRISE_CUSTOM_DAYS:
                        custom_included_days = parsed
                except (TypeError, ValueError):
                    if strict:
                        raise
    except ImportError:
        logger.debug("retention_contract_module_unavailable")
    except Exception:  # noqa: BLE001 - best-effort contract lookup unless strict
        if strict:
            raise
        logger.debug("retention_contract_lookup_failed", exc_info=True)

    # Check Pricing V2 subscription tier when no active contract defines the plan
    # (Cloud V2 orgs store legacy OrganizationSubscription.plan='payg' while their
    # active V2 plan is developer/team/business/enterprise).
    if raw_plan is None:
        try:
            from ee.cloud.billing.billing_v2_views import (
                _subscription as _v2_subscription,
            )
            from ee.cloud.billing.billing_v2_views import (
                catalog as _v2_catalog,
            )
            from ee.cloud.billing.billing_v2_views import (
                state_for as _v2_state_for,
            )

            v2_sub = _v2_subscription(organization)
            v2_state = _v2_state_for(organization, v2_sub, _v2_catalog())
            if (
                strict
                and isinstance(v2_state, dict)
                and (
                    v2_state.get("state_unverified")
                    or _an_older_plan_stands_in(v2_sub, v2_state)
                )
            ):
                # state_for() swallows billing errors and maps the legacy plan.
                raise LookupError("cloud v2 plan state unverified")
            v2_plan = v2_state.get("plan") if isinstance(v2_state, dict) else None
            if v2_plan:
                raw_plan = str(v2_plan)
        except ImportError:
            logger.debug("retention_cloud_v2_module_unavailable")
        except Exception:  # noqa: BLE001 - optional cloud v2 state lookup unless strict
            if strict:
                raise
            logger.debug("retention_cloud_v2_state_lookup_failed", exc_info=True)

    if raw_plan is None:
        try:
            from ee.usage.models.usage import OrganizationSubscription

            sub = OrganizationSubscription.objects.filter(
                organization=organization,
                deleted=False,
            ).first()
            if sub is not None:
                raw_plan = getattr(sub, "plan_v2", None) or sub.plan
        except ImportError:
            raw_plan = None
        except Exception:  # noqa: BLE001 - best-effort subscription lookup unless strict
            if strict:
                raise
            raw_plan = None

    plan_name = str(raw_plan or "").strip().lower()
    if strict and raw_plan is not None and plan_name not in PLAN_TO_RETENTION_TIER:
        # Taken for the smallest plan it would cut every longer window.
        raise LookupError("unknown plan name")
    tier_key = PLAN_TO_RETENTION_TIER.get(plan_name or "developer", "developer")
    base = PLAN_RETENTION_CONFIGS[tier_key]

    if custom_included_days is not None and custom_included_days != base.included_days:
        windows = tuple(sorted(set(base.allowed_windows) | {custom_included_days}))
        return PlanRetentionConfig(
            plan_key=base.plan_key,
            plan_label=base.plan_label,
            included_days=custom_included_days,
            allowed_windows=windows,
            extension_rate_usd_per_gb_month=base.extension_rate_usd_per_gb_month,
            plan_minimum_usd=base.plan_minimum_usd,
            counts_toward_minimum=base.counts_toward_minimum,
            allow_custom_days=base.allow_custom_days or tier_key == "enterprise",
        )
    return base


def _get_org_hard_spend_cap_usd(organization) -> Decimal | None:
    """Return active org hard pause spend cap in USD if configured."""
    try:
        from ee.usage.models.usage import UsageBudget

        budget = (
            UsageBudget.objects.filter(
                organization=organization,
                deleted=False,
                is_active=True,
                action="pause",
            )
            .order_by("threshold_value")
            .values_list("threshold_value", flat=True)
            .first()
        )
        if budget is not None:
            val = Decimal(str(budget))
            if val > Decimal("0"):
                return _q2(val)
    except Exception:  # noqa: BLE001 - best-effort budget cap lookup
        logger.debug("retention_hard_spend_cap_lookup_failed", exc_info=True)
    return None


def _get_measured_stored_gb_30d(
    organization,
    stored_gb_map: dict[str, Decimal | float | int] | None = None,
) -> dict[str, Decimal]:
    """Return measured 30-day volume (GB) per canonical data type.

    Uses ``stored_gb_map`` if provided (for deterministic rating/tests); otherwise
    reads real ``UsageDailyRollup`` storage rows when available and defaults honestly
    to ``Decimal("0.00")`` when no volume has been recorded.
    """
    result = {dt: Decimal("0.00") for dt in CANONICAL_RETENTION_DATA_TYPES}
    if stored_gb_map is not None:
        for raw_k, raw_v in stored_gb_map.items():
            dt = normalize_retention_data_type(raw_k)
            if dt and raw_v is not None:
                try:
                    val = Decimal(str(raw_v))
                    result[dt] = _q2(max(Decimal("0.00"), val))
                except Exception:  # noqa: BLE001 - skip malformed stored GB override
                    logger.debug("retention_stored_gb_parse_failed", key=raw_k)
        return result

    try:
        from django.db.models import Sum

        from ee.usage.models import usage as usage_models

        usage_daily_rollup = getattr(usage_models, "UsageDailyRollup", None)
        if usage_daily_rollup is None:
            return result

        cutoff = timezone.now().date() - timedelta(days=30)
        rows = (
            usage_daily_rollup.objects.filter(
                organization=organization,
                date__gte=cutoff,
                dimension__in=(
                    "storage",
                    "gateway_logs",
                    "gateway_logs_gb",
                    "tracing_events",
                ),
            )
            .values("dimension")
            .annotate(total=Sum("total_quantity"))
        )
        for row in rows:
            dim = row.get("dimension")
            qty = Decimal(str(row.get("total") or 0))
            if qty <= 0:
                continue
            if dim == "storage":
                result[RetentionDataTypeChoices.TRACES] = _q2(qty)
            elif dim in ("gateway_logs", "gateway_logs_gb"):
                result[RetentionDataTypeChoices.GATEWAY_LOGS] = _q2(qty)
    except Exception:  # noqa: BLE001 - best-effort 30d volume rollup read
        logger.debug("retention_measured_gb_lookup_failed", exc_info=True)
    return result


def compute_incremental_retention_cost(
    *,
    target_days: int,
    included_days: int,
    stored_gb_30d: Decimal,
    rate_usd_per_gb_month: Decimal,
) -> dict[str, Decimal | int]:
    """Calculate transparent incremental retention extension cost.

    Formula (per Pricing V2 audit §3.1):
    - ``extra_days = max(0, target_days - included_days)``
    - ``avg_daily_gb = stored_gb_30d / 30``
    - ``extra_gb_month = avg_daily_gb * extra_days``
    - ``monthly_usd = extra_gb_month * rate_usd_per_gb_month``
    - ``per_day_usd = avg_daily_gb * rate_usd_per_gb_month``
    """
    extra_days = max(0, int(target_days) - int(included_days))
    vol = max(Decimal("0.00"), Decimal(str(stored_gb_30d)))
    rate = max(Decimal("0.00"), Decimal(str(rate_usd_per_gb_month)))

    avg_daily_gb = vol / THIRTY_DAYS if vol > 0 else Decimal("0.00")
    extra_gb_month = (
        _q2(avg_daily_gb * Decimal(extra_days)) if extra_days > 0 else Decimal("0.00")
    )
    monthly_usd = _q2(extra_gb_month * rate)
    per_day_usd = _q4(avg_daily_gb * rate) if extra_days > 0 else Decimal("0.0000")
    gb_days = _q2(vol * Decimal(extra_days)) if extra_days > 0 else Decimal("0.00")

    return {
        "extra_days": extra_days,
        "extra_gb_month": extra_gb_month,
        "extra_gb_days": gb_days,
        "rate_usd_per_gb_month": _q2(rate),
        "per_day_usd": per_day_usd,
        "monthly_usd": monthly_usd,
    }


def _validate_days_for_plan(
    plan_cfg: PlanRetentionConfig, data_type: str, target_days: int
) -> bool:
    """Validate target_days against the org's plan tier floor and allowed windows.

    Returns ``True`` when the window is a custom Enterprise override outside the standard preset list.
    """
    if not isinstance(target_days, int) or isinstance(target_days, bool):
        raise RetentionPolicyError(
            f"Retention days for {data_type} must be an integer."
        )
    if target_days < 1 or target_days > MAX_ENTERPRISE_CUSTOM_DAYS:
        raise RetentionPolicyError(
            f"Retention days must be between 1 and {MAX_ENTERPRISE_CUSTOM_DAYS}."
        )
    if target_days < plan_cfg.included_days and not plan_cfg.allow_custom_days:
        raise RetentionPolicyError(
            f"{plan_cfg.plan_label} plan includes a minimum of {plan_cfg.included_days} days; "
            f"cannot set {data_type} below {plan_cfg.included_days} days.",
            code="below_tier_included_floor",
        )
    if target_days in plan_cfg.allowed_windows:
        return False
    if plan_cfg.allow_custom_days:
        if target_days < min(plan_cfg.allowed_windows):
            raise RetentionPolicyError(
                f"Enterprise retention minimum is {min(plan_cfg.allowed_windows)} days.",
                code="below_tier_included_floor",
            )
        return True
    allowed_str = ", ".join(f"{d}d" for d in plan_cfg.allowed_windows)
    raise RetentionPolicyError(
        f"Retention window {target_days}d is not allowed on the {plan_cfg.plan_label} plan "
        f"(allowed: {allowed_str}). Upgrade your plan for longer retention.",
        code="window_not_allowed_for_plan",
    )


def _load_org_policies(organization) -> dict[str, OrganizationRetentionPolicy]:
    rows = OrganizationRetentionPolicy.objects.filter(
        organization=organization,
        deleted=False,
    )
    return {row.data_type: row for row in rows}


def _retention_deletion_worker_available() -> bool:
    """Return True only when the ee.cloud retention worker is installed.

    It is the only worker that expires traces, and windows can be changed only
    where it runs. The daily jobs that apply saved windows to eval results,
    recordings and gateway logs run on every install.
    """
    try:
        from ee.usage.tasks import retention as retention_tasks
    except Exception:  # noqa: BLE001 - optional retention task module probe
        return False
    return callable(getattr(retention_tasks, "soft_delete_expired_data", None))


def _runs_cloud() -> bool:
    return apps.is_installed("ee.cloud.control_plane")


def saved_retention_is_enforced() -> bool:
    """Whether this install deletes data by saved retention windows.

    True on Cloud and where the scheduled deletion worker is installed. Everywhere
    else nobody can set a window, so no stored row may delete anything: neither
    one that was saved together with a log storage mode nor a ``PlanEntitlement``
    row that a migration wrote.
    """
    return _runs_cloud() or _retention_deletion_worker_available()


def _resolve_stream_included_days(
    organization_or_id,
    data_type: str,
    plan_cfg: PlanRetentionConfig,
    *,
    strict: bool = False,
) -> int:
    """Unified per-stream included retention days across summary, preview, apply, and enforce."""
    org_id = str(
        getattr(
            organization_or_id,
            "id",
            getattr(organization_or_id, "pk", organization_or_id),
        )
        or ""
    )
    if org_id:
        contract_days = _call_with_strict(
            _resolve_active_contract_retention_days,
            org_id,
            data_type,
            plan_cfg=plan_cfg,
            strict=strict,
        )
        if contract_days is not None:
            return contract_days
        grandfathered = _grandfathered_included_days(org_id, data_type, strict=strict)
        if grandfathered is not None and grandfathered > plan_cfg.included_days:
            # An organization that existed before the pricing change keeps its
            # old window as included days: no extension charge for it.
            return grandfathered
    return plan_cfg.included_days


_ENTITLEMENT_RETENTION_STREAM: dict[str, str] = {
    RetentionDataTypeChoices.TRACES: "traces",
    RetentionDataTypeChoices.GATEWAY_LOGS: "gateway_logs",
    RetentionDataTypeChoices.EVAL_RESULTS: "eval_results",
    RetentionDataTypeChoices.SIMULATION_RECORDINGS: "sim_recordings",
}


def _grandfathered_included_days(
    org_id: str, data_type: str, *, strict: bool = False
) -> int | None:
    """Days from the org's ``grandfathered`` retention row (usage migration 0044)."""
    stream = _ENTITLEMENT_RETENTION_STREAM.get(str(data_type))
    if stream is None:
        return None
    try:
        from ee.usage.models.usage import PlanEntitlement
        from ee.usage.services.entitlements import GRANDFATHERED_PLAN

        days = (
            PlanEntitlement.objects.filter(
                organization_id=org_id,
                feature=f"retention_{stream}_days",
                plan=GRANDFATHERED_PLAN,
                deleted=False,
            )
            .values_list("value_int", flat=True)
            .first()
        )
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 - best-effort grandfather lookup unless strict
        if strict:
            raise
        logger.debug("retention_grandfather_lookup_failed", exc_info=True)
        return None
    return int(days) if isinstance(days, int) and days > 0 else None


def _days_are_in_force(policy: OrganizationRetentionPolicy) -> bool:
    """Whether the days of a saved row hold.

    No job of Cloud went by them up to v1.68.2, so an update must not begin to: those
    from before wait until somebody saves them again (``days_saved_at``). Gateway logs
    have a rule of their own, because their row also holds the log storage mode.
    """
    return (
        policy.data_type == RetentionDataTypeChoices.GATEWAY_LOGS
        or not runs_cloud()
        or policy.days_saved_at is not None
    )


def chosen_window_days(
    policy: OrganizationRetentionPolicy, now: datetime
) -> int | None:
    """The window saved on a row, with no plan clamp; None when none was chosen.

    A shortening whose grace has ended wins over ``retention_days``.

    A ``gateway_logs`` row may hold the Developer plan's days without a choice:
    changing only the log storage mode used to save them. Developer offers no
    other window and no paid plan offers that one, so without a pending change
    it does not say that someone chose.
    """
    if (
        policy.pending_days is not None
        and policy.pending_effective_at is not None
        and policy.pending_effective_at <= now
    ):
        return int(policy.pending_days) or None
    days = int(policy.retention_days)
    if (
        policy.data_type == RetentionDataTypeChoices.GATEWAY_LOGS
        and policy.pending_days is None
        and days == PLAN_RETENTION_CONFIGS["developer"].included_days
    ):
        return None
    return days or None


def _window_change(
    data_type: str,
    policy: OrganizationRetentionPolicy | None,
    target_days: int,
    *,
    shown_days: int,
    now: datetime,
    confirmed: bool = False,
) -> Literal["cancel", "shorten", "extend"]:
    """What saving ``target_days`` does to the window the daily jobs apply.

    ``shown_days`` is the window the page shows. Choosing it again while a
    change waits out its grace takes that change back, unless the request
    confirms a shortening.

    While plan windows are not enforced, the jobs go by the chosen window alone
    and expire nothing without one. So a first window shortens, also when it is
    longer than the plan's days the page shows. Traces are not theirs: they
    expire by the window shown.
    """
    if (
        policy is not None
        and _days_are_in_force(policy)
        and policy.pending_days is not None
        and (policy.pending_effective_at is None or policy.pending_effective_at > now)
        and target_days == shown_days
        and not confirmed
    ):
        return "cancel"
    applied_days: int | None = shown_days
    if data_type != RetentionDataTypeChoices.TRACES and not plan_windows_enforced():
        applied_days = (
            chosen_window_days(policy, now)
            if policy is not None and _days_are_in_force(policy)
            else None
        )
    if applied_days is None or target_days < applied_days:
        return "shorten"
    return "extend"


def _effective_days_for_row(
    policy: OrganizationRetentionPolicy | None,
    plan_cfg: PlanRetentionConfig,
    now: datetime,
    *,
    included_days: int | None = None,
) -> int:
    """Resolve the single as-of-time effective retention window for a row.

    Once ``pending_effective_at <= now``, ``pending_days`` is the active window
    across summaries, previews, mutations, and enforcement reads.
    """
    base_included = (
        included_days if included_days is not None else plan_cfg.included_days
    )
    if policy is None or not _days_are_in_force(policy):
        days = base_included
    elif (
        policy.pending_days is not None
        and policy.pending_effective_at is not None
        and policy.pending_effective_at <= now
    ):
        days = policy.pending_days
    elif (
        policy.data_type == RetentionDataTypeChoices.GATEWAY_LOGS
        and policy.days_saved_at is None
        and not _runs_cloud()
    ):
        # As ``get_effective_retention_days``: these days shorten nothing.
        days = max(policy.retention_days, base_included)
    else:
        days = policy.retention_days or base_included
    if days < _min_allowed_days(plan_cfg, base_included):
        return base_included
    return min(days, max(_max_allowed_days(plan_cfg), base_included))


def _serialize_pending_change(
    policy: OrganizationRetentionPolicy | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    if policy is None or policy.pending_days is None or not _days_are_in_force(policy):
        return None
    if (
        now is not None
        and policy.pending_effective_at is not None
        and policy.pending_effective_at <= now
    ):
        return None
    effective_on = (
        policy.pending_effective_at.date().isoformat()
        if policy.pending_effective_at is not None
        else None
    )
    return {
        "days": policy.pending_days,
        "effective_on": effective_on,
        "effective_at": (
            policy.pending_effective_at.isoformat()
            if policy.pending_effective_at is not None
            else None
        ),
        "grace_days": SHORTENING_GRACE_DAYS,
    }


def get_org_retention_summary(
    organization,
    *,
    is_admin: bool = True,
    stored_gb_map: dict[str, Decimal | float | int] | None = None,
    self_hosted: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the canonical retention policy summary for an organization.

    Schema satisfies both ``GET /usage/v2/retention/`` (used by ``DataRetentionSection.jsx``)
    and ``GET /usage/retention-policy/``.
    """
    now = now or timezone.now()
    plan_cfg = resolve_org_plan_config(organization)
    policies = _load_org_policies(organization)
    volumes = _get_measured_stored_gb_30d(organization, stored_gb_map=stored_gb_map)
    enforcement_available = _retention_deletion_worker_available()

    gw_policy = policies.get(RetentionDataTypeChoices.GATEWAY_LOGS)
    gw_mode = _current_gateway_log_storage_mode(
        organization, gw_policy, self_hosted=self_hosted
    )
    gw_rate = (
        Decimal("0.00")
        if self_hosted or gw_policy is None  # the storage price goes by a saved mode
        else GATEWAY_LOG_STORAGE_RATES_USD_PER_GB.get(gw_mode, Decimal("0.00"))
    )
    gw_gb = volumes[RetentionDataTypeChoices.GATEWAY_LOGS]
    gw_monthly_usd = (
        _q2(gw_gb * gw_rate)
        if gw_mode != GatewayLogStorageModeChoices.OFF
        else Decimal("0.00")
    )

    data_types: list[dict[str, Any]] = []
    policies_by_type: dict[str, dict[str, Any]] = {}
    retention_days_map: dict[str, int] = {}
    total_extra_monthly = Decimal("0.00")

    for dt in CANONICAL_RETENTION_DATA_TYPES:
        pol = policies.get(dt)
        stream_included = _resolve_stream_included_days(organization, dt, plan_cfg)
        active_days = _effective_days_for_row(
            pol, plan_cfg, now, included_days=stream_included
        )

        stored_gb = (
            Decimal("0.00")
            if (
                dt == RetentionDataTypeChoices.GATEWAY_LOGS
                and gw_mode == GatewayLogStorageModeChoices.OFF
            )
            else volumes[dt]
        )
        cost = compute_incremental_retention_cost(
            target_days=active_days,
            included_days=stream_included,
            stored_gb_30d=stored_gb,
            rate_usd_per_gb_month=plan_cfg.extension_rate_usd_per_gb_month,
        )
        total_extra_monthly = _q2(total_extra_monthly + Decimal(cost["monthly_usd"]))

        row_options = sorted(
            set(plan_cfg.allowed_windows) | {stream_included, active_days}
        )
        pending = _serialize_pending_change(pol, now=now)
        row_read_only = (
            (not is_admin)
            or (not enforcement_available)
            or (
                plan_cfg.plan_key == "developer"
                and dt != RetentionDataTypeChoices.GATEWAY_LOGS
            )
        )

        row_payload: dict[str, Any] = {
            "data_type": dt,
            "label": DATA_TYPE_LABELS[dt],
            "days": active_days,
            "included_days": stream_included,
            "extra_days": cost["extra_days"],
            "options": row_options,
            "allowed_windows": row_options,
            "allow_custom_days": plan_cfg.allow_custom_days,
            "read_only": row_read_only,
            "extension_usd_per_gb_month": float(
                plan_cfg.extension_rate_usd_per_gb_month
            ),
            "rate_usd_per_gb_mo": float(plan_cfg.extension_rate_usd_per_gb_month),
            "per_day_usd": float(cost["per_day_usd"]),
            "stored_gb": float(stored_gb),
            "extra_gb_month": float(cost["extra_gb_month"]),
            "monthly_cost_usd": float(cost["monthly_usd"]),
            "stripe_meter_event_name": STRIPE_V2_RETENTION_METERS[dt],
            "pending_change": pending,
            "custom_enterprise_override": bool(pol.custom_enterprise_override)
            if pol
            else False,
        }
        if dt == RetentionDataTypeChoices.GATEWAY_LOGS:
            row_payload["gateway_log_storage_mode"] = gw_mode
            row_payload["log_storage_mode"] = gw_mode

        data_types.append(row_payload)
        policies_by_type[dt] = row_payload
        retention_days_map[dt] = active_days

    return {
        "plan": plan_cfg.plan_key,
        "plan_label": plan_cfg.plan_label,
        "included_days": plan_cfg.included_days,
        "options": list(plan_cfg.allowed_windows),
        "allow_custom_days": plan_cfg.allow_custom_days,
        "read_only": not is_admin,
        "extension_usd_per_gb_month": float(plan_cfg.extension_rate_usd_per_gb_month),
        "monthly_cost_usd": float(total_extra_monthly),
        "extra_retention_monthly_usd": float(total_extra_monthly),
        "gateway_log_monthly_cost_usd": float(gw_monthly_usd),
        "total_monthly_cost_usd": float(_q2(total_extra_monthly + gw_monthly_usd)),
        "plan_minimum_usd": float(plan_cfg.plan_minimum_usd),
        "counts_toward_minimum": plan_cfg.counts_toward_minimum,
        "shortening_grace_days": SHORTENING_GRACE_DAYS,
        "enforcement_available": enforcement_available,
        "gateway_log_storage_mode": gw_mode,
        "gateway_log_storage": {
            "mode": gw_mode,
            "usd_per_gb": float(gw_rate),
            "measured": volumes[RetentionDataTypeChoices.GATEWAY_LOGS] > 0,
            "gb_month": float(volumes[RetentionDataTypeChoices.GATEWAY_LOGS]),
            "monthly_cost_usd": float(gw_monthly_usd),
        },
        "retention_days": retention_days_map,
        "policies": policies_by_type,
        "data_types": data_types,
    }


def _parse_retention_mutation_payload(
    payload: dict[str, Any],
) -> tuple[dict[str, int], str | None]:
    """Parse flexible single-stream, nested-dict, or flat-key retention requests.

    Supports:
    - Single stream: ``{"data_type": "traces", "days": 90}`` (or ``stream`` / ``retention_days``)
    - Nested map: ``{"retention_days": {"traces": 90, "eval_results": 60}}``
    - Flat map: ``{"traces": 90, "gateway_logs": 60, "eval_results": 90}``
    - Gateway log mode: ``{"gateway_log_storage_mode": "raw_050"}`` (or ``log_storage_mode``)
    """
    if not isinstance(payload, dict):
        raise RetentionPolicyError("Request body must be a JSON object.")

    updates: dict[str, int] = {}

    single_raw = (
        payload.get("data_type") or payload.get("stream") or payload.get("category")
    )
    if single_raw is not None:
        dt = normalize_retention_data_type(single_raw)
        if not dt:
            raise RetentionPolicyError(
                f"Unknown data_type '{single_raw}'. Expected one of: {', '.join(CANONICAL_RETENTION_DATA_TYPES)}."
            )
        if "days" in payload or "retention_days" in payload:
            raw_days = (
                payload["days"] if "days" in payload else payload["retention_days"]
            )
            if isinstance(raw_days, bool):
                raise RetentionPolicyError(
                    f"Retention days for {dt} must be an integer."
                )
            try:
                updates[dt] = int(raw_days)
            except (TypeError, ValueError) as exc:
                raise RetentionPolicyError(
                    f"Retention days for {dt} must be an integer."
                ) from exc

    if isinstance(payload.get("retention_days"), dict):
        for raw_k, raw_v in payload["retention_days"].items():
            dt = normalize_retention_data_type(raw_k)
            if not dt:
                raise RetentionPolicyError(f"Unknown retention data_type '{raw_k}'.")
            if isinstance(raw_v, bool):
                raise RetentionPolicyError(
                    f"Retention days for {dt} must be an integer."
                )
            try:
                updates[dt] = int(raw_v)
            except (TypeError, ValueError) as exc:
                raise RetentionPolicyError(
                    f"Retention days for {dt} must be an integer."
                ) from exc

    for raw_k in (
        "traces",
        "gateway_logs",
        "eval_results",
        "simulation_recordings",
        "sim_recordings",
    ):
        if raw_k in payload and payload[raw_k] is not None:
            dt = normalize_retention_data_type(raw_k)
            if not dt:
                continue
            raw_v = payload[raw_k]
            if isinstance(raw_v, bool):
                raise RetentionPolicyError(
                    f"Retention days for {dt} must be an integer."
                )
            try:
                updates[dt] = int(raw_v)
            except (TypeError, ValueError) as exc:
                raise RetentionPolicyError(
                    f"Retention days for {dt} must be an integer."
                ) from exc

    gw_mode: str | None = None
    raw_mode = payload.get("gateway_log_storage_mode")
    if raw_mode is None and "log_storage_mode" in payload:
        raw_mode = payload.get("log_storage_mode")
    if raw_mode is not None:
        gw_mode = normalize_gateway_log_storage_mode(raw_mode)
        if not gw_mode:
            raise RetentionPolicyError(
                "gateway_log_storage_mode must be one of: off, raw_050, observe_100."
            )

    if not updates and gw_mode is None:
        raise RetentionPolicyError(
            "Provide at least one retention data_type/days update or gateway_log_storage_mode."
        )
    return updates, gw_mode


def preview_retention_change(
    organization,
    payload: dict[str, Any],
    *,
    stored_gb_map: dict[str, Decimal | float | int] | None = None,
    now: datetime | None = None,
    self_hosted: bool = False,
) -> dict[str, Any]:
    """Validate and preview incremental monthly cost + shortening grace window."""
    now = now or timezone.now()
    plan_cfg = resolve_org_plan_config(organization)
    policies = _load_org_policies(organization)
    volumes = _get_measured_stored_gb_30d(organization, stored_gb_map=stored_gb_map)
    hard_cap_usd = _get_org_hard_spend_cap_usd(organization)

    updates, proposed_gw_mode = _parse_retention_mutation_payload(payload)
    if (
        not self_hosted
        and proposed_gw_mode is not None
        and proposed_gw_mode != GatewayLogStorageModeChoices.OFF
        and plan_cfg.plan_key == "developer"
    ):
        raise RetentionPolicyError(
            "Paid gateway log storage modes require an active Team, Business, or Enterprise plan.",
            code="upgrade_required",
            status_code=403,
        )

    gw_policy = policies.get(RetentionDataTypeChoices.GATEWAY_LOGS)
    current_gw_mode = _current_gateway_log_storage_mode(
        organization, gw_policy, self_hosted=self_hosted
    )
    _require_offered_log_storage_mode(organization, proposed_gw_mode, current_gw_mode)
    effective_gw_mode = (
        proposed_gw_mode if proposed_gw_mode is not None else current_gw_mode
    )

    changes: list[dict[str, Any]] = []
    shortening_streams: list[str] = []
    enforcement_available = _retention_deletion_worker_available()
    grace_at = now + timedelta(days=SHORTENING_GRACE_DAYS)
    deletes_on_str = grace_at.date().isoformat() if enforcement_available else None

    primary_retention_preview: dict[str, Any] | None = None

    for dt, target_days in updates.items():
        is_custom_override = _validate_days_for_plan(plan_cfg, dt, target_days)
        pol = policies.get(dt)
        stream_included = _resolve_stream_included_days(organization, dt, plan_cfg)
        current_days = _effective_days_for_row(
            pol, plan_cfg, now, included_days=stream_included
        )

        stored_gb = (
            Decimal("0.00")
            if (
                dt == RetentionDataTypeChoices.GATEWAY_LOGS
                and effective_gw_mode == GatewayLogStorageModeChoices.OFF
            )
            else volumes[dt]
        )
        new_cost = compute_incremental_retention_cost(
            target_days=target_days,
            included_days=stream_included,
            stored_gb_30d=stored_gb,
            rate_usd_per_gb_month=plan_cfg.extension_rate_usd_per_gb_month,
        )
        old_cost = compute_incremental_retention_cost(
            target_days=current_days,
            included_days=stream_included,
            stored_gb_30d=stored_gb,
            rate_usd_per_gb_month=plan_cfg.extension_rate_usd_per_gb_month,
        )
        is_shortening = (
            _window_change(dt, pol, target_days, shown_days=current_days, now=now)
            == "shorten"
        )
        if is_shortening:
            shortening_streams.append(dt)

        cap_headroom = (
            float(
                _q2(
                    max(
                        Decimal("0.00"), hard_cap_usd - Decimal(new_cost["monthly_usd"])
                    )
                )
            )
            if hard_cap_usd is not None
            else None
        )

        item = {
            "data_type": dt,
            "label": DATA_TYPE_LABELS[dt],
            "current_days": current_days,
            "days": target_days,
            "included_days": plan_cfg.included_days,
            "extra_days": new_cost["extra_days"],
            "extra_gb_month": float(new_cost["extra_gb_month"]),
            "extra_gb_mo": float(new_cost["extra_gb_month"]),
            "extra_gb_days": float(new_cost["extra_gb_days"]),
            "rate_usd_per_gb_month": float(plan_cfg.extension_rate_usd_per_gb_month),
            "rate_usd_per_gb_mo": float(plan_cfg.extension_rate_usd_per_gb_month),
            "per_day_usd": float(new_cost["per_day_usd"]),
            "monthly_usd": float(new_cost["monthly_usd"]),
            "delta_monthly_usd": float(
                _q2(Decimal(new_cost["monthly_usd"]) - Decimal(old_cost["monthly_usd"]))
            ),
            "counts_toward_minimum": plan_cfg.counts_toward_minimum,
            "hard_cap_usd": float(hard_cap_usd) if hard_cap_usd is not None else None,
            "cap_headroom_usd": cap_headroom,
            "shortening": is_shortening,
            "requires_confirmation": is_shortening,
            "grace_days": SHORTENING_GRACE_DAYS if is_shortening else 0,
            "deletes_on": deletes_on_str if is_shortening else None,
            "enforcement_available": enforcement_available,
            "custom_enterprise_override": is_custom_override,
        }
        changes.append(item)
        if primary_retention_preview is None:
            primary_retention_preview = item

    gw_preview: dict[str, Any] | None = None
    if proposed_gw_mode is not None:
        gw_rate = (
            Decimal("0.00")
            if self_hosted
            else GATEWAY_LOG_STORAGE_RATES_USD_PER_GB[proposed_gw_mode]
        )
        gw_gb = volumes[RetentionDataTypeChoices.GATEWAY_LOGS]
        gw_monthly = (
            _q2(gw_gb * gw_rate)
            if proposed_gw_mode != GatewayLogStorageModeChoices.OFF
            else Decimal("0.00")
        )
        gw_preview = {
            "gateway_log_storage_mode": proposed_gw_mode,
            "current_mode": current_gw_mode,
            "usd_per_gb": float(gw_rate),
            "measured": gw_gb > 0,
            "gb_month": float(gw_gb),
            "monthly_usd": float(gw_monthly),
        }

    result: dict[str, Any] = {
        "plan": plan_cfg.plan_key,
        "included_days": plan_cfg.included_days,
        "counts_toward_minimum": plan_cfg.counts_toward_minimum,
        "hard_cap_usd": float(hard_cap_usd) if hard_cap_usd is not None else None,
        "is_shortening": len(shortening_streams) > 0,
        "requires_confirmation": len(shortening_streams) > 0,
        "shortening_streams": shortening_streams,
        "grace_days": SHORTENING_GRACE_DAYS,
        "deletes_on": deletes_on_str if shortening_streams else None,
        "enforcement_available": enforcement_available,
        "changes": changes,
    }
    if primary_retention_preview is not None:
        result["retention"] = primary_retention_preview
    if gw_preview is not None:
        result["gateway_log_storage"] = gw_preview
    return result


def _is_shortening_confirmed(
    payload: dict[str, Any], target_days_list: list[int]
) -> bool:
    if (
        payload.get("confirm_shortening") is True
        or payload.get("confirm") is True
        or payload.get("confirmed") is True
    ):
        return True
    text = (
        str(payload.get("confirmation") or payload.get("confirm_text") or "")
        .strip()
        .upper()
    )
    if text == "CONFIRM":
        return True
    if "confirm_days" in payload and payload["confirm_days"] is not None:
        try:
            c_days = int(payload["confirm_days"])
            return c_days in target_days_list
        except (TypeError, ValueError):
            return False
    return False


def apply_retention_change(
    organization,
    payload: dict[str, Any],
    *,
    actor=None,
    stored_gb_map: dict[str, Decimal | float | int] | None = None,
    now: datetime | None = None,
    self_hosted: bool = False,
) -> dict[str, Any]:
    """Validate, persist, and invalidate caches for an org's retention policy update."""
    now = now or timezone.now()
    plan_cfg = resolve_org_plan_config(organization)
    updates, proposed_gw_mode = _parse_retention_mutation_payload(payload)
    if (
        not self_hosted
        and proposed_gw_mode is not None
        and proposed_gw_mode != GatewayLogStorageModeChoices.OFF
        and plan_cfg.plan_key == "developer"
    ):
        raise RetentionPolicyError(
            "Paid gateway log storage modes require an active Team, Business, or Enterprise plan.",
            code="upgrade_required",
            status_code=403,
        )

    # Validate every requested stream upfront before mutating DB.
    custom_flags: dict[str, bool] = {}
    for dt, target_days in updates.items():
        custom_flags[dt] = _validate_days_for_plan(plan_cfg, dt, target_days)

    grace_at = now + timedelta(days=SHORTENING_GRACE_DAYS)

    from ee.usage.signals import suppress_gateway_retention_push

    with suppress_gateway_retention_push(), transaction.atomic():
        existing = {
            row.data_type: row
            for row in OrganizationRetentionPolicy.objects.select_for_update().filter(
                organization=organization,
                deleted=False,
            )
        }

        default_gw_mode = _default_gateway_log_storage_mode(self_hosted=self_hosted)
        current_gw_mode = default_gw_mode
        if (
            proposed_gw_mode is not None
            or RetentionDataTypeChoices.GATEWAY_LOGS in updates
        ):
            current_gw_mode = _current_gateway_log_storage_mode(
                organization,
                existing.get(RetentionDataTypeChoices.GATEWAY_LOGS),
                self_hosted=self_hosted,
            )
            _require_offered_log_storage_mode(
                organization, proposed_gw_mode, current_gw_mode
            )

        changes: dict[str, Literal["cancel", "shorten", "extend"]] = {}
        for dt, target_days in updates.items():
            cur = existing.get(dt)
            stream_included = _resolve_stream_included_days(organization, dt, plan_cfg)
            changes[dt] = _window_change(
                dt,
                cur,
                target_days,
                shown_days=_effective_days_for_row(
                    cur, plan_cfg, now, included_days=stream_included
                ),
                now=now,
                confirmed=_is_shortening_confirmed(payload, [target_days]),
            )
        shortening_targets = [
            updates[dt] for dt, change in changes.items() if change == "shorten"
        ]

        if updates and not _retention_deletion_worker_available():
            detail = (
                "Configuring data retention windows is not supported on self-hosted "
                "deployments without the ee.cloud retention worker."
                if self_hosted
                else "Configuring data retention windows requires an active retention deletion worker."
            )
            raise RetentionPolicyError(
                detail,
                code="retention_enforcement_unavailable",
                status_code=409,
            )

        if shortening_targets and not _is_shortening_confirmed(
            payload, shortening_targets
        ):
            raise RetentionPolicyError(
                "A first or shorter retention window requires explicit confirmation "
                "(confirm_shortening=true, confirm_days matching target days, "
                "confirm=true, or confirmation='CONFIRM'). Older data expires "
                "after a 7-day grace window and cannot be restored from the product.",
                code="shortening_confirmation_required",
            )

        for dt, target_days in updates.items():
            cur = existing.get(dt)
            is_shortening = changes[dt] == "shorten"

            if cur is None:
                cur = OrganizationRetentionPolicy.objects.create(
                    organization=organization,
                    data_type=dt,
                    retention_days=NO_CHOSEN_WINDOW if is_shortening else target_days,
                    gateway_log_storage_mode=(
                        (proposed_gw_mode or current_gw_mode)
                        if dt == RetentionDataTypeChoices.GATEWAY_LOGS
                        else default_gw_mode
                    ),
                    pending_days=target_days if is_shortening else None,
                    pending_effective_at=grace_at if is_shortening else None,
                    custom_enterprise_override=custom_flags[dt],
                    set_by=actor
                    if (actor is not None and getattr(actor, "is_authenticated", False))
                    else None,
                    days_saved_at=now,
                )
                existing[dt] = cur
            else:
                if changes[dt] == "cancel":
                    # The days shown may be the plan's, so they are not saved.
                    cur.pending_days = None
                    cur.pending_effective_at = None
                elif is_shortening:
                    # Promote any already-elapsed pending window into retention_days
                    # before scheduling the new 7-day grace window. The days shown
                    # may be the plan's, and on Cloud rows saved before v1.68.2 are
                    # not in force yet, so only what was chosen and in force is saved.
                    cur.retention_days = (
                        chosen_window_days(cur, now) or NO_CHOSEN_WINDOW
                        if _days_are_in_force(cur)
                        else NO_CHOSEN_WINDOW
                    )
                    cur.pending_days = target_days
                    cur.pending_effective_at = grace_at
                    cur.days_saved_at = now
                else:
                    cur.retention_days = target_days
                    cur.pending_days = None
                    cur.pending_effective_at = None
                    cur.custom_enterprise_override = custom_flags[dt]
                    cur.days_saved_at = now
                if (
                    dt == RetentionDataTypeChoices.GATEWAY_LOGS
                    and proposed_gw_mode is not None
                ):
                    cur.gateway_log_storage_mode = proposed_gw_mode
                if actor is not None and getattr(actor, "is_authenticated", False):
                    cur.set_by = actor
                cur.save()

        if (
            proposed_gw_mode is not None
            and RetentionDataTypeChoices.GATEWAY_LOGS not in updates
        ):
            gw_pol = existing.get(RetentionDataTypeChoices.GATEWAY_LOGS)
            if gw_pol is None:
                # The row needs a number, but nobody chose one: the included days
                # are no window (``get_effective_retention_days``).
                OrganizationRetentionPolicy.objects.create(
                    organization=organization,
                    data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
                    retention_days=NO_CHOSEN_WINDOW,
                    gateway_log_storage_mode=proposed_gw_mode,
                    set_by=actor
                    if (actor is not None and getattr(actor, "is_authenticated", False))
                    else None,
                )
            else:
                gw_pol.gateway_log_storage_mode = proposed_gw_mode
                if actor is not None and getattr(actor, "is_authenticated", False):
                    gw_pol.set_by = actor
                gw_pol.save()

    # Invalidate Entitlements cache after commit so retention tasks observe changes immediately.
    try:
        from ee.usage.services.entitlements import Entitlements

        Entitlements.invalidate_cache(str(organization.pk))
    except Exception:  # noqa: BLE001 - best-effort cache invalidation
        logger.warning(
            "retention_entitlement_cache_invalidation_failed",
            org_id=str(organization.pk),
        )

    # Push updated gateway_log_storage_mode to the Go gateway so ZDR OFF / paid
    # storage changes take effect immediately without waiting for periodic sync.
    if proposed_gw_mode is not None:
        try:
            from agentcc.services import config_push

            push_fn = getattr(config_push, "push_active_org_config", None)
            if push_fn is not None:
                push_fn(str(organization.pk))
        except Exception:  # noqa: BLE001 - best-effort gateway config push
            logger.warning(
                "retention_gateway_config_push_failed",
                org_id=str(organization.pk),
                gateway_log_storage_mode=proposed_gw_mode,
            )

    logger.info(
        "retention_policy_updated",
        org_id=str(organization.pk),
        plan=plan_cfg.plan_key,
        updated_streams=updates,
        gateway_log_storage_mode=proposed_gw_mode,
        actor_id=getattr(actor, "pk", None),
    )
    return get_org_retention_summary(
        organization,
        is_admin=True,
        stored_gb_map=stored_gb_map,
        self_hosted=self_hosted,
        now=now,
    )


def _max_allowed_days(plan_cfg: PlanRetentionConfig) -> int:
    if plan_cfg.allow_custom_days:
        return MAX_ENTERPRISE_CUSTOM_DAYS
    return (
        max(plan_cfg.allowed_windows)
        if plan_cfg.allowed_windows
        else plan_cfg.included_days
    )


def _min_allowed_days(plan_cfg: PlanRetentionConfig, included: int) -> int:
    """Lowest retention window allowed under ``plan_cfg`` for a stream whose
    included window is ``included`` (matching ``_validate_days_for_plan``)."""
    if not plan_cfg.allow_custom_days:
        return included
    if plan_cfg.allowed_windows:
        return min(*plan_cfg.allowed_windows, included)
    return included


def _resolve_plan_config_for_org_id(
    org_id: str, row=None, *, strict: bool = False
) -> PlanRetentionConfig | None:
    """Resolve current PlanRetentionConfig for an org_id without crashing on mock rows."""
    org_obj = None
    if row is not None and not isinstance(row, OrganizationRetentionPolicy):
        org_obj = getattr(row, "organization", None)
    if org_obj is None:
        try:
            from accounts.models.organization import Organization

            org_obj = Organization.objects.filter(pk=org_id).first()
        except ImportError:
            org_obj = None
        except Exception:  # noqa: BLE001 - best-effort org lookup by id unless strict
            if strict:
                raise
            org_obj = None
    if org_obj is None:
        return None
    try:
        return _call_with_strict(resolve_org_plan_config, org_obj, strict=strict)
    except Exception:  # noqa: BLE001 - best-effort plan config resolution unless strict
        if strict:
            raise
        return None


def _per_stream_contract_value(per_type: Any, data_type: str) -> Any:
    """Look up ``data_type`` in a contract's ``extra_limits.retention_days`` map,
    accepting both canonical (``simulation_recordings``) and internal
    (``sim_recordings``) aliases."""
    if not isinstance(per_type, Mapping):
        return None
    canonical = normalize_retention_data_type(data_type) or data_type
    if canonical in per_type:
        return per_type.get(canonical)
    for raw_key, raw_val in per_type.items():
        if normalize_retention_data_type(str(raw_key)) == canonical:
            return raw_val
    return None


def _active_contract_retention_bounds(
    org_id: str,
    *,
    strict: bool = True,
) -> tuple[PlanRetentionConfig, dict[str, int]] | None:
    """Return ``(contract_plan_cfg, per_stream_agreed_days)`` for an active,
    non-expired billing contract, or None when no such contract exists.

    When ``strict`` is True (the default), lookup errors are logged and
    re-raised so plan clamps never cut contracted retention on transient
    database errors.
    """
    try:
        from django.db.models import Q

        from ee.usage.models.custom_billing import (
            ContractStatusChoices,
            OrganizationBillingContract,
        )

        today = timezone.now().date()
        contract = (
            OrganizationBillingContract.objects.filter(
                organization_id=org_id,
                deleted=False,
                status=ContractStatusChoices.ACTIVE,
            )
            .filter(Q(contract_end_date__isnull=True) | Q(contract_end_date__gte=today))
            .order_by("-contract_start_date", "-created_at")
            .only(
                "plan_key",
                "contract_start_date",
                "contract_end_date",
                "observe_retention_days",
                "extra_limits",
            )
            .first()
        )
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 - logged and re-raised in strict mode so clamps never cut contracted retention
        logger.exception("retention_contract_lookup_failed", org_id=str(org_id))
        if strict:
            raise
        return None
    if contract is None:
        return None

    plan_name = str(contract.plan_key or "").strip().lower()
    tier_key = PLAN_TO_RETENTION_TIER.get(plan_name or "developer", "developer")
    base = PLAN_RETENTION_CONFIGS[tier_key]
    extra = contract.extra_limits if isinstance(contract.extra_limits, dict) else {}

    raw_observe = contract.observe_retention_days
    if raw_observe is None:
        raw_observe = extra.get("observe_retention_days")
    custom_included: int | None = None
    if raw_observe is not None and not isinstance(raw_observe, bool):
        try:
            parsed = int(raw_observe)
            if 1 <= parsed <= MAX_ENTERPRISE_CUSTOM_DAYS:
                custom_included = parsed
        except (TypeError, ValueError):
            pass

    if custom_included is not None and custom_included != base.included_days:
        windows = tuple(sorted(set(base.allowed_windows) | {custom_included}))
        contract_cfg = PlanRetentionConfig(
            plan_key=base.plan_key,
            plan_label=base.plan_label,
            included_days=custom_included,
            allowed_windows=windows,
            extension_rate_usd_per_gb_month=base.extension_rate_usd_per_gb_month,
            plan_minimum_usd=base.plan_minimum_usd,
            counts_toward_minimum=base.counts_toward_minimum,
            allow_custom_days=base.allow_custom_days or tier_key == "enterprise",
        )
    else:
        contract_cfg = base

    per_stream: dict[str, int] = {}
    per_type = extra.get("retention_days")
    if isinstance(per_type, dict):
        for raw_dt, raw_val in per_type.items():
            canonical = normalize_retention_data_type(str(raw_dt))
            if not canonical:
                continue
            if isinstance(raw_val, bool):
                continue
            try:
                parsed = int(raw_val)
            except (TypeError, ValueError):
                continue
            if 1 <= parsed <= MAX_ENTERPRISE_CUSTOM_DAYS:
                per_stream[canonical] = parsed
    return contract_cfg, per_stream


def clamp_org_retention_policies_to_plan(
    organization_or_id,
    *,
    target_plan: str | None = None,
    now: datetime | None = None,
) -> int:
    """Clamp or reset stored ``OrganizationRetentionPolicy`` rows to the org's
    current plan ceiling (called on plan changes / downgrades). Returns count of
    rows updated.

    Never cuts an organization with an active billing contract below its
    contract's plan ceiling or agreed retention days, and clears
    ``days_saved_at`` on any row whose retention days are cut by the system so a
    clamped value is never treated as saved by the customer."""
    del now  # reserved for future grace-window transitions
    org_id = str(getattr(organization_or_id, "pk", organization_or_id))
    if target_plan is not None:
        tier_key = PLAN_TO_RETENTION_TIER.get(
            str(target_plan).strip().lower(), "developer"
        )
        plan_cfg = PLAN_RETENTION_CONFIGS[tier_key]
    else:
        resolved_cfg: PlanRetentionConfig | None = (
            resolve_org_plan_config(organization_or_id)
            if hasattr(organization_or_id, "pk")
            else _resolve_plan_config_for_org_id(org_id)
        )
        plan_cfg = (
            resolved_cfg
            if resolved_cfg is not None
            else PLAN_RETENTION_CONFIGS["developer"]
        )

    contract_bounds = _active_contract_retention_bounds(org_id)
    contract_cfg, contract_stream_days = (
        contract_bounds if contract_bounds is not None else (None, {})
    )
    max_days = _max_allowed_days(plan_cfg)
    if contract_cfg is not None:
        max_days = max(max_days, _max_allowed_days(contract_cfg))
    is_developer_only = plan_cfg.plan_key == "developer" and (
        contract_cfg is None or contract_cfg.plan_key == "developer"
    )
    from ee.usage.signals import suppress_gateway_retention_push

    changed = 0
    with suppress_gateway_retention_push(), transaction.atomic():
        rows = list(
            OrganizationRetentionPolicy.objects.select_for_update().filter(
                organization_id=org_id,
                deleted=False,
            )
        )
        for row in rows:
            row_max_days = max(max_days, contract_stream_days.get(row.data_type, 0))
            dirty = False
            if row.retention_days > row_max_days:
                row.retention_days = row_max_days
                row.custom_enterprise_override = False
                row.days_saved_at = None
                dirty = True
            if row.pending_days is not None and row.pending_days > row_max_days:
                row.pending_days = None
                row.pending_effective_at = None
                dirty = True
            if (
                is_developer_only
                and row.gateway_log_storage_mode != GatewayLogStorageModeChoices.OFF
            ):
                row.gateway_log_storage_mode = GatewayLogStorageModeChoices.OFF
                dirty = True
            if dirty:
                row.save()
                changed += 1

    if changed:
        try:
            from ee.usage.services.entitlements import Entitlements

            Entitlements.invalidate_cache(org_id)
        except Exception:  # noqa: BLE001 - best-effort cache invalidation
            logger.warning("retention_clamp_cache_invalidation_failed", org_id=org_id)
        try:
            from agentcc.services import config_push

            push_fn = getattr(config_push, "push_active_org_config", None)
            if push_fn is not None:
                push_fn(org_id)
        except Exception:  # noqa: BLE001 - best-effort gateway config push
            logger.warning(
                "retention_clamp_gateway_config_push_failed",
                org_id=org_id,
            )
        logger.info(
            "retention_policies_clamped_to_plan",
            org_id=org_id,
            plan=plan_cfg.plan_key,
            rows_clamped=changed,
        )
    return changed


def _resolve_active_contract_retention_days(
    org_id: str,
    data_type: str,
    *,
    plan_cfg: PlanRetentionConfig | None = None,
    strict: bool = False,
) -> int | None:
    """Return retention days granted by an active, non-expired billing contract.

    ``strict`` re-raises a failed lookup, and raises for days that are no number,
    instead of returning None.

    - Orders active contracts deterministically by ``(-contract_start_date, -created_at)``.
    - Reads per-stream ``extra_limits.retention_days[data_type]`` for any canonical stream
      (normalizing aliases such as ``sim_recordings`` / ``simulation_recordings``).
    - Applies ``observe_retention_days`` only to ``traces`` (never non-trace streams).
    - Returns agreed days up to ``MAX_ENTERPRISE_CUSTOM_DAYS`` (matching
      ``contract_retention_days``; never shortens a contract's agreed window to
      a lower plan maximum).
    """
    _ = plan_cfg
    canonical = normalize_retention_data_type(data_type) or data_type
    try:
        from django.db.models import Q

        from ee.usage.models.custom_billing import (
            ContractStatusChoices,
            OrganizationBillingContract,
        )

        today = timezone.now().date()
        contract = (
            OrganizationBillingContract.objects.filter(
                organization_id=org_id,
                deleted=False,
                status=ContractStatusChoices.ACTIVE,
            )
            .filter(Q(contract_end_date__isnull=True) | Q(contract_end_date__gte=today))
            .order_by("-contract_start_date", "-created_at")
            .only("observe_retention_days", "extra_limits", "contract_start_date")
            .first()
        )
        if contract is None:
            return None
        extra = contract.extra_limits if isinstance(contract.extra_limits, dict) else {}
        raw_days = _per_stream_contract_value(extra.get("retention_days"), canonical)
        if raw_days is None and canonical == RetentionDataTypeChoices.TRACES:
            raw_days = contract.observe_retention_days
            if raw_days is None:
                raw_days = extra.get("observe_retention_days")
        if raw_days is not None:
            try:
                parsed = int(raw_days)
            except (TypeError, ValueError):
                if strict:
                    raise
                return None
            if 1 <= parsed <= MAX_ENTERPRISE_CUSTOM_DAYS:
                return parsed
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 - best-effort contract lookup unless strict
        if strict:
            raise
        logger.debug("effective_retention_contract_lookup_failed", exc_info=True)
    return None


def days_promised_by_contract(org_id: str, data_type: str) -> int | None:
    """Days that the organization's active contract gives ``data_type``, as the retention
    page shows them: the agreed ones, else those of the contract's own plan. None without
    one. Raises when it cannot be read."""
    try:
        from ee.usage.models.custom_billing import (
            ContractStatusChoices,
            OrganizationBillingContract,
        )
    except ImportError:
        return None
    contracts = OrganizationBillingContract.objects.filter(
        organization_id=org_id, deleted=False, status=ContractStatusChoices.ACTIVE
    ).exclude(contract_end_date__lt=timezone.now().date())
    if not contracts.exists():
        return None
    plan_cfg = _resolve_plan_config_for_org_id(str(org_id), strict=True)
    if plan_cfg is None:
        return None
    return _resolve_stream_included_days(org_id, data_type, plan_cfg, strict=True)


def days_saved_in_the_product(
    org_id: str, data_type: str, *, strict: bool = False
) -> int | None:
    """The days that hold for ``data_type`` because somebody saved them in the product.
    None without such days, or when the row holds days outside what the organization's
    current plan allows (such as a clamped row or a row from an earlier smaller plan).
    Gateway logs have their own (``entered_log_days``): their row also holds the log
    storage mode."""
    canonical = normalize_retention_data_type(data_type)
    if not canonical or canonical == RetentionDataTypeChoices.GATEWAY_LOGS:
        return None
    row = OrganizationRetentionPolicy.objects.filter(
        organization_id=org_id,
        data_type=canonical,
        deleted=False,
        days_saved_at__isnull=False,
    ).first()
    if row is None:
        return None
    due = row.pending_effective_at
    saved = (
        row.pending_days
        if row.pending_days is not None and due is not None and due <= timezone.now()
        else row.retention_days
    )
    if saved < 1:
        return None
    plan_cfg = _resolve_plan_config_for_org_id(str(org_id), row=row, strict=strict)
    if plan_cfg is not None:
        included = _resolve_stream_included_days(
            str(org_id), canonical, plan_cfg, strict=strict
        )
        max_allowed = max(_max_allowed_days(plan_cfg), included)
        if saved > max_allowed:
            return None
        if saved < _min_allowed_days(plan_cfg, included):
            return None
    return saved


def _is_chosen_gateway_log_window(
    org_id: str,
    days: int,
    plan_cfg: PlanRetentionConfig,
    *,
    shortened: bool,
    strict: bool,
) -> bool:
    """Outside Cloud: whether somebody chose the days of a ``gateway_logs`` row.

    Choosing a storage mode writes the included days, and they stay when the plan
    grows. A chosen window is longer than the included days, or was confirmed as a
    shortening (``shortened``). On a plan with days of one's own every other shorter
    number is one too: such a plan offers none of those that the smaller plans
    include, but for its minimum, and that is always a confirmed shortening.
    """
    included = _resolve_stream_included_days(
        org_id, RetentionDataTypeChoices.GATEWAY_LOGS, plan_cfg, strict=strict
    )
    if days < included and not plan_cfg.allow_custom_days:
        return False  # left from a smaller plan; this one shows its included days
    if shortened or days > included:
        return True
    return days < included and days not in {
        plan.included_days
        for plan in PLAN_RETENTION_CONFIGS.values()
        if not plan.allow_custom_days
    }


def contract_retention_days(org_id: str, data_type: str) -> int:
    """Days for which the organization's contract keeps ``data_type``: the agreed ones,
    else those that the contract's own plan includes, as the retention page says. 0
    without a contract.

    The days of the plan outlast the contract by the grace of every shortening, so that
    a late renewal costs no data. For agreed days that grace is held in the entitlement
    rows. Raises when the contract cannot be read: somebody deletes by the answer.
    """
    canonical = normalize_retention_data_type(data_type)
    if canonical not in CANONICAL_RETENTION_DATA_TYPES:
        return 0
    try:
        from ee.usage.models.custom_billing import (
            ContractStatusChoices,
            OrganizationBillingContract,
        )
    except ImportError:
        return 0
    contract = (
        OrganizationBillingContract.objects.using("default")
        .filter(organization_id=org_id, deleted=False)
        .exclude(status=ContractStatusChoices.PENDING_PAYMENT)
        .first()
    )
    if contract is None:
        return 0
    today = timezone.now().date()
    end = contract.contract_end_date
    is_over = end is not None and end < today
    runs = contract.status == ContractStatusChoices.ACTIVE and not is_over

    extra = contract.extra_limits if isinstance(contract.extra_limits, dict) else {}
    per_stream_agreed = _per_stream_contract_value(
        extra.get("retention_days"), canonical
    )
    agreed = (
        per_stream_agreed
        or contract.observe_retention_days
        or extra.get("observe_retention_days")
    )
    if agreed is not None and int(agreed) > 0:
        if runs:
            return int(agreed)
        # Per-stream contract windows need the same seven-day protection as a
        # plan window when the contract ends, so a saved older choice cannot
        # become deletable on the first day after expiry.
        if per_stream_agreed is not None:
            ended_on = (
                end if end is not None and is_over else contract.updated_at.date()
            )
            if today <= ended_on + timedelta(days=SHORTENING_GRACE_DAYS):
                return int(agreed)
        return 0
    if not runs:
        # Nothing says when a contract was stopped before its last day. It was saved then.
        ended_on = end if end is not None and is_over else contract.updated_at.date()
        if today > ended_on + timedelta(days=SHORTENING_GRACE_DAYS):
            return 0
    return PLAN_RETENTION_CONFIGS[
        PLAN_TO_RETENTION_TIER[contract.plan_key]
    ].included_days


def get_effective_retention_days(
    org_id: str, data_type: str, *, strict: bool = False
) -> int | None:
    """Return active ``OrganizationRetentionPolicy.retention_days`` for an org+data_type if set,
    clamped strictly to the organization's current plan ceiling.

    A ``gateway_logs`` row also holds the log storage mode, and its days can be those
    of the smaller plan on which the mode was chosen. On Cloud, where days are bought
    or agreed and never chosen by this row, it makes no logs go earlier. Elsewhere it
    does so only by days that somebody chose (``_is_chosen_gateway_log_window``). A
    number that nobody is known to have saved can have come with the mode, so it only
    ever keeps logs longer there too.

    ``strict`` re-raises a failed plan or contract lookup. Without it the plan
    falls back to Developer, whose ceiling would shorten a longer saved window:
    a job that expires data by the answer has to pass it.
    """
    canonical = normalize_retention_data_type(data_type)
    if not canonical or not saved_retention_is_enforced():
        # Self-hosted without the ee.cloud retention worker: traces never expire and
        # no window can be changed in the product, so stored windows are not reported
        # as the effective retention. The daily retention jobs read saved rows directly
        # only where saved_retention_is_enforced() holds.
        return None
    row = (
        OrganizationRetentionPolicy.objects.filter(
            organization_id=org_id,
            data_type=canonical,
            deleted=False,
        )
        .only(
            "data_type",
            "retention_days",
            "pending_days",
            "pending_effective_at",
            "days_saved_at",
        )
        .first()
    )
    now = timezone.now()
    shortened = bool(
        row is not None
        and row.pending_days is not None
        and row.pending_effective_at is not None
        and row.pending_effective_at <= now
    )
    effective = (
        chosen_window_days(row, now)
        if row is not None and _days_are_in_force(row)
        else None
    )
    if effective is None:
        # Reads the plan only when a contract names days for this data.
        return _call_with_strict(
            _resolve_active_contract_retention_days,
            str(org_id),
            canonical,
            strict=strict,
        )

    plan_cfg = _call_with_strict(
        _resolve_plan_config_for_org_id, str(org_id), row=row, strict=strict
    )
    if canonical == RetentionDataTypeChoices.GATEWAY_LOGS:
        if plan_cfg is not None:
            effective = min(effective, _max_allowed_days(plan_cfg))
        agreed = _call_with_strict(
            _resolve_active_contract_retention_days,
            str(org_id),
            canonical,
            plan_cfg=plan_cfg,
            strict=strict,
        )
        if _runs_cloud() or (
            (row is None or row.days_saved_at is None) and not shortened
        ):
            return None if agreed is None else max(agreed, effective)
        if plan_cfg is None or not _is_chosen_gateway_log_window(
            str(org_id), effective, plan_cfg, shortened=shortened, strict=strict
        ):
            return agreed
    elif plan_cfg is not None:
        has_contract = (
            _active_contract_retention_bounds(str(org_id), strict=strict) is not None
        )
        if has_contract:
            try:
                included = _resolve_stream_included_days(
                    str(org_id), canonical, plan_cfg, strict=strict
                )
            except (TypeError, ValueError):
                if strict:
                    raise
                included = plan_cfg.included_days
            max_allowed = max(_max_allowed_days(plan_cfg), included)
            effective = min(effective, max_allowed)
            if effective < _min_allowed_days(plan_cfg, included):
                effective = included
        else:
            effective = min(effective, _max_allowed_days(plan_cfg))
    return int(effective) if effective is not None else None


def days_beside_log_storage_mode(org_id: str) -> int | None:
    """The days of a ``gateway_logs`` row that nobody chose. They shorten nothing, but
    where the plan gives fewer (a contract without a stored plan) logs stay in sight
    as long as they did, and as the retention summary says."""
    if not saved_retention_is_enforced():
        return None
    days = (
        OrganizationRetentionPolicy.objects.filter(
            organization_id=org_id,
            data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
            deleted=False,
        )
        .values_list("retention_days", flat=True)
        .first()
    )
    return days or None


def resolve_entitlement_retention_days(
    org_id: str,
    data_type: str,
    *,
    override_rows: Sequence[tuple[str, int | None]] | None = None,
) -> int | None:
    """Return the one entitlement window the retention jobs may apply to an org.

    None unless ``plan_windows_enforced``, also for an explicit override: it can
    be the customer's choice or a plan or contract sync's, and a row does not say.

    Precedence: active billing contract, then the newest explicit per-org
    override (``-1`` means no cap) and never fewer days than the contract gives,
    because a smaller plan before the contract can have left that row, then the
    ``grandfathered`` row only when it is longer than the plan's included days.
    ``None`` means the entitlements impose no window, so the plan default and saved
    policies apply. It is always ``None`` where saved windows are not enforced. The
    ``grandfathered`` row counts on Cloud only: migration 0044 wrote it, with 30 days,
    for every organization without a paid plan on self-hosted installs too, and nobody
    chose it there.

    ``override_rows`` carries the org's ``(plan, value_int)`` rows for the
    stream, newest first; when omitted they are read from the database.
    """
    if not plan_windows_enforced():
        return None
    canonical = normalize_retention_data_type(data_type)
    if canonical is None or not saved_retention_is_enforced():
        return None
    stream = _ENTITLEMENT_RETENTION_STREAM.get(canonical)
    if stream is None:
        return None
    contract_days = _call_with_strict(
        _resolve_active_contract_retention_days, org_id, canonical, strict=True
    )
    if contract_days is not None:
        return contract_days
    if override_rows is None:
        from ee.usage.models.usage import PlanEntitlement

        override_rows = list(
            PlanEntitlement.objects.filter(
                organization_id=org_id,
                feature=f"retention_{stream}_days",
                deleted=False,
            )
            .order_by("-created_at")
            .values_list("plan", "value_int")
        )
    from ee.usage.services.entitlements import GRANDFATHERED_PLAN

    explicit_days = next(
        (
            value
            for plan, value in override_rows
            if plan != GRANDFATHERED_PLAN and value is not None
        ),
        None,
    )
    if explicit_days is not None:
        if explicit_days <= 0:
            return None
        return max(explicit_days, contract_retention_days(org_id, canonical))
    if not _runs_cloud() or not any(
        plan == GRANDFATHERED_PLAN for plan, _ in override_rows
    ):
        return None
    plan_cfg = _resolve_plan_config_for_org_id(org_id, strict=True)
    if plan_cfg is None:
        return None
    included_days = _resolve_stream_included_days(
        org_id, canonical, plan_cfg, strict=True
    )
    return included_days if included_days > plan_cfg.included_days else None


# ==============================================================================
# Pricing V2 Retention Enforcement, Privacy TTL Min, Audio Scrub & Admin Guards
# (OME-1590, OME-1603, OME-1660, OME-2052)
# ==============================================================================

PAID_ORG_MINIMUM_RETENTION_DAYS: dict[str, int] = {
    "team": 30,
    "business": 90,
    "enterprise": 90,
}

CANONICAL_V2_RETENTION_WINDOWS: dict[str, tuple[int, ...]] = {
    "developer": (14,),
    "free": (14,),
    "team": (30, 90),
    "business": (90, 180, 365),
    "enterprise": (30, 90, 180, 365),
}


def effective_gateway_log_retention_days(
    org_policy_days: int | None,
    privacy_request_log_days: int | None,
) -> int | None:
    """OME-1590 AC3: Stricter of org retention policy and privacy.retention.request_log_days wins."""
    candidates = [
        int(v)
        for v in (org_policy_days, privacy_request_log_days)
        if v is not None and int(v) > 0
    ]
    return min(candidates) if candidates else None


def effective_paid_org_retention_floor(
    plan: str | None, configured_days: int | None
) -> int:
    """OME-2052: Paid orgs (Team/Business/Enterprise) must never fall back to 14-day free retention."""
    norm = str(plan or "developer").strip().lower()
    floor_days = PAID_ORG_MINIMUM_RETENTION_DAYS.get(norm, 14)
    if configured_days is None or int(configured_days) <= 0:
        return floor_days
    return max(int(configured_days), floor_days)


def normalize_retention_confirmation(payload: dict) -> bool:
    """OME-2052: Accept one canonical confirmation field (`confirm_shorten`), with
    backwards-compatible read of `confirm` only when `confirm_shorten` is absent."""
    if "confirm_shorten" in payload:
        return bool(payload["confirm_shorten"])
    return bool(payload.get("confirm", False))


def _invoke_recording_delete(
    delete_object_fn, url: str, *, row=None, org_id: str | None = None
):
    """Invoke ``delete_object_fn``, forwarding ``call`` / ``org_id`` when accepted."""
    try:
        sig = inspect.signature(delete_object_fn)
    except (TypeError, ValueError):
        return delete_object_fn(url)
    params = sig.parameters
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {}
    if accepts_var_kw or "call" in params:
        kwargs["call"] = row
    if accepts_var_kw or "org_id" in params:
        kwargs["org_id"] = org_id
    if kwargs:
        return delete_object_fn(url, **kwargs)
    return delete_object_fn(url)


def _recorded_at(row) -> datetime | None:
    """When the audio on a call or snapshot row was made: its latest time.

    A rerun fills the same call row again, so ``created_at`` can be much older
    than the audio.
    """
    times = [
        value
        for field in ("created_at", "started_at", "ended_at", "completed_at")
        if isinstance((value := getattr(row, field, None)), datetime)
    ]
    return max(times, default=None)


_CLOUD_RECORDINGS_DAYS_FEATURE = "retention_sim_recordings_days"
_CLOUD_RECORDINGS_PENDING_FEATURE = "retention_sim_recordings_pending_days"
_CLOUD_RECORDINGS_GRACE_FEATURE = "retention_sim_recordings_grace_until_day"
USER_CHOSEN_RECORDINGS_FEATURE = "retention_sim_recordings_user_chosen"
_CONTRACT_RETENTION_MARKER_FEATURE = "contract_retention_override_days"


def effective_chosen_policy_days(
    row: OrganizationRetentionPolicy,
    *,
    now: datetime,
    strict: bool = True,
    is_cloud: bool | None = None,
) -> int | None:
    """Return the chosen retention window of ``row``, or ``None`` if not in force
    or below an active Cloud contract's minimum allowed window."""
    if not _days_are_in_force(row):
        return None
    days = chosen_window_days(row, now)
    if days is None:
        return None
    on_cloud = _runs_cloud() if is_cloud is None else is_cloud
    if on_cloud:
        bounds = _active_contract_retention_bounds(
            str(row.organization_id), strict=strict
        )
        if bounds is not None:
            contract_cfg, contract_stream_days = bounds
            canonical = normalize_retention_data_type(str(row.data_type)) or str(
                row.data_type
            )
            agreed = contract_stream_days.get(canonical)
            floor_days = (
                agreed
                if agreed is not None
                else _min_allowed_days(contract_cfg, contract_cfg.included_days)
            )
            if days < floor_days:
                return None
    return days


def chosen_cloud_recordings_days(
    org_id: str,
    *,
    now: datetime | None = None,
    is_cloud: bool | None = None,
) -> int | None:
    """Return the recordings window an org explicitly chose on the Cloud Billing
    page (marked with ``USER_CHOSEN_RECORDINGS_FEATURE``), honoring active grace
    periods and active contracts. Returns ``None`` outside Cloud or when no
    explicit Billing-page recordings choice exists (automatic plan/contract sync
    rows without the marker never authorize permanent audio deletion)."""
    on_cloud = _runs_cloud() if is_cloud is None else is_cloud
    if not on_cloud:
        return None
    from ee.usage.models.usage import PlanEntitlement

    current_time = now or timezone.now()
    rows = dict(
        PlanEntitlement.objects.filter(
            organization_id=org_id,
            plan="custom",
            deleted=False,
            feature__in=(
                _CLOUD_RECORDINGS_DAYS_FEATURE,
                _CLOUD_RECORDINGS_PENDING_FEATURE,
                _CLOUD_RECORDINGS_GRACE_FEATURE,
                USER_CHOSEN_RECORDINGS_FEATURE,
                _CONTRACT_RETENTION_MARKER_FEATURE,
            ),
        )
        .order_by("created_at")
        .values_list("feature", "value_int")
    )
    if rows.get(USER_CHOSEN_RECORDINGS_FEATURE) != 1:
        return None
    current_days = rows.get(_CLOUD_RECORDINGS_DAYS_FEATURE)
    pending_days = rows.get(_CLOUD_RECORDINGS_PENDING_FEATURE)
    grace_until_day = rows.get(_CLOUD_RECORDINGS_GRACE_FEATURE)
    contract_marker_days = rows.get(_CONTRACT_RETENTION_MARKER_FEATURE)

    today = int(current_time.timestamp() // 86_400)
    days: int | None = None
    has_matured_pending = (
        isinstance(pending_days, int)
        and pending_days > 0
        and isinstance(grace_until_day, int)
        and grace_until_day <= today
    )
    if has_matured_pending:
        days = pending_days
    elif isinstance(current_days, int) and current_days > 0:
        if (
            isinstance(contract_marker_days, int)
            and current_days == contract_marker_days
            and pending_days is None
        ):
            return None
        days = current_days
    if days is None:
        return None
    contract_days = contract_retention_days(
        str(org_id), RetentionDataTypeChoices.SIMULATION_RECORDINGS
    )
    if contract_days > 0:
        days = max(days, contract_days)
    return days


def chosen_recordings_days(
    org_id: str,
    *,
    now: datetime | None = None,
    is_cloud: bool | None = None,
) -> int | None:
    """The recordings window the org chose (from ``OrganizationRetentionPolicy``
    or an explicitly marked Cloud Billing-page ``PlanEntitlement``), or ``None``
    if no chosen window applies."""
    if not saved_retention_is_enforced():
        return None
    current_time = now or timezone.now()
    row = OrganizationRetentionPolicy.objects.filter(
        organization_id=org_id,
        data_type=RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        deleted=False,
    ).first()
    policy_days = (
        effective_chosen_policy_days(
            row, now=current_time, strict=True, is_cloud=is_cloud
        )
        if row is not None
        else None
    )
    cloud_days = chosen_cloud_recordings_days(
        str(org_id), now=current_time, is_cloud=is_cloud
    )
    candidates = [d for d in (policy_days, cloud_days) if d is not None]
    return min(candidates) if candidates else None


def _chosen_recordings_cutoff(
    org_id: str, *, is_cloud: bool | None = None
) -> datetime | None:
    """Audio made before this is past the window the org chose; None: no window."""
    now = timezone.now()
    days = chosen_recordings_days(org_id, now=now, is_cloud=is_cloud)
    return now - timedelta(days=days) if days is not None else None


def scrub_expired_recording_urls(
    call_rows,
    delete_object_fn=None,
    *,
    org_id: str | None = None,
    cutoff: datetime | None = None,
    failed_row_ids: set[Any] | None = None,
    is_cloud: bool | None = None,
) -> dict[str, int]:
    """Delete stored audio objects and clear recording_url / stereo_recording_url.

    Deleted audio cannot be restored. So with ``org_id``, a row is touched only
    when its audio is older than the recordings window that org chose, whatever
    window the caller selected rows by (a plan's, for example). ``cutoff`` is
    that window's, from a caller that has read it already.

    Fail-safe: if ``delete_object_fn`` raises ``RecordingStorageDeleteError`` for
    a field, that field URL is preserved so the next retention sweep retries
    deleting the backing object instead of orphaning it in object storage. A URL
    into our own bucket is also preserved, and counted in ``kept_objects``, when
    the object was not removed (for example a key refused as not owned). A URL on
    somebody else's storage is cleared.

    Does nothing while ``retention_deletes`` says no, whichever job calls it.
    """
    if not retention_deletes():
        return {"scrubbed_rows": 0, "deleted_objects": 0}
    from ee.usage.services.data_retention_enforcement import (
        is_own_bucket_recording_url,
    )

    if org_id is not None and cutoff is None:
        cutoff = _chosen_recordings_cutoff(org_id, is_cloud=is_cloud)
        if cutoff is None:
            call_rows = []
    if cutoff is not None:
        call_rows = [
            row
            for row in call_rows
            if (recorded_at := _recorded_at(row)) is not None and recorded_at < cutoff
        ]
    scrubbed_rows = 0
    deleted_objects = 0
    failed_objects = 0
    kept_objects = 0
    for row in call_rows:
        field_names = ["recording_url"]
        if hasattr(row, "stereo_recording_url"):
            field_names.append("stereo_recording_url")
        non_empty_fields = [
            (field, val)
            for field in field_names
            if isinstance((val := getattr(row, field, None)), str) and val.strip()
        ]
        if not non_empty_fields:
            continue

        cleared_fields: list[str] = []
        row_failed = False
        for field, url in non_empty_fields:
            removed = False
            if delete_object_fn is not None:
                try:
                    result = _invoke_recording_delete(
                        delete_object_fn, url, row=row, org_id=org_id
                    )
                except RecordingStorageDeleteError:
                    failed_objects += 1
                    row_failed = True
                    logger.warning(
                        "recording_retention_url_preserved_after_storage_error",
                        row_id=str(getattr(row, "id", "")),
                        field=field,
                        org_id=org_id,
                    )
                    continue
                removed = result is not False
            if removed:
                deleted_objects += 1
            elif is_own_bucket_recording_url(url):
                kept_objects += 1
                row_failed = True
                logger.warning(
                    "recording_retention_url_kept_object_not_removed",
                    row_id=str(getattr(row, "id", "")),
                    field=field,
                    org_id=org_id,
                )
                continue
            setattr(row, field, "")
            cleared_fields.append(field)

        if row_failed and failed_row_ids is not None:
            row_id = getattr(row, "id", None)
            if row_id is not None:
                failed_row_ids.add(row_id)

        if cleared_fields:
            if hasattr(row, "save"):
                # Keep historical behavior of saving both recording fields when all
                # non-empty URLs on the row were cleared without error.
                save_fields = (
                    field_names
                    if len(cleared_fields) == len(non_empty_fields)
                    else cleared_fields
                )
                row.save(update_fields=save_fields)
            scrubbed_rows += 1

    summary = {"scrubbed_rows": scrubbed_rows, "deleted_objects": deleted_objects}
    if failed_objects:
        summary["failed_objects"] = failed_objects
    if kept_objects:
        summary["kept_objects"] = kept_objects
    return summary


def assert_retention_deletion_worker_available() -> None:
    """OME-1660 AC1: Refuse retention-day mutations when deletion worker is absent."""
    if not _retention_deletion_worker_available():
        from django.core.exceptions import ValidationError

        raise ValidationError(
            "Retention windows cannot be modified on self-hosted installs without "
            "the ee.cloud retention deletion worker mounted."
        )


def get_retention_admin_readonly_fields(
    base_readonly: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """OME-1660 AC1: Mark retention_days and pending_days read-only in Django admin
    when `_retention_deletion_worker_available()` is False."""
    if _retention_deletion_worker_available():
        return tuple(base_readonly)
    extra = ("retention_days", "pending_days")
    merged = list(base_readonly)
    for field in extra:
        if field not in merged:
            merged.append(field)
    return tuple(merged)
