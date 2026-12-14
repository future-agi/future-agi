"""Floats that are not finite, written as null in a stored JSON value."""

import math
from typing import Any

# Internal attribute key an adapter sets when a prompt or completion token count
# was dropped, popped before PII scrubbing or storage so pricing treats cost as
# unknown instead of pricing from a partial count.
DROPPED_TOKEN_COUNT_KEY = "_fi_dropped_token_count"


def sanitize_nonfinite_floats(value: Any) -> Any:
    """Recursively replace NaN/+-Infinity floats with ``None``.

    Python's ``json.dumps`` emits the bare tokens ``NaN``/``Infinity``/
    ``-Infinity`` for non-finite floats, which PostgreSQL's json/jsonb type
    rejects during COPY (``invalid input syntax for type json``), as does a
    strict JSON decoder. User-supplied span attributes can carry these values,
    so scrub them before serialization. Mirrors
    ``tracer.views.trace._sanitize_nonfinite_floats`` on the read path, except
    that a non-finite value on the simulation origin mark
    (``fi.simulation.origin`` or nested ``fi.simulation.origin``) is stored as
    its canonical OTLP text (``"NaN"``, ``"Infinity"``, or ``"-Infinity"``) so
    the span keeps its simulation mark.
    """
    return _sanitize_value(value, ())


_SIMULATION_ORIGIN_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {("fi.simulation.origin",), ("fi", "simulation", "origin")}
)


def _nonfinite_float_text(value: float) -> str:
    """Canonical OTLP/JSON text for a float that is not finite."""
    if math.isnan(value):
        return "NaN"
    return "Infinity" if value > 0 else "-Infinity"


def _sanitize_value(value: Any, path: tuple[Any, ...] | None) -> Any:
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if path is not None and path in _SIMULATION_ORIGIN_PATHS:
            return _nonfinite_float_text(value)
        return None
    if isinstance(value, dict):
        if path is not None and len(path) < 3:
            return {k: _sanitize_value(v, (*path, k)) for k, v in value.items()}
        return {k: _sanitize_value(v, None) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(v, None) for v in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(v, None) for v in value)
    return value
