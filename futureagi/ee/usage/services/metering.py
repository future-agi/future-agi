"""Usage metering — pre-check before billable actions.

Usage:
    from ee.usage.services.metering import check_usage

    check = check_usage(str(org.id), "turing_large_evaluator")
    if not check.allowed:
        return Response({"error": check.reason}, status=403)

Synchronous. The usage counters are Redis-only. The ledger's balance check
reads its Redis cache and, on a cache miss (once per org per 5 minutes) or
while Redis is down, the org's ManagedCreditAccount row in Postgres.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Protocol

import structlog
from django.core.exceptions import ValidationError
from django.db.models import Q
from redis.exceptions import NoScriptError, RedisError

from ee.usage.schemas.events import CheckResult, UpgradeCTA
from ee.usage.services.config import BillingConfig
from ee.usage.services.emitter import get_redis, get_request_redis

logger = structlog.get_logger(__name__)

_lua_sha: str | None = None


def _get_lua_sha(*, reload: bool = False) -> str:
    """Load and cache the Lua check script SHA.

    ``reload=True`` loads the script again, for when Redis has dropped it
    (a restart or SCRIPT FLUSH empties the script cache).
    """
    global _lua_sha
    if _lua_sha is None or reload:
        script_path = os.path.join(
            os.path.dirname(__file__), "..", "lua", "check_quota.lua"
        )
        with open(script_path) as f:
            _lua_sha = get_redis().script_load(f.read())
    return _lua_sha


def _eval_check_quota(usage_key: str, limit: float, amount: float):
    """Run the quota check script, loading it again once if Redis lost it."""
    args = (1, usage_key, str(limit), str(amount))
    try:
        return get_redis().evalsha(_get_lua_sha(), *args)
    except NoScriptError:
        logger.warning("check_quota_script_missing_reloading")
        return get_redis().evalsha(_get_lua_sha(reload=True), *args)


LEGACY_PAYG_PLANS = frozenset({"payg", "legacy_payg"})
V2_SUBSCRIPTION_PLANS = frozenset({"developer", "team", "business", "enterprise"})


LIFETIME_PERIOD = "lifetime"


class _UsageKeyReader(Protocol):
    def get(self, name: str) -> str | bytes | None: ...


def _get_current_period() -> str:
    """Get current UTC billing period as a ``YYYY-MM`` string."""
    return datetime.now(UTC).strftime("%Y-%m")


def monthly_usage_key(org_id: str, dimension: str, period: str | None = None) -> str:
    """Monthly Redis usage counter key matching Go gateway and fi-collector."""
    target_period = period or _get_current_period()
    return f"usage:{org_id}:{dimension}:{target_period}"


def lifetime_usage_key(org_id: str, dimension: str) -> str:
    """Non-expiring lifetime Redis counter that Cloud EE writes."""
    return f"usage:{org_id}:{dimension}:{LIFETIME_PERIOD}"


def resolve_usage_key(
    org_id: str,
    dimension: str,
    *,
    period: str | None = None,
    redis_client: _UsageKeyReader | None = None,
) -> str:
    """Resolve the single authoritative Redis counter key for ``(org_id, dimension)``.

    Uses ``usage:{org_id}:{dimension}:lifetime`` when ``period == "lifetime"`` or
    when a lifetime counter key exists in Redis, and otherwise falls back to the
    UTC monthly key ``usage:{org_id}:{dimension}:{YYYY-MM}`` — matching
    ``fi-collector`` and ``agentcc-gateway`` so requests are neither dropped on
    monthly-keyed dimensions nor double-counted across monthly and lifetime keys.
    An allowance kept from before Pricing V2 is a monthly one: use
    ``monthly_usage_key`` for it, as ``fi-collector`` and ``agentcc-gateway`` do.
    """
    lt_key = lifetime_usage_key(org_id, dimension)
    if period == LIFETIME_PERIOD:
        return lt_key
    client = redis_client if redis_client is not None else get_redis()
    if client.get(lt_key) is not None:
        return lt_key
    return monthly_usage_key(org_id, dimension, period)


def is_v2_first_plan_hint(plan: str | None) -> bool:
    """Return True only when the cached plan explicitly belongs to Pricing V2.

    OME-2292: Never guess that a legacy PAYG org is V2-first from a cached plan hint.
    """
    normalized = str(plan or "").strip().lower()
    if normalized in LEGACY_PAYG_PLANS:
        return False
    return normalized in V2_SUBSCRIPTION_PLANS


def get_cached_plan(org_id: str, *, use_cache: bool = True) -> str:
    """Get org's plan from Redis cache, or fetch from DB and cache (5 min TTL)."""
    cache_key = f"plan:{org_id}"
    r = None
    if use_cache:
        try:
            r = get_request_redis()
            cached = r.get(cache_key)
            if cached:
                return cached if isinstance(cached, str) else cached.decode()
        except RedisError:
            logger.warning("plan_cache_read_failed", org_id=org_id)
            r = None

    # Fetch from DB (one query, only on cache miss)
    from ee.usage.models.usage import OrganizationSubscription

    rows = (
        OrganizationSubscription.objects
        if use_cache
        else OrganizationSubscription.objects.using("default")
    )
    plan = (
        rows.filter(organization_id=org_id, deleted=False)
        .values_list("plan", flat=True)
        .first()
    )
    plan = plan or "free"
    if r is not None:
        try:
            r.setex(cache_key, 300, plan)  # 5 min TTL
        except RedisError:
            logger.warning("plan_cache_write_failed", org_id=org_id)
    return plan


def _get_cached_billing_status(org_id: str) -> str:
    """Get org's billing status from Redis cache, or fetch from DB and cache (5 min TTL)."""
    cache_key = f"billing_status:{org_id}"
    try:
        r = get_request_redis()
        cached = r.get(cache_key)
        if cached:
            return cached if isinstance(cached, str) else cached.decode()
    except RedisError:
        logger.warning("billing_status_cache_read_failed", org_id=org_id)
        r = None

    from ee.usage.models.usage import (
        OrganizationStatusChoices,
        OrganizationSubscription,
    )

    status = (
        OrganizationSubscription.objects.filter(organization_id=org_id, deleted=False)
        .values_list("status", flat=True)
        .first()
    )
    status = status or OrganizationStatusChoices.ACTIVE
    if r is not None:
        try:
            r.setex(cache_key, 300, status)
        except RedisError:
            logger.warning("billing_status_cache_write_failed", org_id=org_id)
    return status


def _pays_by_contract(org_id: str) -> bool:
    """Whether an active contract stands behind the org. It owes the contract's
    invoices then, not those of a subscription it had before."""
    from ee.usage.models.custom_billing import (
        ContractStatusChoices,
        OrganizationBillingContract,
    )

    today = datetime.now(UTC).date()
    try:
        return (
            OrganizationBillingContract.objects.filter(
                organization_id=org_id, status=ContractStatusChoices.ACTIVE
            )
            .filter(Q(contract_end_date__isnull=True) | Q(contract_end_date__gte=today))
            .exists()
        )
    except ValidationError:  # not the id of an organization
        return False


def _is_blocked_by_an_invoice(org_id: str) -> bool:
    """Stripe exhausted its retry window (grace period) without payment.
    past_due stays soft: the grace period itself never blocks."""
    from ee.usage.models.usage import OrganizationStatusChoices

    unpaid = _get_cached_billing_status(org_id) == OrganizationStatusChoices.UNPAID
    return unpaid and not _pays_by_contract(org_id)


_V2_VOICE_ADMISSION_DIMENSION = "rl_environment_model_usd"
_V2_VOICE_ADMISSION_ESTIMATE_USD_PER_CALL = 0.01


def _v2_catalog(pv2: Any) -> Any:
    """The billing catalog, by the path that Cloud V2's admission uses too. The
    catalog's cache holds one path, so with another spelling of the same file
    every check would read it anew."""
    from django.conf import settings

    return pv2.load_catalog(getattr(settings, "BILLING_CONFIG_PATH", None))


def _is_v2_voice_per_minute_retired() -> bool:
    """Return True when Cloud Pricing V2 has retired per-minute ``voice_sim_minutes``."""
    try:
        from ee.cloud.billing import pricing_v2 as pv2
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return False

    retired = set(getattr(pv2, "V2_RETIRED_LEGACY_DIMENSIONS", ()))
    if "voice_sim_minutes" in retired:
        return True
    try:
        cat = _v2_catalog(pv2)
    except Exception:  # noqa: BLE001 - treat unreadable catalog conservatively
        return False
    usage_rates = getattr(cat, "usage_rates", None)
    return isinstance(usage_rates, dict) and "voice_sim_minutes" not in usage_rates


def _resolve_v2_admission_target(dimension: str, amount: float) -> tuple[str, float]:
    """Map retired per-minute voice admission onto the funded model-credit dimension.

    Under Pricing V2, ``voice_sim_minutes`` is informational ($0), so passing it
    directly to ``check_v2_usage_admission`` would allow zero-wallet Developer
    orgs to run unlimited platform-funded native voice calls. Gating on
    ``rl_environment_model_usd`` enforces the Developer wallet hard stop while
    preserving per-minute admission when the legacy tariff is still active.
    """
    if dimension == "voice_sim_minutes" and _is_v2_voice_per_minute_retired():
        qty = amount if amount > 0 else 1.0
        estimated_usd = max(
            _V2_VOICE_ADMISSION_ESTIMATE_USD_PER_CALL,
            qty * _V2_VOICE_ADMISSION_ESTIMATE_USD_PER_CALL,
        )
        return _V2_VOICE_ADMISSION_DIMENSION, estimated_usd
    return dimension, amount


def _resolve_v2_call_type_fallback(
    event_type: str,
) -> tuple[str, float | None, float] | None:
    """The Pricing V2 dimension, per-call amount and divisor of an event type, or
    None where Cloud V2 is not installed or does not know the event."""
    try:
        from ee.cloud.billing import pricing_v2 as pv2
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return None

    try:
        cat = _v2_catalog(pv2)
    except Exception:  # noqa: BLE001 - fall back to unknown-event handling
        return None

    resolver = getattr(cat, "resolve_v2_call_type", None)
    if callable(resolver):
        v2_ct = resolver(event_type)
        if v2_ct is not None:
            divisor = float(getattr(v2_ct, "divisor", 1) or 1)
            per_call = getattr(v2_ct, "per_call", None)
            return (
                str(v2_ct.dimension),
                float(per_call) if per_call is not None else None,
                divisor,
            )

    usage_rates = getattr(cat, "usage_rates", None)
    if isinstance(usage_rates, dict) and event_type in usage_rates:
        return event_type, None, 1.0
    return None


def _check_cloud_v2_usage_admission(
    org_id: str,
    dimension: str,
    amount: float,
    period: str,
) -> CheckResult | None:
    """Delegate hard-cap/Developer admission to Cloud V2 when ``ee.cloud`` is installed.

    Returns ``None`` on self-hosted/OSS builds without ``ee.cloud``.
    """
    try:
        from ee.cloud.billing.entitlements_v2 import check_v2_usage_admission
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return None

    target_dimension, target_amount = _resolve_v2_admission_target(dimension, amount)

    org_ref: Any = SimpleNamespace(id=org_id, pk=org_id)
    try:
        from accounts.models.organization import Organization

        found = Organization.objects.filter(pk=org_id).first()
        if found is not None:
            org_ref = found
    except Exception:  # noqa: BLE001 - unit-test / DB-less fallback
        logger.debug(
            "check_usage_v2_org_lookup_fallback",
            org_id=org_id,
            exc_info=True,
        )

    v2_res = check_v2_usage_admission(
        org_ref,
        target_dimension,
        amount=target_amount,
        period=period,
    )
    if v2_res.get("allowed"):
        return CheckResult(allowed=True, dimension=target_dimension)

    return CheckResult(
        allowed=False,
        error_code=str(v2_res.get("error_code") or "FREE_TIER_LIMIT"),
        reason=str(
            v2_res.get("reason") or f"Usage limit reached for {target_dimension}"
        ),
        dimension=target_dimension,
        current_usage=float(v2_res.get("current_usage") or 0.0),
        limit=float(v2_res.get("free_allowance") or 0.0),
        upgrade_cta=UpgradeCTA(
            text="Upgrade to Team for pay-as-you-go usage",
            plan="team",
        ),
    )


def _kept_monthly_amounts(org_id: str) -> dict[str, Any]:
    """The monthly amounts, in display units by dimension, of an organization that is
    still on the free plan from before Pricing V2.

    Empty for every other organization, and on builds without ``ee.cloud``.
    """
    try:
        from ee.cloud.billing.existing_companies import kept_monthly_amounts
    except ModuleNotFoundError as exc:
        # Not installed, or an ee.cloud from before this question.
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return {}
    amounts: dict[str, Any] = kept_monthly_amounts(org_id)
    return amounts


def _is_installed_cloud_module(module_name: str) -> bool:
    """True when ``module_name`` is loaded from an installed ``ee.cloud`` file."""
    module = sys.modules.get(module_name)
    return isinstance(getattr(module, "__file__", None), str)


def _existing_free_allowances(org_id: str) -> dict[str, Any]:
    """Monthly allowances, in display units by dimension, that a free
    organization from before Pricing V2 keeps.

    Empty for every other organization, and on builds without ``ee.cloud``. Ask
    only for an organization on the free plan.
    """
    try:
        from ee.cloud.billing.entitlements_v2 import existing_free_allowances
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return {}
    except ImportError:
        if _is_installed_cloud_module("ee.cloud.billing.entitlements_v2"):
            raise
        # Partial stub module without the kept allowances.
        return {}
    allowances = existing_free_allowances(org_id)
    return allowances if isinstance(allowances, dict) else {}


def _contract_sets_limits(org_id: str) -> bool:
    """True while an active contract, not the stored plan, sets the
    organization's limits. False on builds without ``ee.cloud``."""
    try:
        from ee.cloud.billing.entitlements_v2 import contract_sets_limits
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return False
    except ImportError:
        if _is_installed_cloud_module("ee.cloud.billing.entitlements_v2"):
            raise
        # Partial stub module without this check.
        return False
    return contract_sets_limits(org_id) is True


def keeps_existing_free_plan(org_id: str) -> bool:
    """True for an organization on the free plan that keeps the allowances it
    had before Pricing V2."""
    return bool(_existing_free_allowances(org_id)) and get_cached_plan(org_id) == "free"


def _configured_free_allowance(config: Any, dimension: str, plan: str) -> Any:
    """Resolve explicit free allowance (distinguishing 0 from unconfigured None)."""
    if isinstance(config, BillingConfig):
        return config.get_free_allowance_or_none(dimension, plan)
    return config.get_free_allowance(dimension, plan)


def _is_of_an_earlier_month(flag: Any) -> bool:
    """A pause flag holds the month it belongs to (YYYY-MM) and ends with it. Late
    usage of a closed month can leave one behind."""
    if isinstance(flag, (bytes, bytearray)):
        flag = flag.decode(errors="ignore")
    return (
        isinstance(flag, str)
        and re.fullmatch(r"\d{4}-\d{2}", flag) is not None
        and flag < _get_current_period()
    )


# Names under which the monthly spend limit, and that of a contract, are stored.
_SPEND_LIMIT_NAME = "Spend limit (hard cap)"
_CONTRACT_LIMIT_NAME = "Contract spend limit (hard cap)"


def _reached_spend_limit(
    org_id: str,
) -> tuple[tuple[str, Decimal] | None, Decimal | None]:
    """Name and amount of the total-spend limit that pauses, and the spend, as noted
    beside the pause. The saved budgets do not have the limit of a contract."""
    try:
        noted = json.loads(get_redis().get(f"warn:{org_id}:total_spend") or "null")
        if noted["budget_action"] == "pause":
            name, limit = noted["name"], Decimal(noted["threshold"])
            if not name or not limit.is_finite():
                raise ValueError("no limit is noted")
            # The spend is only in the note's text: "...at 350 (threshold: 300)".
            spend = re.search(
                r" at (\d+(?:\.\d+)?) \(threshold: [^()]*\)$",
                str(noted.get("message")),
            )
            return (str(name), limit), Decimal(spend[1]) if spend else None
    except (ArithmeticError, KeyError, RedisError, TypeError, ValueError):
        logger.debug("reached_spend_limit_unread", org_id=org_id)
    return None, None


def _contract_spend_cap(org_id: str) -> Decimal | None:
    """The spend limit of the active contract. Billing saves no higher one."""
    try:
        from ee.usage.models.custom_billing import (
            ContractStatusChoices,
            OrganizationBillingContract,
        )

        today = datetime.now(UTC).date()
        return (
            OrganizationBillingContract.objects.filter(
                organization_id=org_id, status=ContractStatusChoices.ACTIVE
            )
            .filter(Q(contract_end_date__isnull=True) | Q(contract_end_date__gte=today))
            .values_list("hard_spend_cap_usd", flat=True)
            .first()
        )
    except Exception:
        logger.warning("contract_spend_cap_unread", org_id=org_id, exc_info=True)
        return None


def _budget_scope_words(scope: str, limit: Decimal) -> tuple[str, str]:
    """What a budget on ``scope`` watches, and its limit in the budget's unit."""
    try:
        from ee.cloud.billing.budget_words import notice_words
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        if scope == "total_spend":
            return "Usage", f"${limit:,.2f}"
        dimension = BillingConfig.get().get_dimension(scope)
        unit = dimension.display_unit
        words = unit.removesuffix("s") if limit == 1 else unit
        return dimension.display_name, f"{limit.normalize():,f} {words}"
    name, _, size = notice_words(scope, "0", str(limit))
    if name == scope.replace("_", " "):
        raise KeyError(scope)  # it has no words for people
    return name, size


def _budget_pause_words(org_id: str, scope: str) -> str:
    """What is paused, by which budget, and who can let it go on. Everybody in the
    organization can read it, so it blames nobody. Only asked once usage is paused."""
    is_total = scope == "total_spend"
    what, name, limit, size, spend = "Usage", None, None, None, None
    try:
        from ee.usage.models.usage import UsageBudget

        reached = None
        if is_total:
            reached, spend = _reached_spend_limit(org_id)
        if reached is None:
            budgets = UsageBudget.objects.filter(
                organization_id=org_id,
                scope=scope,
                action="pause",
                is_active=True,
                deleted=False,
            )
            if is_total:
                # The monthly spend limit pauses under the same scope.
                budgets = budgets.filter(last_triggered_period=_get_current_period())
            reached = (
                budgets.order_by("threshold_value")
                .values_list("name", "threshold_value")
                .first()
            )
        name, limit = reached or (None, None)
        named, words = _budget_scope_words(scope, limit or Decimal(0))
        what = what if is_total else named
        size = words if limit is not None else None
    except Exception:
        logger.warning("budget_pause_words_unread", org_id=org_id, exc_info=True)
    of_size = f" of {size}" if size else ""
    who = "An owner or admin can raise it under Settings > Billing."
    if is_total and name == _CONTRACT_LIMIT_NAME:
        because = f"the spend limit{of_size} in your organization's contract is reached"
        # A higher limit of the organization's own would not end this pause.
        who = "Contact your account team to raise it."
    elif name and not (is_total and name == _SPEND_LIMIT_NAME):
        because = f'the budget "{name}"{of_size} is reached'
    elif is_total:
        because = (
            f"the monthly spend limit{of_size or ' of your organization'} is reached"
        )
    else:
        because = "a budget of your organization is reached"
    if is_total and name != _CONTRACT_LIMIT_NAME:
        cap = _contract_spend_cap(org_id)
        # Raising it helps only while the limit and the spend are below the contract's.
        if cap is not None and (limit is None or cap <= max(limit, spend or limit)):
            who = (
                f"Your organization's contract allows no more than ${cap:,.2f}. "
                "Contact your account team to raise that."
            )
    paused = "Usage is paused" if what == "Usage" else f"{what}: usage is paused"
    return f"{paused}, because {because}. {who}"


def _budget_pause_refusal(org_id: str, scope: str) -> CheckResult | None:
    """Read the EE budget flag on every admission; an unreadable flag is not an allow."""
    try:
        paused = get_redis().get(f"pause:{org_id}:{scope}")
    except Exception:
        logger.exception("check_usage_budget_check_failed", org_id=org_id, scope=scope)
        return CheckResult(
            allowed=False,
            error_code="BUDGET_CHECK_UNAVAILABLE",
            reason="Budget status is unavailable. Retry when the check is restored.",
            dimension=scope,
        )
    if _is_of_an_earlier_month(paused):
        return None
    if paused and isinstance(paused, (str, bytes, bytearray, int, bool)):
        return CheckResult(
            allowed=False,
            error_code="BUDGET_PAUSED",
            reason=_budget_pause_words(org_id, scope),
            dimension=scope,
        )
    return None


def check_usage(org_id: str, event_type: str, amount: float = 0) -> CheckResult:
    """Pre-check: can this org perform this billable action?

    Synchronous. The usage counters are Redis-only; the ledger's balance
    check reads Postgres on a balance-cache miss or while Redis is down.

    Args:
        org_id: Organization ID.
        event_type: API call type key from billing.yaml.
        amount: Override amount. If 0, uses per_call from config.

    Returns:
        CheckResult with allowed=True/False and details.
    """
    # EE's total-spend enforcement writes pause:{org}:total_spend. Check it
    # before every early return, including unknown event types and quota errors.
    refusal = _budget_pause_refusal(org_id, "total_spend")
    if refusal is not None:
        return refusal

    config = BillingConfig.get()

    # The ledger's zero-balance check (PLAN 1.4): a prepaid_only dimension
    # (gateway_managed_spend), or a prepaid-only org on the ledger path, is
    # refused at or below zero. It runs first because an unknown call type is
    # allowed below. It never raises into the caller: a failure logs and falls
    # through, and the gateway's own 402 still guards managed model calls.
    try:
        from ee.usage.services.balance_cache import admission_refusal

        refusal = admission_refusal(org_id, event_type)
    except Exception:
        logger.exception("check_usage_balance_check_failed", org_id=org_id)
        refusal = None
    if refusal is not None:
        return refusal

    # Resolve event_type → dimension + amount
    v2_only_call_type = False
    v2_divisor = 1.0
    per_call_default: float | None = None
    try:
        call_type_config = config.get_call_type(event_type)
        dimension = call_type_config.dimension
        per_call_default = call_type_config.per_call
    except KeyError:
        v2_fallback = _resolve_v2_call_type_fallback(event_type)
        if v2_fallback is None:
            logger.warning(
                "check_usage_unknown_event_type", event_type=event_type, org_id=org_id
            )
            return CheckResult(
                allowed=True
            )  # Unknown type — don't block, log for investigation
        dimension, per_call_default, v2_divisor = v2_fallback
        v2_only_call_type = True

    # A budget pauses the name the usage is counted under. That is the event's
    # own dimension on a legacy plan and its Pricing V2 dimension on the others,
    # so a pause under either refuses.
    effective_v2_dim, _ = _resolve_v2_admission_target(dimension, amount or 1.0)
    paused_by = [dimension, effective_v2_dim]
    if not v2_only_call_type:
        v2_call_type = _resolve_v2_call_type_fallback(event_type)
        if v2_call_type is not None:
            paused_by.append(v2_call_type[0])
    for scope in dict.fromkeys(paused_by):
        # Jev is counted under the eval-judge dimension. An unrelated
        # ai_feature_usd pause must never gate a hosted judge run, even when a
        # mixed legacy/V2 catalog advertises that dimension for the event.
        if event_type == "jev_evaluator" and scope == "ai_feature_usd":
            continue
        refusal = _budget_pause_refusal(org_id, scope)
        if refusal is not None:
            return refusal

    if _is_blocked_by_an_invoice(org_id):
        return CheckResult(
            allowed=False,
            error_code="PAYMENT_REQUIRED",
            reason=(
                "Your subscription has unpaid invoices. "
                "Pay them on the Billing page to restore access."
            ),
            dimension=dimension,
        )

    # Resolve amount from config if not explicitly provided
    resolved_amount = amount
    if resolved_amount == 0:
        if per_call_default is not None:
            resolved_amount = per_call_default
        else:
            resolved_amount = 1
    if v2_only_call_type and v2_divisor > 1:
        resolved_amount = resolved_amount / v2_divisor

    # Get plan
    plan = get_cached_plan(org_id)
    period = _get_current_period()
    try:
        plan_config = config.get_plan(plan)
    except KeyError:
        if not v2_only_call_type:
            raise
        # Call types resolved via the V2 fallback (for example under an empty V1
        # billing config in test_the_credits_are_what_jev_is_charged) delegate
        # directly to Cloud V2 admission when V1 plan definitions are absent.
        v2_result = _check_cloud_v2_usage_admission(
            org_id, dimension, resolved_amount, period
        )
        if v2_result is not None:
            return v2_result
        return CheckResult(allowed=True, dimension=dimension)

    # Check free tier hard cap
    if plan_config.usage_caps == "hard":
        # An organization from before Pricing V2 keeps its monthly amount,
        # checked on the monthly counter; credits play no part.
        kept_amounts = _kept_monthly_amounts(org_id) or _existing_free_allowances(
            org_id
        )
        kept_amount = kept_amounts.get(dimension)
        if kept_amount is None:
            v2_result = _check_cloud_v2_usage_admission(
                org_id, dimension, resolved_amount, period
            )
            if v2_result is not None:
                return v2_result
            if v2_only_call_type:
                return CheckResult(allowed=True, dimension=dimension)

        dim_config = config.get_dimension(dimension)
        configured_allowance = (
            _configured_free_allowance(config, dimension, plan)
            if kept_amount is None
            else kept_amount
        )

        if configured_allowance is not None and float(configured_allowance) >= 0:
            free_allowance_native = float(
                configured_allowance * dim_config.native_to_display_divisor
            )
            usage_key = (
                resolve_usage_key(org_id, dimension, period=period)
                if kept_amount is None
                else monthly_usage_key(org_id, dimension, period)
            )
            result = _eval_check_quota(
                usage_key, free_allowance_native, resolved_amount
            )
            current = float(result)

            if current == -1:
                # Over limit (includes explicit 0 allowance on hard-cap plans)
                actual_current = float(get_redis().get(usage_key) or 0)
                is_v2_plan = kept_amount is not None or is_v2_first_plan_hint(plan)
                return CheckResult(
                    allowed=False,
                    error_code="FREE_TIER_LIMIT",
                    reason=(
                        f"Free tier {dim_config.display_name} limit reached "
                        f"({actual_current:,.2f} / {free_allowance_native:,.2f} {dim_config.native_unit})"
                    ),
                    dimension=dimension,
                    current_usage=actual_current,
                    limit=free_allowance_native,
                    upgrade_cta=UpgradeCTA(
                        text=(
                            "Upgrade to Team for pay-as-you-go usage"
                            if is_v2_plan
                            else "Upgrade to Pay-as-you-go"
                        ),
                        plan="team" if is_v2_plan else "payg",
                    ),
                )

    return CheckResult(allowed=True, dimension=dimension)


QUOTA_KEY_TTL = 3600


def publish_quota(org_id: str, dimension: str, limit_native: float) -> None:
    r = get_redis()
    key = f"quota:{org_id}:{dimension}"
    r.setex(key, QUOTA_KEY_TTL, str(limit_native))


def _included_on_cloud_plans() -> frozenset[str]:
    """Usage that the Cloud plans count but do not limit by number.

    ``check_usage`` does not hold it against the old free allowance, so the
    gateway and the trace collector must not get that allowance as a limit.
    """
    try:
        from ee.cloud.billing import pricing_v2
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return frozenset()
    return frozenset(getattr(pricing_v2, "V2_INFORMATIONAL_DIMENSIONS", ()))


def publish_quotas_for_org(org_id: str, *, plan: str | None = None) -> None:
    config = BillingConfig.get()
    if plan is None:
        plan = get_cached_plan(org_id)
    else:
        try:
            get_redis().setex(f"plan:{org_id}", 300, plan)
        except RedisError:
            logger.warning("plan_cache_write_failed", org_id=org_id)
    plan_config = config.get_plan(plan)
    is_hard_cap = plan_config.usage_caps == "hard"
    kept_amounts = (
        (_kept_monthly_amounts(org_id) or _existing_free_allowances(org_id))
        if is_hard_cap
        else {}
    )
    if (
        is_hard_cap
        and not kept_amounts
        and (_contract_sets_limits(org_id) or _pays_by_contract(org_id))
    ):
        # check_usage admits it by its contract; the gateway and the collector
        # must not refuse it by the free limits of its stored plan.
        is_hard_cap = False
    included = _included_on_cloud_plans() if is_hard_cap else frozenset()
    if included and _is_blocked_by_an_invoice(org_id):
        # Nothing is included while an invoice is unpaid, as in check_usage.
        included = frozenset()
    # A free organization from before Pricing V2 keeps its monthly allowances.
    # Gateway requests have no limit on the free plan now, so not for it either.
    unlimited = included - (kept_amounts.keys() - {"gateway_requests"})

    for dim_key, dim_config in config.get_all_dimensions().items():
        if is_hard_cap and dim_key not in unlimited:
            configured_allowance = kept_amounts.get(dim_key)
            if configured_allowance is None:
                configured_allowance = _configured_free_allowance(config, dim_key, plan)
            if configured_allowance is None or float(configured_allowance) < 0:
                limit_native = -1.0
            else:
                limit_native = float(
                    configured_allowance * dim_config.native_to_display_divisor
                )
        else:
            limit_native = -1.0

        publish_quota(org_id, dim_key, limit_native)
