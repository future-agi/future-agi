"""Bounded subprocess executor for Jinja2 prompt template rendering.

Uses pre-warmed one-shot ``subprocess.Popen([sys.executable, "-I", ...])``
children (safe inside daemonic Celery workers, Temporal workers, and Gunicorn)
with address-space (``RLIMIT_AS``), CPU (``RLIMIT_CPU``), stdout byte cap, and
wall-clock timeout enforcement. Every worker handles at most one render so
memory never accumulates across requests.
"""

from __future__ import annotations

import atexit
import datetime
import decimal
import json
import math
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from typing import Any

from jinja2 import TemplateSyntaxError

from model_hub.utils.prompt_sandbox import (
    DEFAULT_MAX_JINJA_RENDER_CHARS,
    PromptRenderLimitError,
    SecurityError,
)

DEFAULT_RENDER_TIMEOUT_SECONDS = 2.0
DEFAULT_RENDER_MAX_MEMORY_BYTES = 256 * 1024 * 1024
DEFAULT_STANDBY_WORKERS = 2

_WORKER_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "_template_render_worker.py"
)


class NonSerializableContextError(TypeError):
    """Raised when a caller passes an internal non-JSON-normalizable object."""


def _encode_value(value: Any) -> Any:
    """Normalize JSON-adjacent production types into our tagged wire format."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        # Preserve raw JSON text for JsonStr subclasses (which subclass str).
        raw = getattr(value, "_raw", None)
        if isinstance(raw, str):
            return raw
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value) if value.is_finite() else str(value)
    if isinstance(value, tuple):
        if type(value) is not tuple:
            raise NonSerializableContextError(type(value).__name__)
        return {"__t__": [_encode_value(item) for item in value]}
    if isinstance(value, list):
        if type(value) is not list:
            raise NonSerializableContextError(type(value).__name__)
        return [_encode_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_encode_value(item) for item in value]
    if isinstance(value, dict):
        if type(value) is not dict:
            raise NonSerializableContextError(type(value).__name__)
        encoded = {str(k): _encode_value(v) for k, v in value.items()}
        if len(encoded) == 1 and ("__t__" in encoded or "__d__" in encoded):
            return {"__d__": encoded}
        return encoded
    raise NonSerializableContextError(type(value).__name__)


def normalize_variables_for_worker(variables: dict[str, Any]) -> dict[str, Any]:
    return {str(k): _encode_value(v) for k, v in variables.items()}


def _worker_env() -> dict[str, str]:
    env = {
        "MALLOC_ARENA_MAX": "2",
        "PYTHONHASHSEED": "0",
        "LANG": "C.UTF-8",
    }
    if "PATH" in os.environ:
        env["PATH"] = os.environ["PATH"]
    return env


def _spawn_worker() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-I", _WORKER_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        start_new_session=True,
        env=_worker_env(),
    )


def _terminate_worker(proc: subprocess.Popen[bytes]) -> None:
    try:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                proc.kill()
        proc.wait(timeout=2.0)
    except Exception:  # noqa: BLE001 - best-effort cleanup
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


class _StandbyWorkerPool:
    """Small pool of pre-warmed 1-shot worker subprocesses, recycled per task."""

    def __init__(self, size: int = DEFAULT_STANDBY_WORKERS) -> None:
        self._size = max(0, size)
        self._lock = threading.Lock()
        self._idle: deque[subprocess.Popen[bytes]] = deque()
        self._closed = False
        atexit.register(self.close)

    def acquire(self) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] | None = None
        with self._lock:
            while self._idle:
                candidate = self._idle.popleft()
                if candidate.poll() is None:
                    proc = candidate
                    break
                _terminate_worker(candidate)
        if proc is None:
            proc = _spawn_worker()
        self._replenish_async()
        return proc

    def _replenish_async(self) -> None:
        if self._size <= 0 or self._closed:
            return
        with self._lock:
            if len(self._idle) >= self._size or self._closed:
                return
        thread = threading.Thread(target=self._fill_one, daemon=True)
        thread.start()

    def _fill_one(self) -> None:
        with self._lock:
            if self._closed or len(self._idle) >= self._size:
                return
        try:
            proc = _spawn_worker()
        except OSError:
            return
        with self._lock:
            if self._closed or len(self._idle) >= self._size:
                _terminate_worker(proc)
                return
            self._idle.append(proc)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pending = list(self._idle)
            self._idle.clear()
        for proc in pending:
            _terminate_worker(proc)


_POOL = _StandbyWorkerPool()


def _communicate_bounded(
    proc: subprocess.Popen[bytes],
    payload: bytes,
    *,
    timeout_seconds: float,
    max_output_bytes: int,
) -> bytes:
    deadline = time.monotonic() + timeout_seconds
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(payload)
        proc.stdin.flush()
    except BrokenPipeError:
        pass
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass

    stdout_fd = proc.stdout.fileno()
    os.set_blocking(stdout_fd, False)
    chunks: list[bytes] = []
    total = 0

    with selectors.DefaultSelector() as sel:
        sel.register(stdout_fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("template render timed out")
            events = sel.select(timeout=remaining)
            if not events:
                raise TimeoutError("template render timed out")
            try:
                chunk = os.read(stdout_fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                break
            total += len(chunk)
            if total > max_output_bytes:
                raise PromptRenderLimitError()
            chunks.append(chunk)

    remaining = max(0.05, deadline - time.monotonic())
    rc = proc.wait(timeout=remaining)
    if rc != 0:
        raise PromptRenderLimitError()
    return b"".join(chunks)


def _configured_timeout() -> float:
    raw = os.getenv("PROMPT_RENDER_TIMEOUT_SECONDS")
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_RENDER_TIMEOUT_SECONDS


def _configured_memory_bytes() -> int:
    raw = os.getenv("PROMPT_RENDER_MAX_MEMORY_BYTES")
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_RENDER_MAX_MEMORY_BYTES


def render_jinja_bounded(
    template_str: str,
    variables: dict[str, Any],
    *,
    max_render_chars: int = DEFAULT_MAX_JINJA_RENDER_CHARS,
    timeout_seconds: float | None = None,
    max_memory_bytes: int | None = None,
) -> str:
    """Render a Jinja2 template in an isolated, bounded 1-shot worker subprocess."""
    encoded_vars = normalize_variables_for_worker(variables)
    eff_timeout = _configured_timeout() if timeout_seconds is None else timeout_seconds
    eff_mem = (
        _configured_memory_bytes() if max_memory_bytes is None else max_memory_bytes
    )
    max_cpu = max(2, math.ceil(eff_timeout) + 1)
    max_output_bytes = max_render_chars * 4 + 65536

    request_bytes = json.dumps(
        {
            "template": template_str,
            "variables": encoded_vars,
            "max_render_chars": max_render_chars,
            "max_memory_bytes": eff_mem,
            "max_cpu_seconds": max_cpu,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    proc = _POOL.acquire()
    try:
        raw_out = _communicate_bounded(
            proc,
            request_bytes,
            timeout_seconds=eff_timeout,
            max_output_bytes=max_output_bytes,
        )
    except PromptRenderLimitError:
        _terminate_worker(proc)
        raise PromptRenderLimitError(max_render_chars) from None
    except (TimeoutError, subprocess.TimeoutExpired, OSError):
        _terminate_worker(proc)
        raise PromptRenderLimitError(max_render_chars) from None
    finally:
        _terminate_worker(proc)

    try:
        resp = json.loads(raw_out.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PromptRenderLimitError(max_render_chars) from None

    if resp.get("ok") is True and isinstance(resp.get("rendered"), str):
        return resp["rendered"]

    err = resp.get("error")
    if err == "security":
        raise SecurityError("Operation is not permitted in prompt templates.")
    if err == "syntax":
        raise TemplateSyntaxError("Invalid template syntax.", 1)
    raise PromptRenderLimitError(max_render_chars)
