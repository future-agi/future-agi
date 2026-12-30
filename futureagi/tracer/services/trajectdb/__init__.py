"""TrajectDB access: client, query service, health, schema and lifecycle.

Names are loaded on first use, so ``apply_schema`` and ``retention`` still run
in images that have only the standard library.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tracer.services.trajectdb.client import (
        TrajectDbClient,
        TrajectDbQueryResult,
        close_trajectdb_clients,
        get_trajectdb_client,
    )
    from tracer.services.trajectdb.errors import (
        TrajectDbCancelledError,
        TrajectDbCircuitOpenError,
        TrajectDbConnectionError,
        TrajectDbError,
        TrajectDbPermissionError,
        TrajectDbQueryError,
        TrajectDbRateLimitError,
        TrajectDbTimeoutError,
        TrajectDbUnavailableError,
        is_read_budget_error,
        is_read_unavailable_error,
    )
    from tracer.services.trajectdb.query_service import TrajectDbQueryService

_MODULES = {
    "client": (
        "TrajectDbClient",
        "TrajectDbQueryResult",
        "close_trajectdb_clients",
        "get_trajectdb_client",
    ),
    "errors": (
        "TrajectDbCancelledError",
        "TrajectDbCircuitOpenError",
        "TrajectDbConnectionError",
        "TrajectDbError",
        "TrajectDbPermissionError",
        "TrajectDbQueryError",
        "TrajectDbRateLimitError",
        "TrajectDbTimeoutError",
        "TrajectDbUnavailableError",
        "is_read_budget_error",
        "is_read_unavailable_error",
    ),
    "query_service": ("TrajectDbQueryService",),
}
_HOME = {name: module for module, names in _MODULES.items() for name in names}


def __getattr__(name: str) -> Any:
    module = _HOME.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value


__all__ = [
    "TrajectDbCancelledError",
    "TrajectDbCircuitOpenError",
    "TrajectDbClient",
    "TrajectDbConnectionError",
    "TrajectDbError",
    "TrajectDbPermissionError",
    "TrajectDbQueryError",
    "TrajectDbQueryResult",
    "TrajectDbQueryService",
    "TrajectDbRateLimitError",
    "TrajectDbTimeoutError",
    "TrajectDbUnavailableError",
    "close_trajectdb_clients",
    "get_trajectdb_client",
    "is_read_budget_error",
    "is_read_unavailable_error",
]
