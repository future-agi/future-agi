from __future__ import annotations

import re
import shlex
import sys
import uuid
from types import SimpleNamespace

import pytest
import structlog
import structlog.testing
from django.utils import timezone

from simulate.services.agent_reading_sandbox import _run_async_reading
from simulate.services.hosted_harness_diagnostics import redact_log_text
from simulate.services.hosted_sandbox import (
    DaytonaSandboxRuntimeProvider,
    E2BSandboxRuntimeProvider,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxFileNotFoundError,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    sandbox_provider_name,
    sandbox_runtime_reference,
)
from simulate.services.hosted_sandbox.command_env import (
    PLATFORM_COMMAND_ENV,
    hosted_command_env,
)
from simulate.services.hosted_sandbox.e2b import E2BFilesystem, E2BProcess
from simulate.tests.e2b_commands import RecordingCommands
from simulate.tests.sandbox_reads import Read, answer_read, reading_exec


def _spec(**overrides) -> SandboxLaunchSpec:
    values = {
        "cpu_units": 4,
        "memory_mb": 8192,
        "disk_gb": 10,
        "ttl_seconds": 7200,
        "os_user": "svc-control",
        "labels": {"futureagi.job": "job-1"},
        "allowed_domains": ("api.deepgram.com", "platform.example.com"),
        "allowed_cidrs": ("143.223.88.0/21",),
        "unrestricted_egress": False,
    }
    values.update(overrides)
    return SandboxLaunchSpec(**values)


class _Value:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _DaytonaSandbox:
    id = "daytona-sandbox"
    fs = SimpleNamespace()
    process = SimpleNamespace()

    def create_signed_preview_url(self, port, *, expires_in_seconds):
        return SimpleNamespace(
            url=f"https://daytona.example/{port}?ttl={expires_in_seconds}"
        )


class _DaytonaClient:
    created = None

    def __init__(self, _config):
        self.sandbox = _DaytonaSandbox()

    def create(self, params, *, timeout):
        type(self).created = (params, timeout)
        return self.sandbox

    def get(self, _sandbox_id, *, request_timeout=None):
        return self.sandbox

    def delete(self, _sandbox, *, timeout, wait):
        return None


def _fake_daytona_module():
    class Image:
        @staticmethod
        def from_dockerfile(value):
            return value

    error = type("DaytonaError", (Exception,), {})
    return SimpleNamespace(
        Daytona=_DaytonaClient,
        DaytonaConfig=_Value,
        CreateSandboxFromImageParams=_Value,
        CreateSandboxFromSnapshotParams=_Value,
        Image=Image,
        Resources=_Value,
        DaytonaError=error,
        DaytonaNotFoundError=type("DaytonaNotFoundError", (error,), {}),
        DaytonaConflictError=type("DaytonaConflictError", (error,), {}),
    )


def test_daytona_adapter_maps_provider_neutral_launch_spec(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "daytona", _fake_daytona_module())
    settings.DAYTONA_API_KEY = "key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_DOCKERFILE = ""
    settings.ALK_DAYTONA_SNAPSHOT_DIGEST = "sha256:digest"

    provider = DaytonaSandboxRuntimeProvider()
    sandbox = provider.create(_spec(), timeout=300)

    params, timeout = _DaytonaClient.created
    assert sandbox.id == "daytona-sandbox"
    assert timeout == 300
    assert params.snapshot == "alk-hosted-v1"
    assert params.ttl_minutes == 120
    assert params.network_block_all is False
    assert params.domain_allow_list == "api.deepgram.com,platform.example.com"
    assert not hasattr(params, "network_allow_list")
    assert provider.runtime_digest == "sha256:digest"

    provider.create(_spec(runtime_name="alk-hosted-certified-large"), timeout=300)
    params, _ = _DaytonaClient.created
    assert params.snapshot == "alk-hosted-certified-large"


def test_daytona_adapter_ignores_cidrs_for_restricted_empty_policy(
    settings, monkeypatch
):
    monkeypatch.setitem(sys.modules, "daytona", _fake_daytona_module())
    settings.DAYTONA_API_KEY = "key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_DOCKERFILE = ""

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(
        _spec(
            allowed_domains=(),
            allowed_cidrs=tuple(f"143.223.{index}.0/24" for index in range(11)),
        ),
        timeout=300,
    )

    params, _ = _DaytonaClient.created
    assert not hasattr(params, "network_allow_list")
    assert params.domain_allow_list is None
    assert params.network_block_all is True


def test_daytona_adapter_preserves_unrestricted_network_policy(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "daytona", _fake_daytona_module())
    settings.DAYTONA_API_KEY = "key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_DOCKERFILE = ""

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(unrestricted_egress=True), timeout=300)

    params, _ = _DaytonaClient.created
    assert not hasattr(params, "network_allow_list")
    assert params.domain_allow_list is None
    assert params.network_block_all is False


def test_daytona_direct_image_preserves_extended_create_timeout(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "daytona", _fake_daytona_module())
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = "key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_DOCKERFILE = "/tmp/Dockerfile.hosted"
    settings.ALK_DAYTONA_SNAPSHOT_DIGEST = "sha256:snapshot-digest"

    provider = DaytonaSandboxRuntimeProvider()
    provider.create(_spec(), timeout=provider.create_timeout_seconds)

    params, timeout = _DaytonaClient.created
    assert params.image == "/tmp/Dockerfile.hosted"
    assert timeout == 1200
    assert provider.runtime_name == "direct-image-adjustments-v1"
    assert provider.runtime_digest == "sha256:snapshot-digest"
    assert sandbox_runtime_reference() == (
        "direct-image-adjustments-v1",
        "sha256:snapshot-digest",
    )


class _E2BFiles:
    def __init__(self):
        self.values = {}

    def write(self, path, data):
        self.values[path] = data

    def read(self, path, **_kwargs):
        if path not in self.values:
            from e2b import FileNotFoundException

            raise FileNotFoundException(path)
        return self.values[path]


class _E2BCommands:
    bootstrap_exit_code = 0

    def __init__(self, files=None):
        self.calls = []
        # What a bounded read through exec finds: the sandbox's files, by path.
        self.files = {} if files is None else files

    def run(self, command, **kwargs):
        self.calls.append((command, kwargs))
        # An isolated session starts with `install -d` too, so a background command is answered first.
        if kwargs.get("background"):
            return SimpleNamespace(pid=73)
        if command.startswith("install -d "):
            return SimpleNamespace(
                stdout="",
                stderr="",
                exit_code=type(self).bootstrap_exit_code,
            )
        marker = re.search(r"(__FUTUREAGI_EXIT_[0-9a-f]+__)", command).group(1)
        wrapped = command.removeprefix("set +e; ( ")
        read = answer_read(self.files, wrapped.partition(" ); _futureagi_code=")[0])
        if read is not None:
            return SimpleNamespace(
                stdout=f"{read.result}\n{marker}{read.exit_code}\n", stderr=""
            )
        return SimpleNamespace(stdout=f"output\n{marker}7\n", stderr="problem")

    def list(self, **_kwargs):
        return [SimpleNamespace(pid=73)]


class _E2BSandbox:
    sandbox_id = "e2b-sandbox"
    traffic_access_token = "traffic-token"

    def __init__(self):
        self.files = _E2BFiles()
        self.commands = _E2BCommands(self.files.values)
        self.killed = False
        self.renewed_timeout = None

    def set_timeout(self, timeout):
        self.renewed_timeout = timeout

    def kill(self):
        self.killed = True
        return True

    def get_host(self, port):
        return f"{port}-e2b-sandbox.e2b.app"


class _E2BSandboxClass:
    created = None
    sandbox = _E2BSandbox()

    @classmethod
    def create(cls, **kwargs):
        cls.sandbox.killed = False
        cls.created = kwargs
        return cls.sandbox

    @classmethod
    def connect(cls, sandbox_id, **_kwargs):
        if cls.sandbox.killed:
            from e2b import SandboxNotFoundException

            raise SandboxNotFoundException(sandbox_id)
        return cls.sandbox


def _fake_e2b_module():
    error = type("SandboxException", (Exception,), {})
    return SimpleNamespace(
        Sandbox=_E2BSandboxClass,
        SandboxException=error,
        SandboxNotFoundException=type("SandboxNotFoundException", (error,), {}),
        FileNotFoundException=type("FileNotFoundException", (error,), {}),
    )


def test_e2b_adapter_combines_domain_and_cidr_egress(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    settings.E2B_API_KEY = "e2b-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"

    provider = E2BSandboxRuntimeProvider()
    sandbox = provider.create(_spec(), timeout=300)

    assert sandbox.id == "e2b-sandbox"
    assert _E2BSandboxClass.created["template"] == "alk-hosted-e2b:build-123"
    assert _E2BSandboxClass.created["timeout"] == 7200
    assert _E2BSandboxClass.created["network"] == {
        "allow_public_traffic": False,
        "deny_out": ["0.0.0.0/0"],
        "allow_out": [
            "api.deepgram.com",
            "platform.example.com",
            "143.223.88.0/21",
        ],
    }
    bootstrap_command, bootstrap_options = _E2BSandboxClass.sandbox.commands.calls[0]
    assert bootstrap_command == (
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
        "test -x /usr/local/bin/uv && test -x /usr/local/bin/uvx"
    )
    assert bootstrap_options["user"] == "root"
    preview = provider.create_preview_url(sandbox, 8080, expires_in_seconds=600)
    assert preview.url == "https://8080-e2b-sandbox.e2b.app"
    assert preview.headers == {"E2B-Traffic-Access-Token": "traffic-token"}

    provider.renew_ttl(sandbox, 7200)
    assert _E2BSandboxClass.sandbox.renewed_timeout == 7200

    assert provider.delete(sandbox, timeout=1, wait=True) is True
    assert sandbox._sandbox.killed is True


def test_e2b_adapter_kills_sandbox_when_runtime_bootstrap_fails(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    settings.E2B_API_KEY = "e2b-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    _E2BCommands.bootstrap_exit_code = 1

    try:
        with pytest.raises(SandboxProviderError, match="initialization failed"):
            E2BSandboxRuntimeProvider().create(_spec(), timeout=300)
        assert _E2BSandboxClass.sandbox.killed is True
    finally:
        _E2BCommands.bootstrap_exit_code = 0


def test_e2b_process_preserves_exit_code_and_reconnectable_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    process = E2BProcess(raw, "svc-control")

    result = process.exec("echo output")
    secret = "must-not-appear-in-command"
    command = process.execute_session_command(
        "alk-harness",
        SandboxCommandRequest(
            command="sleep 60",
            env={"PROVIDER_TOKEN": secret},
            run_async=True,
        ),
    )

    assert result.exit_code == 7
    assert result.stdout == "output"
    assert result.stderr == "problem"
    assert command.cmd_id.startswith("73:")
    assert (
        process.get_session_command("alk-harness", command.cmd_id).status == "running"
    )

    [(submitted_command, submitted_options)] = [
        call for call in raw.commands.calls if call[1].get("background")
    ]
    assert secret not in submitted_command
    assert submitted_options["envs"] == {
        "PROVIDER_TOKEN": secret,
        "ALK_HANDLER_ISOLATION": "namespace",
    }


def test_e2b_recovers_finished_entrypoint_without_its_submission_reply(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    token = uuid.uuid4()
    request = SandboxCommandRequest(
        command="true", run_async=True, recovery_token=token
    )
    command = E2BProcess(raw, "svc-control").execute_session_command("entry", request)
    path = f"/run/futureagi/provider-commands/{token.hex}.exit"
    assert path in raw.commands.calls[-1][0]

    # A different worker has only the persisted attempt id, not the pid.
    process = E2BProcess(raw, "svc-control")
    assert process.recover_command_id("entry", token, request_timeout=5) is None
    raw.files.write(path, "4")
    recovered = process.recover_command_id("entry", token, request_timeout=5)
    assert len(raw.commands.calls) == 1
    assert process.get_session_command("entry", recovered).exit_code == 4
    assert process.get_session_command("entry", command.cmd_id).exit_code == 4


def test_e2b_recovers_a_running_entrypoint_by_its_token(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    token = uuid.uuid4()
    request = SandboxCommandRequest(
        command="sleep 60", run_async=True, recovery_token=token
    )
    E2BProcess(raw, "svc-control").execute_session_command("entry", request)
    submitted = raw.commands.calls[-1][0]
    # The submission reply was lost while the wrapper still runs.
    raw.commands.list = lambda **_kwargs: [
        SimpleNamespace(pid=12, cmd="/bin/bash", args=["-l", "-c", "sleep 1"]),
        SimpleNamespace(pid=73, cmd="/bin/bash", args=["-l", "-c", submitted]),
    ]

    process = E2BProcess(raw, "svc-control")
    recovered = process.recover_command_id("entry", token, request_timeout=5)

    assert recovered == f"73:{token.hex}"
    assert len(raw.commands.calls) == 1
    assert process.get_session_command("entry", recovered).status == "running"


_COMMAND_DIR = "/run/futureagi/provider-commands"


def _tokenless_wrapper(token: str) -> str:
    """The background command as the adapter submitted it before commands carried a
    recovery token: its log and exit file are named by a random token of its own."""
    return (
        f"mkdir -p {_COMMAND_DIR}; set +e; ( sleep 60 ) > {_COMMAND_DIR}/{token}.log "
        "2>&1; _futureagi_code=$?; printf '%s' \"$_futureagi_code\" > "
        f"{_COMMAND_DIR}/{token}.exit; "
        'exit "$_futureagi_code"'
    )


def _listing(raw, names):
    """Answer the adapter's listing of the command directory with ``names``."""
    run = raw.commands.run

    def answer(command, **kwargs):
        if f"ls -1 {_COMMAND_DIR}" not in command:
            return run(command, **kwargs)
        marker = re.search(r"(__FUTUREAGI_EXIT_[0-9a-f]+__)", command)
        assert marker is not None
        listed = [*names, f"{marker.group(1)}0"]
        return SimpleNamespace(stdout="\n".join(listed) + "\n", stderr="")

    raw.commands.run = answer


def test_e2b_recovers_a_running_entrypoint_submitted_without_a_token(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    legacy = uuid.uuid4().hex
    chat = SimpleNamespace(
        pid=12,
        cmd="/bin/bash",
        args=["-l", "-c", "python -m fi.alk.harness.hosted_chat_entrypoint"],
    )
    wrapper = SimpleNamespace(
        pid=73, cmd="/bin/bash", args=["-l", "-c", _tokenless_wrapper(legacy)]
    )
    raw.commands.list = lambda **_kwargs: [chat, wrapper]
    process = E2BProcess(raw, "svc-control")
    attempt = uuid.uuid4()

    # Looked for only by the attempt's token, the token-less command is not found.
    assert process.recover_command_id("entry", attempt, request_timeout=5) is None
    recovered = process.recover_command_id(
        "entry", attempt, request_timeout=5, legacy_others=["hosted_chat_entrypoint"]
    )

    # The chat runtime's command is told apart; the one wrapper left is the entrypoint.
    assert recovered == f"73:{legacy}"
    assert raw.commands.calls == []
    assert process.get_session_command("entry", recovered).status == "running"


def test_e2b_recovers_a_finished_entrypoint_submitted_without_a_token(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    legacy, chat = uuid.uuid4().hex, uuid.uuid4().hex
    raw.commands.list = lambda **_kwargs: []
    raw.files.write(f"{_COMMAND_DIR}/{legacy}.exit", "3")
    _listing(raw, [f"{chat}.exit", f"{chat}.log", f"{legacy}.exit", f"{legacy}.log"])
    process = E2BProcess(raw, "svc-control")
    attempt = uuid.uuid4()

    recovered = process.recover_command_id(
        "entry",
        attempt,
        request_timeout=5,
        legacy_others=["hosted_chat_entrypoint", f"41:{chat}"],
    )

    assert recovered == f"0:{legacy}"
    assert process.get_session_command("entry", recovered).exit_code == 3
    # Two finished commands neither of which is known as the chat's: the entrypoint is
    # not guessed.
    assert (
        process.recover_command_id(
            "entry",
            attempt,
            request_timeout=5,
            legacy_others=["hosted_chat_entrypoint"],
        )
        is None
    )


def test_e2b_isolation_probe_failure_is_not_a_sent_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()

    class _ProbeTimesOut(_E2BCommands):
        def run(self, command, **kwargs):
            if "test -f /opt/alk/process-isolation" in command:
                raise TimeoutError("probe timed out")
            return super().run(command, **kwargs)

    raw.commands = _ProbeTimesOut()

    with pytest.raises(SandboxCommandNotSentError):
        _session(E2BProcess(raw, "svc-control"), isolate=True)
    # The entrypoint itself never ran.
    assert raw.commands.calls == []


class _E2BIsolationCommands(_E2BCommands):
    """An image that has, or lacks, the per-user isolation marker."""

    def __init__(self, marker: bool):
        super().__init__()
        self.marker = marker

    def run(self, command, **kwargs):
        if "test -f /opt/alk/process-isolation" in command:
            self.calls.append((command, kwargs))
            found = re.search(r"(__FUTUREAGI_EXIT_[0-9a-f]+__)", command).group(1)
            return SimpleNamespace(
                stdout=f"{found}{0 if self.marker else 1}\n", stderr=""
            )
        return super().run(command, **kwargs)


# A build's session: the two harness entrypoints around a step that is not one.
_STEPS = (
    SandboxCommandStep(
        "python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json",
        harness=True,
    ),
    SandboxCommandStep("python -m fi.alk.harness.cli scenarios extend --count 4"),
    SandboxCommandStep(
        "python -m fi.alk.harness.hosted_entrypoint /work/job.json", harness=True
    ),
)
_COMMAND = " && ".join(step.command for step in _STEPS)


def _session(process, *, isolate):
    process.execute_session_command(
        "alk-harness",
        SandboxCommandRequest(
            command=_COMMAND,
            env={"PATH": "/usr/bin"},
            run_async=True,
            steps=_STEPS if isolate else (),
        ),
    )
    return process._sandbox.commands.calls[-1]


def _drops(command):
    """Each step's drop to the sandbox user: its setpriv flags and env, and the step it runs."""
    tokens = shlex.split(command)
    drops = []
    for index, token in enumerate(tokens):
        if token == "setpriv":
            end = tokens.index("-c", index)
            drops.append((tokens[index:end], tokens[end + 1]))
    return drops


def test_e2b_isolation_grants_only_the_harness_steps(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    raw.commands = _E2BIsolationCommands(marker=True)

    command, options = _session(E2BProcess(raw, "svc-control"), isolate=True)

    assert options["user"] == "root"  # only to wrap each step
    assert options["envs"] == {"PATH": "/usr/bin", "ALK_HANDLER_ISOLATION": "namespace"}
    drops = _drops(command)
    assert [step for _, step in drops] == [
        f"umask 077; {step.command}" for step in _STEPS
    ]
    caps = "+chown,+dac_override,+fowner,+kill,+setgid,+setuid"
    for (flags, _), step in zip(drops, _STEPS, strict=True):
        assert flags[1:4] == [
            "--reuid=svc-control",
            "--regid=svc-control",
            "--init-groups",
        ]
        assert "HOME=/home/svc-control" in flags and "sh" == flags[-1]
        if step.harness:
            assert f"--inh-caps={caps}" in flags and f"--ambient-caps={caps}" in flags
            assert "ALK_PROCESS_ISOLATION=required" in flags
        else:
            # Extend and everything else between the entrypoints holds no capability.
            assert "--inh-caps=-all" in flags and "--ambient-caps=-all" in flags
            assert not [flag for flag in flags if caps in flag]
            assert "ALK_PROCESS_ISOLATION=required" not in flags


def test_e2b_isolation_locks_work_down_as_root_and_always_writes_the_exit_code(
    monkeypatch,
):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    raw.commands = _E2BIsolationCommands(marker=True)

    command, _options = _session(E2BProcess(raw, "svc-control"), isolate=True)

    # The commands directory and the log stay the sandbox user's, so its later sessions can write
    # theirs and the poller can read them.
    assert command.startswith(
        "install -d -m 0700 -o svc-control -g svc-control /run/futureagi/provider-commands && "
        "install -m 0600 -o svc-control -g svc-control /dev/null /run/futureagi/provider-commands/"
    )
    # /work is closed before the first step, by root: a relaunch can find files a declared user owns.
    assert "( chmod -R go-rwx /work && chmod 0711 /work && setpriv " in command
    # The exit code is written by the root shell after the steps, so a drop that fails to start
    # still ends with its code instead of reading as a command that disappeared.
    steps_end = command.rindex(") >> /run/futureagi/provider-commands/")
    written = command.index("python3 -I -c ")
    assert steps_end < written
    tail = command[written:]
    assert "/run/futureagi/provider-commands/" in tail
    assert ".exit" in tail
    assert "O_NOFOLLOW" in tail
    assert "fchown" in tail
    assert "svc-control" in tail
    assert "chown svc-control:svc-control" not in tail


def test_e2b_without_the_image_marker_runs_exactly_today_s_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    raw.commands = _E2BIsolationCommands(marker=False)
    process = E2BProcess(raw, "svc-control")

    with structlog.testing.capture_logs() as logged:
        asked, asked_options = _session(process, isolate=True)
    plain, plain_options = _session(process, isolate=False)

    pattern = re.compile(r"provider-commands/[0-9a-f]+\.")
    assert pattern.sub("X.", asked) == pattern.sub("X.", plain)
    assert asked_options["user"] == plain_options["user"] == "svc-control"
    assert "ALK_PROCESS_ISOLATION" not in asked and "setpriv" not in asked
    # Isolation is expected once the image carries it: an image without it says so.
    assert [one["event"] for one in logged] == ["hosted_isolation_marker_missing"]


def test_a_request_s_steps_must_be_its_command():
    with pytest.raises(ValueError):
        SandboxCommandRequest(command="python -m one", steps=_STEPS)


def test_e2b_a_request_without_isolation_never_checks_the_image(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    raw.commands = _E2BIsolationCommands(marker=True)

    command, options = _session(E2BProcess(raw, "svc-control"), isolate=False)

    assert options["user"] == "svc-control" and "setpriv" not in command
    assert not any("process-isolation" in sent for sent, _ in raw.commands.calls)


@pytest.mark.parametrize("weaker", ["process", "in-process", ""])
def test_the_platform_s_command_settings_are_applied_last(weaker):
    asked = {"PATH": "/usr/bin", "ALK_HANDLER_ISOLATION": weaker}

    env = hosted_command_env(asked)

    assert env == {"PATH": "/usr/bin", "ALK_HANDLER_ISOLATION": "namespace"}
    # The caller's own settings are left as they were.
    assert asked["ALK_HANDLER_ISOLATION"] == weaker
    assert hosted_command_env() == {"ALK_HANDLER_ISOLATION": "namespace"}
    assert hosted_command_env(None) == dict(PLATFORM_COMMAND_ENV)
    with pytest.raises(TypeError):
        PLATFORM_COMMAND_ENV["ALK_HANDLER_ISOLATION"] = "process"


# A caller can ask for in-process handlers, or clear the setting; neither reaches the SDK.
_WEAKER = [
    None,
    {},
    {"ALK_HANDLER_ISOLATION": "process"},
    {"ALK_HANDLER_ISOLATION": "in-process"},
    {"ALK_HANDLER_ISOLATION": ""},
]


@pytest.mark.parametrize("asked", _WEAKER)
def test_every_e2b_command_runs_with_handler_isolation(monkeypatch, asked):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    raw.commands = _E2BIsolationCommands(marker=True)
    process = E2BProcess(raw, "svc-control")
    env = None if asked is None else {"PATH": "/usr/bin", **asked}

    process.exec("echo output", env=env)
    process.execute_session_command(
        "alk-harness", SandboxCommandRequest(command="python -m one", env=env)
    )
    process.execute_session_command(
        "alk-harness",
        SandboxCommandRequest(command="sleep 60", env=env, run_async=True),
    )
    isolated, isolated_options = _session(process, isolate=True)
    if env is not None:
        process.execute_session_command(
            "alk-harness",
            SandboxCommandRequest(
                command=_COMMAND, env=env, run_async=True, steps=_STEPS
            ),
        )

    assert "setpriv" in isolated and isolated_options["user"] == "root"
    # exec, a session run in the foreground and one in the background, and an isolated session
    # (its image check and its root shell).
    assert len(raw.commands.calls) == (5 if env is None else 7)
    for _command, options in raw.commands.calls:
        assert options["envs"]["ALK_HANDLER_ISOLATION"] == "namespace"
        if env is not None and "PATH" in options["envs"]:
            assert options["envs"]["PATH"] == "/usr/bin"
    if env is not None:
        assert env.get("ALK_HANDLER_ISOLATION") == asked.get("ALK_HANDLER_ISOLATION")


def test_e2b_bootstrap_runs_with_handler_isolation(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    settings.E2B_API_KEY = "e2b-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    monkeypatch.setattr(_E2BSandboxClass, "sandbox", _E2BSandbox())

    E2BSandboxRuntimeProvider().create(_spec(), timeout=300)

    [(bootstrap, options)] = _E2BSandboxClass.sandbox.commands.calls
    assert bootstrap.startswith("install -d -o svc-control ")
    assert options["user"] == "root"
    assert options["envs"] == {"ALK_HANDLER_ISOLATION": "namespace"}
    # The template's build is not the kit's build id; the platform passes none of its own.
    assert "ALK_BUILD_ID" not in options["envs"]


def test_e2b_process_fails_when_command_disappears_without_exit_marker(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    process = E2BProcess(raw, "svc-control")

    with pytest.raises(
        SandboxProviderError, match="disappeared without an exit marker"
    ):
        process.get_session_command("alk-harness", "99:missing")

    # Both the initial check and the post-list recheck ran before raising.
    assert len(raw.commands.calls) == 2


def _ends_between_the_status_checks(raw, *, log: str, exit_code: str = "0"):
    """``commands.list`` for a command whose wrapper writes its files and ends
    after the exit file was looked for and before the processes are listed."""

    def list_processes(**_kwargs):
        for command, options in raw.commands.calls:
            if not options.get("background"):
                continue
            exit_path = re.search(r"[^'\s]+/[0-9a-f]{32}\.exit", command).group(0)
            raw.files.write(exit_path, exit_code)
            raw.files.write(exit_path.removesuffix(".exit") + ".log", log)
        return []

    return list_processes


def test_e2b_reads_a_command_that_ends_between_the_two_status_checks(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    process = E2BProcess(raw, "svc-control")
    started = process.execute_session_command(
        "entry", SandboxCommandRequest(command="true", run_async=True)
    )
    monkeypatch.setattr(
        raw.commands, "list", _ends_between_the_status_checks(raw, log="done")
    )

    command = process.get_session_command("entry", started.cmd_id)

    assert (command.exit_code, command.status) == (0, "finished")


def test_e2b_keeps_a_reading_that_ends_between_the_two_status_checks(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    monkeypatch.setattr(
        raw.commands,
        "list",
        _ends_between_the_status_checks(raw, log="outcome=success"),
    )
    sandbox = SimpleNamespace(id=raw.sandbox_id, process=E2BProcess(raw, "svc-control"))

    exit_code, output, _finished_at = _run_async_reading(
        sandbox,
        command="true",
        env={},
        timeout=60,
        started_at=timezone.now(),
        secret_values=(),
        on_progress=None,
    )

    assert (exit_code, output) == (0, "outcome=success")


def test_e2b_recheck_reads_nonzero_exit_forwards_timeout_and_logs_warning(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())

    # Normal first-read completion does not log the recheck warning.
    normal_raw = _E2BSandbox()
    normal_process = E2BProcess(normal_raw, "svc-control")
    normal_started = normal_process.execute_session_command(
        "entry", SandboxCommandRequest(command="true", run_async=True)
    )
    token = normal_started.cmd_id.partition(":")[2]
    normal_raw.files.write(f"/run/futureagi/provider-commands/{token}.exit", "0")
    with structlog.testing.capture_logs() as normal_logs:
        normal_cmd = normal_process.get_session_command(
            "entry", normal_started.cmd_id, request_timeout=7
        )
    assert (normal_cmd.exit_code, normal_cmd.status) == (0, "finished")
    assert not any(
        entry.get("event") == "e2b_command_exit_marker_found_on_recheck"
        for entry in normal_logs
    )

    # Second-read recovery preserves non-zero exit code, forwards timeout, and warns once.
    race_raw = _E2BSandbox()
    race_process = E2BProcess(race_raw, "svc-control")
    race_started = race_process.execute_session_command(
        "entry", SandboxCommandRequest(command="false", run_async=True)
    )
    monkeypatch.setattr(
        race_raw.commands,
        "list",
        _ends_between_the_status_checks(race_raw, log="killed", exit_code="137"),
    )
    with structlog.testing.capture_logs() as race_logs:
        race_cmd = race_process.get_session_command(
            "entry", race_started.cmd_id, request_timeout=7
        )

    assert (race_cmd.exit_code, race_cmd.status) == (137, "finished")
    exec_calls = [
        options
        for _cmd, options in race_raw.commands.calls
        if not options.get("background")
    ]
    assert len(exec_calls) == 2
    assert all(
        (options["user"], options["timeout"]) == ("svc-control", 7)
        for options in exec_calls
    )
    warnings = [
        entry
        for entry in race_logs
        if entry.get("event") == "e2b_command_exit_marker_found_on_recheck"
    ]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["sandbox_id"] == "e2b-sandbox"
    assert warnings[0]["command_id"] == race_started.cmd_id
    assert warnings[0]["exit_code"] == 137


@pytest.mark.parametrize(
    "marker",
    [b"exited", b"0" + b" " * 64],
    ids=["malformed", "over-the-cap"],
)
def test_e2b_recheck_enforces_exit_file_cap_and_rejects_malformed_marker(
    monkeypatch, marker
):
    reads = []
    files: dict[str, bytes] = {}
    process = _log_process(monkeypatch, files, ceiling=64, reads=reads)

    def list_after_marker_written(**_kwargs):
        files[_EXIT_PATH] = marker
        return []

    process._sandbox.commands.list = list_after_marker_written

    with pytest.raises(ValueError):
        process.get_session_command("alk-harness", _LOG_ID)

    # Both reads stayed capped at 33 bytes; the exit file was never read whole.
    assert reads == [Read("head", _EXIT_PATH, 33), Read("head", _EXIT_PATH, 33)]


@pytest.mark.parametrize(
    ("exc_name", "expected_cls"),
    [
        ("SandboxNotFoundException", SandboxNotFoundError),
        ("SandboxException", SandboxProviderError),
    ],
    ids=["sandbox-not-found", "provider-error"],
)
def test_e2b_recheck_propagates_provider_errors_instead_of_disappeared(
    monkeypatch, exc_name, expected_cls
):
    fake_e2b = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    raw = _E2BSandbox()
    process = E2BProcess(raw, "svc-control")
    orig_run = raw.commands.run
    run_calls = 0

    def fail_on_recheck(command, **kwargs):
        nonlocal run_calls
        run_calls += 1
        if run_calls == 2:
            raise getattr(fake_e2b, exc_name)("provider boom")
        return orig_run(command, **kwargs)

    monkeypatch.setattr(raw.commands, "run", fail_on_recheck)
    monkeypatch.setattr(raw.commands, "list", lambda **_kwargs: [])

    with pytest.raises(expected_cls) as exc_info:
        process.get_session_command("alk-harness", "99:missing")

    assert "disappeared without an exit marker" not in str(exc_info.value)
    assert run_calls == 2


def test_e2b_reports_a_missing_file_apart_from_a_missing_sandbox(monkeypatch):
    """A caller treats a missing sandbox as gone; a missing file in a live one is not that."""
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    files = E2BFilesystem(raw, "svc-control")

    with pytest.raises(SandboxFileNotFoundError) as missing:
        files.download_file("/work/builder-cost.json")
    assert not isinstance(missing.value, SandboxNotFoundError)
    assert isinstance(missing.value, SandboxProviderError)

    raw.files.values["/work/builder-cost.json"] = b"{}"
    assert files.download_file("/work/builder-cost.json") == b"{}"


class _E2BReaderGonePartWay:
    """A stream whose file is reported missing after its first chunk."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def __iter__(self):
        from e2b import FileNotFoundException

        yield b"{"
        raise FileNotFoundException("/work/seed-result.json")


@pytest.mark.parametrize("when", ["on-open", "part-way"])
def test_e2b_reports_a_missing_file_from_a_stream_as_missing(monkeypatch, when):
    """A stream reports a missing file as download_file does, not as a lost sandbox.
    'on-open' is existing behaviour, kept so it stays covered; 'part-way' is the case
    a stream read that fails after its first chunk needs."""
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    if when == "part-way":
        raw.files.read = lambda *_args, **_kwargs: _E2BReaderGonePartWay()
    files = E2BFilesystem(raw, "svc-control")

    with pytest.raises(SandboxFileNotFoundError) as missing:
        list(files.download_file_stream("/work/seed-result.json"))
    assert not isinstance(missing.value, SandboxNotFoundError)


_LOG_ID = "73:tok"
_LOG_PATH = "/run/futureagi/provider-commands/tok.log"
_OVER_CEILING = "[command log exceeded the 16 MiB read ceiling]"
# A key file's text; the header is built at run time so none sits in the source.
_KEY_HEADER = "-----" + "BEGIN PRIVATE KEY-----"
_KEY_FILE = (
    f"{_KEY_HEADER}\n"
    "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQDf3kz9Wq7nRt2L\n"
    "x8Hc1vYb6PsMe4Ju0aGi5NoKd3TrQ9wZl7FhXc2UyB8mVe1OqS4gIa6jDp0EtRn\n"
    "-----END PRIVATE KEY-----"
)


def _whole_read(*_args, **_kwargs):
    raise AssertionError("a command's file was read whole")


def _log_process(monkeypatch, files, *, ceiling, reads):
    """The E2B adapter, its log ceiling ``ceiling`` bytes, over a guest that answers
    bounded reads from ``files``. Reading a command's log or exit file whole fails
    the test."""
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    monkeypatch.setattr(
        "simulate.services.hosted_sandbox.e2b._COMMAND_LOG_CEILING_BYTES", ceiling
    )
    raw = SimpleNamespace(
        sandbox_id="e2b-sandbox",
        commands=RecordingCommands(reading_exec(files, reads=reads)),
        files=SimpleNamespace(read=_whole_read),
    )
    return E2BProcess(raw, "svc-control")


def test_an_e2b_command_log_over_the_ceiling_comes_back_as_a_note_alone(monkeypatch):
    reads = []
    log = b"guest-log-line\n" * 8
    process = _log_process(monkeypatch, {_LOG_PATH: log}, ceiling=64, reads=reads)

    logs = process.get_session_command_logs("alk-harness", _LOG_ID, request_timeout=30)

    # Not one byte of the log, so no part of a secret in it reaches a sink.
    assert logs.output == _OVER_CEILING
    assert "guest-log" not in logs.output
    # The guest was asked for the ceiling and one byte, as the adapter's user, with
    # time to move a whole ceiling even when the caller allows less.
    assert reads == [Read("head", _LOG_PATH, 65)]
    [(_command, options)] = process._sandbox.commands.calls
    assert (options["user"], options["timeout"]) == ("svc-control", 60)


def test_an_e2b_command_log_under_the_ceiling_is_read_whole(monkeypatch):
    reads = []
    text = f"loading the key\n{_KEY_FILE}\ncafé ready\r\n"
    process = _log_process(
        monkeypatch, {_LOG_PATH: text.encode()}, ceiling=4096, reads=reads
    )

    output = process.get_session_command_logs("alk-harness", _LOG_ID).output

    # The text E2B's whole-file read gave, so redaction sees the whole key.
    assert output == text
    assert reads == [Read("head", _LOG_PATH, 4097)]
    redacted = redact_log_text(output, [_KEY_FILE])
    assert redacted == "loading the key\n[REDACTED]\ncafé ready\r\n"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({}, ""),
        ({_LOG_PATH: b""}, ""),
        ({_LOG_PATH: b"caf\xc3\xa9\r\n\xff"}, "café\r\n\N{REPLACEMENT CHARACTER}"),
    ],
    ids=["missing", "empty", "not-utf-8"],
)
def test_an_e2b_command_log_reads_as_e2b_s_text_read_did(monkeypatch, files, expected):
    reads = []
    process = _log_process(monkeypatch, files, ceiling=64, reads=reads)

    logs = process.get_session_command_logs("alk-harness", _LOG_ID)

    assert logs.output == expected
    assert reads == [Read("head", _LOG_PATH, 65)]


def _erased(size):
    """``size`` bytes that redaction deletes: ANSI resets, then NULs."""
    ansi = b"\x1b[0m" * (size // 8)
    return ansi + b"\x00" * (size - len(ansi))


@pytest.mark.parametrize("over", [False, True], ids=["at-the-ceiling", "past-it"])
def test_padding_cannot_cut_an_e2b_command_log_inside_a_secret(monkeypatch, over):
    """Padding that redaction deletes still counts toward the ceiling. The log is
    read whole, so redaction sees all of the key, or not at all: never cut in it."""
    key = _KEY_FILE.encode()
    # Past it, a cut at the ceiling would end half way through the key.
    log = _erased(1024 - (len(key) // 2 if over else len(key))) + key
    reads = []
    process = _log_process(monkeypatch, {_LOG_PATH: log}, ceiling=1024, reads=reads)

    output = process.get_session_command_logs("alk-harness", _LOG_ID).output
    redacted = redact_log_text(output, [_KEY_FILE])

    assert reads == [Read("head", _LOG_PATH, 1025)]
    if over:
        assert output == _OVER_CEILING
    else:
        assert output == log.decode()
        assert redacted == "[REDACTED]"
    for line in _KEY_FILE.splitlines():
        assert line not in redacted


def test_the_command_log_ceiling_stays_above_the_diagnostics_cuts():
    """Diagnostics keep a cut of a log read whole: a log they would cut must not come
    back as the over-ceiling note instead."""
    from simulate.services import hosted_harness_diagnostics as diagnostics
    from simulate.services.hosted_sandbox import e2b

    assert e2b._COMMAND_LOG_CEILING_BYTES > diagnostics._ENTRYPOINT_LOG_LIMIT_BYTES
    assert e2b._COMMAND_LOG_CEILING_BYTES > diagnostics._EPHEMERAL_LOG_LIMIT_BYTES


_EXIT_PATH = "/run/futureagi/provider-commands/tok.exit"


@pytest.mark.parametrize(
    ("marker", "code"),
    [(b"0", 0), (b"137", 137), (b" 2\n", 2)],
    ids=["success", "killed", "padded"],
)
def test_an_e2b_exit_file_is_read_capped_and_parsed_as_before(
    monkeypatch, marker, code
):
    reads = []
    process = _log_process(monkeypatch, {_EXIT_PATH: marker}, ceiling=64, reads=reads)

    command = process.get_session_command("alk-harness", _LOG_ID, request_timeout=7)

    assert command.exit_code == code
    assert (command.cmd_id, command.status) == (_LOG_ID, "finished")
    # The cap and one byte, as the adapter's user, in the caller's time.
    assert reads == [Read("head", _EXIT_PATH, 33)]
    [(_command, options)] = process._sandbox.commands.calls
    assert (options["user"], options["timeout"]) == ("svc-control", 7)


@pytest.mark.parametrize(
    "marker",
    # Padded past the cap, a whole read would have parsed it as a success.
    [b"exited", b"0" + b" " * 64],
    ids=["malformed", "over-the-cap"],
)
def test_an_e2b_exit_file_over_its_cap_fails_as_a_malformed_one_does(
    monkeypatch, marker
):
    reads = []
    process = _log_process(monkeypatch, {_EXIT_PATH: marker}, ceiling=64, reads=reads)

    with pytest.raises(ValueError):
        process.get_session_command("alk-harness", _LOG_ID)

    # Only the cap and one byte left the guest; the file was never read whole.
    assert reads == [Read("head", _EXIT_PATH, 33)]


def test_e2b_template_capacity_fails_closed(settings):
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400

    with pytest.raises(SandboxProviderConfigurationError, match="requires 8 vCPU"):
        E2BSandboxRuntimeProvider.validate_requested_resources(8, 8192, 10)


def test_e2b_continuous_runtime_limit_fails_closed(settings):
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600

    with pytest.raises(
        SandboxProviderConfigurationError, match="requires a 7200-second"
    ):
        E2BSandboxRuntimeProvider.validate_requested_resources(4, 8192, 10, 7200)


def test_unknown_sandbox_provider_fails_closed(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "unknown"

    with pytest.raises(SandboxProviderConfigurationError, match="unsupported"):
        sandbox_provider_name()


def test_e2b_require_isolation_without_marker_raises(monkeypatch):
    from simulate.services.hosted_sandbox import SandboxIsolationUnavailable

    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    raw.commands = _E2BIsolationCommands(marker=False)
    process = E2BProcess(raw, "svc-control")

    with pytest.raises(SandboxIsolationUnavailable, match="isolation marker missing"):
        process.execute_session_command(
            "rl-serve",
            SandboxCommandRequest(
                command=_COMMAND,
                steps=_STEPS,
                run_async=True,
                require_isolation=True,
            ),
        )


def test_e2b_require_isolation_on_synchronous_command_raises(monkeypatch):
    from simulate.services.hosted_sandbox import SandboxIsolationUnavailable

    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    raw = _E2BSandbox()
    raw.commands = _E2BIsolationCommands(marker=True)
    process = E2BProcess(raw, "svc-control")

    with pytest.raises(
        SandboxIsolationUnavailable, match="synchronous session commands cannot isolate"
    ):
        process.execute_session_command(
            "rl-serve",
            SandboxCommandRequest(
                command=_COMMAND,
                steps=_STEPS,
                run_async=False,
                require_isolation=True,
            ),
        )


def test_daytona_refuses_require_isolation():
    from simulate.services.hosted_sandbox.base import SandboxIsolationUnavailable
    from simulate.services.hosted_sandbox.daytona import DaytonaProcessProxy

    proxy = DaytonaProcessProxy(object())
    with pytest.raises(SandboxIsolationUnavailable, match="provider cannot isolate"):
        proxy.execute_session_command(
            "rl-serve",
            SandboxCommandRequest(
                command=_COMMAND,
                steps=_STEPS,
                require_isolation=True,
            ),
        )


def _rich_e2b_module(sandbox_cls):
    base_err = type("SandboxException", (Exception,), {})
    return SimpleNamespace(
        Sandbox=sandbox_cls,
        SandboxException=base_err,
        SandboxNotFoundException=type("SandboxNotFoundException", (base_err,), {}),
        FileNotFoundException=type("FileNotFoundException", (base_err,), {}),
        RateLimitException=type("RateLimitException", (base_err,), {}),
        AuthenticationException=type("AuthenticationException", (Exception,), {}),
        InvalidArgumentException=type("InvalidArgumentException", (base_err,), {}),
        TemplateException=type("TemplateException", (base_err,), {}),
        TimeoutException=type("TimeoutException", (base_err,), {}),
        NotEnoughSpaceException=type("NotEnoughSpaceException", (base_err,), {}),
    )


def test_e2b_exception_translation_maps_429_and_status_codes(settings, monkeypatch):
    from simulate.services.hosted_sandbox import SandboxCapacityError

    class _ErrorSandbox:
        exc_to_raise = None

        @classmethod
        def create(cls, **_kwargs):
            raise cls.exc_to_raise

    fake_e2b = _rich_e2b_module(_ErrorSandbox)
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.E2B_API_KEY = "e2b-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS = 0.0

    provider = E2BSandboxRuntimeProvider()

    _ErrorSandbox.exc_to_raise = fake_e2b.RateLimitException("429: too many sandboxes")
    with pytest.raises(SandboxCapacityError) as exc_info:
        provider.create(_spec(), timeout=60)
    assert exc_info.value.status_code == 429

    _ErrorSandbox.exc_to_raise = fake_e2b.SandboxException("429: concurrent limit")
    with pytest.raises(SandboxCapacityError) as exc_info:
        provider.create(_spec(), timeout=60)
    assert exc_info.value.status_code == 429

    cases = [
        (fake_e2b.AuthenticationException("401: bad key"), 401),
        (fake_e2b.InvalidArgumentException("400: bad arg"), 400),
        (fake_e2b.TemplateException("422: bad template"), 422),
        (fake_e2b.TimeoutException("408: timed out"), 408),
        (fake_e2b.NotEnoughSpaceException("507: full"), 507),
        (fake_e2b.SandboxException("403: forbidden"), 403),
    ]
    for sdk_exc, expected_status in cases:
        _ErrorSandbox.exc_to_raise = sdk_exc
        with pytest.raises(SandboxProviderError) as exc_info:
            provider.create(_spec(), timeout=60)
        assert not isinstance(exc_info.value, SandboxCapacityError)
        assert exc_info.value.status_code == expected_status


def test_e2b_init_failure_with_failed_kill_attaches_unverified_sandbox_id(
    settings, monkeypatch
):
    fake_e2b = None

    class _FailingInitCommands:
        def run(self, *_args, **_kwargs):
            raise fake_e2b.SandboxException("500: init failed")

    class _UnkillableSandbox:
        sandbox_id = "e2b-leaked-99"
        traffic_access_token = "tok"

        def __init__(self):
            self.commands = _FailingInitCommands()

        def kill(self):
            raise fake_e2b.SandboxException("503: kill failed")

    class _SandboxCls:
        @classmethod
        def create(cls, **_kwargs):
            return _UnkillableSandbox()

    fake_e2b = _rich_e2b_module(_SandboxCls)
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.E2B_API_KEY = "e2b-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS = 0.0

    provider = E2BSandboxRuntimeProvider()
    with pytest.raises(SandboxProviderError) as exc_info:
        provider.create(_spec(), timeout=60)
    assert exc_info.value.unverified_sandbox_id == "e2b-leaked-99"


def test_e2b_sandbox_delete_releases_platform_slot_and_init_kill_failure_retains_slot(
    settings, monkeypatch
):
    from simulate.services.hosted_sandbox import e2b as e2b_mod

    fake_e2b = None
    created_ids: list[str] = []
    mode = {"init": "ok", "kill": "ok"}

    class _Commands:
        def run(self, *_args, **_kwargs):
            if mode["init"] == "fail":
                raise fake_e2b.SandboxException("500: init failed")
            return SimpleNamespace(exit_code=0)

    class _FakeSandbox:
        def __init__(self, sandbox_id: str) -> None:
            self.sandbox_id = sandbox_id
            self.traffic_access_token = "tok"
            self.commands = _Commands()

        def kill(self) -> bool:
            if mode["kill"] == "fail":
                raise fake_e2b.SandboxException("503: kill failed")
            if mode["kill"] == "not_found":
                raise fake_e2b.SandboxNotFoundException("404: already gone")
            return True

    class _SandboxCls:
        @classmethod
        def create(cls, **_kwargs):
            sbx_id = f"sbx-slot-{len(created_ids) + 1}"
            created_ids.append(sbx_id)
            return _FakeSandbox(sbx_id)

    fake_e2b = _rich_e2b_module(_SandboxCls)
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.E2B_API_KEY = "e2b-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT = 1
    settings.ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS = 0.0

    from simulate.services.hosted_sandbox import SandboxCapacityError

    e2b_mod.reset_platform_slots()
    try:
        provider = E2BSandboxRuntimeProvider()

        # Direct E2BSandbox.delete() must release its slot so the next create succeeds.
        sbx1 = provider.create(_spec(), timeout=60)
        assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1
        with pytest.raises(SandboxCapacityError):
            provider.create(_spec(), timeout=60)
        sbx1.delete()
        assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 0
        sbx2 = provider.create(_spec(), timeout=60)
        sbx2.delete()
        assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 0

        # Init failure with failed kill attaches unverified_sandbox_id and keeps slot reserved.
        mode["init"] = "fail"
        mode["kill"] = "fail"
        with pytest.raises(SandboxProviderError) as orphan_exc:
            provider.create(_spec(), timeout=60)
        orphan_id = orphan_exc.value.unverified_sandbox_id
        assert orphan_id == created_ids[-1]
        assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1
        with pytest.raises(SandboxCapacityError):
            provider.create(_spec(), timeout=60)
        e2b_mod.reset_platform_slots()

        # Init failure with confirmed kill releases the slot.
        mode["kill"] = "ok"
        with pytest.raises(SandboxProviderError) as killed_exc:
            provider.create(_spec(), timeout=60)
        assert killed_exc.value.unverified_sandbox_id is None
        assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 0

        # Init failure when sandbox is already absent (404) also releases the slot.
        mode["kill"] = "not_found"
        with pytest.raises(SandboxProviderError) as gone_exc:
            provider.create(_spec(), timeout=60)
        assert gone_exc.value.unverified_sandbox_id is None
        assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 0
    finally:
        e2b_mod.reset_platform_slots()


def test_e2b_create_and_get_fail_fast_on_rate_limit_without_retrying(
    settings, monkeypatch
):
    from simulate.services.hosted_sandbox import SandboxCapacityError
    from simulate.services.hosted_sandbox import e2b as e2b_mod

    fake_e2b = None
    calls = {"create": 0, "connect": 0}
    sleeps: list[float] = []
    connect_mode = {"succeed_on": None}

    class _RateLimitedSandbox:
        @classmethod
        def create(cls, **_kwargs):
            calls["create"] += 1
            raise fake_e2b.RateLimitException("429: too many sandboxes")

        @classmethod
        def connect(cls, sandbox_id, **_kwargs):
            calls["connect"] += 1
            if (
                connect_mode["succeed_on"] is not None
                and calls["connect"] >= connect_mode["succeed_on"]
            ):
                return SimpleNamespace(
                    sandbox_id=sandbox_id,
                    traffic_access_token="tok",
                    commands=SimpleNamespace(),
                    files=SimpleNamespace(),
                )
            raise fake_e2b.RateLimitException("429: probe rate limited")

    fake_e2b = _rich_e2b_module(_RateLimitedSandbox)
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    monkeypatch.setattr(e2b_mod.time, "sleep", lambda delay: sleeps.append(delay))
    settings.E2B_API_KEY = "e2b-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS = 4
    settings.ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS = 0.5
    settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT = 0

    provider = E2BSandboxRuntimeProvider()

    # 1. create() always fails fast on 429 with zero retries/sleeps.
    with pytest.raises(SandboxCapacityError) as create_exc:
        provider.create(_spec(), timeout=60)
    assert create_exc.value.status_code == 429
    assert calls["create"] == 1
    assert sleeps == []

    # 2. get(..., fail_fast_429=True) fails fast on 429 for bounded reconciler/delete probes.
    with pytest.raises(SandboxCapacityError) as get_exc:
        provider.get("sbx-probe-1", request_timeout=5, fail_fast_429=True)
    assert get_exc.value.status_code == 429
    assert calls["connect"] == 1
    assert sleeps == []

    # 3. Default get() keeps 429 retry resilience for live in-flight run/chat/cancel callers.
    calls["connect"] = 0
    connect_mode["succeed_on"] = 3
    reconnected = provider.get("sbx-inflight-1", request_timeout=5)
    assert reconnected.id == "sbx-inflight-1"
    assert calls["connect"] == 3
    assert len(sleeps) == 2


def test_daytona_rate_limit_maps_to_sandbox_capacity_error_with_retry_after(
    settings, monkeypatch
):
    from simulate.services.hosted_sandbox import SandboxCapacityError

    class _DaytonaError(Exception):
        def __init__(self, message, *, status_code=None, headers=None):
            super().__init__(message)
            self.status_code = status_code
            self.headers = headers or {}

    class _DaytonaRateLimitError(_DaytonaError):
        pass

    class _RateLimitedClient:
        def __init__(self, _config):
            pass

        def create(self, _params, *, timeout):
            raise _DaytonaRateLimitError(
                "rate limited", status_code=429, headers={"Retry-After": "12"}
            )

    fake_daytona = _fake_daytona_module()
    fake_daytona.Daytona = _RateLimitedClient
    fake_daytona.DaytonaError = _DaytonaError
    fake_daytona.DaytonaRateLimitError = _DaytonaRateLimitError
    monkeypatch.setitem(sys.modules, "daytona", fake_daytona)
    settings.DAYTONA_API_KEY = "key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_DOCKERFILE = ""

    provider = DaytonaSandboxRuntimeProvider()
    with pytest.raises(SandboxCapacityError) as exc_info:
        provider.create(_spec(), timeout=60)
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after_seconds == 12.0
