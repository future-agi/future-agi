"""Canonical simulation marks, SQL predicates, and provider-call classification.

A simulated trace carries one of two canonical marks:
- span attribute ``SIMULATION_MARK_KEY`` (``fi.simulator.call_execution_id``), or
- resource/span attribute ``RESOURCE_MARK_KEY`` (``fi.simulation.origin``).

This module is the single Python source of truth for both mark keys, the HTTP
headers sent on simulated endpoint requests, the SQL predicates used by Tracing
and Error Feed readers, and provider-call simulation classification.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

from tracer.services.simulator_phones import (
    all_simulator_phone_numbers,
    normalize_phone_number,
)

# Both keys are matched case-sensitively, as TrajectDB's map keys are.
SIMULATION_MARK_KEY = "fi.simulator.call_execution_id"
RESOURCE_MARK_KEY = "fi.simulation.origin"
SIMULATION_ORIGIN_VALUE = "simulation"
SIMULATION_RUN_ID_KEY = "fi.simulation.run_id"

# Outbound HTTP headers attached to simulated endpoint requests.
SIMULATION_HEADER = "X-FI-Simulation"
SIMULATION_RUN_ID_HEADER = "X-FI-Simulation-Run-Id"

# Query-parameter choices controlling simulated trace visibility on Tracing views.
SIMULATION_FILTER_EXCLUDE: Literal["exclude"] = "exclude"
SIMULATION_FILTER_INCLUDE: Literal["include"] = "include"
SIMULATION_FILTER_ONLY: Literal["only"] = "only"
SimulationFilterMode = Literal["exclude", "include", "only"]
SIMULATION_FILTER_CHOICES: tuple[SimulationFilterMode, ...] = (
    SIMULATION_FILTER_EXCLUDE,
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_FILTER_ONLY,
)

# ALK's Vapi originator stamps calls with "alk-" + uuid4().hex (36 chars total).
_ALK_VAPI_CALL_NAME_PREFIX = "alk-"
_ALK_VAPI_CALL_NAME_LEN = 36


def resolve_simulation_filter(
    simulation_filter: str | None = None,
    *,
    remove_simulation_calls: object = False,
    default: SimulationFilterMode = SIMULATION_FILTER_EXCLUDE,
) -> SimulationFilterMode:
    """Resolve effective simulation filter mode across new and legacy query params.

    An explicit ``simulation_filter`` takes precedence. Otherwise a truthy
    ``remove_simulation_calls`` maps to ``"exclude"`` for backward compatibility,
    falling back to ``default``.
    """
    if simulation_filter is not None:
        normalized = str(simulation_filter).strip().lower()
        if normalized == SIMULATION_FILTER_EXCLUDE:
            return SIMULATION_FILTER_EXCLUDE
        if normalized == SIMULATION_FILTER_INCLUDE:
            return SIMULATION_FILTER_INCLUDE
        if normalized == SIMULATION_FILTER_ONLY:
            return SIMULATION_FILTER_ONLY
        if normalized:
            raise ValueError(f"Unsupported simulation_filter: {simulation_filter!r}")
    if remove_simulation_calls and str(remove_simulation_calls).strip().lower() not in (
        "false",
        "0",
        "",
        "none",
    ):
        return SIMULATION_FILTER_EXCLUDE
    return default


def marked_row_sql(alias: str = "") -> str:
    """SQL predicate true when a span carries any canonical simulation mark.

    Matches the span attributes ``fi.simulator.call_execution_id`` and
    ``fi.simulation.origin`` (promoted from forwarded HTTP headers or stamped on
    pulled simulated voice calls), and the resource attribute
    ``fi.simulation.origin``: TrajectDB lists a span's resource attributes among
    its ``attributes`` too. ``alias`` names the span table in a join.
    """
    column = f"{alias}.attributes" if alias else "attributes"
    return (
        "("
        + " OR ".join(
            f"{column}['{key}'] IS NOT NULL"
            for key in (SIMULATION_MARK_KEY, RESOURCE_MARK_KEY)
        )
        + ")"
    )


def unmarked_row_sql(alias: str = "") -> str:
    """SQL predicate true when a span carries no canonical simulation mark."""
    return f"NOT {marked_row_sql(alias)}"


def is_marked_span_attributes(
    span_attributes: Mapping[str, Any] | None,
    resource_attributes: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when span or resource attributes carry a canonical simulation mark."""
    if isinstance(span_attributes, Mapping):
        for key in (SIMULATION_MARK_KEY, RESOURCE_MARK_KEY):
            if key in span_attributes and span_attributes[key] not in (None, ""):
                return True
    if (
        isinstance(resource_attributes, Mapping)
        and RESOURCE_MARK_KEY in resource_attributes
        and resource_attributes[RESOURCE_MARK_KEY] not in (None, "")
    ):
        return True
    return False


def _iter_provider_metadata_dicts(
    raw_log: Mapping[str, Any], provider: str
) -> list[Mapping[str, Any]]:
    """Collect provider-specific metadata objects from a raw call payload."""
    candidates: list[Any] = [raw_log.get("metadata")]
    normalized = str(provider or "").strip().lower()
    if normalized == "vapi":
        overrides = raw_log.get("assistantOverrides")
        if isinstance(overrides, Mapping):
            candidates.append(overrides.get("metadata"))
    elif normalized == "retell":
        candidates.append(raw_log.get("retell_llm_dynamic_variables"))
    elif normalized == "bland":
        candidates.append(raw_log.get("request_data"))
    return [item for item in candidates if isinstance(item, Mapping)]


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def classify_provider_call_simulation(
    raw_log: Mapping[str, Any] | None,
    provider: str,
    *,
    matched_call_execution_id: str | None = None,
    simulator_phones: Iterable[str] | None = None,
) -> tuple[bool, str | None]:
    """Classify whether a polled voice-provider call came from a simulation.

    Checks signals in priority order:
    1. Exact ``CallExecution`` match by provider call ID.
    2. Canonical simulation metadata stamped on outbound Vapi/Retell/Bland calls
       (including ALK's ``metadata.futureagi_call_id`` and outbound ``test_type``).
    3. ALK Vapi call-name convention (``alk-<32 hex>``).
    4. Known simulator phone numbers (including PSTN/SIP outbound caller numbers).

    Returns ``(is_simulated, call_execution_id)``. ``call_execution_id`` is
    populated only from the org-scoped ``matched_call_execution_id`` lookup so
    unvalidated customer-editable provider metadata can never forge a
    ``fi.simulator.call_execution_id`` reference.
    """
    exec_id = _non_empty_str(matched_call_execution_id)
    if exec_id:
        return True, exec_id

    if not isinstance(raw_log, Mapping):
        return False, None

    normalized_provider = str(provider or "").strip().lower()

    for meta in _iter_provider_metadata_dicts(raw_log, normalized_provider):
        if (
            _non_empty_str(meta.get(SIMULATION_MARK_KEY))
            or _non_empty_str(meta.get("call_execution_id"))
            or _non_empty_str(meta.get("futureagi_call_id"))
        ):
            return True, None

        origin = _non_empty_str(meta.get(RESOURCE_MARK_KEY)) or _non_empty_str(
            meta.get("fi_simulation_origin")
        )
        test_type = _non_empty_str(meta.get("test_type"))
        if origin or test_type == "outbound_simulation":
            return True, None

    if normalized_provider == "vapi":
        call_name = _non_empty_str(raw_log.get("name"))
        if (
            call_name
            and len(call_name) == _ALK_VAPI_CALL_NAME_LEN
            and call_name.startswith(_ALK_VAPI_CALL_NAME_PREFIX)
        ):
            suffix = call_name[len(_ALK_VAPI_CALL_NAME_PREFIX) :]
            if all(ch in "0123456789abcdefABCDEF" for ch in suffix):
                return True, None

    phones = {
        normalize_phone_number(num)
        for num in all_simulator_phone_numbers(simulator_phones)
        if normalize_phone_number(num)
    }
    if phones:
        if normalized_provider == "vapi":
            from tracer.utils.attribute_accessor import vapi_customer

            customer_phone = normalize_phone_number(
                vapi_customer(dict(raw_log)).get("number")
            )
            if customer_phone and customer_phone in phones:
                return True, None
        elif normalized_provider == "retell":
            for key in ("from_number", "to_number"):
                phone = normalize_phone_number(raw_log.get(key))
                if phone and phone in phones:
                    return True, None
        elif normalized_provider in ("bland", "twilio"):
            for key in ("from", "to"):
                phone = normalize_phone_number(raw_log.get(key))
                if phone and phone in phones:
                    return True, None

    return False, None
