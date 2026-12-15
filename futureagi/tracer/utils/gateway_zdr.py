"""Enforce Gateway Log Storage OFF (ZDR) on Django OTel ingestion boundaries."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

import structlog

logger = structlog.get_logger(__name__)

_GATEWAY_SERVICE_NAME = "agentcc-gateway"
_GATEWAY_ATTR_PREFIX = "agentcc."


def _unwrap_otlp_value(raw: Any) -> Any:
    if not isinstance(raw, Mapping):
        return raw
    for key in (
        "string_value",
        "stringValue",
        "bool_value",
        "boolValue",
        "int_value",
        "intValue",
        "double_value",
        "doubleValue",
    ):
        if key in raw:
            return raw[key]
    return raw


def _attr_map(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, list):
        out: dict[str, Any] = {}
        for item in raw:
            if isinstance(item, Mapping) and "key" in item:
                out[str(item["key"])] = _unwrap_otlp_value(item.get("value"))
        return out
    return {}


def is_gateway_otel_span(
    span: Any,
    resource_attributes: Any = None,
) -> bool:
    """Return True when an OTel span originated from agentcc-gateway."""
    if not isinstance(span, Mapping):
        return False

    res_attrs = _attr_map(resource_attributes)
    if not res_attrs:
        res_attrs = _attr_map(span.get("resource_attributes"))
    if not res_attrs and isinstance(span.get("resource"), Mapping):
        res_attrs = _attr_map(span["resource"].get("attributes"))

    service_name = str(res_attrs.get("service.name") or "").strip().lower()
    if service_name == _GATEWAY_SERVICE_NAME:
        return True

    scope = span.get("scope")
    if isinstance(scope, Mapping):
        scope_name = str(scope.get("name") or "").strip().lower()
        if scope_name == _GATEWAY_SERVICE_NAME:
            return True

    span_attrs = _attr_map(span.get("attributes"))
    if not span_attrs and isinstance(span.get("span_data"), Mapping):
        span_attrs = _attr_map(span["span_data"].get("attributes"))
    return any(
        isinstance(key, str) and key.startswith(_GATEWAY_ATTR_PREFIX)
        for key in span_attrs
    )


def is_gateway_log_storage_off(organization_id: UUID | str | None) -> bool:
    """Return True when the org enforces Gateway Log Storage OFF (ZDR passthrough).

    Fails closed to True on missing organization_id or lookup errors so a DB
    fault never persists gateway spans for a ZDR organization.
    """
    if organization_id is None or str(organization_id).strip() == "":
        return True
    try:
        from agentcc.services.config_push import resolve_org_log_storage_mode

        return resolve_org_log_storage_mode(str(organization_id)) == "off"
    except Exception:  # noqa: BLE001 - fail closed to ZDR OFF on lookup failure
        logger.exception(
            "gateway_otel_zdr_mode_lookup_failed",
            org_id=str(organization_id),
        )
        return True


def filter_gateway_otel_spans(
    spans: Iterable[Any],
    organization_id: UUID | str | None,
) -> tuple[list[Any], int]:
    """Drop gateway OTel spans when the org's gateway log storage mode is OFF."""
    span_list = list(spans)
    if not span_list:
        return [], 0
    if not any(is_gateway_otel_span(s) for s in span_list):
        return span_list, 0
    if not is_gateway_log_storage_off(organization_id):
        return span_list, 0

    kept = [s for s in span_list if not is_gateway_otel_span(s)]
    dropped = len(span_list) - len(kept)
    return kept, dropped


def strip_gateway_spans_from_otlp_payload(
    payload: Any,
    organization_id: UUID | str | None,
) -> tuple[Any, int, int]:
    """Strip gateway OTel spans from an OTLP dict payload when ZDR OFF applies.

    Returns ``(cleaned_payload, remaining_span_count, dropped_span_count)``.
    """
    if not isinstance(payload, Mapping):
        return payload, 0, 0

    rs_key = "resource_spans" if "resource_spans" in payload else "resourceSpans"
    resource_spans = payload.get(rs_key)
    if not isinstance(resource_spans, list):
        return payload, 0, 0

    has_gateway = False
    total_spans = 0
    for rs in resource_spans:
        if not isinstance(rs, Mapping):
            continue
        resource = rs.get("resource")
        res_attrs = (
            resource.get("attributes") if isinstance(resource, Mapping) else None
        )
        ss_key = "scope_spans" if "scope_spans" in rs else "scopeSpans"
        for ss in rs.get(ss_key) or []:
            if not isinstance(ss, Mapping):
                continue
            for sp in ss.get("spans") or []:
                total_spans += 1
                if is_gateway_otel_span(sp, resource_attributes=res_attrs):
                    has_gateway = True

    if not has_gateway or not is_gateway_log_storage_off(organization_id):
        return payload, total_spans, 0

    cleaned_rs = []
    remaining = 0
    dropped = 0
    for rs in resource_spans:
        if not isinstance(rs, Mapping):
            cleaned_rs.append(rs)
            continue
        resource = rs.get("resource")
        res_attrs = (
            resource.get("attributes") if isinstance(resource, Mapping) else None
        )
        ss_key = "scope_spans" if "scope_spans" in rs else "scopeSpans"
        scope_spans = rs.get(ss_key)
        if not isinstance(scope_spans, list):
            cleaned_rs.append(rs)
            continue
        cleaned_ss = []
        for ss in scope_spans:
            if not isinstance(ss, Mapping):
                cleaned_ss.append(ss)
                continue
            spans = ss.get("spans")
            if not isinstance(spans, list):
                cleaned_ss.append(ss)
                continue
            kept_spans = []
            for sp in spans:
                if is_gateway_otel_span(sp, resource_attributes=res_attrs):
                    dropped += 1
                else:
                    kept_spans.append(sp)
                    remaining += 1
            if kept_spans:
                cleaned_ss.append({**ss, "spans": kept_spans})
        if cleaned_ss:
            cleaned_rs.append({**rs, ss_key: cleaned_ss})

    return {**payload, rs_key: cleaned_rs}, remaining, dropped
