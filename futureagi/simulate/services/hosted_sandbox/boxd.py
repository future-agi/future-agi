from __future__ import annotations

import posixpath
import re
import shlex
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping
from types import SimpleNamespace
from typing import Any

import structlog
from django.conf import settings

from .base import (
    SandboxCapacityError,
    SandboxCommand,
    SandboxCommandLogs,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxConflictError,
    SandboxExecResult,
    SandboxFileNotFoundError,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxPreview,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxProviderUnavailableError,
    SandboxRuntimeProvider,
)
from .command_env import hosted_command_env
from .guest_files import capped_file_head
from .session_commands import (
    COMMAND_LOG_CEILING_BYTES,
    COMMAND_LOG_OVER_CEILING,
    COMMAND_LOG_READ_TIMEOUT_SECONDS,
    EXIT_FILE_CAP_BYTES,
    ISOLATION_MARKER,
    command_paths,
    isolated_session_command,
    plain_session_command,
)

logger = structlog.get_logger(__name__)

# A boxd sandbox is an isolated machine restored from ALK_BOXD_SNAPSHOT. The snapshot runs the
# hosted ALK image (Dockerfile.hosted) as this container, and every command and file of the
# sandbox goes through it, so the guest sees the same image, users and paths it has on E2B and
# Daytona. The machine's own user (boxd) only drives the container; customer processes never
# see the machine's files.
CONTAINER = "futureagi-alk"
# Where files pass through on the machine on their way into or out of the container: this
# directory in the machine user's home, mode 0700. The home is asked of the machine, not assumed.
STAGING_DIR_NAME = ".futureagi-staging"
# Exit codes of the file wrappers below, apart from anything cat or sh can exit with.
_FILE_MISSING = 66
_NOT_A_FILE = 67
# A command's environment reaches it on stdin, so its values never appear in a command line
# or in a file. ``$1`` is the command.
_LOAD_ENV = 'eval "$(cat)"; exec /bin/bash -c "$1"'
_TIMEOUT_EXIT = 124
# A docker exec that never reached the container exits with this, and says why on stderr.
_DAEMON_ERROR = "Error response from daemon"
# How long one SDK call may take. Uploads are one call, and a source archive can be 256 MiB.
_CLIENT_TIMEOUT_SECONDS = 600.0
# How long moving one file between the staging directory and the container may take, and
# how long a small housekeeping command on the machine may take.
_FILE_COPY_TIMEOUT_SECONDS = 600
_MACHINE_COMMAND_TIMEOUT_SECONDS = 60
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOWNLOAD_CHUNK = 1 << 20

# Lists the session wrappers in the container, run as the sandbox user with python3 (the
# image has it). A wrapper is a process whose command line is exactly /bin/bash -c and a
# script the wrapper functions in session_commands.py start; its subshells share that
# command line and are left out by their parent. Only what is asked for leaves the
# container: "R <pid> <token>" per running wrapper, "F <token>" per exit file when no token
# is asked for, at most _WRAPPER_LINES lines, then "OVER". A command line is read up to
# 1 MiB; a wrapper whose exit path lies past that is not found.
_WRAPPER_LINES = 1000
_LIST_WRAPPERS_SCRIPT = "\n".join(
    (
        "import os, re",
        'top = os.environ["FUTUREAGI_DIR"]',
        'find = os.environ.get("FUTUREAGI_FIND", "")',
        'skip = [p for p in os.environ.get("FUTUREAGI_SKIP", "").split("\\n") if p]',
        'exit_path = re.compile(re.escape(top) + r"/([0-9a-f]{32})\\.exit")',
        'starts = ("mkdir -p ", "install -d -m 0700 ")',
        "wrappers = {}",
        'for name in os.listdir("/proc"):',
        "    if not name.isdigit():",
        "        continue",
        "    try:",
        '        with open(f"/proc/{name}/cmdline", "rb") as f:',
        '            argv = f.read(1 << 20).decode("utf-8", "replace").split("\\0")',
        '        with open(f"/proc/{name}/stat", "rb") as f:',
        '            ppid = int(f.read(4096).rsplit(b")", 1)[1].split()[1])',
        "    except (OSError, ValueError, IndexError):",
        "        continue",
        '    if len(argv) < 3 or argv[:2] != ["/bin/bash", "-c"]:',
        "        continue",
        "    script = argv[2]",
        "    if not script.startswith(starts) or (find and find not in script):",
        "        continue",
        "    if any(part in script for part in skip):",
        "        continue",
        "    wrappers[int(name)] = (ppid, sorted(set(exit_path.findall(script))))",
        "lines = []",
        "for pid, (ppid, tokens) in sorted(wrappers.items()):",
        "    if ppid not in wrappers:",
        '        lines += [f"R {pid} {token}" for token in tokens]',
        "if not find:",
        "    try:",
        "        names = sorted(os.listdir(top))",
        "    except OSError:",
        "        names = []",
        '    lines += ["F " + n[:-5] for n in names if re.fullmatch(r"[0-9a-f]{32}\\.exit", n)]',
        f"for line in lines[:{_WRAPPER_LINES}]:",
        "    print(line)",
        f"if len(lines) > {_WRAPPER_LINES}:",
        '    print("OVER")',
    )
)

PUBLIC_INGRESS_UNSUPPORTED = (
    "the boxd sandbox provider has no public ingress: hosted callbacks into the "
    "sandbox are not supported"
)


def configuration_problem() -> str | None:
    """What keeps the boxd provider from starting with these settings, or None. Readiness
    checks ask this too, so they agree with the provider. Reads settings only: the SDK's
    presence is checked apart."""
    api_key = str(getattr(settings, "BOXD_API_KEY", "") or "")
    snapshot = str(getattr(settings, "ALK_BOXD_SNAPSHOT", "") or "")
    digest = str(getattr(settings, "ALK_BOXD_SNAPSHOT_DIGEST", "") or "")
    if not api_key or not snapshot or not digest:
        return (
            "BOXD_API_KEY, ALK_BOXD_SNAPSHOT, and ALK_BOXD_SNAPSHOT_DIGEST are required"
        )
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        return (
            "ALK_BOXD_SNAPSHOT_DIGEST must be the sha256: image ID of the "
            f"{CONTAINER} container in ALK_BOXD_SNAPSHOT"
        )
    return None


def _translate_error(exc: Exception) -> SandboxProviderError | None:
    from boxd import errors

    if isinstance(exc, errors.MachineFileNotFoundError):
        return SandboxFileNotFoundError(str(exc), status_code=404)
    if isinstance(exc, errors.NotFoundError):
        return SandboxNotFoundError(str(exc), status_code=404)
    if isinstance(exc, errors.ConflictError):
        return SandboxConflictError(str(exc), status_code=409)
    if isinstance(exc, errors.AuthenticationError):
        return SandboxProviderError(str(exc), status_code=401)
    if isinstance(exc, errors.PermissionDeniedError):
        return SandboxProviderError(str(exc), status_code=403)
    if isinstance(exc, errors.RateLimitError):
        # Retried by the caller's capacity handling, as a Daytona or E2B 429 is.
        return SandboxCapacityError(str(exc), status_code=429)
    if isinstance(exc, errors.BoxdError):
        return SandboxProviderError(
            str(exc), status_code=getattr(exc, "http_status", None)
        )
    if isinstance(exc, TimeoutError):
        # A wait the SDK gave up on, such as a machine that did not get ready in time.
        return SandboxProviderError(str(exc) or "boxd call timed out", status_code=504)
    return None


def _call(operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return operation(*args, **kwargs)
    except Exception as exc:
        translated = _translate_error(exc)
        if translated is None:
            raise
        raise translated from exc


def _env_script(env: Mapping[str, str]) -> bytes:
    lines = []
    for name, value in sorted(env.items()):
        if not _ENV_NAME.fullmatch(str(name)):
            raise ValueError(f"invalid environment variable name {name!r}")
        lines.append(f"export {name}={shlex.quote(str(value))}\n")
    return "".join(lines).encode("utf-8")


def _in_container(user: str, *, stdin: bool, argv: list[str]) -> str:
    """A command line for the machine that runs ``argv`` in the container as ``user``."""
    flags = ["-i"] if stdin else []
    return shlex.join(["docker", "exec", *flags, "-u", user, CONTAINER, *argv])


class _Run:
    """One command on the machine: its exit code and output."""

    def __init__(self, exit_code: int, stdout: bytes, stderr: bytes) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def error_text(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")


def _run(
    client: Any,
    machine_id: str,
    command: str,
    *,
    stdin: bytes | None = None,
    timeout: float | None = None,
    check_runtime: bool = True,
) -> _Run:
    """Runs ``command`` on the machine and collects its output. ``stdin`` is written to it and
    closed; without it the command's stdin is closed at once. Past ``timeout`` the call is
    abandoned and raises SandboxProviderError."""
    stream = _call(
        client.machines.stream_exec,
        machine_id,
        command=command,
        close_stdin=stdin is None,
    )
    timer = None
    timed_out = threading.Event()
    if timeout is not None:

        def give_up() -> None:
            timed_out.set()
            stream.close()

        timer = threading.Timer(timeout, give_up)
        timer.daemon = True
        timer.start()
    stdout, stderr = bytearray(), bytearray()
    try:
        with stream:
            if stdin is not None:
                stream.write(stdin)
                stream.write_eof()
            for chunk in stream.iter_chunks():
                (stderr if chunk.is_stderr else stdout).extend(chunk.data)
            exit_code = stream.exit_code
    except Exception as exc:
        if timed_out.is_set():
            raise SandboxProviderError(
                f"boxd command timed out after {timeout:g} seconds", status_code=504
            ) from exc
        translated = _translate_error(exc)
        if translated is None:
            raise
        raise translated from exc
    finally:
        if timer is not None:
            timer.cancel()
    if timed_out.is_set():
        raise SandboxProviderError(
            f"boxd command timed out after {timeout:g} seconds", status_code=504
        )
    if exit_code is None:
        raise SandboxProviderError("boxd command ended without an exit code")
    result = _Run(int(exit_code), bytes(stdout), bytes(stderr))
    if (
        check_runtime
        and result.exit_code != 0
        and result.error_text.startswith(_DAEMON_ERROR)
        and not _runtime_running(client, machine_id)
    ):
        raise SandboxProviderError(
            f"boxd sandbox runtime is unavailable: {result.error_text.strip()}",
            status_code=502,
        )
    return result


def _runtime_running(client: Any, machine_id: str) -> bool:
    """Whether the sandbox's container runs: asked of Docker, not read from a command's output,
    so a guest command cannot make its own failure look like the platform's."""
    name = shlex.quote(CONTAINER)
    state = _run(
        client,
        machine_id,
        f"docker inspect --format '{{{{.State.Running}}}}' {name}",
        timeout=60,
        check_runtime=False,
    )
    return state.exit_code == 0 and state.text.strip() == "true"


def _private_dir_command(directory: str) -> str:
    """Makes ``directory`` if it is missing and sets it to 0700 either way."""
    quoted = shlex.quote(directory)
    return f"mkdir -p -m 0700 -- {quoted} && chmod 0700 -- {quoted}"


class BoxdFilesystem:
    def __init__(self, client: Any, machine_id: str, os_user: str) -> None:
        self._client = client
        self._machine_id = machine_id
        self._os_user = os_user
        self._staging: str | None = None

    def _staging_dir(self) -> str:
        """The staging directory in the machine user's home. The home is read once."""
        if self._staging is None:
            result = _run(
                self._client,
                self._machine_id,
                'printf "%s" "$HOME"',
                timeout=_MACHINE_COMMAND_TIMEOUT_SECONDS,
            )
            home = result.text
            if (
                result.exit_code != 0
                or not home.startswith("/")
                or any(char in home for char in "\n\r")
            ):
                raise SandboxProviderError(
                    "the boxd machine user's home directory could not be read"
                )
            self._staging = f"{home.rstrip('/')}/{STAGING_DIR_NAME}"
        return self._staging

    def _staging_path(self) -> str:
        return f"{self._staging_dir()}/{uuid.uuid4().hex}"

    def upload_file(self, data: bytes, path: str) -> None:
        staged = self._staging_path()
        try:
            self._upload_staged(staged, data, path)
        except BaseException:
            # The staged copy can be a secrets file: never leave it behind.
            self._discard(staged)
            raise

    def _upload_staged(self, staged: str, data: bytes, path: str) -> None:
        # The staged copy can be a secrets file: its directory is private before it is written.
        made = _run(
            self._client,
            self._machine_id,
            _private_dir_command(self._staging_dir()),
            timeout=_MACHINE_COMMAND_TIMEOUT_SECONDS,
        )
        if made.exit_code != 0:
            raise SandboxProviderError(
                "preparing the boxd staging directory failed: "
                f"{made.error_text.strip()}"
            )
        _call(
            self._client.machines.fs.write, self._machine_id, staged, data, mode=0o600
        )
        write = _in_container(
            self._os_user,
            stdin=True,
            argv=[
                # Stopped in the container too, if the target never takes the data.
                "timeout",
                "-k",
                "5",
                str(_FILE_COPY_TIMEOUT_SECONDS),
                "/bin/sh",
                "-c",
                'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"',
                "sh",
                path,
            ],
        )
        quoted = shlex.quote(staged)
        result = _run(
            self._client,
            self._machine_id,
            f"{write} < {quoted}; code=$?; rm -f -- {quoted}; exit $code",
            timeout=_FILE_COPY_TIMEOUT_SECONDS + 30,
        )
        if result.exit_code != 0:
            raise SandboxProviderError(
                f"writing {path} in the boxd sandbox failed: {result.error_text.strip()}"
            )

    def _stage_download(self, path: str, timeout: int | None) -> str:
        staged = self._staging_path()
        read = _in_container(
            self._os_user,
            stdin=False,
            argv=[
                "/bin/sh",
                "-c",
                f'test -e "$1" || exit {_FILE_MISSING}; '
                f'test -f "$1" || exit {_NOT_A_FILE}; exec cat -- "$1"',
                "sh",
                path,
            ],
        )
        quoted = shlex.quote(staged)
        result = _run(
            self._client,
            self._machine_id,
            f"{_private_dir_command(self._staging_dir())} && "
            f"{read} > {quoted}; code=$?; "
            f'[ "$code" -eq 0 ] || rm -f -- {quoted}; exit $code',
            timeout=timeout or _FILE_COPY_TIMEOUT_SECONDS,
        )
        if result.exit_code == _FILE_MISSING:
            raise SandboxFileNotFoundError(f"{path} does not exist in the boxd sandbox")
        if result.exit_code == _NOT_A_FILE:
            raise SandboxProviderError(
                f"{path} in the boxd sandbox is not a regular file"
            )
        if result.exit_code != 0:
            raise SandboxProviderError(
                f"reading {path} in the boxd sandbox failed: {result.error_text.strip()}"
            )
        return staged

    def _discard(self, staged: str) -> None:
        try:
            _run(
                self._client,
                self._machine_id,
                f"rm -f -- {shlex.quote(staged)}",
                timeout=_MACHINE_COMMAND_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001 - the staged copy is the machine user's own
            logger.warning("boxd_staged_file_not_removed", machine_id=self._machine_id)

    def download_file(self, path: str, timeout: int | None = None) -> bytes:
        return b"".join(self.download_file_stream(path, timeout=timeout))

    def download_file_stream(
        self, path: str, timeout: int | None = None
    ) -> Iterator[bytes]:
        staged = self._stage_download(path, timeout)
        try:
            for chunk in _call(
                self._client.machines.fs.read_stream, self._machine_id, staged
            ):
                yield from (
                    chunk[start : start + _DOWNLOAD_CHUNK]
                    for start in range(0, len(chunk), _DOWNLOAD_CHUNK)
                )
        finally:
            self._discard(staged)


class BoxdProcess:
    def __init__(self, client: Any, machine_id: str, os_user: str) -> None:
        self._client = client
        self._machine_id = machine_id
        self._os_user = os_user

    def _command(
        self,
        command: str,
        *,
        user: str,
        env: Mapping[str, str] | None,
        timeout: int | None,
    ) -> _Run:
        loader = _LOAD_ENV
        if timeout:
            # The command stops in the container too, not only the call that waits for it.
            loader = (
                f'eval "$(cat)"; exec timeout -k 5 {int(timeout)} /bin/bash -c "$1"'
            )
        line = _in_container(
            user, stdin=True, argv=["/bin/bash", "-c", loader, "bash", command]
        )
        return _run(
            self._client,
            self._machine_id,
            line,
            stdin=_env_script(hosted_command_env(env)),
            timeout=(timeout + 30) if timeout else None,
        )

    def exec(
        self,
        command: str,
        *,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
    ) -> SandboxExecResult:
        limit = timeout or 60
        started = time.monotonic()
        result = self._command(command, user=self._os_user, env=env, timeout=limit)
        if result.exit_code == _TIMEOUT_EXIT and time.monotonic() - started >= limit:
            raise SandboxProviderError(
                f"boxd command timed out after {limit} seconds", status_code=504
            )
        stdout, stderr = result.text, result.error_text
        return SandboxExecResult(
            exit_code=result.exit_code,
            result="\n".join(part for part in (stdout, stderr) if part),
            stdout=stdout,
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
        command_token = (request.recovery_token or uuid.uuid4()).hex
        log_path, exit_path = command_paths(command_token)
        isolate = False
        if request.steps:
            probe_cmd = f"test -f {ISOLATION_MARKER}"
            if request.isolation_probe:
                probe_cmd = f"{probe_cmd} && {request.isolation_probe}"
            try:
                probe = self.exec(probe_cmd)
            except Exception as exc:
                # The entrypoint itself was never sent, so nothing started.
                raise SandboxCommandNotSentError(
                    "isolation probe failed before the command was sent",
                    status_code=getattr(exc, "status_code", None),
                ) from exc
            isolate = probe.exit_code == 0
            if not isolate:
                if request.require_isolation:
                    raise SandboxIsolationUnavailable("isolation marker missing")
                # An image the platform expects to isolate: one without the marker is a pin moved back.
                logger.warning(
                    "hosted_isolation_marker_missing", sandbox_id=self._machine_id
                )
        if isolate:
            wrapped = isolated_session_command(
                request.steps,
                self._os_user,
                log_path,
                exit_path,
                lock_work=request.lock_work,
            )
            user = "root"
        else:
            wrapped = plain_session_command(request.command, log_path, exit_path)
            user = self._os_user
        # Detached from the call that starts it: it runs until it ends, and reports through
        # its log and exit files.
        detached = (
            f"setsid nohup /bin/bash -c {shlex.quote(wrapped)} "
            "> /dev/null 2>&1 < /dev/null & echo $!"
        )
        started = self._command(detached, user=user, env=request.env, timeout=60)
        pid = started.text.strip()
        if started.exit_code != 0 or not pid.isdigit():
            raise SandboxProviderError(
                f"boxd session command did not start: {started.error_text.strip()}"
            )
        return SandboxCommand(cmd_id=f"{pid}:{command_token}", status="running")

    @staticmethod
    def _command_parts(command_id: str) -> tuple[int, str]:
        pid, separator, token = str(command_id).partition(":")
        if not separator or not token or not re.fullmatch(r"[0-9a-f]+", token):
            raise ValueError("invalid boxd command identifier")
        # Only a process id: no sign, no spaces. 0 alone is a recovered command that
        # had finished: its status comes from its exit file, and without one, no
        # process 0 is found, so it reads as gone, never as running.
        if not (pid.isascii() and pid.isdigit()) or (pid != "0" and int(pid) <= 0):
            raise ValueError("invalid boxd command identifier")
        return int(pid), token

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
        _, exit_path = command_paths(token.hex)
        status = self.exec(
            f"[ ! -e {exit_path} ] || head -c {EXIT_FILE_CAP_BYTES + 1} {exit_path}",
            timeout=request_timeout,
        )
        if status.exit_code != 0:
            raise SandboxProviderError(
                f"boxd could not read the exit marker of command {token.hex}"
            )
        if status.stdout.strip():
            return f"0:{token.hex}"
        listed = self._list_wrappers(request_timeout, find=token.hex)
        if listed is None:
            return None
        running, _ = listed
        if token.hex in running:
            return f"{running[token.hex]}:{token.hex}"
        if legacy_others is None:
            return None
        return self._legacy_command_id(legacy_others, request_timeout)

    def _list_wrappers(
        self, request_timeout: int, *, find: str = "", skip: Collection[str] = ()
    ) -> tuple[dict[str, int], set[str]] | None:
        """The session wrappers running in the container, as their tokens and pids, and,
        without ``find``, the tokens of the finished ones. None when the guest listed more
        than the cap."""
        listing = self.exec(
            f"python3 -I -c {shlex.quote(_LIST_WRAPPERS_SCRIPT)}",
            # On stdin with the environment: in a command line, the token would make
            # the listing, or any shell that carries it, look like the wrapper.
            env={
                "FUTUREAGI_DIR": posixpath.dirname(command_paths("")[1]),
                "FUTUREAGI_FIND": find,
                "FUTUREAGI_SKIP": "\n".join(skip),
            },
            timeout=request_timeout,
        )
        if listing.exit_code != 0:
            raise SandboxProviderError("boxd could not list the sandbox's commands")
        running: dict[str, int] = {}
        finished: set[str] = set()
        for line in listing.stdout.splitlines():
            kind, _, rest = line.partition(" ")
            if kind == "OVER":
                return None
            if kind == "R":
                pid, _, found = rest.partition(" ")
                # The lowest pid, as a token's wrapper is listed once per relaunch.
                running.setdefault(found, int(pid))
            elif kind == "F":
                finished.add(rest)
        return running, finished

    def _legacy_command_id(
        self, others: Collection[str], request_timeout: int
    ) -> str | None:
        """The command submitted before commands carried a recovery token, whose wrapper
        named a random token of its own. ``others`` identifies the sandbox's other
        commands, by command id or by part of their command line. The one wrapper left,
        running or else finished, is taken; with none or several the outcome stays
        unknown, as a wrong command would be read as the entrypoint's."""
        skip = {other.partition(":")[2] or other for other in others}
        listed = self._list_wrappers(request_timeout, skip=sorted(skip))
        if listed is None:
            return None
        running, finished = listed
        if running:
            if len(running) != 1:
                return None
            ((found, pid),) = running.items()
            return f"{pid}:{found}"
        finished -= skip
        if len(finished) != 1:
            return None
        return f"0:{finished.pop()}"

    def get_session_command(
        self,
        _session_id: str,
        command_id: str,
        request_timeout: int | None = None,
    ) -> SandboxCommand:
        pid, token = self._command_parts(command_id)
        _, exit_path = command_paths(token)
        # The guest can write the exit file: no more than one byte past its cap is read.
        read_exit = f"head -c {EXIT_FILE_CAP_BYTES + 1} {exit_path}"
        probe = (
            f"if [ -f {exit_path} ]; then printf 'exit:'; {read_exit}; "
            f'elif s=$(ps -o stat= -p {pid}) && [ "${{s#Z}}" = "$s" ]; then '
            "printf running; "
            # The command can end between the two checks above.
            f"elif [ -f {exit_path} ]; then printf 'exit:'; {read_exit}; "
            "else printf gone; fi"
        )
        state = self.exec(probe, timeout=request_timeout or 60).stdout.strip()
        if state.startswith("exit:"):
            body = state.removeprefix("exit:").strip()
            if len(body) > EXIT_FILE_CAP_BYTES:
                # No exit status is this long: it fails as a malformed marker does.
                raise ValueError(f"boxd command {command_id!r} exit marker is too long")
            return SandboxCommand(
                cmd_id=command_id,
                exit_code=int(body),
                status="finished",
            )
        if state == "running":
            return SandboxCommand(cmd_id=command_id, exit_code=None, status="running")
        raise SandboxProviderError(
            f"boxd command {command_id!r} disappeared without an exit marker"
        )

    def get_session_command_logs(
        self,
        _session_id: str,
        command_id: str,
        request_timeout: int | None = None,
    ) -> SandboxCommandLogs:
        _, token = self._command_parts(command_id)
        log_path, _ = command_paths(token)
        try:
            # Capped, as the guest sizes it, and read as the sandbox user.
            body = capped_file_head(
                SimpleNamespace(process=self),
                log_path,
                max(request_timeout or 0, COMMAND_LOG_READ_TIMEOUT_SECONDS),
                COMMAND_LOG_CEILING_BYTES,
            )
        except SandboxFileNotFoundError:
            body = b""
        if body is None:
            # Nothing of it: a cut could end inside a secret redaction then misses.
            return SandboxCommandLogs(output=COMMAND_LOG_OVER_CEILING)
        return SandboxCommandLogs(output=body.decode("utf-8", errors="replace"))


class BoxdSandbox:
    def __init__(self, client: Any, machine: Any, os_user: str) -> None:
        self._client = client
        self.machine = machine
        self.id = str(machine.id)
        self.fs = BoxdFilesystem(client, self.id, os_user)
        self.process = BoxdProcess(client, self.id, os_user)

    def delete(self) -> None:
        try:
            _call(self._client.machines.delete, self.id)
        except SandboxNotFoundError:
            # Already gone: its lease ran out, or an earlier delete went through.
            return


class BoxdSandboxRuntimeProvider(SandboxRuntimeProvider):
    name = "boxd"
    max_egress_domains = None
    supports_adjustments = True
    # No public callbacks into a boxd sandbox: its address requires a boxd sign-in, SSH is
    # off, create_preview_url refuses, and the harness health check reports public_ingress
    # False.
    supports_public_ingress = False

    def __init__(self) -> None:
        # Every method below imports `boxd` lazily; check it once here so a backend image
        # without the optional `sandbox` extra fails with a typed, non-retryable error.
        try:
            from boxd import Boxd
        except ImportError as exc:
            raise SandboxProviderUnavailableError("boxd", "boxd") from exc

        problem = configuration_problem()
        if problem is not None:
            raise SandboxProviderConfigurationError(problem)
        api_key = str(getattr(settings, "BOXD_API_KEY", "") or "")
        self.runtime_name = str(getattr(settings, "ALK_BOXD_SNAPSHOT", "") or "")
        self.runtime_digest = str(
            getattr(settings, "ALK_BOXD_SNAPSHOT_DIGEST", "") or ""
        )
        self.name_prefix = str(
            getattr(settings, "BOXD_MACHINE_NAME_PREFIX", "futureagi-") or ""
        )
        self.org = str(getattr(settings, "BOXD_ORG", "") or "") or None
        self.region = str(getattr(settings, "BOXD_REGION", "") or "") or None
        self._api_key = api_key
        self._client_cls = Boxd
        # boxd's SyncTransport, SyncCredentials, and SyncRouter mutate token,
        # channel, and region caches without locks. Keep one SDK client per
        # thread so a cached provider can be shared safely across worker
        # threads without racing or rebuilding a channel on every poll.
        self._thread_local = threading.local()
        self._thread_local.client = self._new_client()

    def _new_client(self) -> Any:
        return self._client_cls(
            api_key=self._api_key,
            region=self.region,
            timeout=_CLIENT_TIMEOUT_SECONDS,
        )

    @property
    def _client(self) -> Any:
        client = getattr(self._thread_local, "client", None)
        if client is None:
            client = self._new_client()
            self._thread_local.client = client
        return client

    @staticmethod
    def configured_resources() -> tuple[int, int, int]:
        return (
            int(getattr(settings, "ALK_BOXD_SNAPSHOT_CPU_UNITS", 4)),
            int(getattr(settings, "ALK_BOXD_SNAPSHOT_MEMORY_MB", 16384)),
            int(getattr(settings, "ALK_BOXD_SNAPSHOT_DISK_GB", 100)),
        )

    @classmethod
    def validate_requested_resources(
        cls,
        cpu_units: int,
        memory_mb: int,
        disk_gb: int,
        ttl_seconds: int | None = None,
    ) -> None:
        del ttl_seconds
        snapshot_cpu, snapshot_memory, snapshot_disk = cls.configured_resources()
        if (
            cpu_units > snapshot_cpu
            or memory_mb > snapshot_memory
            or disk_gb > snapshot_disk
        ):
            snapshot = str(getattr(settings, "ALK_BOXD_SNAPSHOT", "") or "")
            raise SandboxProviderConfigurationError(
                f"boxd snapshot {snapshot!r} provides "
                f"{snapshot_cpu} vCPU/{snapshot_memory} MiB/{snapshot_disk} GiB, "
                f"but the job requires {cpu_units} vCPU/{memory_mb} MiB/{disk_gb} GiB"
            )

    @staticmethod
    def egress_allowlist(spec: SandboxLaunchSpec) -> list[str] | None:
        """The machine's egress allowlist, or None for unrestricted egress. An empty
        policy lets the machine reach nothing."""
        if spec.unrestricted_egress:
            return None
        for cidr in spec.allowed_cidrs:
            if ":" in cidr:
                raise SandboxProviderConfigurationError(
                    f"boxd egress allowlists take IPv4 addresses and CIDRs, not {cidr!r}"
                )
        return [*spec.allowed_domains, *spec.allowed_cidrs] or ["none"]

    def renew_ttl(self, sandbox: BoxdSandbox, ttl_seconds: int) -> None:
        _call(
            self._client.machines.set_delete_after,
            sandbox.id,
            int(ttl_seconds),
            region=self.region,
        )

    def create(self, spec: SandboxLaunchSpec, *, timeout: int) -> BoxdSandbox:
        from boxd.spec import spec as machine_spec_builder

        self.validate_requested_resources(
            spec.cpu_units, spec.memory_mb, spec.disk_gb, spec.ttl_seconds
        )
        allowlist = self.egress_allowlist(spec)
        machine_spec = (
            machine_spec_builder()
            # Untrusted agent code runs here: never on the org's private network.
            .isolated()
            .label(dict(spec.labels))
        )
        if allowlist is not None:
            # Set with the machine, so it holds from its first packet.
            machine_spec = machine_spec.egress(*allowlist)
        machine = _call(
            self._client.machines.create,
            f"{self.name_prefix}{uuid.uuid4().hex[:12]}",
            from_snapshot=spec.runtime_name or self.runtime_name,
            org=self.org,
            spec=machine_spec,
            # The lease: the platform deletes the machine when it runs out (renew_ttl).
            delete_after=int(spec.ttl_seconds),
            # Long silent phases of a job must not put it to sleep; auto-hibernate is
            # turned off below.
            auto_suspend_timeout=0,
            idle_ignore_outbound=False,
            # No way in from outside but the API: SSH off here, and every HTTPS route put
            # behind a boxd sign-in by _check_closed before any customer code runs.
            ssh=False,
            region=self.region,
        )
        sandbox = BoxdSandbox(self._client, machine, spec.os_user)
        try:
            _call(
                self._client.machines.wait_until_ready,
                sandbox.id,
                timeout=float(timeout),
                region=self.region,
            )
            self._check_closed(sandbox, allowlist)
            _call(
                self._client.machines.set_auto_hibernate_timeout,
                sandbox.id,
                0,
                region=self.region,
            )
            self._start_runtime(sandbox, timeout=min(timeout, 120))
        except BaseException:
            try:
                sandbox.delete()
            except Exception:  # noqa: BLE001 - the lease deletes it anyway
                logger.warning("boxd_sandbox_not_deleted", sandbox_id=sandbox.id)
            raise
        return sandbox

    def _check_closed(self, sandbox: BoxdSandbox, allowlist: list[str] | None) -> None:
        """Checks the machine as created before any customer code runs in it: isolated, SSH
        off, the egress allowlist exactly the job's, every HTTPS route behind a boxd sign-in
        and no raw port exposed. A snapshot can carry routes and ports of its own; a route is
        closed here, anything else refuses the sandbox."""
        machines = self._client.machines
        for route in _call(machines.proxies.list, sandbox.id, region=self.region):
            if not getattr(route, "auth", False):
                _call(
                    machines.proxies.set_auth,
                    sandbox.id,
                    "on",
                    name=getattr(route, "name", None) or None,
                    region=self.region,
                )
        routes = _call(machines.proxies.list, sandbox.id, region=self.region)
        ports = _call(machines.ports.list, sandbox.id, region=self.region)
        machine = _call(machines.get, sandbox.id, region=self.region)
        problems = []
        if not all(getattr(route, "auth", False) for route in routes):
            problems.append("an HTTPS route is open to the public")
        if ports:
            problems.append("the snapshot exposes raw ports")
        if not getattr(getattr(machine, "networking", None), "isolated", False):
            problems.append("the machine is not isolated")
        if getattr(machine, "ssh", True):
            problems.append("SSH is on")
        if sorted(getattr(machine, "egress_allow", None) or []) != sorted(
            allowlist or []
        ):
            problems.append("its egress allowlist is not the job's")
        if problems:
            raise SandboxProviderError(
                f"boxd sandbox {sandbox.id} refused: " + "; ".join(problems),
                status_code=502,
            )

    def _start_runtime(self, sandbox: BoxdSandbox, *, timeout: int) -> None:
        """Starts the snapshot's container if the machine booted cold, and checks it runs
        the pinned image."""
        name = shlex.quote(CONTAINER)
        result = _run(
            self._client,
            sandbox.id,
            f"docker start {name} > /dev/null && "
            f"docker inspect --format '{{{{.Image}}}}' {name}",
            timeout=timeout,
        )
        image = result.text.strip()
        if result.exit_code != 0:
            raise SandboxProviderError(
                f"boxd sandbox runtime did not start: {result.error_text.strip()}",
                status_code=502,
            )
        if image != self.runtime_digest:
            raise SandboxProviderError(
                f"boxd snapshot runs image {image!r}, not ALK_BOXD_SNAPSHOT_DIGEST",
                status_code=502,
            )

    def get(
        self,
        sandbox_id: str,
        *,
        request_timeout: int | None = None,
        fail_fast_429: bool = False,
    ) -> BoxdSandbox:
        # Each SDK call is made once: a 429 already reaches the caller at once.
        del fail_fast_429
        machine = _call(self._client.machines.get, sandbox_id, region=self.region)
        status = str(getattr(machine, "status", ""))
        if status in {"destroyed", "failed"}:
            raise SandboxNotFoundError(
                f"boxd machine {sandbox_id} is gone", status_code=404
            )
        sandbox = BoxdSandbox(
            self._client,
            machine,
            str(getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control")),
        )
        if status == "stopped":
            # A machine in standby or hibernated wakes on the next command; a stopped one
            # is started here.
            _call(self._client.machines.start, sandbox.id, region=self.region)
            wait = float(request_timeout or self.create_timeout_seconds)
            _call(
                self._client.machines.wait_until_ready,
                sandbox.id,
                timeout=wait,
                region=self.region,
            )
            self._start_runtime(sandbox, timeout=int(min(wait, 120)))
        return sandbox

    def delete(self, sandbox: BoxdSandbox, *, timeout: int, wait: bool) -> bool:
        del timeout, wait
        sandbox.delete()
        return True

    def create_preview_url(
        self, sandbox: BoxdSandbox, port: int, *, expires_in_seconds: int
    ) -> SandboxPreview:
        del sandbox, port, expires_in_seconds
        raise SandboxProviderConfigurationError(PUBLIC_INGRESS_UNSUPPORTED)
