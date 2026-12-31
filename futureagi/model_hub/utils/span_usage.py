"""Usage of the spans of one trace that a caller has already read."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


def _attributes(span: Mapping[str, Any]) -> dict[str, Any]:
    """The span's attributes in every shape a caller holds: by type in
    ``attrs_string``, all together in ``span_attributes``, or there only the
    rest of them, as JSON text."""
    named = span.get("span_attributes")
    if isinstance(named, str):
        try:
            named = json.loads(named)
        except ValueError:
            named = None
    return {
        **(named if isinstance(named, Mapping) else {}),
        **(span.get("attrs_string") or {}),
    }


def usage_row(span: Mapping[str, Any]) -> dict[str, Any]:
    """A span of a trace detail, or ``vars`` of a ``TrajectDbSpan``, under the names
    ``span_reader.billable_spans`` and ``span_reader.trace_usage`` read."""
    attributes = _attributes(span)
    return {
        "id": span["id"],
        "parent_span_id": span.get("parent_span_id") or "",
        "name": span.get("name") or "",
        "kind": str(span.get("observation_type") or "").upper(),
        "status": span.get("status") or "",
        "cost": span.get("cost"),
        "total_tokens": span.get("total_tokens") or 0,
        "prompt_tokens": span.get("prompt_tokens") or 0,
        "completion_tokens": span.get("completion_tokens") or 0,
        "operation": attributes.get("gen_ai.operation.name") or "",
        "contribution": attributes.get("fi.usage.contribution") or "",
        "usage_scope": attributes.get("fi.usage.scope") or "",
    }


__all__ = ["usage_row"]
