"""Shared rules for the config an eval writes to its usage log row.

The usage log row's top-level ``trace_id`` and ``project_id`` name the trace
and project the eval ran on. Readers join a log row to a span by them (the
``eval_trace_id`` column and the eval usage project expression). The run
location keys are written by the server: the trace-attached writers in
``tracer.utils.eval`` set them from the span, trace or session they loaded.
Every writer that copies a caller's runtime or stored config into the logged
config copies it through ``without_run_location_keys``, so those keys come
only from the server.
"""

from collections.abc import Mapping
from typing import Any

# Top-level usage-log config keys that name where an eval ran.
RUN_LOCATION_CONFIG_KEYS = frozenset({"trace_id", "project_id"})


def without_run_location_keys(config: Any) -> dict[str, Any]:
    """Return a shallow copy of ``config`` without ``RUN_LOCATION_CONFIG_KEYS``.

    The caller's dict is not modified. ``None`` gives ``{}``. Any other value
    is read the way ``dict.update`` reads it (a mapping, or key/value pairs).
    Only the top level is filtered; nested values are kept as they are.
    """
    if config is None:
        return {}
    items = config.items() if isinstance(config, Mapping) else dict(config).items()
    return {key: value for key, value in items if key not in RUN_LOCATION_CONFIG_KEYS}
