"""Deterministic Pricing V2 usage producers aligned with the billing catalog.

Provides canonical, fail-safe, idempotent producers for Pricing V2 meters so
in-process platform services and exporters emit uniform ``UsageEvent`` payloads
(and ``usage-event-v1`` ledger records) with deterministic RFC 4122 UUIDv5
idempotency keys, exact catalog ``event_type`` / ``dimension`` / ``unit``
metadata, and zero double-billing across retries.

Only structural identifiers (event types, dimensions, products, native units,
and unit divisors) live in this module; commercial rates, tiers, and free
allowances remain exclusively in the private billing catalog.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog

from ee.usage.schemas.event_types import V2BillingEventType
from ee.usage.schemas.events import UsageEvent
from ee.usage.services import emitter as usage_emitter
from ee.usage.services.usage_ingest import derive_event_id

logger = structlog.get_logger(__name__)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_ATTR_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_LEDGER_V1_PRODUCTS = frozenset(
    {"gateway", "agents", "sandboxes", "deployments", "evals", "platform"}
)
_MAX_LEDGER_ATTRIBUTES = 16
_MAX_LEDGER_ATTR_LEN = 256
_MAX_SOURCE_REF_LEN = 255

# Sandbox lifecycle states that must never be billed (active-only invariant).
NON_BILLABLE_SANDBOX_STATES = frozenset(
    {
        "paused",
        "hibernated",
        "approval_wait",
        "waiting_approval",
        "idle",
        "infra_failure",
        "infrastructure_failure",
        "failed_infra",
    }
)


@dataclass(frozen=True)
class V2MeterSpec:
    """Structural contract for one Pricing V2 meter event type."""

    event_type: V2BillingEventType
    dimension: str
    product: str
    native_unit: str
    divisor: float
    idempotency_prefix: str


def _spec(
    event_type: V2BillingEventType,
    dimension: str,
    product: str,
    native_unit: str,
    divisor: float,
    idempotency_prefix: str,
) -> tuple[V2BillingEventType, V2MeterSpec]:
    return (
        event_type,
        V2MeterSpec(
            event_type=event_type,
            dimension=dimension,
            product=product,
            native_unit=native_unit,
            divisor=divisor,
            idempotency_prefix=idempotency_prefix,
        ),
    )


V2_PRODUCER_SPECS: Mapping[V2BillingEventType, V2MeterSpec] = dict(
    [
        # ── Sandboxes ──
        _spec(
            V2BillingEventType.SANDBOX_VCPU_SECONDS,
            "sandbox_vcpu_hours",
            "sandboxes",
            "vcpu_second",
            3600.0,
            "sbx-vcpu-s",
        ),
        _spec(
            V2BillingEventType.SANDBOX_VCPU_HOURS,
            "sandbox_vcpu_hours",
            "sandboxes",
            "vcpu_hour",
            1.0,
            "sbx-vcpu-h",
        ),
        _spec(
            V2BillingEventType.SANDBOX_RAM_GIB_SECONDS,
            "sandbox_ram_gib_hours",
            "sandboxes",
            "gib_second",
            3600.0,
            "sbx-ram-s",
        ),
        _spec(
            V2BillingEventType.SANDBOX_RAM_GIB_HOURS,
            "sandbox_ram_gib_hours",
            "sandboxes",
            "gib_hour",
            1.0,
            "sbx-ram-h",
        ),
        _spec(
            V2BillingEventType.SANDBOX_PERF_VCPU_SECONDS,
            "sandbox_perf_vcpu_hours",
            "sandboxes",
            "vcpu_second",
            3600.0,
            "sbx-perf-vcpu-s",
        ),
        _spec(
            V2BillingEventType.SANDBOX_PERF_VCPU_HOURS,
            "sandbox_perf_vcpu_hours",
            "sandboxes",
            "vcpu_hour",
            1.0,
            "sbx-perf-vcpu-h",
        ),
        _spec(
            V2BillingEventType.SANDBOX_PERF_RAM_GIB_SECONDS,
            "sandbox_perf_ram_gib_hours",
            "sandboxes",
            "gib_second",
            3600.0,
            "sbx-perf-ram-s",
        ),
        _spec(
            V2BillingEventType.SANDBOX_PERF_RAM_GIB_HOURS,
            "sandbox_perf_ram_gib_hours",
            "sandboxes",
            "gib_hour",
            1.0,
            "sbx-perf-ram-h",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_T4_SECONDS,
            "sandbox_gpu_t4_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-t4",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_L4_SECONDS,
            "sandbox_gpu_l4_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-l4",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_A10G_SECONDS,
            "sandbox_gpu_a10g_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-a10g",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_L40S_SECONDS,
            "sandbox_gpu_l40s_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-l40s",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_A100_40_SECONDS,
            "sandbox_gpu_a100_40_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-a100-40",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_A100_80_SECONDS,
            "sandbox_gpu_a100_80_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-a100-80",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_H100_SECONDS,
            "sandbox_gpu_h100_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-h100",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_H200_SECONDS,
            "sandbox_gpu_h200_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-h200",
        ),
        _spec(
            V2BillingEventType.SANDBOX_GPU_B200_SECONDS,
            "sandbox_gpu_b200_hours",
            "sandboxes",
            "gpu_second",
            3600.0,
            "sbx-gpu-b200",
        ),
        _spec(
            V2BillingEventType.SANDBOX_VOLUME_GB_MONTH,
            "sandbox_volume_gb_month",
            "sandboxes",
            "gb_month",
            1.0,
            "sbx-vol",
        ),
        _spec(
            V2BillingEventType.SANDBOX_STORAGE_GB_MONTH,
            "sandbox_volume_gb_month",
            "sandboxes",
            "gb_month",
            1.0,
            "sbx-storage",
        ),
        _spec(
            V2BillingEventType.SANDBOX_SNAPSHOT_GB_MONTH,
            "sandbox_snapshot_gb_month",
            "sandboxes",
            "gb_month",
            1.0,
            "sbx-snap",
        ),
        _spec(
            V2BillingEventType.SANDBOX_EGRESS_BYTES,
            "sandbox_egress_gb",
            "sandboxes",
            "bytes",
            1_000_000_000.0,
            "sbx-egress-b",
        ),
        _spec(
            V2BillingEventType.SANDBOX_EGRESS_GB,
            "sandbox_egress_gb",
            "sandboxes",
            "gb",
            1.0,
            "sbx-egress-gb",
        ),
        # ── Platform & Managed State ──
        _spec(
            V2BillingEventType.KEPT_FILES_GB_MONTH,
            "kept_files_gb_month",
            "platform",
            "gb_month",
            1.0,
            "kept-files",
        ),
        _spec(
            V2BillingEventType.OBJECT_STORAGE_GB_MONTH,
            "object_storage_gb_month",
            "platform",
            "gb_month",
            1.0,
            "obj-storage",
        ),
        _spec(
            V2BillingEventType.SETUP_HELPER_RUNS,
            "setup_helper_runs",
            "platform",
            "run",
            1.0,
            "setup-helper",
        ),
        # ── Deployments ──
        _spec(
            V2BillingEventType.DEPLOYMENT_VCPU_SECONDS,
            "deployment_vcpu_hours",
            "deployments",
            "vcpu_second",
            3600.0,
            "dep-vcpu-s",
        ),
        _spec(
            V2BillingEventType.DEPLOYMENT_VCPU_HOURS,
            "deployment_vcpu_hours",
            "deployments",
            "vcpu_hour",
            1.0,
            "dep-vcpu-h",
        ),
        _spec(
            V2BillingEventType.DEPLOYMENT_RAM_GIB_SECONDS,
            "deployment_ram_gib_hours",
            "deployments",
            "gib_second",
            3600.0,
            "dep-ram-s",
        ),
        _spec(
            V2BillingEventType.DEPLOYMENT_RAM_GIB_HOURS,
            "deployment_ram_gib_hours",
            "deployments",
            "gib_hour",
            1.0,
            "dep-ram-h",
        ),
        _spec(
            V2BillingEventType.DEPLOYMENT_EDGE_REQUESTS,
            "deployment_edge_requests",
            "deployments",
            "request",
            1.0,
            "dep-edge",
        ),
        _spec(
            V2BillingEventType.POSTGRES_CU_HOURS,
            "postgres_cu_hours",
            "deployments",
            "cu_hour",
            1.0,
            "pg-cu",
        ),
        _spec(
            V2BillingEventType.POSTGRES_STORAGE_GB_MONTH,
            "postgres_storage_gb_month",
            "deployments",
            "gb_month",
            1.0,
            "pg-storage",
        ),
        _spec(
            V2BillingEventType.KV_COMMANDS,
            "kv_commands",
            "deployments",
            "command",
            1.0,
            "kv-cmds",
        ),
        _spec(
            V2BillingEventType.KV_STORAGE_GB_MONTH,
            "kv_storage_gb_month",
            "deployments",
            "gb_month",
            1.0,
            "kv-storage",
        ),
        # ── Observe & Retention ──
        _spec(
            V2BillingEventType.OBSERVE_INGEST_BYTES,
            "observe_ingest_gb",
            "observe",
            "bytes",
            1_000_000_000.0,
            "obs-ingest-b",
        ),
        _spec(
            V2BillingEventType.OBSERVE_INGEST_GB,
            "observe_ingest_gb",
            "observe",
            "gb",
            1.0,
            "obs-ingest-gb",
        ),
        _spec(
            V2BillingEventType.EVAL_RESULT_BYTES,
            "retention_extended_gb_month",
            "observe",
            "bytes",
            1_000_000_000.0,
            "eval-result-b",
        ),
        _spec(
            V2BillingEventType.SIM_RECORDING_BYTES,
            "retention_extended_gb_month",
            "observe",
            "bytes",
            1_000_000_000.0,
            "sim-rec-b",
        ),
        _spec(
            V2BillingEventType.ERROR_FEED_TRACES,
            "error_feed_traces",
            "observe",
            "trace",
            1.0,
            "err-feed",
        ),
        # ── Gateway, MCP & Triggers ──
        _spec(
            V2BillingEventType.GATEWAY_LOG_BYTES,
            "gateway_logs_gb",
            "gateway",
            "bytes",
            1_000_000_000.0,
            "gw-log-b",
        ),
        _spec(
            V2BillingEventType.GATEWAY_LOGS_GB,
            "gateway_logs_gb",
            "gateway",
            "gb",
            1.0,
            "gw-log-gb",
        ),
        _spec(
            V2BillingEventType.GATEWAY_MANAGED_SPEND,
            "managed_spend",
            "gateway",
            "usd_micros",
            1_000_000.0,
            "gw-managed",
        ),
        _spec(
            V2BillingEventType.MODEL_PASSTHROUGH_USD,
            "model_passthrough_usd",
            "gateway",
            "usd",
            1.0,
            "model-pt-usd",
        ),
        _spec(
            V2BillingEventType.MODEL_PASSTHROUGH_MICROS,
            "model_passthrough_usd",
            "gateway",
            "micros",
            1_000_000.0,
            "model-pt-micros",
        ),
        _spec(
            V2BillingEventType.MCP_BYO_CALLS,
            "mcp_byo_calls",
            "gateway_mcp",
            "call",
            1.0,
            "mcp-byo",
        ),
        _spec(
            V2BillingEventType.MCP_MANAGED_CALLS,
            "mcp_managed_calls",
            "gateway_mcp",
            "call",
            1.0,
            "mcp-managed",
        ),
        _spec(
            V2BillingEventType.PAID_TOOL_UPSTREAM_USD,
            "paid_tool_upstream_usd",
            "gateway_mcp",
            "usd",
            1.0,
            "tool-up-usd",
        ),
        _spec(
            V2BillingEventType.PAID_TOOL_UPSTREAM_MICROS,
            "paid_tool_upstream_usd",
            "gateway_mcp",
            "micros",
            1_000_000.0,
            "tool-up-micros",
        ),
        _spec(
            V2BillingEventType.TRIGGER_EVENTS,
            "trigger_events",
            "gateway_mcp",
            "event",
            1.0,
            "trigger-ev",
        ),
        # ── Memory ──
        _spec(
            V2BillingEventType.MEMORY_STORAGE_GB_MONTH,
            "memory_storage_gb_month",
            "memory",
            "gb_month",
            1.0,
            "mem-storage",
        ),
        _spec(
            V2BillingEventType.MEMORY_EXTRACTION_TOKENS,
            "memory_extraction_tokens",
            "memory",
            "token",
            1.0,
            "mem-extract",
        ),
        _spec(
            V2BillingEventType.MEMORY_VAULT_TOKENS,
            "memory_vault_tokens",
            "memory",
            "token",
            1.0,
            "mem-vault",
        ),
        _spec(
            V2BillingEventType.MEMORY_DREAMING_TOKENS,
            "memory_dreaming_tokens",
            "memory",
            "token",
            1.0,
            "mem-dream",
        ),
        # ── Evaluate & Protect ──
        _spec(
            V2BillingEventType.PROTECT_AI_CHECKS,
            "protect_ai_checks",
            "protect",
            "check",
            1.0,
            "protect-chk",
        ),
        _spec(
            V2BillingEventType.EVAL_CODE_CHECKS,
            "eval_code_checks",
            "evaluate",
            "run",
            1.0,
            "eval-code",
        ),
        _spec(
            V2BillingEventType.EVAL_JUDGE_RUNS,
            "eval_judge_runs",
            "evaluate",
            "run",
            1.0,
            "eval-judge",
        ),
        # ── Simulate ──
        _spec(
            V2BillingEventType.VOICE_SIM_MINUTES,
            "voice_sim_minutes",
            "simulate",
            "minute",
            1.0,
            "voice-sim-m",
        ),
        _spec(
            V2BillingEventType.VOICE_SIM_SECONDS,
            "voice_sim_minutes",
            "simulate",
            "second",
            60.0,
            "voice-sim-s",
        ),
        _spec(
            V2BillingEventType.REAL_CALL_SCORING_MINUTES,
            "real_call_scoring_minutes",
            "simulate",
            "minute",
            1.0,
            "real-call-score",
        ),
        _spec(
            V2BillingEventType.RL_ENVIRONMENT_MODEL_USD,
            "rl_environment_model_usd",
            "simulate",
            "usd",
            1.0,
            "rl-model-usd",
        ),
        _spec(
            V2BillingEventType.RL_ENVIRONMENT_MODEL_MICROS,
            "rl_environment_model_usd",
            "simulate",
            "micros",
            1_000_000.0,
            "rl-model-micros",
        ),
    ]
)

# Canonical GPU tier aliases -> catalog GPU seconds event type.
GPU_TIER_EVENT_TYPES: Mapping[str, V2BillingEventType] = {
    "t4": V2BillingEventType.SANDBOX_GPU_T4_SECONDS,
    "l4": V2BillingEventType.SANDBOX_GPU_L4_SECONDS,
    "a10g": V2BillingEventType.SANDBOX_GPU_A10G_SECONDS,
    "l40s": V2BillingEventType.SANDBOX_GPU_L40S_SECONDS,
    "a100_40": V2BillingEventType.SANDBOX_GPU_A100_40_SECONDS,
    "a100_40gb": V2BillingEventType.SANDBOX_GPU_A100_40_SECONDS,
    "a100-40": V2BillingEventType.SANDBOX_GPU_A100_40_SECONDS,
    "a100-40gb": V2BillingEventType.SANDBOX_GPU_A100_40_SECONDS,
    "a100_80": V2BillingEventType.SANDBOX_GPU_A100_80_SECONDS,
    "a100_80gb": V2BillingEventType.SANDBOX_GPU_A100_80_SECONDS,
    "a100-80": V2BillingEventType.SANDBOX_GPU_A100_80_SECONDS,
    "a100-80gb": V2BillingEventType.SANDBOX_GPU_A100_80_SECONDS,
    "a100": V2BillingEventType.SANDBOX_GPU_A100_80_SECONDS,
    "h100": V2BillingEventType.SANDBOX_GPU_H100_SECONDS,
    "h200": V2BillingEventType.SANDBOX_GPU_H200_SECONDS,
    "b200": V2BillingEventType.SANDBOX_GPU_B200_SECONDS,
}


def resolve_gpu_event_type(gpu_tier: str) -> V2BillingEventType | None:
    """Resolve a GPU tier label to its canonical Pricing V2 event type."""
    normalized = str(gpu_tier or "").strip().lower()
    if not normalized:
        return None
    return GPU_TIER_EVENT_TYPES.get(normalized)


def derive_v2_event_id(prefix: str, org_id: str, dedup_key: str) -> str:
    """Derive a deterministic, org-scoped RFC 4122 UUIDv5 idempotency key."""
    return derive_event_id(f"fa:usage:v2:{prefix}:{org_id}:{dedup_key}")


def _clean_positive_amount(raw: Any) -> float | None:
    """Validate and round a strictly positive finite amount to 6 decimal places."""
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0.0:
        return None
    rounded = round(value, 6)
    return rounded if rounded > 0.0 else None


def _clean_positive_int(raw: Any) -> int | None:
    """Validate a strictly positive integer count."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    try:
        fval = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval) or fval <= 0.0 or not fval.is_integer():
        return None
    return int(fval)


def _normalize_id(raw: Any) -> str:
    return str(raw or "").strip()


def _format_quantity_str(amount: float) -> str | None:
    """Format a positive float into a ``Decimal(20,6)`` string for usage-event-v1."""
    cleaned = _clean_positive_amount(amount)
    if cleaned is None:
        return None
    dec = Decimal(f"{cleaned:.6f}").normalize()
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text and text != "0" else None


def emit_v2_usage(
    *,
    event_type: V2BillingEventType,
    org_id: str,
    amount: float | int,
    dedup_key: str,
    workspace_id: str | None = None,
    properties: Mapping[str, Any] | None = None,
    integer_only: bool = False,
) -> UsageEvent | None:
    """Emit a deterministic, fail-safe Pricing V2 ``UsageEvent``.

    Returns the emitted ``UsageEvent`` on success, or ``None`` if validation
    fails (empty org/dedup key, non-positive/non-finite amount, unknown spec)
    or if emission raises unexpectedly. Never raises to callers.
    """
    spec = V2_PRODUCER_SPECS.get(event_type)
    if spec is None:
        logger.warning(
            "v2_usage_producer_unknown_event_type", event_type=str(event_type)
        )
        return None

    clean_org = _normalize_id(org_id)
    clean_dedup = _normalize_id(dedup_key)
    if not clean_org or not clean_dedup:
        return None

    clean_amount: float | int | None = (
        _clean_positive_int(amount) if integer_only else _clean_positive_amount(amount)
    )
    if clean_amount is None:
        return None

    clean_ws = _normalize_id(workspace_id) or None
    merged_props: dict[str, Any] = dict(properties or {})
    if clean_ws is not None:
        merged_props["workspace_id"] = clean_ws
    merged_props["dimension"] = spec.dimension
    merged_props["unit"] = spec.native_unit
    merged_props["product"] = spec.product

    event = UsageEvent(
        event_id=derive_v2_event_id(spec.idempotency_prefix, clean_org, clean_dedup),
        org_id=clean_org,
        event_type=spec.event_type.value,
        amount=clean_amount,
        properties=merged_props,
    )
    try:
        usage_emitter.emit(event)
    except Exception:
        logger.exception(
            "v2_usage_producer_emit_failed",
            event_type=spec.event_type.value,
            dimension=spec.dimension,
            org_id=clean_org,
        )
        return None
    return event


def build_v1_ledger_event(
    *,
    event_type: V2BillingEventType,
    org_id: str,
    amount: float | int,
    dedup_key: str,
    source_ref: str,
    occurred_at: datetime | None = None,
    workspace_id: str | None = None,
    source_system: str = "fa_platform",
    agent_id: str | None = None,
    agent_run_id: str | None = None,
    api_key_id: str | None = None,
    purpose: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build a schema-valid ``usage-event-v1`` dict for ``usage_ingest.ingest_events``.

    Converts sub-unit event types (for example ``*_seconds`` with divisor 3600)
    into the native dimension unit so ``unit`` and ``quantity`` match the
    catalog dimension contract. Returns ``None`` when any required input is
    invalid or the dimension product is outside the ``usage-event-v1`` enum.
    """
    spec = V2_PRODUCER_SPECS.get(event_type)
    if spec is None or spec.product not in _LEDGER_V1_PRODUCTS:
        return None

    clean_org = _normalize_id(org_id).lower()
    clean_dedup = _normalize_id(dedup_key)
    clean_ref = _normalize_id(source_ref)[:_MAX_SOURCE_REF_LEN]
    if (
        not clean_org
        or not _UUID_RE.match(clean_org)
        or not clean_dedup
        or not clean_ref
    ):
        return None

    clean_ws = _normalize_id(workspace_id).lower() or None
    if clean_ws is not None and not _UUID_RE.match(clean_ws):
        return None

    cleaned_amount = _clean_positive_amount(amount)
    if cleaned_amount is None:
        return None

    # usage-event-v1 carries quantity in the native dimension unit.
    dim_amount = cleaned_amount / spec.divisor if spec.divisor > 1.0 else cleaned_amount
    quantity_str = _format_quantity_str(dim_amount)
    if quantity_str is None:
        return None

    ts = (occurred_at or datetime.now(tz=UTC)).astimezone(UTC)
    occurred_str = ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ").replace(".000000Z", "Z")

    dim_unit = spec.native_unit
    if spec.divisor == 3600.0 and dim_unit.endswith("_second"):
        dim_unit = f"{dim_unit[:-7]}_hour"
    elif spec.divisor == 1_000_000_000.0 and dim_unit == "bytes":
        dim_unit = "gb"
    elif spec.divisor == 1_000_000.0 and dim_unit == "micros":
        dim_unit = "usd"

    clean_attrs: dict[str, str] = {}
    for raw_k, raw_v in (attributes or {}).items():
        if len(clean_attrs) >= _MAX_LEDGER_ATTRIBUTES:
            break
        if raw_v is None:
            continue
        key = re.sub(r"[^a-z0-9_]", "_", str(raw_k).lower())[:32]
        if not _ATTR_KEY_RE.match(key):
            continue
        clean_attrs[key] = str(raw_v)[:_MAX_LEDGER_ATTR_LEN]

    return {
        "v": "1",
        "event_id": derive_v2_event_id(spec.idempotency_prefix, clean_org, clean_dedup),
        "org_id": clean_org,
        "workspace_id": clean_ws,
        "product": spec.product,
        "dimension": spec.dimension,
        "event_type": spec.event_type.value,
        "quantity": quantity_str,
        "unit": dim_unit,
        "occurred_at": occurred_str,
        "source": {"system": source_system, "ref": clean_ref},
        "attribution": {
            "agent_id": _normalize_id(agent_id) or None,
            "agent_run_id": _normalize_id(agent_run_id) or None,
            "api_key_id": _normalize_id(api_key_id) or None,
            "purpose": purpose if purpose == "learning" else None,
        },
        "attributes": clean_attrs,
    }


# ── Memory Producers ──────────────────────────────────────────────────────────


def emit_memory_storage_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    namespace: str = "default",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent memory-storage GB-month usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_ns = _normalize_id(namespace) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.MEMORY_STORAGE_GB_MONTH,
        org_id=org_id,
        amount=gb_months,
        dedup_key=f"{clean_ns}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "namespace": clean_ns,
            "window_id": clean_window,
        },
    )


def emit_memory_extraction_tokens(
    *,
    org_id: str,
    tokens: int,
    request_id: str,
    namespace: str = "default",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent memory extraction token usage event."""
    clean_req = _normalize_id(request_id)
    if not clean_req:
        return None
    clean_ns = _normalize_id(namespace) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.MEMORY_EXTRACTION_TOKENS,
        org_id=org_id,
        amount=tokens,
        dedup_key=f"{clean_ns}:{clean_req}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "namespace": clean_ns,
            "request_id": clean_req,
        },
        integer_only=True,
    )


def emit_memory_vault_tokens(
    *,
    org_id: str,
    tokens: int,
    request_id: str,
    namespace: str = "default",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent multimodal memory vault token usage event."""
    clean_req = _normalize_id(request_id)
    if not clean_req:
        return None
    clean_ns = _normalize_id(namespace) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.MEMORY_VAULT_TOKENS,
        org_id=org_id,
        amount=tokens,
        dedup_key=f"{clean_ns}:{clean_req}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "namespace": clean_ns,
            "request_id": clean_req,
        },
        integer_only=True,
    )


def emit_memory_dreaming_tokens(
    *,
    org_id: str,
    tokens: int,
    run_id: str,
    namespace: str = "default",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent memory dreaming token usage event."""
    clean_run = _normalize_id(run_id)
    if not clean_run:
        return None
    clean_ns = _normalize_id(namespace) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.MEMORY_DREAMING_TOKENS,
        org_id=org_id,
        amount=tokens,
        dedup_key=f"{clean_ns}:{clean_run}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "namespace": clean_ns,
            "run_id": clean_run,
        },
        integer_only=True,
    )


# ── Platform & Storage Producers ──────────────────────────────────────────────


def emit_kept_files_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent kept-files GB-month storage usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    scope = _normalize_id(workspace_id) or "org"
    return emit_v2_usage(
        event_type=V2BillingEventType.KEPT_FILES_GB_MONTH,
        org_id=org_id,
        amount=gb_months,
        dedup_key=f"{scope}:{clean_window}",
        workspace_id=workspace_id,
        properties={**(extra_properties or {}), "window_id": clean_window},
    )


def emit_object_storage_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    scope: str = "default",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent platform object-storage GB-month usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_scope = _normalize_id(scope) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.OBJECT_STORAGE_GB_MONTH,
        org_id=org_id,
        amount=gb_months,
        dedup_key=f"{clean_scope}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "scope": clean_scope,
            "window_id": clean_window,
        },
    )


def emit_setup_helper_run(
    *,
    org_id: str,
    run_id: str,
    count: int = 1,
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent setup-helper run usage event."""
    clean_run = _normalize_id(run_id)
    if not clean_run:
        return None
    return emit_v2_usage(
        event_type=V2BillingEventType.SETUP_HELPER_RUNS,
        org_id=org_id,
        amount=count,
        dedup_key=clean_run,
        workspace_id=workspace_id,
        properties={**(extra_properties or {}), "run_id": clean_run},
        integer_only=True,
    )


# ── Deployment & Managed State Producers ──────────────────────────────────────


def emit_deployment_edge_requests(
    *,
    org_id: str,
    requests: int,
    window_id: str,
    deployment_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent deployment edge-request count usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_dep = _normalize_id(deployment_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.DEPLOYMENT_EDGE_REQUESTS,
        org_id=org_id,
        amount=requests,
        dedup_key=f"{clean_dep}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "deployment_id": clean_dep,
            "window_id": clean_window,
        },
        integer_only=True,
    )


def emit_deployment_vcpu_hours(
    *,
    org_id: str,
    vcpu_hours: float,
    window_id: str,
    deployment_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent deployment active vCPU-hour usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_dep = _normalize_id(deployment_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.DEPLOYMENT_VCPU_HOURS,
        org_id=org_id,
        amount=vcpu_hours,
        dedup_key=f"{clean_dep}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "deployment_id": clean_dep,
            "window_id": clean_window,
        },
    )


def emit_deployment_ram_gib_hours(
    *,
    org_id: str,
    ram_gib_hours: float,
    window_id: str,
    deployment_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent deployment active RAM GiB-hour usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_dep = _normalize_id(deployment_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.DEPLOYMENT_RAM_GIB_HOURS,
        org_id=org_id,
        amount=ram_gib_hours,
        dedup_key=f"{clean_dep}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "deployment_id": clean_dep,
            "window_id": clean_window,
        },
    )


def emit_postgres_cu_hours(
    *,
    org_id: str,
    cu_hours: float,
    window_id: str,
    database_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent managed Postgres CU-hour usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_db = _normalize_id(database_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.POSTGRES_CU_HOURS,
        org_id=org_id,
        amount=cu_hours,
        dedup_key=f"{clean_db}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "database_id": clean_db,
            "window_id": clean_window,
        },
    )


def emit_postgres_storage_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    database_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent managed Postgres storage GB-month usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_db = _normalize_id(database_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.POSTGRES_STORAGE_GB_MONTH,
        org_id=org_id,
        amount=gb_months,
        dedup_key=f"{clean_db}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "database_id": clean_db,
            "window_id": clean_window,
        },
    )


def emit_kv_commands(
    *,
    org_id: str,
    commands: int,
    window_id: str,
    store_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent managed KV command count usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_store = _normalize_id(store_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.KV_COMMANDS,
        org_id=org_id,
        amount=commands,
        dedup_key=f"{clean_store}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "store_id": clean_store,
            "window_id": clean_window,
        },
        integer_only=True,
    )


def emit_kv_storage_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    store_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent managed KV storage GB-month usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_store = _normalize_id(store_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.KV_STORAGE_GB_MONTH,
        org_id=org_id,
        amount=gb_months,
        dedup_key=f"{clean_store}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "store_id": clean_store,
            "window_id": clean_window,
        },
    )


# ── Sandbox GPU & Storage Producers ───────────────────────────────────────────


def emit_sandbox_gpu_seconds(
    *,
    org_id: str,
    gpu_tier: str,
    gpu_seconds: float,
    window_id: str,
    sandbox_id: str = "",
    status: str = "active",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent active-only GPU-seconds usage event for a catalog GPU tier."""
    if _normalize_id(status).lower() in NON_BILLABLE_SANDBOX_STATES:
        return None
    ev_type = resolve_gpu_event_type(gpu_tier)
    clean_window = _normalize_id(window_id)
    if ev_type is None or not clean_window:
        return None
    clean_sbx = _normalize_id(sandbox_id) or "default"
    return emit_v2_usage(
        event_type=ev_type,
        org_id=org_id,
        amount=gpu_seconds,
        dedup_key=f"{clean_sbx}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "gpu_tier": _normalize_id(gpu_tier).lower(),
            "sandbox_id": clean_sbx,
            "window_id": clean_window,
        },
    )


def emit_sandbox_volume_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    volume_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent sandbox persistent-volume GB-month usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_vol = _normalize_id(volume_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.SANDBOX_VOLUME_GB_MONTH,
        org_id=org_id,
        amount=gb_months,
        dedup_key=f"{clean_vol}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "volume_id": clean_vol,
            "window_id": clean_window,
        },
    )


def emit_sandbox_snapshot_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    snapshot_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent sandbox snapshot GB-month usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_snap = _normalize_id(snapshot_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.SANDBOX_SNAPSHOT_GB_MONTH,
        org_id=org_id,
        amount=gb_months,
        dedup_key=f"{clean_snap}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "snapshot_id": clean_snap,
            "window_id": clean_window,
        },
    )


def emit_sandbox_egress_gb(
    *,
    org_id: str,
    egress_gb: float,
    window_id: str,
    sandbox_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent sandbox network egress GB usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_sbx = _normalize_id(sandbox_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.SANDBOX_EGRESS_GB,
        org_id=org_id,
        amount=egress_gb,
        dedup_key=f"{clean_sbx}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "sandbox_id": clean_sbx,
            "window_id": clean_window,
        },
    )


def emit_sandbox_egress_bytes(
    *,
    org_id: str,
    egress_bytes: int,
    window_id: str,
    sandbox_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent sandbox network egress bytes usage event."""
    clean_window = _normalize_id(window_id)
    if not clean_window:
        return None
    clean_sbx = _normalize_id(sandbox_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.SANDBOX_EGRESS_BYTES,
        org_id=org_id,
        amount=egress_bytes,
        dedup_key=f"{clean_sbx}:{clean_window}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "sandbox_id": clean_sbx,
            "window_id": clean_window,
        },
        integer_only=True,
    )


# ── Gateway / MCP / Triggers / Passthrough Producers ──────────────────────────


def emit_trigger_events(
    *,
    org_id: str,
    events: int,
    event_key: str,
    trigger_id: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent connector/MCP trigger-event count usage event."""
    clean_key = _normalize_id(event_key)
    if not clean_key:
        return None
    clean_trigger = _normalize_id(trigger_id) or "default"
    return emit_v2_usage(
        event_type=V2BillingEventType.TRIGGER_EVENTS,
        org_id=org_id,
        amount=events,
        dedup_key=f"{clean_trigger}:{clean_key}",
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "trigger_id": clean_trigger,
            "event_key": clean_key,
        },
        integer_only=True,
    )


def emit_model_passthrough_usd(
    *,
    org_id: str,
    usd: float,
    request_id: str,
    provider: str = "",
    model: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent 0%-markup model passthrough USD usage event."""
    clean_req = _normalize_id(request_id)
    if not clean_req:
        return None
    return emit_v2_usage(
        event_type=V2BillingEventType.MODEL_PASSTHROUGH_USD,
        org_id=org_id,
        amount=usd,
        dedup_key=clean_req,
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "request_id": clean_req,
            "provider": _normalize_id(provider),
            "model": _normalize_id(model),
        },
    )


def emit_paid_tool_upstream_usd(
    *,
    org_id: str,
    usd: float,
    tool_call_id: str,
    server_id: str = "",
    tool: str = "",
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent 0%-markup paid-tool upstream passthrough USD event."""
    clean_call = _normalize_id(tool_call_id)
    if not clean_call:
        return None
    return emit_v2_usage(
        event_type=V2BillingEventType.PAID_TOOL_UPSTREAM_USD,
        org_id=org_id,
        amount=usd,
        dedup_key=clean_call,
        workspace_id=workspace_id,
        properties={
            **(extra_properties or {}),
            "tool_call_id": clean_call,
            "server_id": _normalize_id(server_id),
            "tool": _normalize_id(tool),
        },
    )


# ── Simulate Producers ────────────────────────────────────────────────────────


def emit_real_call_scoring_minutes(
    *,
    org_id: str,
    minutes: float,
    call_id: str,
    workspace_id: str | None = None,
    extra_properties: Mapping[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent real-call scoring minutes usage event."""
    clean_call = _normalize_id(call_id)
    if not clean_call:
        return None
    return emit_v2_usage(
        event_type=V2BillingEventType.REAL_CALL_SCORING_MINUTES,
        org_id=org_id,
        amount=minutes,
        dedup_key=clean_call,
        workspace_id=workspace_id,
        properties={**(extra_properties or {}), "call_id": clean_call},
    )
