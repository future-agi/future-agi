"""Low-cardinality OpenTelemetry counters for internal websocket relay outcomes."""

from __future__ import annotations

import threading
from typing import Any

RELAY_OUTCOMES_METRIC = "websocket_relay.calls"
_METER_NAME = "futureagi.websocket_relay"

_VALID_SIDES = frozenset({"client", "server"})
_VALID_OUTCOMES = frozenset(
    {
        "ok",
        "vendor_endpoint_refused",
        "missing_credentials",
        "http_error",
        "invalid_response",
        "transport_error",
        "missing_organization",
        "delivery_failed",
    }
)

_lock = threading.Lock()
_cached_provider_id: int | None = None
_cached_counter: Any = None


def _status_class(status_code: int | None) -> str:
    if isinstance(status_code, int) and 100 <= status_code <= 599:
        return f"{status_code // 100}xx"
    return "none"


def _get_counter() -> Any:
    global _cached_provider_id, _cached_counter
    try:
        from opentelemetry import metrics
    except ImportError:
        return None

    provider = metrics.get_meter_provider()
    provider_id = id(provider)
    with _lock:
        if _cached_counter is not None and _cached_provider_id == provider_id:
            return _cached_counter
        meter = metrics.get_meter(_METER_NAME)
        counter = meter.create_counter(
            name=RELAY_OUTCOMES_METRIC,
            unit="1",
            description="Outcomes of internal live-update websocket relay calls.",
        )
        _cached_provider_id = provider_id
        _cached_counter = counter
        return counter


def reset_relay_metrics_cache() -> None:
    """Clear the cached counter so tests can swap the active MeterProvider."""
    global _cached_provider_id, _cached_counter
    with _lock:
        _cached_provider_id = None
        _cached_counter = None


def record_relay_outcome(
    side: str,
    outcome: str,
    *,
    status_code: int | None = None,
) -> None:
    """Increment the websocket relay outcome counter without ever raising."""
    safe_side = side if side in _VALID_SIDES else "unknown"
    safe_outcome = outcome if outcome in _VALID_OUTCOMES else "unknown"
    try:
        counter = _get_counter()
        if counter is None:
            return
        counter.add(
            1,
            {
                "side": safe_side,
                "outcome": safe_outcome,
                "status_class": _status_class(status_code),
            },
        )
    except Exception:  # noqa: BLE001 - telemetry must never break best-effort relay
        return
