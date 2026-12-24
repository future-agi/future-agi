"""Which scenario row a result sent from outside belongs to.

A call of a run test with dataset scenarios is created for one row. Every
reader of that row's columns (the run's table, the call drawer, the evaluators)
asks here whether the stored result is that row's, so they cannot disagree.
"""

import uuid
from collections.abc import Iterable
from typing import Any

UNKNOWN_PERSONA = "Unknown persona"

DETACHED_COLUMNS_REASON = (
    "The uploaded result ran another case than this scenario row, so the row's "
    "columns were not used. Send the row's persona with the result, or its "
    "scenario's name as call_metadata.scenario_name, to grade it with the row."
)

# ``call_metadata.persona_attribution`` of a result that named only its scenario:
# it is the row its call was created for.
SCENARIO_ROW_ATTRIBUTION = "scenario_row"

# The result says it ran another case, or no case at all: the row's persona,
# situation and expected outcome are not this conversation's.
_DETACHED_ATTRIBUTIONS = ("mapped", "unknown")


def names_own_scenario(scenario_name: Any, call_execution: Any) -> bool:
    """Whether ``scenario_name`` is the call's scenario, but for case and spacing."""
    scenario = getattr(call_execution, "scenario", None)
    submitted = " ".join(str(scenario_name or "").split()).casefold()
    own = " ".join(str(getattr(scenario, "name", None) or "").split()).casefold()
    return bool(submitted) and submitted == own


def kept_template_row_data(
    call_metadata: Any, call_execution: Any
) -> dict[str, Any] | None:
    """The row of a result stored as "mapped" although it named only its scenario.

    Releases before ``SCENARIO_ROW_ATTRIBUTION`` stored such results that way.
    They kept the row on the call and graded with it, and put its values aside
    here. None for every other call.
    """
    if not isinstance(call_metadata, dict):
        return None
    scenario_name = call_metadata.get("scenario_name")
    replaced = call_metadata.get("template_row_data_replaced")
    if (
        call_metadata.get("persona_attribution") != "mapped"
        or not isinstance(replaced, dict)
        or "template_row_id_replaced" in call_metadata
        or call_metadata.get("row_data")
        != {"persona": UNKNOWN_PERSONA, "situation": str(scenario_name or "").strip()}
        or not names_own_scenario(scenario_name, call_execution)
    ):
        return None
    return replaced


def is_detached_from_template_row(call_metadata: Any, call_execution: Any) -> bool:
    """Whether the row the call was created for must not be read for its result."""
    return (
        isinstance(call_metadata, dict)
        and call_metadata.get("persona_attribution") in _DETACHED_ATTRIBUTIONS
        and kept_template_row_data(call_metadata, call_execution) is None
    )


def _is_column_id(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def detached_columns_reason(
    call_execution: Any, eval_config: Any, fields: Iterable[str]
) -> str | None:
    """Why an evaluator's scenario columns are empty on a detached call, else None."""
    mapping = getattr(eval_config, "mapping", None)
    if not isinstance(mapping, dict) or not any(
        _is_column_id(mapping.get(field)) for field in fields
    ):
        return None
    if not is_detached_from_template_row(
        getattr(call_execution, "call_metadata", None), call_execution
    ):
        return None
    return DETACHED_COLUMNS_REASON
