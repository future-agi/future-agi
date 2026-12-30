"""Health of TrajectDB and of the PostgreSQL mirror that feeds it.

Checks never raise. They report an error's type and never its text, which can
hold hosts and statements.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Literal

import urllib3

from tfc.utils.redaction import http_client_span_url_scope
from tracer.services.trajectdb.client import TrajectDbClient, get_trajectdb_client

HealthStatus = Literal["healthy", "degraded", "unhealthy"]
MirrorStatus = Literal["healthy", "degraded", "unhealthy", "disabled"]

_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class TrajectDbHealth:
    """``unhealthy`` means that our queries do not run, whatever else answers;
    ``degraded`` that they do on a server that reports it is not ready."""

    status: HealthStatus
    alive: bool
    ready: bool
    query_ok: bool
    latency_ms: float | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class PgMirrorHealth:
    """``degraded`` is a mirror that answers but is still copying or lags.

    ``disabled`` means that no mirror is configured.
    """

    status: MirrorStatus
    ready: bool = False
    snapshot_complete: bool = False
    lag_alert_active: bool = False
    wal_lag_bytes: int | None = None
    replication_lag_ms: int | None = None
    error_type: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


class TrajectDbHealthClient:
    """Checks one TrajectDB endpoint, past the client's circuit breaker."""

    def __init__(self, client: TrajectDbClient | None = None) -> None:
        self._client = client

    def check(self, *, timeout_seconds: float = _TIMEOUT_SECONDS) -> TrajectDbHealth:
        """``/healthz``, ``/readyz`` and ``SELECT 1``, each with the timeout."""
        passed = {"alive": False, "ready": False, "query_ok": False}
        error_type: str | None = None
        latency_ms: float | None = None
        try:
            client = self._client or get_trajectdb_client("app")
            steps = (
                ("alive", client.healthz),
                ("ready", client.readyz),
                ("query_ok", client.select_one),
            )
        except Exception as exc:  # noqa: BLE001 - bad settings are a failed check
            return TrajectDbHealth("unhealthy", **passed, error_type=type(exc).__name__)
        for name, step in steps:
            started = time.monotonic()
            try:
                step(timeout_seconds=timeout_seconds)
            except Exception as exc:  # noqa: BLE001 - any failure is unhealthy
                error_type = error_type or type(exc).__name__
                if name == "alive":
                    break
            else:
                passed[name] = True
                if name == "query_ok":
                    latency_ms = round((time.monotonic() - started) * 1000, 3)
        status: HealthStatus = "unhealthy"
        if passed["query_ok"]:
            status = "healthy" if passed["ready"] else "degraded"
        return TrajectDbHealth(
            status, **passed, latency_ms=latency_ms, error_type=error_type
        )


class PgMirrorHealthClient:
    """Checks ``trajectdb pg-mirror`` through its status listener.

    ``status_url`` is the listener's base URL, with or without ``/status``.
    """

    def __init__(self, status_url: str | None) -> None:
        self._base_url = (status_url or "").strip().rstrip("/").removesuffix("/status")

    def _get(self, path: str, timeout_seconds: float) -> bytes:
        with (
            http_client_span_url_scope(redact_path=True),
            urllib3.PoolManager(num_pools=1, maxsize=1) as pool,
        ):
            response = pool.request(
                "GET",
                self._base_url + path,
                timeout=urllib3.Timeout(total=timeout_seconds),
                retries=False,
                redirect=False,
            )
        if response.status != 200:
            raise RuntimeError(f"pg-mirror answered HTTP {response.status}")
        return response.data

    def check(self, *, timeout_seconds: float = _TIMEOUT_SECONDS) -> PgMirrorHealth:
        if not self._base_url:
            return PgMirrorHealth("disabled")
        try:
            details = json.loads(self._get("/status", timeout_seconds))
            ready = details["ready"] is True
            copied = details["snapshot_complete"] is True
            lagging = details["lag_alert_active"] is True
        except Exception as exc:  # noqa: BLE001 - any failure is unhealthy
            return PgMirrorHealth("unhealthy", error_type=type(exc).__name__)
        return PgMirrorHealth(
            "healthy" if ready and copied and not lagging else "degraded",
            ready=ready,
            snapshot_complete=copied,
            lag_alert_active=lagging,
            wal_lag_bytes=details.get("wal_lag_bytes"),
            replication_lag_ms=details.get("replication_lag_ms"),
            details=details,
        )

    def metrics(self, *, timeout_seconds: float = _TIMEOUT_SECONDS) -> str:
        """The mirror's Prometheus text. Raises when it cannot be read."""
        return self._get("/metrics", timeout_seconds).decode("utf-8", "replace")


__all__ = [
    "PgMirrorHealth",
    "PgMirrorHealthClient",
    "TrajectDbHealth",
    "TrajectDbHealthClient",
]
