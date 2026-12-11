"""Resource policy for application analytics, not maintenance/diagnostic reads.

Latency objectives are measurements, not per-statement abort thresholds. SQL
pagination, memory safety, spilling and concurrency remain independent controls.
The exceptions are explicit: a caller that owns a real deadline for a single
statement may ask for it as that statement's ``max_execution_time``
(``application_read_context(execution_cap_ms=...)``), and a caller whose single
statement has a reviewed row bound may ask for it as that statement's
``max_rows_to_read`` (``application_read_context(rows_to_read_cap=...)``);
nothing else changes. The context marker prevents a pooled native client from
leaking this policy into catalog maintenance or a subsequent bounded
diagnostic read.
"""

from contextlib import contextmanager
from contextvars import ContextVar

_application_read = ContextVar("application_analytics_read", default=False)
# A statement whose caller explicitly asked for a server execution cap
# (``AnalyticsQueryService.execute_ch_query(server_execution_cap_ms=...)``).
_application_read_execution_cap_ms: ContextVar[int | None] = ContextVar(
    "application_read_execution_cap_ms", default=None
)
# A statement whose caller explicitly asked for a server row-read cap
# (``AnalyticsQueryService.execute_ch_query(server_rows_to_read_cap=...)``).
_application_read_rows_to_read_cap: ContextVar[int | None] = ContextVar(
    "application_read_rows_to_read_cap", default=None
)

# Explicit zeros also override inherited user-profile defaults. A locked server
# profile cannot be overridden and must be reported separately at qualification.
UNLIMITED_STATEMENT_SETTINGS = (
    "max_execution_time",
    "max_execution_time_leaf",
    "max_estimated_execution_time",
    "min_execution_speed",
    "min_execution_speed_bytes",
    "max_rows_to_read",
    "max_bytes_to_read",
    "max_rows_to_read_leaf",
    "max_bytes_to_read_leaf",
    "max_result_rows",
    "max_result_bytes",
    "max_rows_to_group_by",
    "max_rows_in_distinct",
    "max_bytes_in_distinct",
    "max_rows_in_set",
    "max_bytes_in_set",
    "max_rows_in_join",
    "max_bytes_in_join",
    "max_rows_to_transfer",
    "max_bytes_to_transfer",
)


def application_read_settings(settings: dict | None = None) -> dict:
    """Drop statement abort caps while retaining finite, configurable memory.

    Smaller explicit memory budgets remain meaningful, especially for optional
    probes. A zero/negative memory request must never disable the global safety cap.
    Standalone v2 readers retain the same defaults without Django configuration.
    """
    from django.conf import settings as django_settings

    def configured(name, fallback):
        return (
            getattr(django_settings, name, fallback)
            if django_settings.configured
            else fallback
        )

    result = dict(settings or {})
    ceiling = int(
        configured("CLICKHOUSE_APPLICATION_READ_MAX_MEMORY_BYTES", 36 * 1024**3)
    )
    if ceiling <= 0:
        raise ValueError("Application read memory ceiling must be positive")
    memory = int(result.get("max_memory_usage", 0) or 0)
    result["max_memory_usage"] = ceiling if memory <= 0 else min(memory, ceiling)
    threads = int(result.get("max_threads", 0) or 0)
    default_threads = int(configured("CLICKHOUSE_APPLICATION_READ_DEFAULT_THREADS", 4))
    max_threads = int(configured("CLICKHOUSE_APPLICATION_READ_MAX_THREADS", 8))
    result["max_threads"] = (
        default_threads if threads <= 0 else min(threads, max_threads)
    )
    result.update(dict.fromkeys(UNLIMITED_STATEMENT_SETTINGS, 0))
    cap_ms = _application_read_execution_cap_ms.get()
    if cap_ms is not None:
        # An opt-in exception to the no-abort policy, scoped to a single
        # statement by ``application_read_context``.
        result["max_execution_time"] = cap_ms / 1000.0
    rows_cap = _application_read_rows_to_read_cap.get()
    if rows_cap is not None:
        # The other opt-in exception, scoped the same way. ``read_overflow_mode``
        # below makes an overflow an error, never a truncated answer.
        result["max_rows_to_read"] = rows_cap
    result.update(
        readonly=2,
        read_overflow_mode="throw",
        result_overflow_mode="throw",
        timeout_overflow_mode="throw",
    )
    return result


def is_application_read() -> bool:
    return _application_read.get()


def supports_bounded_speculative_reads(executor) -> bool:
    """Whether a speculative query's tighter abort guards really reach CH.

    Accepting query settings (e.g. memory/threads) does not imply honoring a
    timeout or scan-byte cap. Keep legacy executor behavior only when the more
    specific capability is absent. Application services explicitly disable it.
    """
    return bool(
        getattr(
            executor,
            "supports_bounded_speculative_reads",
            getattr(executor, "supports_per_query_read_settings", True),
        )
    )


@contextmanager
def application_read_context(
    enabled: bool = True,
    *,
    execution_cap_ms: int | None = None,
    rows_to_read_cap: int | None = None,
):
    """Scope application mode, including a bounded diagnostic opt-out.

    ``execution_cap_ms`` lets the statements in this scope carry that server
    ``max_execution_time`` instead of none, and ``rows_to_read_cap`` that
    server ``max_rows_to_read``; every other abort cap stays off. Both apply
    only in application mode and are cleared by any inner scope.
    """
    if not isinstance(enabled, bool):
        raise TypeError("Application read mode must be bool")
    if execution_cap_ms is not None and (
        type(execution_cap_ms) is not int or execution_cap_ms <= 0 or not enabled
    ):
        raise ValueError("Application read execution cap must be a positive int")
    if rows_to_read_cap is not None and (
        type(rows_to_read_cap) is not int or rows_to_read_cap <= 0 or not enabled
    ):
        raise ValueError("Application read row cap must be a positive int")
    token = _application_read.set(enabled)
    cap_token = _application_read_execution_cap_ms.set(execution_cap_ms)
    rows_token = _application_read_rows_to_read_cap.set(rows_to_read_cap)
    try:
        yield
    finally:
        _application_read_rows_to_read_cap.reset(rows_token)
        _application_read_execution_cap_ms.reset(cap_token)
        _application_read.reset(token)
