from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

SILENT_AGENT_SKIP_REASON = "The agent never answered."
CONCURRENCY_LIMIT_REASON = (
    "Call did not connect: provider concurrency limit reached. "
    "Reduce concurrent calls or increase the provider concurrency limit and rerun."
)

CONCURRENCY_LIMIT_REGEX_PATTERN = (
    r"over[-_\s]?concurrency|"
    r"concurrency[-_\s]?limit|"
    r"concurrent[-_\s]?(?:call|session|request)s?[-_\s]?limit|"
    r"too\s+many\s+concurrent|"
    r"max(?:imum)?\s+concurren(?:t|cy)|"
    r"rate\s+limit\s+exceeded"
)

_CONCURRENCY_LIMIT_RE = re.compile(CONCURRENCY_LIMIT_REGEX_PATTERN, re.IGNORECASE)


def is_concurrency_limit_failure(*values: str | None) -> bool:
    """Return True when any call error or ended_reason indicates a concurrency limit failure."""
    return any(
        isinstance(value, str)
        and bool(value.strip())
        and _CONCURRENCY_LIMIT_RE.search(value) is not None
        for value in values
    )


# Dedicated key for withheld harness verdicts; platform eval jobs overwrite
# ``processing_skip_reason`` but never this key.
HARNESS_VERDICT_WITHHELD_KEY = "harness_verdict_withheld"


def is_silent_agent_skip(call_metadata: Any) -> bool:
    """Whether the call was withheld because the agent never answered it."""
    return (
        isinstance(call_metadata, Mapping)
        and call_metadata.get("processing_skipped") is True
        and call_metadata.get("processing_skip_reason") == SILENT_AGENT_SKIP_REASON
    )


def is_harness_verdict_withheld(call_metadata: Any) -> bool:
    """Whether the harness verdict of this call is withheld, whatever the receipt sealed."""
    return (
        isinstance(call_metadata, Mapping)
        and call_metadata.get(HARNESS_VERDICT_WITHHELD_KEY) is True
    )


def set_processing_skip_metadata(
    call_metadata: dict | None,
    *,
    skipped: bool,
    reason: str | None = None,
) -> dict:
    """Return call_metadata updated with general processing skip state."""
    metadata = dict(call_metadata or {})
    metadata["processing_skipped"] = bool(skipped)
    metadata["processing_skip_reason"] = reason if skipped else None
    return metadata


def build_skipped_eval_output_payload(
    *,
    eval_name: str,
    reason: str | None,
) -> dict:
    """Build a standardized skipped eval output payload for UI rendering."""
    return {
        "output": None,
        "reason": reason,
        "output_type": None,
        "name": eval_name,
        "status": "skipped",
        "skipped": True,
    }


# Fixed reason code for an eval the shared evaluator refused because one of
# its inputs was empty on the call. Readers count it apart from errors.
REASON_INPUT_MISSING = "input_missing"


def build_missing_input_eval_output_payload(
    *,
    eval_name: str,
    reason: str | None,
    fields: tuple[str, ...] | list[str],
    output_type: str | None,
) -> dict:
    """A skipped eval whose input was empty: not graded, and not an error."""
    from django.utils import timezone

    payload = build_skipped_eval_output_payload(eval_name=eval_name, reason=reason)
    payload.update(
        {
            "reason_code": REASON_INPUT_MISSING,
            "missing_fields": list(fields),
            "output_type": output_type,
            "timestamp": timezone.now().isoformat(),
        }
    )
    return payload


def record_missing_eval_input(
    call_execution,
    eval_config,
    error,
    *,
    expected_reset: str | None = None,
    child_rerun_id: str | None = None,
    cancel_event=None,
    owner_lost=None,
) -> dict | None:
    """Store an eval refused for an empty input on the call, and return what was stored.

    The eval itself is fine, so its config's status is left as it is. The row
    is not a verdict, so it goes through ``store_eval_row``: on a regrade of a
    harness result column, the harness's own result keeps its place. The value
    returned is the row the call now holds for the eval (the harness's own, when
    one is put back from a placeholder), or None when nothing was written.
    """
    from simulate.services.scoring_status import locked_store_eval_row
    from simulate.utils.eval_summary import derive_kpi_output_type
    from simulate.utils.template_rows import detached_columns_reason

    fields = getattr(error, "fields", ())
    detached = detached_columns_reason(call_execution, eval_config, fields)
    payload = build_missing_input_eval_output_payload(
        eval_name=eval_config.name,
        reason=f"{error} {detached}" if detached else str(error),
        fields=fields,
        output_type=derive_kpi_output_type(eval_config.eval_template),
    )
    key = str(eval_config.id)
    if not locked_store_eval_row(
        call_execution,
        key,
        payload,
        expected_reset=expected_reset,
        child_rerun_id=child_rerun_id,
        cancel_event=cancel_event,
        owner_lost=owner_lost,
    ):
        return None
    stored: dict = call_execution.eval_outputs[key]
    return stored
