from __future__ import annotations

import random
import re
import shlex
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from types import SimpleNamespace
from typing import Any

import structlog
from django.conf import settings

from .base import (
    SandboxCommand,
    SandboxCommandLogs,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxExecResult,
    SandboxFileNotFoundError,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxPreview,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxProviderRetryableError,
    SandboxProviderUnavailableError,
    SandboxRuntimeProvider,
)
from .command_env import hosted_command_env
from .guest_files import capped_file_head

logger = structlog.get_logger(__name__)

# The guest sizes this log. Stay above hosted_harness_diagnostics' 2 MiB and
# 512 KiB cuts.
_COMMAND_LOG_CEILING_BYTES = 16 * 1024 * 1024
# Time to move a whole ceiling's base64 out of the guest; a caller may allow more.
_COMMAND_LOG_READ_TIMEOUT_SECONDS = 60
_COMMAND_LOG_OVER_CEILING = (
    f"[command log exceeded the {_COMMAND_LOG_CEILING_BYTES >> 20} MiB read ceiling]"
)
# An exit status is a few digits.
_EXIT_FILE_CAP_BYTES = 32


_ACTIVE_SANDBOX_LOCK = threading.Lock()
_ACTIVE_SANDBOX_SLOTS: set[str] = set()


def _platform_concurrency_cap() -> int:
    raw = getattr(settings, "ALK_HOSTED_SANDBOX_MAX_CONCURRENT", 0)
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _reserve_platform_slot(slot_id: str) -> bool:
    cap = _platform_concurrency_cap()
    if cap <= 0:
        return False
    with _ACTIVE_SANDBOX_LOCK:
        if len(_ACTIVE_SANDBOX_SLOTS) >= cap:
            raise SandboxProviderRetryableError(
                f"E2B platform concurrency cap reached ({cap})",
                status_code=429,
            )
        _ACTIVE_SANDBOX_SLOTS.add(slot_id)
    return True


def _rekey_platform_slot(old_id: str, new_id: str) -> None:
    if not new_id or old_id == new_id:
        return
    with _ACTIVE_SANDBOX_LOCK:
        if old_id in _ACTIVE_SANDBOX_SLOTS:
            _ACTIVE_SANDBOX_SLOTS.discard(old_id)
            _ACTIVE_SANDBOX_SLOTS.add(new_id)


def _release_platform_slot(slot_id: str) -> None:
    if not slot_id:
        return
    with _ACTIVE_SANDBOX_LOCK:
        _ACTIVE_SANDBOX_SLOTS.discard(slot_id)


def _extract_retry_after(exc: Exception) -> float | None:
    raw = getattr(exc, "retry_after", None)
    if raw is None:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None)
        if headers and hasattr(headers, "get"):
            raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _translate_error(exc: Exception) -> SandboxProviderError | None:
    from e2b import FileNotFoundException, SandboxException, SandboxNotFoundException

    status_code = getattr(exc, "status_code", None)
    if isinstance(exc, SandboxNotFoundException):
        return SandboxNotFoundError(str(exc), status_code=status_code)
    if isinstance(exc, FileNotFoundException):
        return SandboxFileNotFoundError(str(exc), status_code=status_code)
    is_rate_limited = type(exc).__name__ == "RateLimitException" or status_code == 429
    is_server_error = isinstance(status_code, int) and 500 <= status_code < 600
    if is_rate_limited or is_server_error:
        return SandboxProviderRetryableError(
            str(exc),
            status_code=status_code if isinstance(status_code, int) else 429,
            retry_after=_extract_retry_after(exc),
        )
    if isinstance(exc, SandboxException):
        return SandboxProviderError(str(exc), status_code=status_code)
    return None


def _retry_delay_seconds(attempt: int, retry_after: float | None) -> float:
    base = float(getattr(settings, "ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS", 0.5))
    cap = float(getattr(settings, "ALK_HOSTED_SANDBOX_RETRY_MAX_SECONDS", 15.0))
    if retry_after is not None:
        return min(cap, max(0.0, retry_after))
    if base <= 0:
        return 0.0
    backoff = min(cap, base * (2.0**attempt))
    return float(backoff * random.uniform(0.5, 1.5))


def _call(operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    attempts = max(
        1, int(getattr(settings, "ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS", 4) or 1)
    )
    for attempt in range(attempts):
        try:
            return operation(*args, **kwargs)
        except Exception as exc:
            translated = _translate_error(exc)
            if translated is None:
                raise
            if (
                isinstance(translated, SandboxProviderRetryableError)
                and attempt + 1 < attempts
            ):
                delay = _retry_delay_seconds(attempt, translated.retry_after)
                logger.warning(
                    "e2b.retryable_error",
                    attempt=attempt + 1,
                    max_attempts=attempts,
                    status_code=translated.status_code,
                    delay_seconds=round(delay, 3),
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            raise translated from exc


class E2BFilesystem:
    def __init__(self, sandbox: Any, os_user: str) -> None:
        self._sandbox = sandbox
        self._os_user = os_user

    def upload_file(self, data: bytes, path: str) -> None:
        _call(self._sandbox.files.write, path, data, user=self._os_user)

    def download_file(self, path: str, timeout: int | None = None) -> bytes:
        try:
            body = self._sandbox.files.read(
                path, format="bytes", request_timeout=timeout, user=self._os_user
            )
        except Exception as exc:
            if _is_file_not_found(exc):
                raise SandboxFileNotFoundError(str(exc)) from exc
            translated = _translate_error(exc)
            if translated is None:
                raise
            raise translated from exc
        return bytes(body)

    def download_file_stream(
        self, path: str, timeout: int | None = None
    ) -> Iterator[bytes]:
        # Translated as download_file does, whether the read fails as it opens or
        # part way, so a missing file reads as missing here too.
        try:
            with self._sandbox.files.read(
                path, format="stream", request_timeout=timeout, user=self._os_user
            ) as reader:
                yield from reader
        except Exception as exc:
            if _is_file_not_found(exc):
                raise SandboxFileNotFoundError(str(exc)) from exc
            translated = _translate_error(exc)
            if translated is None:
                raise
            raise translated from exc


class E2BProcess:
    _COMMAND_DIR = "/run/futureagi/provider-commands"
    # An ALK image whose harness can run each customer process as its own OS user has this.
    _ISOLATION_MARKER = "/opt/alk/process-isolation"
    # What that harness holds: start a declared user, then stop and remove what it owns.
    _ISOLATION_CAPABILITIES = "+chown,+dac_override,+fowner,+kill,+setgid,+setuid"
    # Atomic no-follow exit-file writer: walks parent directories with O_NOFOLLOW,
    # creates a fresh 0600 file, transfers ownership on the open fd, then replaces
    # the exit path via renameat so a guest-planted link is never followed.
    _WRITE_EXIT_FILE_SCRIPT = "\n".join(
        (
            "import os, pwd, secrets, sys",
            "path, code, user = sys.argv[1], sys.argv[2], sys.argv[3]",
            'parts = [p for p in path.split("/") if p]',
            'if not path.startswith("/") or not parts:',
            '    raise ValueError("invalid exit path")',
            'if any(p in (".", "..") for p in parts):',
            '    raise ValueError("invalid exit path")',
            "name = parts.pop()",
            "dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW",
            'dfd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)',
            "try:",
            "    for p in parts:",
            "        nxt = os.open(p, dflags, dir_fd=dfd)",
            "        os.close(dfd)",
            "        dfd = nxt",
            '    tmp = f".{name}.{secrets.token_hex(8)}.tmp"',
            "    fflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW",
            "    fd = os.open(tmp, fflags, 0o600, dir_fd=dfd)",
            "    replaced = False",
            "    try:",
            "        try:",
            "            os.fchmod(fd, 0o600)",
            "            data = code.encode()",
            "            while data:",
            "                written = os.write(fd, data)",
            "                if written <= 0:",
            '                    raise OSError("short write")',
            "                data = data[written:]",
            "            if os.geteuid() == 0:",
            "                pw = pwd.getpwnam(user)",
            "                os.fchown(fd, pw.pw_uid, pw.pw_gid)",
            "        finally:",
            "            os.close(fd)",
            "        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)",
            "        replaced = True",
            "    finally:",
            "        if not replaced:",
            "            try:",
            "                os.unlink(tmp, dir_fd=dfd)",
            "            except OSError:",
            "                pass",
            "finally:",
            "    os.close(dfd)",
        )
    )

    def __init__(self, sandbox: Any, os_user: str) -> None:
        self._sandbox = sandbox
        self._os_user = os_user

    def exec(
        self,
        command: str,
        *,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
    ) -> SandboxExecResult:
        marker = f"__FUTUREAGI_EXIT_{uuid.uuid4().hex}__"
        wrapped = (
            f"set +e; ( {command} ); _futureagi_code=$?; "
            f"printf '\\n{marker}%s\\n' \"$_futureagi_code\"; exit 0"
        )
        result = _call(
            self._sandbox.commands.run,
            wrapped,
            timeout=timeout or 60,
            envs=hosted_command_env(env),
            user=self._os_user,
        )
        stdout = str(getattr(result, "stdout", "") or "")
        stderr = str(getattr(result, "stderr", "") or "")
        exit_code = 1
        cleaned: list[str] = []
        for line in stdout.splitlines():
            if line.startswith(marker):
                try:
                    exit_code = int(line.removeprefix(marker))
                except ValueError:
                    exit_code = 1
            else:
                cleaned.append(line)
        clean_stdout = "\n".join(cleaned)
        return SandboxExecResult(
            exit_code=exit_code,
            result="\n".join(part for part in (clean_stdout, stderr) if part),
            stdout=clean_stdout,
            stderr=stderr,
        )

    def create_session(self, _session_id: str) -> None:
        return None

    def execute_session_command(
        self, _session_id: str, request: SandboxCommandRequest
    ) -> SandboxCommand:
        if not request.run_async:
            if request.require_isolation:
                raise SandboxIsolationUnavailable(
                    "synchronous session commands cannot isolate"
                )
            result = self.exec(request.command, env=request.env)
            return SandboxCommand(
                cmd_id=uuid.uuid4().hex,
                exit_code=result.exit_code,
                status="finished",
            )
        command_token = uuid.uuid4().hex
        log_path = f"{self._COMMAND_DIR}/{command_token}.log"
        exit_path = f"{self._COMMAND_DIR}/{command_token}.exit"
        isolate = False
        if request.steps:
            isolate = self.exec(f"test -f {self._ISOLATION_MARKER}").exit_code == 0
            if not isolate:
                if request.require_isolation:
                    raise SandboxIsolationUnavailable("isolation marker missing")
                # An image the platform expects to isolate: one without the marker is a pin moved back.
                logger.warning(
                    "hosted_isolation_marker_missing",
                    sandbox_id=getattr(self._sandbox, "sandbox_id", None),
                )
        if isolate:
            wrapped = self._isolated_command(request.steps, log_path, exit_path)
            user = "root"
        else:
            wrapped = (
                f"mkdir -p {shlex.quote(self._COMMAND_DIR)}; set +e; "
                f"( {request.command} ) > {shlex.quote(log_path)} 2>&1; "
                "_futureagi_code=$?; "
                f"printf '%s' \"$_futureagi_code\" > {shlex.quote(exit_path)}; "
                'exit "$_futureagi_code"'
            )
            user = self._os_user
        handle = _call(
            self._sandbox.commands.run,
            wrapped,
            background=True,
            timeout=0,
            envs=hosted_command_env(request.env),
            user=user,
        )
        return SandboxCommand(cmd_id=f"{handle.pid}:{command_token}", status="running")

    @classmethod
    def _write_exit_file_command(cls, exit_path: str, os_user: str) -> str:
        return (
            f"python3 -I -c {shlex.quote(cls._WRITE_EXIT_FILE_SCRIPT)} "
            f'{shlex.quote(exit_path)} "$_futureagi_code" {shlex.quote(os_user)}'
        )

    def _isolated_command(
        self, steps: Sequence[SandboxCommandStep], log_path: str, exit_path: str
    ) -> str:
        """The root shell of an isolated session. It only wraps each step: every step
        runs as the sandbox user, and only a harness step holds the capabilities and
        asks for isolation. Root locks /work down first, since it can hold files a
        declared user owns, and writes the exit file without following links, so a
        step that could not even start still ends with its code."""
        name = self._os_user
        user = shlex.quote(name)
        caps = self._ISOLATION_CAPABILITIES

        def drop(step: SandboxCommandStep) -> str:
            grant = (
                f"--inh-caps={caps} --ambient-caps={caps} "
                if step.harness
                else "--inh-caps=-all --ambient-caps=-all "
            )
            step_env = dict(step.env)
            if step.harness:
                step_env.setdefault("ALK_PROCESS_ISOLATION", "required")
            extra = "".join(
                f" {env_key}={shlex.quote(str(env_val))}"
                for env_key, env_val in step_env.items()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(env_key))
            )
            return (
                f"setpriv --reuid={user} --regid={user} --init-groups {grant}-- "
                f"env HOME=/home/{name} USER={name} LOGNAME={name}{extra} "
                f"sh -c {shlex.quote(f'umask 077; {step.command}')}"
            )

        chain = " && ".join(drop(step) for step in steps)
        log = shlex.quote(log_path)
        write_exit = self._write_exit_file_command(exit_path, name)
        return (
            f"install -d -m 0700 -o {user} -g {user} {shlex.quote(self._COMMAND_DIR)} && "
            f"install -m 0600 -o {user} -g {user} /dev/null {log}; set +e; "
            f"( chmod -R go-rwx /work && chmod 0711 /work && {chain} ) >> {log} 2>&1; "
            "_futureagi_code=$?; "
            f"{write_exit}; "
            'exit "$_futureagi_code"'
        )

    @staticmethod
    def _command_parts(command_id: str) -> tuple[int, str]:
        pid, separator, token = str(command_id).partition(":")
        if not separator or not token:
            raise ValueError("invalid E2B command identifier")
        return int(pid), token

    def get_session_command(
        self,
        _session_id: str,
        command_id: str,
        request_timeout: int | None = None,
    ) -> SandboxCommand:
        pid, token = self._command_parts(command_id)
        exit_path = f"{self._COMMAND_DIR}/{token}.exit"
        try:
            # Capped, as the guest can write it; through this adapter's exec, so the
            # read runs as the sandbox user, in the caller's time or exec's 60 s.
            body = capped_file_head(
                SimpleNamespace(process=self),
                exit_path,
                request_timeout or 60,
                _EXIT_FILE_CAP_BYTES,
            )
        except SandboxFileNotFoundError:
            pass
        else:
            if body is None:
                # No exit status is this long: it fails as a malformed marker does.
                raise ValueError(f"E2B command {command_id!r} exit marker is too long")
            return SandboxCommand(
                cmd_id=command_id,
                exit_code=int(body.decode("utf-8", errors="replace").strip()),
                status="finished",
            )
        processes = _call(self._sandbox.commands.list, request_timeout=request_timeout)
        running = any(int(getattr(process, "pid", -1)) == pid for process in processes)
        if not running:
            raise SandboxProviderError(
                f"E2B command {command_id!r} disappeared without an exit marker"
            )
        return SandboxCommand(
            cmd_id=command_id,
            exit_code=None,
            status="running",
        )

    def get_session_command_logs(
        self,
        _session_id: str,
        command_id: str,
        request_timeout: int | None = None,
    ) -> SandboxCommandLogs:
        _, token = self._command_parts(command_id)
        log_path = f"{self._COMMAND_DIR}/{token}.log"
        try:
            # Through this adapter's exec, so the read runs as the sandbox user.
            body = capped_file_head(
                SimpleNamespace(process=self),
                log_path,
                max(request_timeout or 0, _COMMAND_LOG_READ_TIMEOUT_SECONDS),
                _COMMAND_LOG_CEILING_BYTES,
            )
        except SandboxFileNotFoundError:
            body = b""
        if body is None:
            # Nothing of it: a cut could end inside a secret redaction then misses.
            return SandboxCommandLogs(output=_COMMAND_LOG_OVER_CEILING)
        # UTF-8 with invalid bytes replaced, as E2B's text read gave a UTF-8 file.
        return SandboxCommandLogs(output=body.decode("utf-8", errors="replace"))


class E2BSandbox:
    def __init__(self, sandbox: Any, os_user: str) -> None:
        self._sandbox = sandbox
        self.id = str(sandbox.sandbox_id)
        self.traffic_access_token = str(
            getattr(sandbox, "traffic_access_token", "") or ""
        )
        self.fs = E2BFilesystem(sandbox, os_user)
        self.process = E2BProcess(sandbox, os_user)

    def delete(self) -> None:
        _call(self._sandbox.kill)


class E2BSandboxRuntimeProvider(SandboxRuntimeProvider):
    name = "e2b"
    max_egress_domains = None
    supports_adjustments = True
    supports_public_ingress = True

    def renew_ttl(self, sandbox: E2BSandbox, ttl_seconds: int) -> None:
        self.validate_requested_resources(*self.configured_resources(), ttl_seconds)
        _call(sandbox._sandbox.set_timeout, ttl_seconds)

    def __init__(self) -> None:
        # Every method below imports `e2b` lazily; check it once here so a
        # backend image without the optional `sandbox` extra fails with a
        # typed, non-retryable error instead of a ModuleNotFoundError mid-job.
        try:
            import e2b  # noqa: F401
        except ImportError as exc:
            raise SandboxProviderUnavailableError("E2B", "e2b") from exc

        self.api_key = str(getattr(settings, "E2B_API_KEY", "") or "")
        self.runtime_name = str(
            getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""
        )
        self.runtime_digest = str(
            getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""
        )
        if not self.api_key or not self.runtime_name or not self.runtime_digest:
            raise SandboxProviderConfigurationError(
                "E2B_API_KEY, ALK_E2B_TEMPLATE_REFERENCE, and "
                "ALK_E2B_TEMPLATE_BUILD_ID are required"
            )
        if not self.runtime_name.endswith(f":{self.runtime_digest}"):
            raise SandboxProviderConfigurationError(
                "ALK_E2B_TEMPLATE_REFERENCE must pin ALK_E2B_TEMPLATE_BUILD_ID"
            )
        self.template_reference = self.runtime_name
        self.desktop_template_reference = (
            str(getattr(settings, "ALK_E2B_DESKTOP_TEMPLATE_REFERENCE", "") or "")
            or self.template_reference
        )
        (
            self.template_cpu_units,
            self.template_memory_mb,
            self.template_disk_gb,
        ) = self.configured_resources()

    @staticmethod
    def configured_resources() -> tuple[int, int, int]:
        return (
            int(getattr(settings, "ALK_E2B_TEMPLATE_CPU_UNITS", 4)),
            int(getattr(settings, "ALK_E2B_TEMPLATE_MEMORY_MB", 8192)),
            int(getattr(settings, "ALK_E2B_TEMPLATE_DISK_GB", 10)),
        )

    @classmethod
    def validate_requested_resources(
        cls,
        cpu_units: int,
        memory_mb: int,
        disk_gb: int,
        ttl_seconds: int | None = None,
    ) -> None:
        template_cpu_units, template_memory_mb, template_disk_gb = (
            cls.configured_resources()
        )
        template_name = str(getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or "")
        if (
            cpu_units > template_cpu_units
            or memory_mb > template_memory_mb
            or disk_gb > template_disk_gb
        ):
            raise SandboxProviderConfigurationError(
                f"E2B template {template_name!r} provides "
                f"{template_cpu_units} vCPU/{template_memory_mb} MiB/{template_disk_gb} GiB, "
                f"but the job requires {cpu_units} vCPU/{memory_mb} MiB/{disk_gb} GiB"
            )
        max_ttl_seconds = int(getattr(settings, "ALK_E2B_MAX_TTL_SECONDS", 0))
        if max_ttl_seconds <= 0:
            raise SandboxProviderConfigurationError(
                "ALK_E2B_MAX_TTL_SECONDS must match the selected E2B plan limit"
            )
        if ttl_seconds is not None and ttl_seconds > max_ttl_seconds:
            raise SandboxProviderConfigurationError(
                f"E2B is configured for at most {max_ttl_seconds} seconds of continuous "
                f"runtime, but the job requires a {ttl_seconds}-second sandbox lifetime"
            )

    def template_reference_for_needs(
        self, environment_needs: list[str] | tuple[str, ...] | set[str] | str | None
    ) -> str:
        """Select the E2B desktop template when ``desktop`` is requested (P1-7)."""
        if isinstance(environment_needs, str):
            needs = {
                part.strip().lower()
                for part in environment_needs.split(",")
                if part.strip()
            }
        else:
            needs = {str(n).strip().lower() for n in (environment_needs or ())}
        if "desktop" in needs:
            return self.desktop_template_reference
        return self.template_reference

    def create(self, spec: SandboxLaunchSpec, *, timeout: int) -> E2BSandbox:
        from e2b import Sandbox

        self.validate_requested_resources(
            spec.cpu_units,
            spec.memory_mb,
            spec.disk_gb,
            spec.ttl_seconds,
        )
        network: dict[str, Any] = {"allow_public_traffic": False}
        allow_out = [*spec.allowed_domains, *spec.allowed_cidrs]
        if not spec.unrestricted_egress:
            network["deny_out"] = ["0.0.0.0/0"]
            if allow_out:
                network["allow_out"] = allow_out
        needs_template = self.template_reference_for_needs(
            (spec.labels or {}).get("environment_needs")
        )
        template = (
            spec.runtime_name
            if spec.runtime_name and spec.runtime_name != self.template_reference
            else needs_template
        )
        pending_slot = f"pending-{uuid.uuid4().hex}"
        reserved = _reserve_platform_slot(pending_slot)
        try:
            sandbox = _call(
                Sandbox.create,
                template=template,
                timeout=spec.ttl_seconds,
                secure=True,
                allow_internet_access=True,
                network=network,
                metadata=spec.labels,
                api_key=self.api_key,
                request_timeout=timeout,
            )
        except Exception:
            if reserved:
                _release_platform_slot(pending_slot)
            raise
        sandbox_id = str(getattr(sandbox, "sandbox_id", "") or "")
        if reserved:
            _rekey_platform_slot(pending_slot, sandbox_id)
        try:
            initialized = _call(
                sandbox.commands.run,
                "install -d -o svc-control -g svc-control -m 0700 "
                "/run/futureagi /run/user/2000 && "
                "rm -f /usr/local/bin/python && "
                "printf '#!/bin/sh\\nexec /opt/alk-venv/bin/python \"$@\"\\n' "
                "> /usr/local/bin/python && chmod 0755 /usr/local/bin/python && "
                "ln -sfn /opt/alk-venv/bin/pip /usr/local/bin/pip && "
                "if [ -x /opt/alk-venv/bin/uv ]; then "
                "ln -sfn /opt/alk-venv/bin/uv /usr/local/bin/uv; fi && "
                "if [ -x /opt/alk-venv/bin/uvx ]; then "
                "ln -sfn /opt/alk-venv/bin/uvx /usr/local/bin/uvx; fi && "
                "test -x /usr/local/bin/uv && test -x /usr/local/bin/uvx",
                timeout=min(timeout, 60),
                envs=hosted_command_env(),
                user="root",
            )
            if getattr(initialized, "exit_code", None) != 0:
                raise SandboxProviderError(
                    "E2B sandbox runtime initialization failed",
                    status_code=502,
                )
        except Exception:
            if reserved:
                _release_platform_slot(sandbox_id or pending_slot)
            try:
                _call(sandbox.kill)
            except Exception:
                pass
            raise
        return E2BSandbox(sandbox, spec.os_user)

    def get(self, sandbox_id: str, *, request_timeout: int | None = None) -> E2BSandbox:
        from e2b import Sandbox

        sandbox = _call(
            Sandbox.connect,
            sandbox_id,
            api_key=self.api_key,
            request_timeout=request_timeout,
        )
        return E2BSandbox(
            sandbox,
            str(getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control")),
        )

    def delete(self, sandbox: E2BSandbox, *, timeout: int, wait: bool) -> bool:
        del timeout, wait
        try:
            return bool(_call(sandbox._sandbox.kill))
        finally:
            _release_platform_slot(str(getattr(sandbox, "id", "") or ""))

    def create_preview_url(
        self, sandbox: E2BSandbox, port: int, *, expires_in_seconds: int
    ) -> SandboxPreview:
        del expires_in_seconds
        host = str(_call(sandbox._sandbox.get_host, port) or "").strip()
        if not host or not sandbox.traffic_access_token:
            raise SandboxProviderError(
                "E2B sandbox did not return a traffic access token for its public host",
                status_code=502,
            )
        return SandboxPreview(
            url=f"https://{host}",
            headers={"E2B-Traffic-Access-Token": sandbox.traffic_access_token},
        )


def _is_file_not_found(exc: Exception) -> bool:
    from e2b import FileNotFoundException

    return isinstance(exc, FileNotFoundException)
