"""A test sandbox whose process is the real E2B adapter, over a stand-in for the E2B SDK that
records every ``commands.run``.

A test wraps the fake sandbox it already uses: each command still gets that fake's answer, and
what the adapter handed the SDK, environment included, is kept for the test to read."""

from __future__ import annotations

import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from simulate.services.hosted_sandbox.base import SandboxCommandRequest
from simulate.services.hosted_sandbox.e2b import E2BProcess
from simulate.tests.sandbox_reads import answer_read

_EXEC_PREFIX = "set +e; ( "
_EXEC_SUFFIX = " ); _futureagi_code=$?; "
_EXIT_MARKER = "__FUTUREAGI_EXIT_"
_LOG_PATH_RE = re.compile(r"(/run/futureagi/provider-commands/[^'\"\s]+\.log)")
_EXIT_PATH_RE = re.compile(r"(/run/futureagi/provider-commands/[^'\"\s]+\.exit)")


class StopAtCommand(Exception):
    """Raised once the command a test waits for has been recorded."""


def fake_e2b_module() -> SimpleNamespace:
    """What the adapter imports from ``e2b`` to translate a provider error."""
    error = type("SandboxException", (Exception,), {})
    return SimpleNamespace(
        SandboxException=error,
        SandboxNotFoundException=type("SandboxNotFoundException", (error,), {}),
        FileNotFoundException=type("FileNotFoundException", (error,), {}),
    )


class _RecordingFiles:
    """In-memory command output and exit marker files for E2B background commands."""

    def __init__(self, files: dict[str, str]) -> None:
        self._files = files

    def read(self, path: str, **_kwargs: Any) -> str:
        if path in self._files:
            return self._files[path]
        raise FileNotFoundError(path)


class RecordingCommands:
    """E2B's ``commands`` API. A foreground command is answered by ``answer`` with the command
    the caller gave the adapter; a background one is given a pid."""

    def __init__(self, answer, *, stop_at: str | None = None) -> None:
        self.answer = answer
        self.stop_at = stop_at
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.files: dict[str, str] = {}

    def list(self, **_kwargs: Any) -> list[Any]:
        return []

    def run(self, command: str, **kwargs: Any) -> SimpleNamespace:
        if (
            self.files
            and not kwargs.get("background")
            and command.startswith(_EXEC_PREFIX)
            and _EXEC_SUFFIX in command
        ):
            given = command.removeprefix(_EXEC_PREFIX).partition(_EXEC_SUFFIX)[0]
            answered_file = answer_read(self.files, given)
            if answered_file is not None:
                start = command.index(_EXIT_MARKER)
                marker = command[
                    start : command.index("__", start + len(_EXIT_MARKER)) + 2
                ]
                output = str(getattr(answered_file, "result", "") or "")
                code = int(getattr(answered_file, "exit_code", 0) or 0)
                return SimpleNamespace(stdout=f"{output}\n{marker}{code}\n", stderr="")
        self.calls.append((command, kwargs))
        if self.stop_at is not None and self.stop_at in command:
            raise StopAtCommand(self.stop_at)
        if kwargs.get("background"):
            log_match = _LOG_PATH_RE.search(command)
            exit_match = _EXIT_PATH_RE.search(command)
            if log_match is not None:
                self.files[log_match.group(1)] = ""
            if exit_match is not None:
                self.files[exit_match.group(1)] = "0"
            return SimpleNamespace(pid=73)
        if not command.startswith(_EXEC_PREFIX) or _EXEC_SUFFIX not in command:
            return SimpleNamespace(stdout="", stderr="", exit_code=0)
        given = command.removeprefix(_EXEC_PREFIX).partition(_EXEC_SUFFIX)[0]
        start = command.index(_EXIT_MARKER)
        marker = command[start : command.index("__", start + len(_EXIT_MARKER)) + 2]
        answered = self.answer(given, timeout=kwargs.get("timeout"))
        output = str(getattr(answered, "result", "") or "")
        code = int(getattr(answered, "exit_code", 0) or 0)
        return SimpleNamespace(stdout=f"{output}\n{marker}{code}\n", stderr="")


class HandedE2BProcess(E2BProcess):
    """The E2B adapter, keeping the environment each command was handed before the adapter
    added the platform's settings. ``inject`` is laid over each of those environments first, as
    a setting the caller asked for would be."""

    def __init__(
        self, sandbox: Any, os_user: str, *, inject: dict[str, str] | None = None
    ) -> None:
        super().__init__(sandbox, os_user)
        self.inject = dict(inject or {})
        self.handed: list[tuple[str, dict[str, str] | None]] = []

    def _hand(self, command: str, env: dict[str, str] | None) -> dict[str, str] | None:
        if self.inject:
            env = {**(env or {}), **self.inject}
        self.handed.append((command, None if env is None else dict(env)))
        return env

    def exec(
        self,
        command: str,
        *,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
    ):
        return super().exec(command, timeout=timeout, env=self._hand(command, env))

    def execute_session_command(self, session_id: str, request: SandboxCommandRequest):
        if request.run_async:
            request = replace(request, env=self._hand(request.command, request.env))
        # A foreground one goes through exec, which keeps what it was handed.
        return super().execute_session_command(session_id, request)


class E2BBackedSandbox:
    """``fake``'s id and files, with the E2B adapter as its process."""

    def __init__(
        self,
        fake: Any,
        *,
        stop_at: str | None = None,
        os_user: str = "svc-control",
        inject: dict[str, str] | None = None,
    ) -> None:
        self.fake = fake
        self.id = fake.id
        self.fs = fake.fs
        self.commands = RecordingCommands(fake.process.exec, stop_at=stop_at)
        self.process = HandedE2BProcess(
            SimpleNamespace(
                sandbox_id=fake.id,
                commands=self.commands,
                files=_RecordingFiles(self.commands.files),
            ),
            os_user,
            inject=inject,
        )

    def delete(self) -> None:
        return None

    def envs(self, fragment: str) -> list[dict[str, str] | None]:
        """The environment the SDK was given for each command containing ``fragment``."""
        return [
            kwargs.get("envs")
            for command, kwargs in self.commands.calls
            if fragment in command
        ]

    def background(self) -> list[tuple[str, dict[str, str] | None]]:
        """Each command started in the background, with the environment it was given."""
        return [
            (command, kwargs.get("envs"))
            for command, kwargs in self.commands.calls
            if kwargs.get("background")
        ]

    def all_envs(self) -> list[dict[str, str] | None]:
        return [kwargs.get("envs") for _command, kwargs in self.commands.calls]

    def handed(self, fragment: str) -> list[dict[str, str] | None]:
        """The environment the adapter was handed for each command containing ``fragment``,
        before it added the platform's settings."""
        return [env for command, env in self.process.handed if fragment in command]

    def __getattr__(self, name: str) -> Any:
        return getattr(self.fake, name)
