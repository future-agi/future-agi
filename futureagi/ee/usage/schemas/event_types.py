"""Billing event type enum — the canonical set of event types for usage metering.

Derived from billing.yaml `api_call_types` keys. Every emit() call site
should use a member of this enum instead of raw strings.

The old APICallTypeChoices (usage.models.usage) is preserved for the legacy
APICallType / Pricing models. New metering code uses BillingEventType exclusively.
"""

from __future__ import annotations

from enum import Enum


class BillingEventType(str, Enum):  # noqa: UP042 - StrEnum changes str() of every member
    """Event types for the usage metering pipeline.

    Each member maps to an `api_call_types` key in billing.yaml,
    which in turn maps to a billing dimension.
    """

    # ── AI Credits ──
    TURING_LARGE_EVALUATOR = "turing_large_evaluator"
    TURING_SMALL_EVALUATOR = "turing_small_evaluator"
    TURING_FLASH_EVALUATOR = "turing_flash_evaluator"
    PROTECT_EVALUATOR = "protect_evaluator"
    PROTECT_FLASH_EVALUATOR = "protect_flash_evaluator"
    CODE_EVALUATOR = "code_evaluator"
    SYNTHETIC_DATA_GENERATION = "synthetic_data_generation"
    ERROR_LOCALIZER = "error_localizer"
    TRACE_ERROR_ANALYSIS = "trace_error_analysis"
    AUTO_ANNOTATION = "auto_annotation"
    AI_PROMPT_CREATION = "ai_prompt_creation"
    AI_PROMPT_IMPROVEMENT = "ai_prompt_improvement"
    EVAL_EXPLANATION = "eval_explanation"
    FALCON_AI_CHAT = "falcon_ai_chat"
    HARNESS_AUTHORING = "harness_authoring"
    JEV_EVALUATOR = "jev_evaluator"
    INSIGHTS_REPORT = "insights_report"
    AGENT_FIX = "agent_fix"

    # ── Storage ──
    OBSERVE_ADD = "observe_add"
    VOICE_RECORDING_STORAGE = "voice_recording_storage"
    KB_STORAGE = "kb_storage"

    # ── Gateway ──
    GATEWAY_REQUEST = "gateway_request"
    GATEWAY_CACHE_HIT = "gateway_cache_hit"
    # Stored gateway log bytes metered when Gateway Log Storage is ON
    # (raw_050 @ $0.50/GB or observe_100 @ $1.00/GB). Never emitted when OFF.
    # Matches billing.yaml `api_call_types.gateway_log_bytes` (divisor 1e9 -> dimension `gateway_logs_gb`).
    GATEWAY_LOG_BYTES = "gateway_log_bytes"
    # USD micros billed for managed-model calls, already paid from prepaid
    # managed credits. Its own dimension: never ai_credits, which would mark
    # the spend up a second time.
    GATEWAY_MANAGED_SPEND = "gateway_managed_spend"

    # ── Simulation ──
    VOICE_CALL = "voice_call"
    TEXT_CALL = "text_call"

    # ── Tracing ──
    TRACING_EVENT = "tracing_event"


class V2BillingEventType(str, Enum):  # noqa: UP042
    """Native Pricing V2 metering event types consumed by the V2 usage pipeline."""

    SANDBOX_VCPU_SECONDS = "sandbox_vcpu_seconds"
    SANDBOX_RAM_GIB_SECONDS = "sandbox_ram_gib_seconds"
    SANDBOX_VCPU_HOURS = "sandbox_vcpu_hours"
    SANDBOX_RAM_GIB_HOURS = "sandbox_ram_gib_hours"
    SANDBOX_EGRESS_GB = "sandbox_egress_gb"
    DEPLOYMENT_VCPU_HOURS = "deployment_vcpu_hours"
    DEPLOYMENT_RAM_GIB_HOURS = "deployment_ram_gib_hours"
    DEPLOYMENT_EDGE_REQUESTS = "deployment_edge_requests"
    OBSERVE_INGEST_BYTES = "observe_ingest_bytes"
    GATEWAY_LOG_BYTES = "gateway_log_bytes"
    GATEWAY_MANAGED_SPEND = "gateway_managed_spend"
    EVAL_RESULT_BYTES = "eval_result_bytes"
    SIM_RECORDING_BYTES = "sim_recording_bytes"
    MCP_BYO_CALLS = "mcp_byo_calls"
    MCP_MANAGED_CALLS = "mcp_managed_calls"
    SETUP_HELPER_RUNS = "setup_helper_runs"
    MEMORY_STORAGE_GB_MONTH = "memory_storage_gb_month"
    MEMORY_EXTRACTION_TOKENS = "memory_extraction_tokens"
    MEMORY_DREAMING_TOKENS = "memory_dreaming_tokens"
    MEMORY_VAULT_TOKENS = "memory_vault_tokens"
    REAL_CALL_SCORING_MINUTES = "real_call_scoring_minutes"
