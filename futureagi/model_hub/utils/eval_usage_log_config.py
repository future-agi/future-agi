"""Shared rules for the config an eval writes to its usage log row.

The usage log row's top-level ``trace_id`` and ``project_id`` name the trace
and project the eval ran on. Readers join a log row to a span by them (the
``eval_trace_id`` column and the eval usage project expression). The run
location keys are written by the server: the trace-attached writers in
``tracer.utils.eval`` set them from the span, trace or session they loaded.
Every writer that copies a caller's runtime or stored config into the logged
config copies it through ``without_run_location_keys``, so those keys come
only from the server.

The other top-level keys a writer builds itself (for example ``dataset_id``,
``source`` or ``reference_id``) are also read back: some
are lifted into columns such as ``eval_dataset_id``, ``input_tokens`` sets the
row's token count and cost, and a config ``source`` is read before the row's
own source. A writer builds the logged config with
``merge_under_server_fields``, which applies the caller's keys first and the
server-built keys last, so a caller key with the same name as a server-built
key is not recorded and the server value is. A writer that builds such a key
only on some paths also names it in ``server_only_keys``, so on the other
paths the caller's value is left out instead of being recorded.
"""

from collections.abc import Iterable, Mapping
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


def merge_under_server_fields(
    server_fields: Mapping[str, Any],
    caller_config: Any,
    server_only_keys: Iterable[str] = (),
) -> dict[str, Any]:
    """Return the logged config: ``caller_config`` with ``server_fields`` on top.

    The caller's keys are copied through ``without_run_location_keys``, without
    any key named in ``server_only_keys``; then every key in ``server_fields``
    is written over them. A caller key that names a server-built key is
    replaced by the server value; a caller key in ``server_only_keys`` is not
    recorded even when ``server_fields`` has no value for it; any other caller
    key is kept. ``caller_config`` is read like ``without_run_location_keys``
    reads it (``None`` gives no caller keys). No input is modified; the result
    is a new dict and only its top level is copied.
    """
    merged = without_run_location_keys(caller_config)
    for key in server_only_keys:
        merged.pop(key, None)
    merged.update(server_fields)
    return merged
