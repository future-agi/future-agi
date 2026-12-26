"""
ClickHouse 25.3 (`v2`) service layer for FutureAGI.

This package is the production home for everything that talks to the new
typed-Map + typed-JSON spans schema. Imports cleanly from Django so management
commands, migrations, signal handlers, and the eval runner can all use it.

Layout:
    schema/             Versioned .sql files (idempotent via apply_schema.py)
    apply_schema.py     Hash-tracked DDL runner with drift detection
    adapter.py          Pure-Python PG-row → CH-row converter
    span_reader.py      CHSpanReader for read paths (eval runner, future dashboards)

Companion management commands live in `tracer/management/commands/ch25_*`.

Configuration: pulled from `settings.CLICKHOUSE_V2` (env-backed). See the
package docstring of `apply_schema.py` and the README at the bottom of
this package for the operator-facing wiring.

Migration provenance: this code originated in
planning/clickhouse-rearch/migration/ where it was test-driven and codex-
reviewed; the validated implementation files were copied here as a single
atomic move once the migration tooling was production-ready. The original
planning directory keeps the docs (DECISIONS, RUNBOOK, REVIEWS) as the
permanent historical record.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from django.conf import settings


def get_v2_config() -> dict[str, Any]:
    """Read the CH 25.3 connection config, falling back to the legacy
    `CLICKHOUSE` dict's host (so a single-cluster deployment Just Works).

    Settings precedence:
      1. Explicit `settings.CLICKHOUSE_V2[...]` if defined
      2. Env vars `CH25_*`
      3. Legacy `settings.CLICKHOUSE[...]` values (re-used to point at the same host)
    """
    legacy = getattr(settings, "CLICKHOUSE", {}) or {}
    cfg = getattr(settings, "CLICKHOUSE_V2", {}) or {}

    def configured(
        setting_key: str,
        env_key: str,
        fallback: Any,
        *,
        allow_empty: bool = False,
    ) -> Any:
        value = cfg.get(setting_key)
        if value is not None and (allow_empty or value != ""):
            return value
        env_value = os.getenv(env_key)
        if env_value is not None and (allow_empty or env_value != ""):
            return env_value
        return fallback

    from tfc.utils.clickhouse_auth import resolve_ch_password

    auth_mode = configured(
        "CH25_AUTH_MODE",
        "CH25_AUTH_MODE",
        legacy.get("CH_AUTH_MODE", "password"),
    )
    token_file = configured(
        "CH25_TOKEN_FILE",
        "CH25_TOKEN_FILE",
        legacy.get("CH_TOKEN_FILE", ""),
        allow_empty=True,
    )
    static_password = configured(
        "CH25_PASSWORD",
        "CH25_PASSWORD",
        legacy.get("CH_PASSWORD", ""),
        allow_empty=True,
    )

    return {
        "host": configured(
            "CH25_HOST", "CH25_HOST", legacy.get("CH_HOST", "127.0.0.1")
        ),
        "http_port": int(configured("CH25_HTTP_PORT", "CH25_HTTP_PORT", 8123)),
        "tcp_port": int(
            configured("CH25_TCP_PORT", "CH25_TCP_PORT", legacy.get("CH_PORT", 9000))
        ),
        "user": configured(
            "CH25_USER", "CH25_USER", legacy.get("CH_USERNAME", "default")
        ),
        "password": resolve_ch_password(
            auth_mode=auth_mode,
            token_file=token_file,
            password=static_password,
        ),
        "auth_mode": auth_mode,
        "token_file": token_file,
        "database": configured(
            "CH25_DATABASE", "CH25_DATABASE", legacy.get("CH_DATABASE", "futureagi")
        ),
        "server_enforced_readonly": str(
            configured(
                "CH25_SERVER_ENFORCED_READONLY",
                "CH25_SERVER_ENFORCED_READONLY",
                legacy.get("CH_SERVER_ENFORCED_READONLY", False),
                allow_empty=True,
            )
        ).lower()
        in {"1", "true", "yes"},
    }


def get_reader():
    """Returns a CHSpanReader bound to the v2 cluster, configured from settings.

    Used by `tracer/utils/eval.py` (post-cutover read path) and by management
    commands that need to inspect spans during validation.
    """
    from .span_reader import CHSpanReader

    cfg = get_v2_config()
    return CHSpanReader(
        host=cfg["host"],
        port=cfg["http_port"],
        username=cfg["user"],
        password=cfg["password"],
        database=cfg["database"],
        server_enforced_readonly=cfg["server_enforced_readonly"],
        native_port=cfg["tcp_port"],
    )


@contextmanager
def reader_with_server_cap(
    execution_cap_ms: int,
    reader_factory: Callable[[], Any] | None = None,
) -> Iterator[Any]:
    """Open a ``CHSpanReader`` under an explicit application execution cap."""
    from tracer.services.clickhouse.application_read_policy import (
        application_read_context,
    )

    factory = reader_factory or get_reader
    with application_read_context(True, execution_cap_ms=int(execution_cap_ms)):
        with factory() as reader:
            yield reader


__all__ = ["get_v2_config", "get_reader", "reader_with_server_cap"]
