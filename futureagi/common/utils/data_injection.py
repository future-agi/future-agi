"""Helpers for normalizing eval `data_injection` config across surfaces.

The frontend has settled on snake_case keys (full_row, span_context,
trace_context, session_context, call_context, variables_only) but older
saved configs and a few code paths used camelCase (fullRow, spanContext,
...) or the alias `dataset_row` for full_row. This module is the single
place that bridges those.
"""

from collections.abc import Mapping
from typing import Any

CANONICAL_FLAGS = (
    "full_row",
    "span_context",
    "trace_context",
    "session_context",
    "call_context",
    "variables_only",
)

# snake_case canonical name → set of legacy aliases.
_ALIASES: dict[str, tuple] = {
    "full_row": ("fullRow", "dataset_row", "datasetRow"),
    "span_context": ("spanContext",),
    "trace_context": ("traceContext",),
    "session_context": ("sessionContext",),
    "call_context": ("callContext",),
    "variables_only": ("variablesOnly",),
}


def normalize(data_injection: Mapping[str, Any] | None) -> dict[str, bool]:
    """Return a dict keyed by canonical snake_case flag names with bool values.

    Unknown keys are dropped. Missing flags default to False.
    """
    if not isinstance(data_injection, Mapping):
        return dict.fromkeys(CANONICAL_FLAGS, False)
    out = {}
    for flag in CANONICAL_FLAGS:
        value = data_injection.get(flag)
        if not value:
            for alias in _ALIASES.get(flag, ()):
                if data_injection.get(alias):
                    value = data_injection[alias]
                    break
        out[flag] = bool(value)
    return out


def is_enabled(data_injection: Mapping[str, Any] | None, flag: str) -> bool:
    """Return True if the given canonical flag is enabled in data_injection."""
    if flag not in CANONICAL_FLAGS:
        raise ValueError(f"Unknown data_injection flag: {flag!r}")
    return normalize(data_injection).get(flag, False)


def effective_data_injection(
    template_config: Mapping[str, Any] | None, binding_config: Mapping[str, Any] | None
) -> Mapping[str, Any]:
    """The `data_injection` an eval runs with, resolved as `create_eval_instance` does: the binding's
    `run_config.data_injection` when it sets one, else the template's own."""
    run_config = (binding_config or {}).get("run_config")
    chosen = (
        run_config.get("data_injection") if isinstance(run_config, Mapping) else None
    )
    if chosen is not None:
        # A value that is not a mapping sets no flag, as `normalize` reads it.
        return chosen if isinstance(chosen, Mapping) else {}
    return (template_config or {}).get("data_injection") or {}


def reads_full_row(
    template_config: Mapping[str, Any] | None, binding_config: Mapping[str, Any] | None
) -> bool:
    """Whether an evaluation on a dataset row also gets the whole row: switched on where
    it is used, or else in the evaluator itself."""
    binding = binding_config if isinstance(binding_config, Mapping) else {}
    config = template_config if isinstance(template_config, Mapping) else {}
    chosen = (
        (binding.get("run_config") or {}).get("data_injection")
        or binding.get("data_injection")
        or config.get("data_injection")
    )
    return normalize(chosen)["full_row"]


class HostedCallContext(dict):
    """The `call_context` the server builds for a hosted harness call. JSON from a request, a dataset row, a span
    or the SDK is a plain dict and never one of these, whatever keys it carries."""


def is_hosted_call_context(data: object) -> bool:
    """Whether ``data`` is a hosted harness call's server-built context with its `harness` section."""
    return (
        isinstance(data, HostedCallContext)
        and isinstance(data.get("harness"), dict)
        and bool(data["harness"])
    )
