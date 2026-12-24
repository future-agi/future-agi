"""Shared black-box infrastructure for scale Locust journeys.

Uses only the Python standard library plus optional ``locust`` classes so pure
Python unit tests run without requiring Locust or any product imports.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import pathlib
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

try:
    from locust import FastHttpUser as _LocustFastHttpUser
    from locust import LoadTestShape as _LocustLoadTestShape
    from locust import between as _locust_between
    from locust import constant_pacing as _locust_constant_pacing
    from locust import events as _locust_events
    from locust import task as _locust_task

    LOCUST_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised when running stdlib-only tests
    LOCUST_AVAILABLE = False

    class _LocustFastHttpUser:  # type: ignore[no-redef]
        abstract = True
        host = ""
        client: Any = None
        environment: Any = None

        def __init__(self, environment: Any = None) -> None:
            self.environment = environment

    class _LocustLoadTestShape:  # type: ignore[no-redef]
        def __init__(self) -> None:
            self._start = time.monotonic()

        def get_run_time(self) -> float:
            return time.monotonic() - self._start

        def reset_time(self) -> None:
            self._start = time.monotonic()

    class _EventHook:
        def __init__(self) -> None:
            self._listeners: list[Callable[..., Any]] = []

        def add_listener(self, fn: Callable[..., Any]) -> Callable[..., Any]:
            self._listeners.append(fn)
            return fn

        def fire(self, **kwargs: Any) -> None:
            for fn in list(self._listeners):
                fn(**kwargs)

    class _DummyEvents:
        def __init__(self) -> None:
            self.test_start = _EventHook()
            self.test_stop = _EventHook()

    _locust_events = _DummyEvents()  # type: ignore[assignment]

    def _locust_task(weight: int | Callable[..., Any] = 1) -> Any:
        if callable(weight):
            weight.locust_task_weight = 1  # type: ignore[attr-defined]
            return weight

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            fn.locust_task_weight = weight  # type: ignore[attr-defined]
            return fn

        return decorator

    def _locust_between(min_wait: float, max_wait: float) -> Callable[..., float]:
        def wait_fn(_self: Any = None) -> float:
            return random.uniform(min_wait, max_wait)

        return wait_fn

    def _locust_constant_pacing(wait_time: float) -> Callable[..., float]:
        def wait_fn(_self: Any = None) -> float:
            return wait_time

        return wait_fn


FastHttpUser = _LocustFastHttpUser
LoadTestShape = _LocustLoadTestShape
events = _locust_events
task = _locust_task
between = _locust_between
constant_pacing = _locust_constant_pacing

LOAD_SCHEMA = "scale-load/1"
JOURNEYS = ("j1", "j2", "j3", "j4", "j5", "j6", "j7", "smoke")
ROW_CLASSES = ("read", "write", "span_ingest", "other")
FAILURE_KINDS = (
    "unexpected_5xx",
    "unexpected_429",
    "injected",
    "intentional_backpressure",
    "other",
)
RECORDED_PHASES = ("hold", "burst")
INJECTED_ERROR_CODES = frozenset({"mock_injected_429", "mock_injected_500"})

_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_LOCAL_NETWORKS = (ipaddress.ip_network("fc00::/7"),)
_BLOCKED_IPS = frozenset({ipaddress.ip_address("fd00:ec2::254")})
_SINGLE_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)$")
_SAFE_SUFFIXES = (".local", ".internal", ".invalid", ".localhost")
_BLOCKED_SINGLE_LABELS = frozenset(
    {"prod", "production", "staging", "dev", "metadata", "instance-data"}
)


class UnsafeTargetError(ValueError):
    """Raised when a target URL is not strictly local/internal."""


def is_safe_target_host(host: str) -> bool:
    """Allow only loopback, RFC1918 private IPs, internal suffixes, or compose service names."""
    if not isinstance(host, str):
        return False
    cleaned = host.strip().lower().rstrip(".")
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        addr = None
    if addr is not None:
        if isinstance(addr, ipaddress.IPv6Address) and addr.scope_id is not None:
            return False
        if addr in _BLOCKED_IPS or addr.is_unspecified or addr.is_multicast:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if addr.is_loopback:
            return True
        if isinstance(addr, ipaddress.IPv4Address):
            return any(addr in net for net in _RFC1918_NETWORKS)
        return any(addr in net for net in _IPV6_LOCAL_NETWORKS)

    if "futureagi.com" in cleaned:
        return False
    if cleaned == "metadata.google.internal" or cleaned.endswith(".google.internal"):
        return False
    if cleaned == "localhost":
        return True
    if "." not in cleaned:
        if _NUMERIC_HOST_RE.fullmatch(cleaned):
            return False
        return bool(
            _SINGLE_LABEL_RE.fullmatch(cleaned)
            and cleaned not in _BLOCKED_SINGLE_LABELS
        )
    if not any(cleaned.endswith(suffix) for suffix in _SAFE_SUFFIXES):
        return False
    labels = cleaned.split(".")
    return all(_DNS_LABEL_RE.fullmatch(label) for label in labels)


def validate_target_url(url: str) -> str:
    """Validate that ``url`` targets only a local, private, or compose-internal host."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeTargetError("target URL must be a non-empty http(s) URL")
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise UnsafeTargetError(f"target URL scheme must be http or https: {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeTargetError("target URL must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise UnsafeTargetError("target URL must not contain query string or fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise UnsafeTargetError(f"target URL has an invalid port: {url!r}") from exc
    host = parsed.hostname
    if not host or not is_safe_target_host(host):
        raise UnsafeTargetError(
            f"refusing unsafe target host {host!r}; only loopback, RFC1918, "
            ".local/.internal/.invalid, or single-label compose service hosts are allowed"
        )
    return url.strip().rstrip("/")


DEFAULT_BACKEND_URL = "http://backend"
SCALE_MARKER_PATH = "/e2e/scale-marker/"
GATEWAY_MARKER_MODEL = "scale-stack-marker"
_MAX_MARKER_RESPONSE_BYTES = 65_536


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every HTTP redirect so marker probes never follow 3xx off-target."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(
            req.full_url, code, f"refused redirect ({code})", headers, fp
        )


_SAFE_MARKER_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def safe_marker_urlopen(req: urllib.request.Request, *, timeout: float = 5.0) -> Any:
    """Open marker URLs without following redirects or honoring ambient proxy env vars."""
    return _SAFE_MARKER_OPENER.open(req, timeout=timeout)


def _read_bounded(resp: Any, limit: int = _MAX_MARKER_RESPONSE_BYTES) -> Any:
    try:
        return resp.read(limit)
    except TypeError:
        return resp.read()


def verify_scale_stack_marker(
    target_url: str,
    *,
    timeout: float = 5.0,
    opener: Callable[..., Any] = safe_marker_urlopen,
) -> None:
    """Confirm ``target_url`` is the isolated scale stack before sending traffic."""
    safe_base = validate_target_url(target_url)
    marker_url = f"{safe_base}{SCALE_MARKER_PATH}"
    req = urllib.request.Request(marker_url, method="GET")
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            raw = _read_bounded(resp)
    except (OSError, urllib.error.URLError) as exc:
        raise UnsafeTargetError(
            f"refusing unverified target {safe_base!r}: scale marker check failed ({type(exc).__name__})"
        ) from exc
    if status != 200:
        raise UnsafeTargetError(
            f"refusing unverified target {safe_base!r}: {SCALE_MARKER_PATH} returned HTTP {status}"
        )
    try:
        payload = json.loads(
            raw.decode("utf-8", errors="replace")
            if isinstance(raw, (bytes, bytearray))
            else str(raw)
        )
    except ValueError as exc:
        raise UnsafeTargetError(
            f"refusing unverified target {safe_base!r}: {SCALE_MARKER_PATH} did not return JSON"
        ) from exc
    if not isinstance(payload, Mapping) or payload.get("scale_stack") is not True:
        raise UnsafeTargetError(
            f"refusing unverified target {safe_base!r}: {SCALE_MARKER_PATH} did not confirm scale_stack=true"
        )


def verify_scale_gateway_marker(
    gateway_url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 5.0,
    opener: Callable[..., Any] = safe_marker_urlopen,
) -> None:
    """Confirm ``gateway_url`` serves the isolated scale gateway marker model."""
    safe_base = validate_target_url(gateway_url)
    marker_url = f"{safe_base}/v1/models/{GATEWAY_MARKER_MODEL}"
    req_headers = {str(k): str(v) for k, v in (headers or {}).items()}
    req = urllib.request.Request(marker_url, headers=req_headers, method="GET")
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            raw = _read_bounded(resp)
    except (OSError, urllib.error.URLError) as exc:
        raise UnsafeTargetError(
            f"refusing unverified gateway {safe_base!r}: scale gateway marker check failed ({type(exc).__name__})"
        ) from exc
    if status != 200:
        raise UnsafeTargetError(
            f"refusing unverified gateway {safe_base!r}: /v1/models/{GATEWAY_MARKER_MODEL} returned HTTP {status}"
        )
    try:
        payload = json.loads(
            raw.decode("utf-8", errors="replace")
            if isinstance(raw, (bytes, bytearray))
            else str(raw)
        )
    except ValueError as exc:
        raise UnsafeTargetError(
            f"refusing unverified gateway {safe_base!r}: /v1/models/{GATEWAY_MARKER_MODEL} did not return JSON"
        ) from exc
    if not isinstance(payload, Mapping) or payload.get("id") != GATEWAY_MARKER_MODEL:
        raise UnsafeTargetError(
            f"refusing unverified gateway {safe_base!r}: /v1/models/{GATEWAY_MARKER_MODEL} did not confirm marker model"
        )


TERMINAL_JOB_STATES = frozenset({"completed", "failed", "canceled"})


def build_harness_job_payload(
    org: Mapping[str, Any], *, journey: str = "j1"
) -> dict[str, Any]:
    """Build a HostedHarnessJob create payload using a pre-seeded MinIO archive."""
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "archive",
            "archive_artifact_id": str(org["harness_source_id"]),
            "visibility": "public",
        },
        "agent": {
            "connector": "auto",
            "config": {},
        },
        "scenario_count": 1,
        "artifacts": {
            "level": "metadata-only",
        },
        "metadata": {
            "scale_journey": journey,
        },
    }


def extract_job_id(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        job = data.get("job")
        if isinstance(job, dict):
            if job.get("job_id"):
                return str(job["job_id"])
            if job.get("id"):
                return str(job["id"])
        if data.get("job_id"):
            return str(data["job_id"])
        if data.get("id"):
            return str(data["id"])
    return None


def extract_job_state(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        st = data.get("status")
        if isinstance(st, dict) and isinstance(st.get("state"), str):
            return st["state"]
        if isinstance(data.get("state"), str):
            return data["state"]
    return None


@dataclass(frozen=True)
class JourneySpec:
    journey: str
    mode: str
    orgs: int
    warmup_users: int
    ramp_steps: tuple[int, ...]
    hold_users: int
    burst_users: int
    spawn_rate: float
    warmup_seconds: int = 60
    ramp_step_seconds: int = 60
    hold_seconds: int = 120
    burst_seconds: int = 30
    has_quiet_window: bool = False
    normal_users: int = 0


JOURNEY_SPECS: dict[str, JourneySpec] = {
    "j1": JourneySpec(
        journey="j1",
        mode="full",
        orgs=25,
        warmup_users=5,
        ramp_steps=(5, 15, 30),
        hold_users=30,
        burst_users=50,
        spawn_rate=10.0,
    ),
    "j2": JourneySpec(
        journey="j2",
        mode="full",
        orgs=20,
        warmup_users=5,
        ramp_steps=(5, 10, 20),
        hold_users=20,
        burst_users=30,
        spawn_rate=5.0,
    ),
    "j3": JourneySpec(
        journey="j3",
        mode="full",
        orgs=25,
        warmup_users=5,
        ramp_steps=(5, 15, 25),
        hold_users=25,
        burst_users=40,
        spawn_rate=8.0,
    ),
    "j4": JourneySpec(
        journey="j4",
        mode="full",
        orgs=11,
        warmup_users=20,
        # Step 1 runs only the 20 normal-org users (quiet baseline); steps 2-3 ramp the heavy org.
        ramp_steps=(20, 30, 40),
        hold_users=40,
        burst_users=60,
        spawn_rate=10.0,
        has_quiet_window=True,
        normal_users=20,
    ),
    "j5": JourneySpec(
        journey="j5",
        mode="full",
        orgs=50,
        warmup_users=25,
        ramp_steps=(25, 75, 150),
        hold_users=150,
        burst_users=250,
        spawn_rate=25.0,
    ),
    "j6": JourneySpec(
        journey="j6",
        mode="full",
        orgs=30,
        warmup_users=20,
        ramp_steps=(20, 50, 100),
        hold_users=100,
        burst_users=150,
        spawn_rate=20.0,
    ),
    "j7": JourneySpec(
        journey="j7",
        mode="full",
        orgs=25,
        warmup_users=5,
        ramp_steps=(5, 15, 30),
        hold_users=30,
        burst_users=50,
        spawn_rate=10.0,
    ),
    "smoke": JourneySpec(
        journey="smoke",
        mode="smoke",
        orgs=10,
        warmup_users=10,
        ramp_steps=(25,),
        hold_users=25,
        burst_users=0,
        spawn_rate=10.0,
        warmup_seconds=30,
        ramp_step_seconds=30,
        hold_seconds=120,
        burst_seconds=0,
    ),
}


def _env_nonneg_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = int(raw.strip())
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


class PhaseSchedule:
    """Deterministic warmup -> ramp -> hold -> burst phase schedule."""

    def __init__(
        self,
        spec: JourneySpec,
        *,
        warmup_seconds: int | None = None,
        ramp_step_seconds: int | None = None,
        hold_seconds: int | None = None,
        burst_seconds: int | None = None,
    ) -> None:
        self.spec = spec
        self.warmup_seconds = (
            spec.warmup_seconds if warmup_seconds is None else warmup_seconds
        )
        self.ramp_step_seconds = (
            spec.ramp_step_seconds if ramp_step_seconds is None else ramp_step_seconds
        )
        self.hold_seconds = spec.hold_seconds if hold_seconds is None else hold_seconds
        self.burst_seconds = (
            spec.burst_seconds if burst_seconds is None else burst_seconds
        )

    @classmethod
    def from_env(cls, journey: str) -> PhaseSchedule:
        if journey not in JOURNEY_SPECS:
            raise ValueError(f"unknown journey: {journey!r}")
        spec = JOURNEY_SPECS[journey]
        return cls(
            spec,
            warmup_seconds=_env_nonneg_int("SCALE_WARMUP_SECONDS", spec.warmup_seconds),
            ramp_step_seconds=_env_nonneg_int(
                "SCALE_RAMP_STEP_SECONDS", spec.ramp_step_seconds
            ),
            hold_seconds=_env_nonneg_int("SCALE_HOLD_SECONDS", spec.hold_seconds),
            burst_seconds=_env_nonneg_int("SCALE_BURST_SECONDS", spec.burst_seconds),
        )

    @property
    def ramp_total_seconds(self) -> int:
        return len(self.spec.ramp_steps) * self.ramp_step_seconds

    @property
    def hold_start_seconds(self) -> int:
        return self.warmup_seconds + self.ramp_total_seconds

    @property
    def burst_start_seconds(self) -> int:
        return self.hold_start_seconds + self.hold_seconds

    @property
    def total_seconds(self) -> int:
        return self.burst_start_seconds + self.burst_seconds

    def phase_at(self, elapsed_seconds: float) -> str | None:
        if elapsed_seconds < 0:
            return "warmup"
        if elapsed_seconds < self.warmup_seconds:
            return "warmup"
        if elapsed_seconds < self.hold_start_seconds:
            return "ramp"
        if elapsed_seconds < self.burst_start_seconds:
            return "hold"
        if self.burst_seconds > 0 and elapsed_seconds < self.total_seconds:
            return "burst"
        return None

    def in_quiet_window(self, elapsed_seconds: float) -> bool:
        if not self.spec.has_quiet_window or self.ramp_step_seconds <= 0:
            return False
        return (
            self.warmup_seconds
            <= elapsed_seconds
            < self.warmup_seconds + self.ramp_step_seconds
        )

    def users_at(self, elapsed_seconds: float) -> tuple[int, float] | None:
        phase = self.phase_at(elapsed_seconds)
        if phase is None:
            return None
        if phase == "warmup":
            return (self.spec.warmup_users, self.spec.spawn_rate)
        if phase == "ramp":
            step_offset = elapsed_seconds - self.warmup_seconds
            step_idx = (
                int(step_offset // self.ramp_step_seconds)
                if self.ramp_step_seconds > 0
                else len(self.spec.ramp_steps) - 1
            )
            step_idx = min(max(step_idx, 0), len(self.spec.ramp_steps) - 1)
            return (self.spec.ramp_steps[step_idx], self.spec.spawn_rate)
        if phase == "hold":
            return (self.spec.hold_users, self.spec.spawn_rate)
        return (self.spec.burst_users, max(self.spec.spawn_rate, 20.0))

    def phases_metadata(self) -> dict[str, dict[str, int]]:
        meta: dict[str, dict[str, int]] = {
            "warmup": {"seconds": self.warmup_seconds},
            "ramp": {"seconds": self.ramp_total_seconds},
            "hold": {"seconds": self.hold_seconds, "users": self.spec.hold_users},
        }
        if self.burst_seconds > 0:
            meta["burst"] = {
                "seconds": self.burst_seconds,
                "users": self.spec.burst_users,
            }
        return meta


class ScaleLoadTestShape(LoadTestShape):
    """Locust LoadTestShape driven by ``PhaseSchedule``."""

    journey: str = "smoke"
    schedule: PhaseSchedule | None = None

    def __init__(self, schedule: PhaseSchedule | None = None) -> None:
        super().__init__()
        self.schedule = schedule or PhaseSchedule.from_env(self.journey)

    def tick(self) -> tuple[int, float] | None:
        assert self.schedule is not None
        return self.schedule.users_at(self.get_run_time())


def percentile(values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile over finite values; 0.0 if empty."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    if n == 1:
        return round(ordered[0], 3)
    pos = (pct / 100.0) * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 3)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 3)


def _header_float(headers: Mapping[str, Any] | None, target_name: str) -> float | None:
    if not headers:
        return None
    want = target_name.lower()
    for key, raw in headers.items():
        if str(key).lower() == want:
            try:
                value = float(str(raw).strip())
            except ValueError:
                return None
            if math.isfinite(value) and value >= 0.0:
                return value
            return None
    return None


def compute_gateway_overhead_ms(
    elapsed_ms: float, headers: Mapping[str, Any] | None
) -> float | None:
    """Compute per-request gateway overhead using ``x-agentcc-provider-latency-ms``."""
    provider_ms = _header_float(headers, "x-agentcc-provider-latency-ms")
    if provider_ms is None:
        return None
    return round(max(0.0, float(elapsed_ms) - provider_ms), 3)


def compute_relay_overhead_ms(
    elapsed_ms: float, headers: Mapping[str, Any] | None
) -> float | None:
    """Compute per-request ORS relay overhead using ``X-Mock-Delay-Ms``."""
    delay_ms = _header_float(headers, "X-Mock-Delay-Ms")
    if delay_ms is None:
        return None
    return round(max(0.0, float(elapsed_ms) - delay_ms), 3)


def _extract_error_code(body: bytes | str | Mapping[str, Any] | None) -> str | None:
    if body is None:
        return None
    parsed: Any = body
    if isinstance(body, (bytes, bytearray)):
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            return None
    elif isinstance(body, str):
        if not body.strip():
            return None
        try:
            parsed = json.loads(body)
        except ValueError:
            return None
    if not isinstance(parsed, Mapping):
        return None
    error_obj = parsed.get("error")
    if isinstance(error_obj, Mapping) and isinstance(error_obj.get("code"), str):
        return error_obj["code"]
    if isinstance(parsed.get("code"), str):
        return parsed["code"]
    return None


def classify_failure(
    status_code: int | None,
    body: bytes | str | Mapping[str, Any] | None = None,
    headers: Mapping[str, Any] | None = None,
    *,
    intentional_backpressure: bool = False,
    exception: BaseException | None = None,
) -> str | None:
    """Classify an HTTP outcome into one of the five scale-load/1 failure kinds or None."""
    if exception is None and status_code is not None and 200 <= status_code < 300:
        return None
    error_code = _extract_error_code(body)
    if error_code in INJECTED_ERROR_CODES:
        return "injected"
    if intentional_backpressure:
        return "intentional_backpressure"
    if headers:
        for key, value in headers.items():
            if (
                str(key).lower() == "x-backend-state"
                and str(value).strip().lower() == "starting"
                and status_code == 503
            ):
                return "intentional_backpressure"
    if status_code == 429:
        return "unexpected_429"
    if status_code is not None and 500 <= status_code <= 599:
        return "unexpected_5xx"
    return "other"


class _RowAccumulator:
    __slots__ = ("failures", "latencies", "name", "row_class")

    def __init__(self, name: str, row_class: str) -> None:
        self.name = name
        self.row_class = row_class
        self.latencies: list[float] = []
        self.failures: dict[str, int] = {kind: 0 for kind in FAILURE_KINDS}

    def add(self, elapsed_ms: float, failure_kind: str | None) -> None:
        self.latencies.append(max(0.0, float(elapsed_ms)))
        if failure_kind is not None:
            self.failures[failure_kind] += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "class": self.row_class,
            "count": len(self.latencies),
            "p50_ms": percentile(self.latencies, 50.0),
            "p95_ms": percentile(self.latencies, 95.0),
            "p99_ms": percentile(self.latencies, 99.0),
            "failures": dict(self.failures),
        }


class MetricsCollector:
    """Thread-safe collector emitting exact ``scale-load/1`` JSON.

    Warmup and ramp traffic are excluded from ``phases``. Intentional failure
    counts are kept strictly out of ``load.json`` and exposed only via
    ``to_handoff_dict()`` so the stack runner writes them into ``run.json``.
    """

    def __init__(
        self,
        journey: str,
        *,
        include_burst: bool = True,
        schedule: PhaseSchedule | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if journey not in JOURNEYS:
            raise ValueError(f"unknown journey: {journey!r}")
        self.journey = journey
        self.schedule = schedule or PhaseSchedule.from_env(journey)
        self.include_burst = include_burst and self.schedule.burst_seconds > 0
        self._clock = clock or time.monotonic
        self._started_at: float | None = None
        self._lock = threading.Lock()
        self._rows: dict[str, dict[tuple[str, str], _RowAccumulator]] = {
            "hold": {},
            "burst": {},
        }
        self._series: dict[str, dict[str, list[float]]] = {}
        self._fairness_quiet: list[float] = []
        self._fairness_normal: list[float] = []
        self.intentional_failures: int = 0

    def start(self) -> None:
        with self._lock:
            self._started_at = self._clock()

    def elapsed_seconds(self) -> float:
        if self._started_at is None:
            return 0.0
        return max(0.0, self._clock() - self._started_at)

    def current_phase(self) -> str | None:
        return self.schedule.phase_at(self.elapsed_seconds())

    def in_quiet_window(self) -> bool:
        return self.schedule.in_quiet_window(self.elapsed_seconds())

    def record_request(
        self,
        *,
        name: str,
        request_class: str,
        elapsed_ms: float,
        failure_kind: str | None = None,
        phase: str | None = None,
    ) -> None:
        if request_class not in ROW_CLASSES:
            raise ValueError(f"unknown request class: {request_class!r}")
        if failure_kind is not None and failure_kind not in FAILURE_KINDS:
            raise ValueError(f"unknown failure kind: {failure_kind!r}")
        effective_phase = self.current_phase() if phase is None else phase
        if effective_phase not in RECORDED_PHASES:
            return
        if effective_phase == "burst" and not self.include_burst:
            return
        with self._lock:
            key = (name, request_class)
            bucket = self._rows[effective_phase].get(key)
            if bucket is None:
                bucket = _RowAccumulator(name, request_class)
                self._rows[effective_phase][key] = bucket
            bucket.add(elapsed_ms, failure_kind)

    def record_series(
        self, series_name: str, value_ms: float, *, phase: str | None = None
    ) -> None:
        if series_name not in ("gateway_overhead_ms", "relay_overhead_ms"):
            raise ValueError(f"unknown series: {series_name!r}")
        effective_phase = self.current_phase() if phase is None else phase
        if effective_phase not in RECORDED_PHASES:
            return
        if effective_phase == "burst" and not self.include_burst:
            return
        with self._lock:
            by_phase = self._series.setdefault(series_name, {})
            by_phase.setdefault(effective_phase, []).append(max(0.0, float(value_ms)))

    def record_fairness(self, kind: str, elapsed_ms: float) -> None:
        if kind not in ("quiet", "normal"):
            raise ValueError(f"unknown fairness kind: {kind!r}")
        with self._lock:
            if kind == "quiet":
                self._fairness_quiet.append(max(0.0, float(elapsed_ms)))
            else:
                self._fairness_normal.append(max(0.0, float(elapsed_ms)))

    def record_intentional_failure(self, count: int = 1) -> None:
        if count < 0:
            raise ValueError("intentional failure count must be non-negative")
        with self._lock:
            self.intentional_failures += int(count)

    def to_load_dict(self) -> dict[str, Any]:
        with self._lock:
            phases: dict[str, Any] = {
                "hold": {
                    "requests": [
                        row.to_dict() for _, row in sorted(self._rows["hold"].items())
                    ]
                }
            }
            if self.include_burst:
                phases["burst"] = {
                    "requests": [
                        row.to_dict() for _, row in sorted(self._rows["burst"].items())
                    ]
                }
            out: dict[str, Any] = {
                "schema": LOAD_SCHEMA,
                "journey": self.journey,
                "phases": phases,
            }
            if self._series:
                series_out: dict[str, dict[str, dict[str, Any]]] = {}
                for s_name, by_phase in sorted(self._series.items()):
                    entry: dict[str, dict[str, Any]] = {}
                    for phase in RECORDED_PHASES:
                        samples = by_phase.get(phase)
                        if samples:
                            entry[phase] = {
                                "count": len(samples),
                                "p95_ms": percentile(samples, 95.0),
                            }
                    if entry:
                        series_out[s_name] = entry
                if series_out:
                    out["series"] = series_out
            if self._fairness_quiet or self._fairness_normal:
                out["fairness"] = {
                    "normal_p95_ms": percentile(self._fairness_normal, 95.0),
                    "quiet_p95_ms": percentile(self._fairness_quiet, 95.0),
                }
            return out

    def to_handoff_dict(
        self, *, failed_stop_checks: Sequence[str] = ()
    ) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = {
                "journey": self.journey,
                "intentional_failures": self.intentional_failures,
                "phases": self.schedule.phases_metadata(),
            }
            if failed_stop_checks:
                out["failed_stop_checks"] = [str(c) for c in failed_stop_checks]
            return out

    def write_outputs(
        self,
        load_path: str | pathlib.Path,
        handoff_path: str | pathlib.Path | None = None,
        *,
        failed_stop_checks: Sequence[str] = (),
    ) -> None:
        _write_json_atomic(pathlib.Path(load_path), self.to_load_dict())
        if handoff_path is not None:
            _write_json_atomic(
                pathlib.Path(handoff_path),
                self.to_handoff_dict(failed_stop_checks=failed_stop_checks),
            )


def _write_json_atomic(path: pathlib.Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    tmp.replace(path)


class OrgPool:
    """Thread-safe synthetic org pool loaded from ``seed-manifest.json``."""

    def __init__(self, orgs: Sequence[Mapping[str, Any]], journey: str) -> None:
        if not orgs:
            raise ValueError("seed manifest must contain at least one org")
        self.orgs: list[dict[str, Any]] = [dict(o) for o in orgs]
        self.journey = journey
        self._lock = threading.Lock()
        self._next_slot = 0

    @classmethod
    def from_manifest_file(cls, path: str | pathlib.Path, journey: str) -> OrgPool:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        orgs = data.get("orgs") if isinstance(data, Mapping) else None
        if not isinstance(orgs, list) or not orgs:
            raise ValueError("seed manifest must define a non-empty 'orgs' list")
        return cls(orgs, journey)

    def acquire_slot(self) -> tuple[int, dict[str, Any], str]:
        """Assign ``(slot_index, org_dict, role)`` to a newly spawned virtual user."""
        with self._lock:
            slot = self._next_slot
            self._next_slot += 1
        return self.assign_for_slot(slot)

    def assign_for_slot(self, slot: int) -> tuple[int, dict[str, Any], str]:
        if self.journey == "j4":
            heavy = [o for o in self.orgs if o.get("role") == "heavy"] or [self.orgs[0]]
            normal = [o for o in self.orgs if o.get("role") != "heavy"]
            if not normal:
                normal = self.orgs[1:] if len(self.orgs) > 1 else self.orgs
            normal_slots = JOURNEY_SPECS["j4"].normal_users
            if slot < normal_slots:
                return slot, normal[slot % len(normal)], "normal"
            return slot, heavy[0], "heavy"
        return slot, self.orgs[slot % len(self.orgs)], "standard"


def build_otlp_trace_payload(
    *,
    project_name: str,
    trace_id: str | None = None,
    span_id: str | None = None,
    span_name: str = "scale.llm.completion",
    model_name: str = "gpt-4o-mini",
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Build a valid OTLP/HTTP JSON trace payload accepted by ``fi-collector``."""
    tid = trace_id or uuid.uuid4().hex
    sid = span_id or uuid.uuid4().hex[:16]
    end_ns = time.time_ns() if now_ns is None else int(now_ns)
    start_ns = max(0, end_ns - 25_000_000)
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "project_name", "value": {"stringValue": project_name}},
                        {"key": "project_type", "value": {"stringValue": "observe"}},
                        {
                            "key": "service.name",
                            "value": {"stringValue": "scale-harness"},
                        },
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "scale.locust", "version": "1.0.0"},
                        "spans": [
                            {
                                "traceId": tid,
                                "spanId": sid,
                                "name": span_name,
                                "kind": 1,
                                "startTimeUnixNano": str(start_ns),
                                "endTimeUnixNano": str(end_ns),
                                "attributes": [
                                    {
                                        "key": "fi.span.kind",
                                        "value": {"stringValue": "LLM"},
                                    },
                                    {
                                        "key": "llm.model_name",
                                        "value": {"stringValue": model_name},
                                    },
                                    {
                                        "key": "input.value",
                                        "value": {"stringValue": "scale span probe"},
                                    },
                                    {
                                        "key": "output.value",
                                        "value": {
                                            "stringValue": "echo: scale span probe"
                                        },
                                    },
                                ],
                                "status": {"code": 1},
                            }
                        ],
                    }
                ],
            }
        ]
    }


def bearer_headers(org: Mapping[str, Any]) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {org['access_token']}",
        "Content-Type": "application/json",
    }
    if org.get("organization_id"):
        headers["X-Organization-Id"] = str(org["organization_id"])
    if org.get("workspace_id"):
        headers["X-Workspace-Id"] = str(org["workspace_id"])
    return headers


def api_key_headers(org: Mapping[str, Any]) -> dict[str, str]:
    headers = {
        "X-Api-Key": str(org["api_key"]),
        "X-Secret-Key": str(org["secret_key"]),
        "Content-Type": "application/json",
    }
    if org.get("organization_id"):
        headers["X-Organization-Id"] = str(org["organization_id"])
    if org.get("workspace_id"):
        headers["X-Workspace-Id"] = str(org["workspace_id"])
    return headers


def trainer_headers(
    org: Mapping[str, Any], *, session_id: str | None = None
) -> dict[str, str]:
    headers = {
        "X-API-Key": f"{org['api_key']}:{org['secret_key']}",
        "Content-Type": "application/json",
    }
    if org.get("rl_env_name"):
        headers["X-Deployment"] = str(org["rl_env_name"])
    if session_id:
        headers["X-Session-ID"] = session_id
    return headers


def gateway_headers(org: Mapping[str, Any]) -> dict[str, str]:
    key = org.get("gateway_api_key") or os.getenv("SCALE_GATEWAY_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if org.get("organization_id"):
        headers["X-Organization-Id"] = str(org["organization_id"])
    return headers


class JourneyRuntime:
    """Per-journey runtime state shared by users and Locust lifecycle hooks."""

    def __init__(self, journey: str) -> None:
        self.journey = journey
        self.schedule = PhaseSchedule.from_env(journey)
        self.collector = MetricsCollector(
            journey,
            include_burst=self.schedule.burst_seconds > 0,
            schedule=self.schedule,
        )
        self.org_pool: OrgPool | None = None
        self.target_url: str = ""
        self._lock = threading.Lock()
        self._hooks_installed = False
        self.require_marker = False
        self._marker_verified_for: str | None = None
        self._gateway_marker_verified_for: set[str] = set()
        self.marker_opener: Callable[..., Any] = safe_marker_urlopen
        self._stop_checks: list[Callable[[], str | None]] = []

    def register_stop_check(self, fn: Callable[[], str | None]) -> None:
        with self._lock:
            self._stop_checks.append(fn)

    def run_stop_checks(self) -> list[str]:
        with self._lock:
            checks = list(self._stop_checks)
        failures: list[str] = []
        for fn in checks:
            reason = fn()
            if isinstance(reason, str) and reason.strip():
                failures.append(reason.strip())
        return failures

    def ensure_target_verified(self, target_url: str) -> None:
        safe_base = validate_target_url(target_url)
        if not self.require_marker:
            return
        with self._lock:
            if self._marker_verified_for == safe_base:
                return
        verify_scale_stack_marker(safe_base, opener=self.marker_opener)
        with self._lock:
            self._marker_verified_for = safe_base

    def ensure_gateway_verified(
        self, gateway_url: str, *, headers: Mapping[str, str] | None = None
    ) -> None:
        safe_base = validate_target_url(gateway_url)
        if not self.require_marker:
            return
        with self._lock:
            if safe_base in self._gateway_marker_verified_for:
                return
        verify_scale_gateway_marker(
            safe_base, headers=headers, opener=self.marker_opener
        )
        with self._lock:
            self._gateway_marker_verified_for.add(safe_base)

    def configure(
        self,
        *,
        target_url: str,
        manifest_path: str | pathlib.Path | None = None,
        orgs: Sequence[Mapping[str, Any]] | None = None,
        verify_marker: bool = False,
    ) -> None:
        validated = validate_target_url(target_url)
        if verify_marker:
            self.require_marker = True
            self.ensure_target_verified(validated)
        self.target_url = validated
        if orgs is not None:
            self.org_pool = OrgPool(orgs, self.journey)
        elif manifest_path:
            self.org_pool = OrgPool.from_manifest_file(manifest_path, self.journey)
        self.collector.start()

    def install_locust_hooks(self) -> None:
        with self._lock:
            if self._hooks_installed:
                return
            self._hooks_installed = True

        def _on_test_start(environment: Any, **_kwargs: Any) -> None:
            host = getattr(environment, "host", None) or os.getenv(
                "SCALE_TARGET_URL", DEFAULT_BACKEND_URL
            )
            manifest = os.getenv("SCALE_SEED_MANIFEST", "")
            self.configure(
                target_url=host,
                manifest_path=manifest or None,
                verify_marker=True,
            )

        def _on_test_stop(environment: Any, **_kwargs: Any) -> None:
            failures = self.run_stop_checks()
            if failures:
                print(
                    f"scale_locust mandatory stop check failed ({self.journey}): {', '.join(failures)}",
                    file=sys.stderr,
                )
                if environment is not None:
                    environment.process_exit_code = 1
            load_out = os.getenv("SCALE_LOAD_OUT") or None
            handoff_out = os.getenv("SCALE_HANDOFF_OUT") or None
            try:
                if load_out:
                    self.collector.write_outputs(
                        load_out, handoff_out, failed_stop_checks=failures
                    )
                elif handoff_out and failures:
                    _write_json_atomic(
                        pathlib.Path(handoff_out),
                        self.collector.to_handoff_dict(failed_stop_checks=failures),
                    )
            except OSError as exc:
                print(
                    f"scale_locust output write failed ({self.journey}): {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                raise

        events.test_start.add_listener(_on_test_start)
        events.test_stop.add_listener(_on_test_stop)


class ScaleUserBase(FastHttpUser):
    """Base HTTP user enforcing target safety and recording scale-load/1 metrics."""

    abstract = True
    connection_timeout = 10.0
    network_timeout = 60.0
    max_redirects = 0
    runtime: JourneyRuntime

    def on_start(self) -> None:
        pool = self.runtime.org_pool
        if pool is None:
            manifest = os.getenv("SCALE_SEED_MANIFEST", "")
            if manifest:
                pool = OrgPool.from_manifest_file(manifest, self.runtime.journey)
                self.runtime.org_pool = pool
        if pool is not None:
            self.slot_index, self.org, self.org_role = pool.acquire_slot()
        else:
            self.slot_index, self.org, self.org_role = 0, {}, "standard"

    def request_and_record(
        self,
        method: str,
        path: str,
        *,
        name: str,
        request_class: str,
        base_url: str | None = None,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        intentional_backpressure_check: Callable[[int, bytes, Mapping[str, Any]], bool]
        | None = None,
        series_kind: str | None = None,
        fairness_kind: str | None = None,
    ) -> tuple[int | None, bytes, dict[str, str], float]:
        if base_url is not None:
            safe_base = validate_target_url(base_url)
            if self.runtime.require_marker:
                marker_host = (
                    self.runtime.target_url
                    or getattr(self, "host", "")
                    or os.getenv("SCALE_TARGET_URL", DEFAULT_BACKEND_URL)
                )
                self.runtime.ensure_target_verified(marker_host)
            url = f"{safe_base}/{path.lstrip('/')}"
        else:
            effective_host = (
                getattr(self, "host", "")
                or self.runtime.target_url
                or os.getenv("SCALE_TARGET_URL", DEFAULT_BACKEND_URL)
            )
            validate_target_url(effective_host)
            self.runtime.ensure_target_verified(effective_host)
            url = path if path.startswith("/") else f"/{path}"

        req_kwargs: dict[str, Any] = {
            "name": name,
            "headers": dict(headers or {}),
            "catch_response": True,
            "allow_redirects": False,
        }
        if json_body is not None:
            req_kwargs["json"] = json_body

        started = time.perf_counter()
        status_code: int | None = None
        body_bytes = b""
        resp_headers: dict[str, str] = {}
        phase = self.runtime.collector.current_phase()

        try:
            with self.client.request(method, url, **req_kwargs) as resp:
                status_code = getattr(resp, "status_code", None)
                raw_content = getattr(resp, "content", b"")
                body_bytes = (
                    bytes(raw_content)
                    if isinstance(raw_content, (bytes, bytearray))
                    else str(raw_content).encode("utf-8", errors="replace")
                )
                raw_headers = getattr(resp, "headers", None) or {}
                resp_headers = {str(k): str(v) for k, v in raw_headers.items()}
                intentional = bool(
                    intentional_backpressure_check
                    and status_code is not None
                    and intentional_backpressure_check(
                        status_code, body_bytes, resp_headers
                    )
                )
                failure_kind = classify_failure(
                    status_code,
                    body_bytes,
                    resp_headers,
                    intentional_backpressure=intentional,
                )
                if failure_kind is None or failure_kind in (
                    "injected",
                    "intentional_backpressure",
                ):
                    resp.success()
                else:
                    resp.failure(f"HTTP {status_code} ({failure_kind})")
        except Exception as err:  # noqa: BLE001
            failure_kind = classify_failure(None, b"", {}, exception=err)

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self.runtime.collector.record_request(
            name=name,
            request_class=request_class,
            elapsed_ms=elapsed_ms,
            failure_kind=failure_kind,
            phase=phase,
        )
        if series_kind == "gateway_overhead_ms" and failure_kind is None:
            overhead = compute_gateway_overhead_ms(elapsed_ms, resp_headers)
            if overhead is not None:
                self.runtime.collector.record_series(
                    "gateway_overhead_ms", overhead, phase=phase
                )
        elif series_kind == "relay_overhead_ms" and failure_kind is None:
            overhead = compute_relay_overhead_ms(elapsed_ms, resp_headers)
            if overhead is not None:
                self.runtime.collector.record_series(
                    "relay_overhead_ms", overhead, phase=phase
                )
        if fairness_kind is not None and failure_kind is None:
            self.runtime.collector.record_fairness(fairness_kind, elapsed_ms)

        return status_code, body_bytes, resp_headers, elapsed_ms
