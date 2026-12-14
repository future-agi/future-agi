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
    ``tracer.views.trace._sanitize_nonfinite_floats`` on the read path.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: sanitize_nonfinite_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_nonfinite_floats(v) for v in value]
    if isinstance(value, tuple):
        return tuple(sanitize_nonfinite_floats(v) for v in value)
    return value
