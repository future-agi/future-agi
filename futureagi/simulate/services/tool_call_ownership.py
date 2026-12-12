"""Identifier-based ownership matching for hosted harness tool-call rows."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

HARNESS_BINDING_TOKEN_KEY = "harness_binding_token"
HARNESS_TRACE_IDS_KEY = "harness_trace_ids"
HARNESS_PROVIDER_CALL_IDS_KEY = "harness_provider_call_ids"
HARNESS_TOOL_TRACE_EXECUTION_KEY = "harness_tool_trace_execution_key"


class ToolCallIdentifierKind(StrEnum):
    CALL_EXECUTION_ID = "call_execution_id"
    BINDING_TOKEN = "binding_token"
    TRACE_ID = "trace_id"
    PROVIDER_CALL_ID = "provider_call_id"
    EXECUTION_KEY = "execution_key"


class ToolCallOwnership(StrEnum):
    MATCHED = "matched"
    OTHER_CALL = "other_call"
    UNVERIFIABLE = "unverifiable"
    UNIDENTIFIED = "unidentified"


ROW_IDENTIFIER_KEYS: dict[ToolCallIdentifierKind, tuple[str, ...]] = {
    ToolCallIdentifierKind.CALL_EXECUTION_ID: (
        "call_execution_id",
        "fi.simulator.call_execution_id",
    ),
    ToolCallIdentifierKind.BINDING_TOKEN: ("binding_token", "alk_binding"),
    ToolCallIdentifierKind.TRACE_ID: ("trace_id",),
    ToolCallIdentifierKind.PROVIDER_CALL_ID: ("provider_call_id", "chat_id"),
    ToolCallIdentifierKind.EXECUTION_KEY: ("execution_key",),
}


@dataclass(frozen=True)
class CallToolTraceIdentity:
    """Identifiers known to belong to one CallExecution."""

    call_execution_id: str | None = None
    binding_tokens: frozenset[str] = field(default_factory=frozenset)
    trace_ids: frozenset[str] = field(default_factory=frozenset)
    provider_call_ids: frozenset[str] = field(default_factory=frozenset)
    execution_keys: frozenset[str] = field(default_factory=frozenset)

    def expected_for(self, kind: ToolCallIdentifierKind) -> frozenset[str]:
        if kind is ToolCallIdentifierKind.CALL_EXECUTION_ID:
            return (
                frozenset({self.call_execution_id})
                if self.call_execution_id
                else frozenset()
            )
        if kind is ToolCallIdentifierKind.BINDING_TOKEN:
            return self.binding_tokens
        if kind is ToolCallIdentifierKind.TRACE_ID:
            return self.trace_ids
        if kind is ToolCallIdentifierKind.PROVIDER_CALL_ID:
            return self.provider_call_ids
        if kind is ToolCallIdentifierKind.EXECUTION_KEY:
            return self.execution_keys
        return frozenset()


@dataclass(frozen=True)
class ToolTraceFilterResult:
    """Outcome of classifying and filtering a sequence of tool-call rows."""

    kept: list[dict[str, Any]]
    matched: int = 0
    other_call: int = 0
    unverifiable: int = 0
    unidentified: int = 0

    @property
    def has_identified_rows(self) -> bool:
        return (self.matched + self.other_call + self.unverifiable) > 0

    @property
    def is_exact(self) -> bool:
        return self.unidentified == 0 and self.unverifiable == 0


def clean_identifier(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _collect_strings(values: Iterable[object]) -> set[str]:
    collected: set[str] = set()
    for item in values:
        if isinstance(item, str):
            cleaned = clean_identifier(item)
            if cleaned is not None:
                collected.add(cleaned)
        elif isinstance(item, (list, tuple, set, frozenset)):
            for element in item:
                cleaned = clean_identifier(element)
                if cleaned is not None:
                    collected.add(cleaned)
    return collected


def extract_transcript_identifiers(
    payload: object,
) -> tuple[str | None, list[str]]:
    """Extract optional binding token and trace IDs from a sealed transcript payload."""
    if not isinstance(payload, Mapping):
        return None, []
    binding_token = clean_identifier(payload.get("binding_token")) or clean_identifier(
        payload.get("alk_binding")
    )
    trace_ids = sorted(
        _collect_strings((payload.get("trace_id"), payload.get("trace_ids")))
    )
    return binding_token, trace_ids


def build_call_tool_trace_identity(
    call: object | None = None,
    *,
    metadata: Mapping[str, Any] | None = None,
    receipt_body: Mapping[str, Any] | None = None,
    execution_key: str | None = None,
    binding_tokens: Iterable[object] = (),
    trace_ids: Iterable[object] = (),
    provider_call_ids: Iterable[object] = (),
) -> CallToolTraceIdentity:
    """Build the set of identifiers owned by a single call execution."""
    raw_metadata = (
        metadata
        if isinstance(metadata, Mapping)
        else getattr(call, "call_metadata", None)
    )
    call_metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    stored_receipt = call_metadata.get("hosted_harness_receipt")
    receipt = (
        receipt_body
        if isinstance(receipt_body, Mapping)
        else (stored_receipt if isinstance(stored_receipt, Mapping) else {})
    )
    raw_receipt_call = receipt.get("call")
    receipt_call = raw_receipt_call if isinstance(raw_receipt_call, Mapping) else {}
    raw_target_metrics = receipt_call.get("target_metrics")
    target_metrics = (
        raw_target_metrics if isinstance(raw_target_metrics, Mapping) else {}
    )

    raw_call_id = getattr(call, "id", None) if call is not None else None
    call_execution_id = (
        clean_identifier(str(raw_call_id)) if raw_call_id is not None else None
    )

    resolved_binding_tokens = _collect_strings(
        (
            call_metadata.get(HARNESS_BINDING_TOKEN_KEY),
            call_metadata.get("binding_token"),
            call_metadata.get("alk_binding"),
            receipt_call.get("binding_token"),
            receipt_call.get("alk_binding"),
            receipt.get("binding_token"),
            receipt.get("alk_binding"),
            *binding_tokens,
        )
    )
    resolved_trace_ids = _collect_strings(
        (
            call_metadata.get(HARNESS_TRACE_IDS_KEY),
            call_metadata.get("harness_trace_id"),
            call_metadata.get("trace_id"),
            call_metadata.get("trace_ids"),
            receipt_call.get("trace_id"),
            receipt_call.get("trace_ids"),
            receipt.get("trace_id"),
            receipt.get("trace_ids"),
            *trace_ids,
        )
    )
    resolved_provider_call_ids = _collect_strings(
        (
            getattr(call, "customer_call_id", None) if call is not None else None,
            (
                getattr(call, "service_provider_call_id", None)
                if call is not None
                else None
            ),
            call_metadata.get(HARNESS_PROVIDER_CALL_IDS_KEY),
            call_metadata.get("service_provider_call_id"),
            call_metadata.get("provider_call_id"),
            call_metadata.get("customer_call_id"),
            target_metrics.get("provider_call_id"),
            receipt_call.get("provider_call_id"),
            *provider_call_ids,
        )
    )
    resolved_execution_keys = _collect_strings(
        (
            execution_key,
            call_metadata.get(HARNESS_TOOL_TRACE_EXECUTION_KEY),
            call_metadata.get("harness_execution_key"),
        )
    )

    return CallToolTraceIdentity(
        call_execution_id=call_execution_id,
        binding_tokens=frozenset(resolved_binding_tokens),
        trace_ids=frozenset(resolved_trace_ids),
        provider_call_ids=frozenset(resolved_provider_call_ids),
        execution_keys=frozenset(resolved_execution_keys),
    )


def classify_tool_call_ownership(
    row: Mapping[str, Any], identity: CallToolTraceIdentity
) -> ToolCallOwnership:
    """Classify whether a tool-call row belongs to ``identity`` by its row identifiers."""
    extracted: dict[ToolCallIdentifierKind, frozenset[str]] = {}
    for kind, keys in ROW_IDENTIFIER_KEYS.items():
        values = frozenset(
            cleaned
            for key in keys
            if (cleaned := clean_identifier(row.get(key))) is not None
        )
        if values:
            extracted[kind] = values

    if not extracted:
        return ToolCallOwnership.UNIDENTIFIED

    matched_any = False
    for kind, row_values in extracted.items():
        expected = identity.expected_for(kind)
        if not expected:
            continue
        if not row_values.issubset(expected):
            return ToolCallOwnership.OTHER_CALL
        matched_any = True

    if matched_any:
        return ToolCallOwnership.MATCHED
    return ToolCallOwnership.UNVERIFIABLE


def filter_tool_calls_for_call(
    rows: Sequence[Mapping[str, Any]],
    identity: CallToolTraceIdentity,
    *,
    require_identified: bool = False,
) -> ToolTraceFilterResult:
    """Filter tool-call rows for one call using row identifiers only.

    When any row carries an identifier (or ``require_identified`` is True), only
    rows matched to ``identity`` are kept. Legacy untagged traces keep their rows
    when ``require_identified`` is False.
    """
    matched_rows: list[dict[str, Any]] = []
    unidentified_rows: list[dict[str, Any]] = []
    other_call_count = 0
    unverifiable_count = 0

    for raw_row in rows:
        if not isinstance(raw_row, Mapping):
            continue
        row = dict(raw_row)
        ownership = classify_tool_call_ownership(row, identity)
        if ownership is ToolCallOwnership.MATCHED:
            matched_rows.append(row)
        elif ownership is ToolCallOwnership.OTHER_CALL:
            other_call_count += 1
        elif ownership is ToolCallOwnership.UNVERIFIABLE:
            unverifiable_count += 1
        else:
            unidentified_rows.append(row)

    has_identified = bool(matched_rows or other_call_count or unverifiable_count)
    kept = matched_rows if (require_identified or has_identified) else unidentified_rows
    return ToolTraceFilterResult(
        kept=kept,
        matched=len(matched_rows),
        other_call=other_call_count,
        unverifiable=unverifiable_count,
        unidentified=len(unidentified_rows),
    )
