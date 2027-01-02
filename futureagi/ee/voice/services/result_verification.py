"""Shared call-result verification helpers for all voice providers.

A stored provider payload is trusted only when it belongs to the call that was
initiated for this execution (matched by provider call id / LiveKit room name).
"""

from typing import Any

RESULT_UNAVAILABLE_REASON = "Could not fetch or store the call result."
RESULT_UNVERIFIED_REASON = "The call result could not be verified."
UNVERIFIED_RESULT_REASONS = frozenset(
    {RESULT_UNAVAILABLE_REASON, RESULT_UNVERIFIED_REASON}
)

_VOICE_PROVIDER_KEYS = ("vapi", "bland", "retell", "livekit")


def extract_provider_payload_call_id(provider: str, payload: object) -> str | None:
    """Return the provider's own call identifier from a stored payload dict."""
    if not isinstance(payload, dict):
        return None
    provider_key = str(provider or "").strip().lower()
    raw: object = None
    if provider_key == "vapi":
        raw = payload.get("id")
    elif provider_key == "bland":
        raw = payload.get("call_id") or payload.get("c_id") or payload.get("id")
    elif provider_key == "retell":
        raw = payload.get("call_id")
    elif provider_key == "livekit":
        raw = payload.get("room_name")
    else:
        return None
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def provider_payload_matches_call_id(
    provider: str, payload: object, expected_provider_call_id: str
) -> bool:
    """Whether ``payload`` belongs to ``expected_provider_call_id``."""
    expected = (expected_provider_call_id or "").strip()
    if not expected:
        return False
    actual = extract_provider_payload_call_id(provider, payload)
    if not actual:
        return False
    provider_key = str(provider or "").strip().lower()
    if provider_key == "livekit":
        return expected in (actual, f"customer_{actual}")
    return actual == expected


def verify_stored_call_result_for_eval(call_execution: Any) -> str | None:
    """Validate that a stored voice CallExecution is eligible for evaluation.

    Returns ``None`` when the stored result is consistent (or not a voice call),
    otherwise returns ``RESULT_UNVERIFIED_REASON``.
    """
    sim_type = str(getattr(call_execution, "simulation_call_type", "") or "").lower()
    if sim_type == "text":
        return None

    ended_reason = str(getattr(call_execution, "ended_reason", "") or "").strip()
    if ended_reason in UNVERIFIED_RESULT_REASONS:
        return RESULT_UNVERIFIED_REASON

    expected_ids: set[str] = set()
    for attr in ("service_provider_call_id", "customer_call_id"):
        val = getattr(call_execution, attr, None)
        if isinstance(val, str) and val.strip():
            expected_ids.add(val.strip())

    provider_call_data = getattr(call_execution, "provider_call_data", None)
    if not expected_ids or not isinstance(provider_call_data, dict):
        return None

    has_match = False
    has_simulator_room = False
    for provider_key in _VOICE_PROVIDER_KEYS:
        payload = provider_call_data.get(provider_key)
        if not isinstance(payload, dict):
            continue
        actual_id = extract_provider_payload_call_id(provider_key, payload)
        if actual_id is None:
            continue
        if any(
            provider_payload_matches_call_id(provider_key, payload, expected_id)
            for expected_id in expected_ids
        ):
            has_match = True
        elif provider_key == "livekit" and payload.get("outbound_sip") is True:
            # An outbound phone call stores the customer provider's call id, so
            # the simulator's own room has no id to match.
            has_simulator_room = True
        else:
            return RESULT_UNVERIFIED_REASON

    # The room alone proves nothing: the customer provider's result must match.
    if has_simulator_room and not has_match:
        return RESULT_UNVERIFIED_REASON

    return None
