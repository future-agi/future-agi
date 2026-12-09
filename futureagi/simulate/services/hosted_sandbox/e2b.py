from __future__ import annotations

import re
import shlex
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from typing import Any

import structlog
from django.conf import settings

from .base import (
    SandboxCommand,
    SandboxCommandLogs,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxExecResult,
    SandboxFileNotFoundError,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxPreview,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxProviderUnavailableError,
    SandboxRuntimeProvider,
)
from .command_env import hosted_command_env

logger = structlog.get_logger(__name__)


def _translate_error(exc: Exception) -> SandboxProviderError | None:
    from e2b import FileNotFoundException, SandboxException, SandboxNotFoundException

    status_code = getattr(exc, "status_code", None)
    if isinstance(exc, SandboxNotFoundException):
        return SandboxNotFoundError(str(exc), status_code=status_code)
    if isinstance(exc, FileNotFoundException):
        return SandboxFileNotFoundError(str(exc), status_code=status_code)
    if isinstance(exc, SandboxException):
        return SandboxProviderError(str(exc), status_code=status_code)
    return None


def _call(operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return operation(*args, **kwargs)
    except Exception as exc:
        translated = _translate_error(exc)
        if translated is None:
            raise
        raise translated from exc


def _command_words(process: Any) -> list[str]:
    """A listed process's command line, as its words."""
    words = (getattr(process, "cmd", None), *(getattr(process, "args", None) or ()))
    return [str(word or "") for word in words]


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
    # Where a background command's wrapper writes its exit code, named by its token.
    _EXIT_PATH = re.compile(re.escape(_COMMAND_DIR) + r"/([0-9a-f]{32})\.exit")
    _EXIT_NAME = re.compile(r"[0-9a-f]{32}\.exit")
    # An ALK image whose harness can run each customer process as its own OS user has this.
    _ISOLATION_MARKER = "/opt/alk/process-isolation"
    # What that harness holds: start a declared user, then stop and remove what it owns.
    _ISOLATION_CAPABILITIES = "+chown,+dac_override,+fowner,+kill,+setgid,+setuid"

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
            result = self.exec(request.command, env=request.env)
            return SandboxCommand(
                cmd_id=uuid.uuid4().hex,
                exit_code=result.exit_code,
                status="finished",
            )
        command_token = (request.recovery_token or uuid.uuid4()).hex
        log_path = f"{self._COMMAND_DIR}/{command_token}.log"
        exit_path = f"{self._COMMAND_DIR}/{command_token}.exit"
        isolate = False
        if request.steps:
            try:
                probe = self.exec(f"test -f {self._ISOLATION_MARKER}")
            except Exception as exc:
                # The entrypoint itself was never sent, so nothing started.
                raise SandboxCommandNotSentError(
                    "isolation probe failed before the command was sent",
                    status_code=getattr(exc, "status_code", None),
                ) from exc
            isolate = probe.exit_code == 0
            if not isolate:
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

    def _isolated_command(
        self, steps: Sequence[SandboxCommandStep], log_path: str, exit_path: str
    ) -> str:
        """The root shell of an isolated session. It only wraps each step: every step runs as the
        sandbox user, and only a harness step holds the capabilities and asks for isolation. Root
        locks /work down first, since it can hold files a declared user owns, and writes the exit
        file, so a step that could not even start still ends with its code."""
        name = self._os_user
        user = shlex.quote(name)
        caps = self._ISOLATION_CAPABILITIES

        def drop(step: SandboxCommandStep) -> str:
            grant = (
                f"--inh-caps={caps} --ambient-caps={caps} "
                if step.harness
                else "--inh-caps=-all --ambient-caps=-all "
            )
            required = " ALK_PROCESS_ISOLATION=required" if step.harness else ""
            return (
                f"setpriv --reuid={user} --regid={user} --init-groups {grant}-- "
                f"env HOME=/home/{name} USER={name} LOGNAME={name}{required} "
                f"sh -c {shlex.quote(f'umask 077; {step.command}')}"
            )

        chain = " && ".join(drop(step) for step in steps)
        log, exit_file = shlex.quote(log_path), shlex.quote(exit_path)
        return (
            f"install -d -m 0700 -o {user} -g {user} {shlex.quote(self._COMMAND_DIR)} && "
            f"install -m 0600 -o {user} -g {user} /dev/null {log}; set +e; "
            f"( chmod -R go-rwx /work && chmod 0711 /work && {chain} ) >> {log} 2>&1; "
            "_futureagi_code=$?; "
            f"printf '%s' \"$_futureagi_code\" > {exit_file}; "
            f"chown {user}:{user} {exit_file}; "
            'exit "$_futureagi_code"'
        )

    def recover_command_id(
        self,
        _session_id: str,
        token: uuid.UUID,
        *,
        request_timeout: int,
        legacy_others: Collection[str] | None = None,
    ) -> str | None:
        # Even if the worker never received the pid, the wrapper wrote its status
        # and logs under the token allocated before submission. No pid is needed
        # to inspect a finished command. A running one carries the token in its
        # command line. Until either shows, its outcome is unknown.
        try:
            status = _call(
                self._sandbox.files.read,
                f"{self._COMMAND_DIR}/{token.hex}.exit",
                request_timeout=request_timeout,
                user=self._os_user,
            )
        except SandboxFileNotFoundError:
            status = ""
        if status.strip():
            return f"0:{token.hex}"
        processes = _call(self._sandbox.commands.list, request_timeout=request_timeout)
        for process in processes:
            if any(token.hex in word for word in _command_words(process)):
                return f"{int(process.pid)}:{token.hex}"
        if legacy_others is None:
            return None
        return self._legacy_command_id(processes, legacy_others, request_timeout)

    def _legacy_command_id(
        self, processes: Sequence[Any], others: Collection[str], request_timeout: int
    ) -> str | None:
        """The command submitted before commands carried a recovery token, whose wrapper
        named a random token of its own. ``others`` identifies the sandbox's other
        commands, by command id or by part of their command line. The one wrapper left,
        running or else finished, is taken; with none or several the outcome stays
        unknown, as a wrong command would be read as the entrypoint's."""
        skip = {other.partition(":")[2] or other for other in others}
        running: dict[str, int] = {}
        for process in processes:
            words = _command_words(process)
            if any(part in word for part in skip for word in words):
                continue
            for word in words:
                for found in self._EXIT_PATH.findall(word):
                    running[found] = int(process.pid)
        if running:
            if len(running) != 1:
                return None
            ((found, pid),) = running.items()
            return f"{pid}:{found}"
        listing = self.exec(
            f"ls -1 {shlex.quote(self._COMMAND_DIR)} 2>/dev/null",
            timeout=request_timeout,
        )
        finished = {
            name.removesuffix(".exit")
            for name in listing.stdout.split()
            if self._EXIT_NAME.fullmatch(name)
        } - skip
        if len(finished) != 1:
            return None
        return f"0:{finished.pop()}"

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
            value = self._sandbox.files.read(
                exit_path,
                request_timeout=request_timeout,
                user=self._os_user,
            )
        except Exception as exc:
            if _is_file_not_found(exc):
                pass
            else:
                translated = _translate_error(exc)
                if translated is None:
                    raise
                raise translated from exc
        else:
            return SandboxCommand(
                cmd_id=command_id,
                exit_code=int(str(value).strip()),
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
            output = self._sandbox.files.read(
                log_path,
                request_timeout=request_timeout,
                user=self._os_user,
            )
        except Exception as exc:
            if _is_file_not_found(exc):
                output = ""
            else:
                translated = _translate_error(exc)
                if translated is None:
                    raise
                raise translated from exc
        return SandboxCommandLogs(output=str(output or ""))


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
        sandbox = _call(
            Sandbox.create,
            template=spec.runtime_name or self.template_reference,
            timeout=spec.ttl_seconds,
            secure=True,
            allow_internet_access=True,
            network=network,
            metadata=spec.labels,
            api_key=self.api_key,
            request_timeout=timeout,
        )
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
        return bool(_call(sandbox._sandbox.kill))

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
