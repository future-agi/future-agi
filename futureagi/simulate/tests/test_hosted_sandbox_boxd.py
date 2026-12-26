"""The boxd hosted sandbox provider, against a fake boxd SDK.

Commands that would run on the machine run here in a local shell, with a ``docker`` that runs
its command in place, so the quoting, the environment loader and the file wrappers are the
real ones. Machine calls (create, get, delete, the lease) are recorded.
"""

from __future__ import annotations

import os
import shlex
import signal
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulate.services.hosted_sandbox import (
    BoxdSandboxRuntimeProvider,
    SandboxCapacityError,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxFileNotFoundError,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    clear_sandbox_provider_cache,
    get_sandbox_provider,
    sandbox_provider_name,
    sandbox_runtime_policy,
    sandbox_runtime_reference,
    sandbox_supports_public_ingress,
    validate_sandbox_requirements,
)
from simulate.services.hosted_sandbox import boxd as boxd_module

DIGEST = "sha256:" + "ab" * 32
OTHER_DIGEST = "sha256:" + "cd" * 32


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


class _BoxdError(Exception):
    http_status = None


class _NotFoundError(_BoxdError):
    pass


class _ConflictError(_BoxdError):
    pass


class _MachineFileNotFoundError(_NotFoundError):
    pass


_errors = SimpleNamespace(
    BoxdError=_BoxdError,
    NotFoundError=_NotFoundError,
    ConflictError=_ConflictError,
    MachineFileNotFoundError=_MachineFileNotFoundError,
    AuthenticationError=type("AuthenticationError", (_BoxdError,), {}),
    PermissionDeniedError=type("PermissionDeniedError", (_BoxdError,), {}),
    RateLimitError=type("RateLimitError", (_BoxdError,), {}),
)


class _SpecBuilder:
    def __init__(self, value=None):
        self.value = dict(value or {})

    def _with(self, **changes):
        return _SpecBuilder({**self.value, **changes})

    def isolated(self):
        return self._with(isolated=True)

    def label(self, labels):
        return self._with(labels=dict(labels))

    def egress(self, *hosts):
        return self._with(egress=list(hosts))


class _Stream:
    def __init__(self, machines, machine_id, command, close_stdin):
        self._machines = machines
        self.machine_id = machine_id
        self.command = command
        self.close_stdin = close_stdin
        self.stdin = b""
        self.eof = close_stdin
        self.exit_code = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def write(self, data):
        self.stdin += data

    def write_eof(self):
        self.eof = True

    def close(self):
        return None

    def iter_chunks(self):
        self._machines.streams.append(self)
        # A command reading its stdin waits until stdin is closed: a real exec would hang.
        assert self.eof, "stdin was never closed"
        code, out, err = self._machines.run(self)
        self.exit_code = code
        if out:
            yield SimpleNamespace(data=out, is_stderr=False)
        if err:
            yield SimpleNamespace(data=err, is_stderr=True)


class _Fs:
    def __init__(self, root: Path):
        self.root = root
        self.writes = []
        # The mode of each written file's directory when the write came, None if missing.
        self.parent_modes = []

    def local(self, path: str) -> Path:
        target = Path(path)
        # The machine's files live under the test's own directory, never elsewhere.
        assert target.is_relative_to(self.root), f"{path} is outside the fake machine"
        return target

    def write(self, machine_id, path, data, *, mode=None):
        self.writes.append((machine_id, path, mode))
        target = self.local(path)
        self.parent_modes.append(
            stat.S_IMODE(target.parent.stat().st_mode)
            if target.parent.is_dir()
            else None
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if mode is not None:
            target.chmod(mode)

    def read_stream(self, machine_id, path):
        data = self.local(path).read_bytes()
        yield data[:3]
        yield data[3:]


class _Machines:
    """Records machine calls. Commands run in a local shell unless a test scripts them."""

    def __init__(self, tmp_path: Path, fake_bin: Path):
        self.tmp_path = tmp_path
        self.fake_bin = fake_bin
        self.fs = _Fs(tmp_path)
        # The machine user's home, as $HOME reports it on the machine.
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.streams = []
        self.calls = []
        self.status = "running"
        self.missing = False
        self.script = None
        self.image = DIGEST
        self.running = "true"
        self.ready_error = None
        self.route_closes = True
        self.proxies = _Proxies(self)
        self.ports = SimpleNamespace(list=lambda machine_id, region=None: self.exposed)
        self.exposed = []
        self.snapshot_routes = []
        self.isolated = True
        self.ssh = False
        self.egress = None

    def create(self, name, **kwargs):
        self.calls.append(("create", name, kwargs))
        spec = kwargs["spec"].value
        if self.egress is None:
            self.egress = list(spec.get("egress", []))
        # A new machine's own route follows the org's default, public here.
        self.routes = [SimpleNamespace(name=None, auth=False), *self.snapshot_routes]
        return SimpleNamespace(id="machine-1", name=name, status="running")

    def set_auto_hibernate_timeout(self, machine_id, seconds, *, region=None):
        self.calls.append(("set_auto_hibernate_timeout", machine_id, seconds))

    def wait_until_ready(self, machine_id, *, timeout, region=None):
        self.calls.append(("wait_until_ready", machine_id, timeout))
        if self.ready_error is not None:
            raise self.ready_error

    def get(self, machine_id, *, region=None):
        self.calls.append(("get", machine_id))
        if self.missing:
            raise _NotFoundError(f"machine {machine_id} not found")
        return SimpleNamespace(
            id=machine_id,
            name="futureagi-x",
            status=self.status,
            networking=SimpleNamespace(isolated=self.isolated),
            ssh=self.ssh,
            egress_allow=list(self.egress or []),
        )

    def start(self, machine_id, *, region=None):
        self.calls.append(("start", machine_id))

    def delete(self, machine_id, *, region=None):
        self.calls.append(("delete", machine_id))

    def set_delete_after(self, machine_id, seconds, *, region=None):
        self.calls.append(("set_delete_after", machine_id, seconds))

    def stream_exec(self, machine_id, *, command, close_stdin=False):
        if self.missing:
            raise _NotFoundError(f"machine {machine_id} not found")
        return _Stream(self, machine_id, command, close_stdin)

    def run(self, stream):
        if self.script is not None:
            scripted = self.script(stream)
            if scripted is not None:
                return scripted
        env = {
            "PATH": f"{self.fake_bin}:{os.environ['PATH']}",
            "FAKE_IMAGE": self.image,
            "FAKE_RUNNING": self.running,
            "HOME": str(self.home),
        }
        done = subprocess.run(
            ["/bin/sh", "-c", stream.command],
            input=stream.stdin,
            capture_output=True,
            env=env,
            timeout=60,
            check=False,
        )
        return done.returncode, done.stdout, done.stderr


class _Proxies:
    def __init__(self, machines):
        self._machines = machines

    def list(self, machine_id, *, region=None):
        return list(self._machines.routes)

    def set_auth(self, machine_id, auth=None, *, name=None, region=None):
        self._machines.calls.append(("set_auth", machine_id, name, auth))
        for route in self._machines.routes:
            if route.name == name:
                route.auth = self._machines.route_closes and auth == "on"
        return SimpleNamespace(auth=self._machines.route_closes and auth == "on")


# Runs `docker exec [-i] -u USER CONTAINER ARGV...` as ARGV, and answers `docker start` and
# `docker inspect` for the container.
_FAKE_DOCKER = """#!/bin/sh
case "$1" in
  exec)
    shift
    [ "$1" = "-i" ] && shift
    [ "$1" = "-u" ] && shift 2
    shift
    exec "$@" ;;
  start) echo "$2" ;;
  inspect)
    case "$3" in
      *State.Running*) echo "${FAKE_RUNNING:-true}" ;;
      *) echo "$FAKE_IMAGE" ;;
    esac ;;
  *) echo "unexpected docker call: $*" >&2; exit 99 ;;
esac
"""


@pytest.fixture
def boxd(settings, monkeypatch, tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(_FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    machines = _Machines(tmp_path, fake_bin)

    class _Client:
        def __init__(self, *, api_key, region=None, timeout=None):
            self.api_key = api_key
            self.region = region
            self.machines = machines

    module = SimpleNamespace(Boxd=_Client, errors=_errors)
    monkeypatch.setitem(sys.modules, "boxd", module)
    monkeypatch.setitem(sys.modules, "boxd.errors", _errors)
    monkeypatch.setitem(sys.modules, "boxd.spec", SimpleNamespace(spec=_SpecBuilder))
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"
    settings.BOXD_API_KEY = "key"
    settings.BOXD_ORG = "acme"
    settings.BOXD_REGION = "fra"
    settings.BOXD_MACHINE_NAME_PREFIX = "futureagi-"
    settings.ALK_BOXD_SNAPSHOT = "alk-hosted"
    settings.ALK_BOXD_SNAPSHOT_DIGEST = DIGEST
    settings.ALK_BOXD_SNAPSHOT_CPU_UNITS = 4
    settings.ALK_BOXD_SNAPSHOT_MEMORY_MB = 16384
    settings.ALK_BOXD_SNAPSHOT_DISK_GB = 100
    settings.ALK_HOSTED_SANDBOX_OS_USER = "svc-control"
    clear_sandbox_provider_cache()
    try:
        yield machines
    finally:
        clear_sandbox_provider_cache()


def _created(machines):
    (call,) = [call for call in machines.calls if call[0] == "create"]
    return call[1], call[2]


def test_boxd_is_selected_by_hosted_sandbox_provider(boxd):
    clear_sandbox_provider_cache()
    try:
        assert sandbox_provider_name() == "boxd"
        assert isinstance(get_sandbox_provider(), BoxdSandboxRuntimeProvider)
    finally:
        clear_sandbox_provider_cache()
    assert sandbox_runtime_reference() == ("alk-hosted", DIGEST)
    policy = sandbox_runtime_policy()
    assert (policy.name, policy.digest) == ("alk-hosted", DIGEST)
    assert policy.fixed_resources == (4, 16384, 100)
    assert policy.max_ttl_seconds is None
    assert policy.supports_runtime_selection is False


@pytest.mark.parametrize(
    "missing", ["BOXD_API_KEY", "ALK_BOXD_SNAPSHOT", "ALK_BOXD_SNAPSHOT_DIGEST"]
)
def test_boxd_requires_its_key_snapshot_and_digest(boxd, settings, missing):
    setattr(settings, missing, "")

    with pytest.raises(SandboxProviderConfigurationError, match=missing):
        BoxdSandboxRuntimeProvider()


def test_boxd_digest_must_be_the_container_image_id(boxd, settings):
    settings.ALK_BOXD_SNAPSHOT_DIGEST = "alk-hosted-v1"

    with pytest.raises(SandboxProviderConfigurationError, match="image ID"):
        BoxdSandboxRuntimeProvider()


def test_boxd_creates_an_isolated_machine_with_its_egress_and_lease(boxd):
    provider = BoxdSandboxRuntimeProvider()

    sandbox = provider.create(_spec(), timeout=300)

    name, options = _created(boxd)
    assert sandbox.id == "machine-1"
    assert name.startswith("futureagi-") and len(name) == len("futureagi-") + 12
    assert options["from_snapshot"] == "alk-hosted"
    assert options["spec"].value == {
        "isolated": True,
        "labels": {"futureagi.job": "job-1"},
        "egress": ["api.deepgram.com", "platform.example.com", "143.223.88.0/21"],
    }
    assert options["org"] == "acme"
    assert options["region"] == "fra"
    assert options["delete_after"] == 7200
    assert options["auto_suspend_timeout"] == 0
    assert options["ssh"] is False
    assert options["idle_ignore_outbound"] is False
    # Its HTTPS address requires a boxd sign-in before anything runs in it.
    assert ("set_auth", "machine-1", None, "on") in boxd.calls
    assert ("wait_until_ready", "machine-1", 300.0) in boxd.calls
    assert ("set_auto_hibernate_timeout", "machine-1", 0) in boxd.calls
    # The runtime check ran on the machine, not in the container.
    assert boxd.streams[0].command.startswith("docker start futureagi-alk")


def test_boxd_restricted_egress_without_hosts_reaches_nothing(boxd):
    BoxdSandboxRuntimeProvider().create(
        _spec(allowed_domains=(), allowed_cidrs=()), timeout=300
    )

    _, options = _created(boxd)
    assert options["spec"].value["egress"] == ["none"]


def test_boxd_unrestricted_egress_sets_no_allowlist(boxd):
    BoxdSandboxRuntimeProvider().create(_spec(unrestricted_egress=True), timeout=300)

    _, options = _created(boxd)
    assert "egress" not in options["spec"].value
    assert options["spec"].value["isolated"] is True


def test_boxd_refuses_an_ipv6_egress_cidr_before_creating(boxd):
    with pytest.raises(SandboxProviderConfigurationError, match="IPv4"):
        BoxdSandboxRuntimeProvider().create(
            _spec(allowed_cidrs=("2001:db8::/32",)), timeout=300
        )

    assert not [call for call in boxd.calls if call[0] == "create"]


def test_boxd_refuses_a_job_larger_than_the_snapshot(boxd):
    with pytest.raises(SandboxProviderConfigurationError, match="4 vCPU/16384 MiB"):
        validate_sandbox_requirements(8, 8192, 10, 7200)

    with pytest.raises(SandboxProviderConfigurationError):
        BoxdSandboxRuntimeProvider().create(_spec(memory_mb=32768), timeout=300)
    assert not [call for call in boxd.calls if call[0] == "create"]


def test_boxd_deletes_a_machine_whose_container_runs_another_image(boxd):
    boxd.image = OTHER_DIGEST

    with pytest.raises(SandboxProviderError, match="ALK_BOXD_SNAPSHOT_DIGEST"):
        BoxdSandboxRuntimeProvider().create(_spec(), timeout=300)

    assert ("delete", "machine-1") in boxd.calls


def test_boxd_deletes_a_machine_whose_address_stays_public(boxd):
    boxd.route_closes = False

    with pytest.raises(SandboxProviderError, match="HTTPS route is open"):
        BoxdSandboxRuntimeProvider().create(_spec(), timeout=300)

    assert ("delete", "machine-1") in boxd.calls
    assert not boxd.streams  # nothing ran in it


def test_boxd_closes_a_public_route_the_snapshot_brought(boxd):
    boxd.snapshot_routes = [SimpleNamespace(name="api", auth=False)]

    BoxdSandboxRuntimeProvider().create(_spec(), timeout=300)

    assert ("set_auth", "machine-1", "api", "on") in boxd.calls
    assert ("delete", "machine-1") not in boxd.calls


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"exposed": [SimpleNamespace(public_port=31000)]}, "exposes raw ports"),
        ({"isolated": False}, "not isolated"),
        ({"ssh": True}, "SSH is on"),
        ({"egress": ["api.deepgram.com", "evil.example.com"]}, "egress allowlist"),
    ],
)
def test_boxd_refuses_a_machine_that_is_not_closed_as_asked(boxd, change, reason):
    for name, value in change.items():
        setattr(boxd, name, value)

    with pytest.raises(SandboxProviderError, match=reason):
        BoxdSandboxRuntimeProvider().create(_spec(), timeout=300)

    assert ("delete", "machine-1") in boxd.calls
    assert not boxd.streams


def test_boxd_deletes_a_machine_that_never_gets_ready(boxd):
    boxd.ready_error = TimeoutError("machine machine-1 did not reach 'running'")

    with pytest.raises(SandboxProviderError) as raised:
        BoxdSandboxRuntimeProvider().create(_spec(), timeout=300)

    # A provider error callers handle, not the SDK's bare TimeoutError.
    assert raised.value.status_code == 504
    assert "did not reach" in str(raised.value)
    assert ("delete", "machine-1") in boxd.calls


def test_boxd_get_of_a_stopped_machine_that_never_gets_ready_is_a_provider_error(
    boxd,
):
    boxd.status = "stopped"
    boxd.ready_error = TimeoutError("machine machine-1 did not reach 'running'")

    with pytest.raises(SandboxProviderError) as raised:
        BoxdSandboxRuntimeProvider().get("machine-1", request_timeout=10)

    assert raised.value.status_code == 504


def test_boxd_renew_ttl_rearms_the_delete_after_timer(boxd):
    provider = BoxdSandboxRuntimeProvider()
    sandbox = provider.create(_spec(), timeout=300)

    provider.renew_ttl(sandbox, 5400)

    assert ("set_delete_after", "machine-1", 5400) in boxd.calls


def test_boxd_delete_deletes_the_machine_by_id(boxd):
    provider = BoxdSandboxRuntimeProvider()
    sandbox = provider.create(_spec(), timeout=300)

    assert provider.delete(sandbox, timeout=60, wait=True) is True
    assert boxd.calls[-1] == ("delete", "machine-1")


def test_boxd_delete_of_a_machine_already_gone_succeeds(boxd):
    provider = BoxdSandboxRuntimeProvider()
    sandbox = provider.create(_spec(), timeout=300)
    boxd.delete = lambda machine_id, region=None: (_ for _ in ()).throw(
        _NotFoundError(machine_id)
    )

    assert provider.delete(sandbox, timeout=60, wait=True) is True


def test_boxd_get_of_a_deleted_machine_is_not_found(boxd):
    boxd.missing = True

    with pytest.raises(SandboxNotFoundError):
        BoxdSandboxRuntimeProvider().get("machine-1")


def test_boxd_get_starts_a_stopped_machine_and_its_container(boxd):
    boxd.status = "stopped"

    sandbox = BoxdSandboxRuntimeProvider().get("machine-1", request_timeout=30)

    assert sandbox.id == "machine-1"
    assert ("start", "machine-1") in boxd.calls
    assert ("wait_until_ready", "machine-1", 30.0) in boxd.calls
    assert boxd.streams[-1].command.startswith("docker start futureagi-alk")


def test_boxd_get_takes_the_fail_fast_flag_of_the_provider_interface(boxd):
    sandbox = BoxdSandboxRuntimeProvider().get("machine-1", fail_fast_429=True)

    assert sandbox.id == "machine-1"


def test_boxd_rate_limit_on_create_is_a_capacity_error(boxd):
    def refuse(name, **kwargs):
        raise _errors.RateLimitError("too many machines")

    boxd.create = refuse

    with pytest.raises(SandboxCapacityError) as raised:
        BoxdSandboxRuntimeProvider().create(_spec(), timeout=300)

    assert raised.value.status_code == 429


def _sandbox(boxd):
    return BoxdSandboxRuntimeProvider().get("machine-1")


def test_boxd_env_reaches_the_command_on_stdin_never_in_its_command_line(boxd):
    secret = "s3cr3t 'quoted' \"double\" $HOME `tick`\nsecond line"
    sandbox = _sandbox(boxd)

    result = sandbox.process.exec(
        'printf "%s|%s" "$API_TOKEN" "$ALK_HANDLER_ISOLATION"',
        env={"API_TOKEN": secret, "ALK_HANDLER_ISOLATION": "process"},
    )

    assert result.exit_code == 0
    # The platform's settings are applied last, so a caller cannot weaken them.
    assert result.stdout == f"{secret}|namespace"
    stream = boxd.streams[-1]
    assert "s3cr3t" not in stream.command
    assert b"s3cr3t" in stream.stdin
    assert stream.command.startswith("docker exec -i -u svc-control futureagi-alk ")


def test_boxd_exec_keeps_exit_code_and_separates_stdout_from_stderr(boxd):
    result = _sandbox(boxd).process.exec("echo out; echo err >&2; exit 7")

    assert result.exit_code == 7
    assert result.stdout == "out\n"
    assert result.stderr == "err\n"
    assert result.result == "out\n\nerr\n"


def test_boxd_exec_past_its_timeout_raises(boxd):
    with pytest.raises(SandboxProviderError, match="timed out after 1 seconds"):
        _sandbox(boxd).process.exec("sleep 5", timeout=1)


def test_boxd_exec_with_its_container_down_is_a_provider_error(boxd):
    sandbox = _sandbox(boxd)
    boxd.running = "false"
    down = b"Error response from daemon: container futureagi-alk is not running\n"
    boxd.script = lambda stream: (
        (1, b"", down) if stream.command.startswith("docker exec") else None
    )

    with pytest.raises(SandboxProviderError) as raised:
        sandbox.process.exec("true")

    assert raised.value.status_code == 502


def test_boxd_a_guest_printing_a_daemon_error_is_its_own_failure(boxd):
    result = _sandbox(boxd).process.exec(
        "echo 'Error response from daemon: made up' >&2; exit 1"
    )

    assert result.exit_code == 1


def test_boxd_exec_on_a_deleted_machine_is_not_found(boxd):
    sandbox = _sandbox(boxd)
    boxd.missing = True

    with pytest.raises(SandboxNotFoundError):
        sandbox.process.exec("true")


def test_boxd_files_round_trip_through_the_container(boxd, tmp_path):
    sandbox = _sandbox(boxd)
    target = tmp_path / "work dir" / "nested" / "job.json"
    body = bytes(range(256)) * 64

    sandbox.fs.upload_file(body, str(target))

    assert target.read_bytes() == body
    assert sandbox.fs.download_file(str(target)) == body
    assert b"".join(sandbox.fs.download_file_stream(str(target))) == body
    # Every staged copy is gone, and each was the machine user's alone.
    assert not list((boxd.home / ".futureagi-staging").iterdir())
    assert {mode for _, _, mode in boxd.fs.writes} == {0o600}


def test_boxd_upload_makes_its_staging_dir_private_before_the_write(boxd):
    staging = boxd.home / ".futureagi-staging"
    # A directory the snapshot brought, open to every user of the machine.
    staging.mkdir(mode=0o755)
    staging.chmod(0o755)
    sandbox = _sandbox(boxd)

    sandbox.fs.upload_file(b'{"token": "secret"}', str(boxd.tmp_path / "secrets.json"))

    (written,) = boxd.fs.writes
    assert Path(written[1]).parent == staging
    assert boxd.fs.parent_modes == [0o700]
    assert stat.S_IMODE(staging.stat().st_mode) == 0o700


def test_boxd_upload_makes_a_missing_staging_dir_private(boxd):
    sandbox = _sandbox(boxd)

    sandbox.fs.upload_file(b"data", str(boxd.tmp_path / "out.txt"))

    assert boxd.fs.parent_modes == [0o700]


def test_boxd_staging_follows_the_machine_users_home(boxd, tmp_path):
    boxd.home = tmp_path / "users" / "operator"
    boxd.home.mkdir(parents=True)
    staging = f"{boxd.home}/.futureagi-staging/"
    target = tmp_path / "work" / "job.json"
    sandbox = _sandbox(boxd)

    sandbox.fs.upload_file(b"body", str(target))
    assert sandbox.fs.download_file(str(target)) == b"body"

    assert [path for _, path, _ in boxd.fs.writes][0].startswith(staging)
    assert any(staging in stream.command for stream in boxd.streams)
    assert not any("/home/boxd" in stream.command for stream in boxd.streams)
    # The home is asked once per sandbox, not for every file.
    sandbox.fs.upload_file(b"again", str(target))
    homes = [s for s in boxd.streams if s.command == 'printf "%s" "$HOME"']
    assert len(homes) == 1


@pytest.mark.parametrize("home", ["", "relative/home", "/home/a\n/home/b"])
def test_boxd_refuses_a_home_it_cannot_use(boxd, home):
    boxd.script = lambda stream: (
        (0, home.encode(), b"") if "$HOME" in stream.command else None
    )

    with pytest.raises(SandboxProviderError, match="home directory"):
        _sandbox(boxd).fs.upload_file(b"x", str(boxd.tmp_path / "x"))
    assert boxd.fs.writes == []


def test_boxd_reports_a_missing_file_apart_from_a_missing_sandbox(boxd, tmp_path):
    sandbox = _sandbox(boxd)

    with pytest.raises(SandboxFileNotFoundError) as raised:
        sandbox.fs.download_file(str(tmp_path / "absent.json"))
    assert not isinstance(raised.value, SandboxNotFoundError)

    boxd.missing = True
    with pytest.raises(SandboxNotFoundError):
        sandbox.fs.download_file(str(tmp_path / "absent.json"))


_STEPS = (
    SandboxCommandStep(
        "python -m fi.alk.harness.hosted_entrypoint /work/job.json", harness=True
    ),
)


def _scripted(boxd, *, marker: bool, pid: str = "4242"):
    """Answers the commands a session makes: the marker probe and the detached start."""

    def script(stream):
        if "test -f /opt/alk/process-isolation" in stream.command:
            return (0 if marker else 1), b"", b""
        if "setsid nohup" in stream.command:
            return 0, f"{pid}\n".encode(), b""
        return None

    boxd.script = script


def test_boxd_isolated_session_runs_its_wrapper_as_root_detached(boxd):
    _scripted(boxd, marker=True)
    sandbox = _sandbox(boxd)

    command = sandbox.process.execute_session_command(
        "alk-harness",
        SandboxCommandRequest(
            command=_STEPS[0].command,
            env={"FI_TOKEN": "t0k3n"},
            run_async=True,
            steps=_STEPS,
        ),
    )

    pid, _, token = command.cmd_id.partition(":")
    assert (pid, command.status) == ("4242", "running")
    started = boxd.streams[-1]
    assert started.command.startswith("docker exec -i -u root futureagi-alk ")
    assert "setpriv --reuid=svc-control" in started.command
    assert f"/run/futureagi/provider-commands/{token}.exit" in started.command
    assert "t0k3n" not in started.command and b"t0k3n" in started.stdin


def test_boxd_session_without_the_image_marker_runs_as_the_sandbox_user(boxd):
    _scripted(boxd, marker=False)

    _sandbox(boxd).process.execute_session_command(
        "alk-harness",
        SandboxCommandRequest(command=_STEPS[0].command, run_async=True, steps=_STEPS),
    )

    started = boxd.streams[-1]
    assert started.command.startswith("docker exec -i -u svc-control futureagi-alk ")
    assert "setpriv" not in started.command


def test_boxd_require_isolation_without_marker_raises(boxd):
    _scripted(boxd, marker=False)

    with pytest.raises(SandboxIsolationUnavailable, match="isolation marker missing"):
        _sandbox(boxd).process.execute_session_command(
            "alk-harness",
            SandboxCommandRequest(
                command=_STEPS[0].command,
                run_async=True,
                steps=_STEPS,
                require_isolation=True,
            ),
        )
    assert not any("setsid nohup" in stream.command for stream in boxd.streams)


def test_boxd_require_isolation_on_synchronous_command_raises(boxd):
    _scripted(boxd, marker=True)

    with pytest.raises(
        SandboxIsolationUnavailable, match="synchronous session commands cannot isolate"
    ):
        _sandbox(boxd).process.execute_session_command(
            "alk-harness",
            SandboxCommandRequest(
                command=_STEPS[0].command,
                run_async=False,
                steps=_STEPS,
                require_isolation=True,
            ),
        )


@pytest.mark.parametrize(
    ("answer", "status", "exit_code"),
    [("exit:3", "finished", 3), ("running", "running", None)],
)
def test_boxd_session_command_status_comes_from_its_exit_file(
    boxd, answer, status, exit_code
):
    boxd.script = lambda stream: (0, answer.encode(), b"")

    polled = _sandbox(boxd).process.get_session_command("alk-harness", "4242:abc123")

    assert (polled.status, polled.exit_code) == (status, exit_code)
    assert "/run/futureagi/provider-commands/abc123.exit" in boxd.streams[-1].command


def test_boxd_session_command_gone_without_exit_file_is_an_error(boxd):
    boxd.script = lambda stream: (0, b"gone", b"")

    with pytest.raises(SandboxProviderError, match="disappeared"):
        _sandbox(boxd).process.get_session_command("alk-harness", "4242:abc123")


def test_boxd_session_command_id_is_checked_before_it_reaches_a_shell(boxd):
    with pytest.raises(ValueError):
        _sandbox(boxd).process.get_session_command("alk-harness", "4242:x; rm -rf /")


@pytest.mark.parametrize(
    "command_id",
    [
        "-1:abc123",
        "+42:abc123",
        "00:abc123",
        " 42:abc123",
        "42 :abc123",
        "\u0664\u0662:abc123",
        ":abc123",
    ],
)
def test_boxd_session_command_pid_is_a_process_id(boxd, command_id):
    process = _sandbox(boxd).process

    with pytest.raises(ValueError, match="invalid boxd command identifier"):
        process.get_session_command("alk-harness", command_id)
    with pytest.raises(ValueError, match="invalid boxd command identifier"):
        process.get_session_command_logs("alk-harness", command_id)


def test_boxd_has_no_public_ingress(boxd):
    provider = BoxdSandboxRuntimeProvider()
    sandbox = provider.create(_spec(), timeout=300)

    assert provider.supports_public_ingress is False
    assert sandbox_supports_public_ingress() is False
    with pytest.raises(SandboxProviderConfigurationError, match="no public ingress"):
        provider.create_preview_url(sandbox, 8080, expires_in_seconds=600)


@pytest.mark.parametrize("provider", ["daytona", "e2b"])
def test_daytona_and_e2b_keep_public_ingress(settings, provider):
    settings.HOSTED_SANDBOX_PROVIDER = provider

    assert sandbox_supports_public_ingress() is True


def test_rl_sessions_refuse_a_provider_without_public_ingress(boxd):
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.rl_sessions import require_public_ingress

    with pytest.raises(HostedHarnessError) as raised:
        require_public_ingress()

    assert raised.value.code == "rl_ingress_unsupported"
    assert raised.value.status_code == 501


def test_boxd_a_failed_upload_leaves_no_staged_copy(boxd, tmp_path):
    sandbox = _sandbox(boxd)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")

    with pytest.raises(SandboxProviderError, match="writing"):
        sandbox.fs.upload_file(b'{"token": "secret"}', str(blocker / "secrets.json"))

    assert not list((boxd.home / ".futureagi-staging").iterdir())


def test_boxd_reads_only_regular_files(boxd, tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)

    with pytest.raises(SandboxProviderError, match="not a regular file"):
        _sandbox(boxd).fs.download_file(str(fifo))


@pytest.fixture
def command_dir(monkeypatch, tmp_path):
    from simulate.services.hosted_sandbox import session_commands

    directory = tmp_path / "provider-commands"
    directory.mkdir()
    monkeypatch.setattr(session_commands, "COMMAND_DIR", str(directory))
    return directory


def test_boxd_status_probe_reads_exit_files_and_live_processes(boxd, command_dir):
    process = _sandbox(boxd).process
    (command_dir / "aa11.exit").write_text("3")
    alive = subprocess.Popen(["sleep", "30"])
    try:
        finished = process.get_session_command("s", f"{alive.pid}:aa11")
        running = process.get_session_command("s", f"{alive.pid}:bb22")
    finally:
        alive.kill()
        alive.wait()

    assert (finished.status, finished.exit_code) == ("finished", 3)
    assert (running.status, running.exit_code) == ("running", None)
    with pytest.raises(SandboxProviderError, match="disappeared"):
        process.get_session_command("s", f"{alive.pid}:cc33")


def test_boxd_session_log_reads_are_capped(boxd, command_dir, monkeypatch):
    process = _sandbox(boxd).process
    (command_dir / "aa11.log").write_text("line one\nline two\n")
    (command_dir / "bb22.log").write_bytes(b"x" * 4096)
    monkeypatch.setattr(boxd_module, "COMMAND_LOG_CEILING_BYTES", 1024)

    small = process.get_session_command_logs("s", "4242:aa11")
    large = process.get_session_command_logs("s", "4242:bb22")
    missing = process.get_session_command_logs("s", "4242:cc33")

    assert small.output == "line one\nline two\n"
    # Nothing of an oversized log: a cut could end inside a secret redaction.
    assert large.output == boxd_module.COMMAND_LOG_OVER_CEILING
    assert missing.output == ""
    # The log never came out whole: one byte past the cap at most.
    assert all("cat " not in stream.command for stream in boxd.streams)


def test_boxd_an_oversized_exit_marker_is_refused(boxd, command_dir):
    process = _sandbox(boxd).process
    (command_dir / "aa11.exit").write_text("7" * 4096)

    with pytest.raises(ValueError, match="exit marker is too long"):
        process.get_session_command("s", "4242:aa11")

    (exit_probe,) = [s for s in boxd.streams if "aa11.exit" in s.command]
    assert "head -c 33 " in exit_probe.command


def test_boxd_every_machine_command_has_a_time_limit(boxd, monkeypatch, tmp_path):
    limits = []
    real_run = boxd_module._run

    def recording_run(client, machine_id, command, **kwargs):
        limits.append((command.split()[0], kwargs.get("timeout")))
        return real_run(client, machine_id, command, **kwargs)

    monkeypatch.setattr(boxd_module, "_run", recording_run)
    provider = BoxdSandboxRuntimeProvider()
    sandbox = provider.create(_spec(), timeout=300)
    target = tmp_path / "work" / "job.json"

    sandbox.fs.upload_file(b"body", str(target))
    sandbox.fs.download_file(str(target))
    sandbox.process.exec("true")
    sandbox.fs._discard(str(tmp_path / "gone"))

    assert limits
    assert [command for command, limit in limits if limit is None] == []


def test_boxd_an_upload_whose_target_never_takes_the_data_stops(
    boxd, monkeypatch, tmp_path
):
    # A guest can put a FIFO where the platform will write: the write must not wait forever.
    fifo = tmp_path / "work" / "fifo"
    fifo.parent.mkdir()
    os.mkfifo(fifo)
    monkeypatch.setattr(boxd_module, "_FILE_COPY_TIMEOUT_SECONDS", 1)
    sandbox = _sandbox(boxd)

    with pytest.raises(SandboxProviderError, match="writing"):
        sandbox.fs.upload_file(b"secret", str(fifo))

    assert not list((boxd.home / ".futureagi-staging").iterdir())


def _start(boxd, token, *, steps=_STEPS):
    """Submits the entrypoint with ``token`` as its recovery token; the start is scripted."""
    _scripted(boxd, marker=True)
    command = _sandbox(boxd).process.execute_session_command(
        "alk-harness",
        SandboxCommandRequest(
            command=steps[0].command,
            run_async=True,
            steps=steps,
            recovery_token=token,
        ),
    )
    boxd.script = None
    return command


def _wrapper(token: str, body: str = "sleep 30; true") -> str:
    """The script of a background command's wrapper, as boxd starts it. A command that
    was submitted before commands carried a recovery token has the same wrapper, named by
    a random token of its own. Its ``( body )`` subshell keeps the wrapper's command line."""
    from simulate.services.hosted_sandbox import session_commands

    log_path, exit_path = session_commands.command_paths(token)
    return session_commands.plain_session_command(body, log_path, exit_path)


def _running(*scripts):
    """Local processes running ``/bin/bash -c <script>``, as the container lists them, each
    in a session of its own so it is stopped with everything it started."""
    return [
        subprocess.Popen(["/bin/bash", "-c", script], start_new_session=True)
        for script in scripts
    ]


def _stop(processes):
    for process in processes:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def test_boxd_session_command_is_named_by_its_recovery_token(boxd):
    token = uuid.uuid4()

    command = _start(boxd, token)

    assert command.cmd_id == f"4242:{token.hex}"
    started = next(s for s in boxd.streams if "setsid nohup" in s.command)
    assert f"/run/futureagi/provider-commands/{token.hex}.exit" in started.command


def test_boxd_recovers_finished_entrypoint_without_its_submission_reply(
    boxd, command_dir
):
    token = uuid.uuid4()
    command = _start(boxd, token)
    submitted = len(boxd.streams)

    # A different worker has only the persisted attempt id, not the pid.
    process = _sandbox(boxd).process
    assert process.recover_command_id("entry", token, request_timeout=5) is None
    (command_dir / f"{token.hex}.exit").write_text("4")
    recovered = process.recover_command_id("entry", token, request_timeout=5)

    assert recovered == f"0:{token.hex}"
    assert not any("setsid nohup" in s.command for s in boxd.streams[submitted:])
    assert process.get_session_command("entry", recovered).exit_code == 4
    assert process.get_session_command("entry", command.cmd_id).exit_code == 4


def test_boxd_recovers_a_running_entrypoint_by_its_token(boxd, command_dir):
    token = uuid.uuid4()
    _start(boxd, token)
    # The submission reply was lost while the wrapper still runs.
    alive = _running(_wrapper(token.hex))
    try:
        process = _sandbox(boxd).process
        recovered = process.recover_command_id("entry", token, request_timeout=5)

        # The wrapper itself, not its subshell, which has the same command line.
        assert recovered == f"{alive[0].pid}:{token.hex}"
        assert process.get_session_command("entry", recovered).status == "running"
    finally:
        _stop(alive)
    # The token reaches the listing on stdin, so the listing never looks like it.
    listing = next(s for s in boxd.streams if "FUTUREAGI_FIND" in s.command)
    assert token.hex not in listing.command
    assert token.hex.encode() in listing.stdin


def test_boxd_recovery_ignores_other_processes_that_carry_the_token(boxd, command_dir):
    token = uuid.uuid4().hex
    wrapper = _wrapper(token)
    # The launch about to start the wrapper, and another worker's status probe.
    alive = _running(
        f"sleep 30; setsid nohup /bin/bash -c {shlex.quote(wrapper)} > /dev/null &",
        f"[ -f {command_dir}/{token}.exit ] || sleep 30",
        f"sleep 30; echo {wrapper}",
    )
    try:
        recovered = _sandbox(boxd).process.recover_command_id(
            "entry", uuid.UUID(token), request_timeout=5
        )
    finally:
        _stop(alive)

    # Until the wrapper itself runs, the outcome is unknown.
    assert recovered is None


def test_boxd_recovers_a_running_entrypoint_submitted_without_a_token(
    boxd, command_dir
):
    legacy, chat = uuid.uuid4().hex, uuid.uuid4().hex
    alive = _running(
        _wrapper(chat, "python -m fi.alk.harness.hosted_chat_entrypoint; sleep 30"),
        _wrapper(legacy),
    )
    try:
        process = _sandbox(boxd).process
        attempt = uuid.uuid4()

        # Looked for only by the attempt's token, the token-less command is not found.
        assert process.recover_command_id("entry", attempt, request_timeout=5) is None
        recovered = process.recover_command_id(
            "entry",
            attempt,
            request_timeout=5,
            legacy_others=["hosted_chat_entrypoint"],
        )

        # The chat runtime's command is told apart; the one wrapper left is the entrypoint.
        assert recovered == f"{alive[1].pid}:{legacy}"
        assert process.get_session_command("entry", recovered).status == "running"
        # With both wrappers left, the entrypoint is not guessed.
        assert (
            process.recover_command_id(
                "entry", attempt, request_timeout=5, legacy_others=[]
            )
            is None
        )
    finally:
        _stop(alive)


def test_boxd_recovers_a_finished_entrypoint_submitted_without_a_token(
    boxd, command_dir
):
    legacy, chat = uuid.uuid4().hex, uuid.uuid4().hex
    for name in (f"{chat}.exit", f"{chat}.log", f"{legacy}.log"):
        (command_dir / name).write_text("0")
    (command_dir / f"{legacy}.exit").write_text("3")
    process = _sandbox(boxd).process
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


def test_boxd_recovery_listing_is_capped(boxd, command_dir):
    # The guest names its own files. Past the listing's cap nothing is guessed, even
    # where the whole listing would have left one command.
    others = [uuid.uuid4().hex for _ in range(boxd_module._WRAPPER_LINES)]
    legacy = uuid.uuid4().hex
    for token in (*others, legacy):
        (command_dir / f"{token}.exit").write_text("0")
    process = _sandbox(boxd).process

    recovered = process.recover_command_id(
        "entry",
        uuid.uuid4(),
        request_timeout=5,
        legacy_others=[f"41:{token}" for token in others],
    )

    assert recovered is None
    (command_dir / f"{others[0]}.exit").unlink()
    assert (
        process.recover_command_id(
            "entry",
            uuid.uuid4(),
            request_timeout=5,
            legacy_others=[f"41:{token}" for token in others],
        )
        == f"0:{legacy}"
    )


def test_boxd_recovery_listing_that_fails_is_a_provider_error(boxd, command_dir):
    boxd.script = lambda stream: (
        (1, b"", b"no python3") if "FUTUREAGI_FIND" in stream.command else None
    )

    with pytest.raises(SandboxProviderError, match="could not list"):
        _sandbox(boxd).process.recover_command_id(
            "entry", uuid.uuid4(), request_timeout=5
        )


def test_boxd_recovered_finished_command_without_its_exit_file_is_gone(
    boxd, command_dir
):
    # A recovered finished command has no pid: it is never reported as running.
    with pytest.raises(SandboxProviderError, match="disappeared"):
        _sandbox(boxd).process.get_session_command("entry", "0:aa11")


def test_boxd_recovery_on_a_deleted_machine_is_not_found(boxd):
    process = _sandbox(boxd).process
    boxd.missing = True

    with pytest.raises(SandboxNotFoundError):
        process.recover_command_id("entry", uuid.uuid4(), request_timeout=5)


def test_boxd_isolation_probe_failure_is_not_a_sent_command(boxd):
    def script(stream):
        if "test -f /opt/alk/process-isolation" in stream.command:
            raise TimeoutError("probe timed out")
        if "setsid nohup" in stream.command:
            return 0, b"4242\n", b""
        return None

    boxd.script = script

    with pytest.raises(SandboxCommandNotSentError):
        _sandbox(boxd).process.execute_session_command(
            "alk-harness",
            SandboxCommandRequest(
                command=_STEPS[0].command, run_async=True, steps=_STEPS
            ),
        )
    # The entrypoint itself never ran.
    assert not any("setsid nohup" in s.command for s in boxd.streams)


_SANDBOX_BLOCKERS = {"sandbox_sdk_missing", "sandbox_provider_not_configured"}


def _preflight_codes(installed=True):
    from unittest.mock import patch

    from simulate.services.hosted_harness_ingress import (
        hosted_runner_preflight_blockers,
    )

    found = object() if installed else None
    with patch("importlib.util.find_spec", return_value=found):
        return {blocker["code"] for blocker in hosted_runner_preflight_blockers()}


def test_boxd_configured_is_a_ready_hosted_runner(boxd, settings):
    settings.HARNESS_PUBLIC_BASE_URL = "https://api.selfhost.example"

    # The run dialog and agent connect ask this before any hosted run.
    assert not _preflight_codes() & _SANDBOX_BLOCKERS
    assert "sandbox_sdk_missing" in _preflight_codes(installed=False)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BOXD_API_KEY", ""),
        ("ALK_BOXD_SNAPSHOT", ""),
        ("ALK_BOXD_SNAPSHOT_DIGEST", ""),
        ("ALK_BOXD_SNAPSHOT_DIGEST", "sha256:abc"),
        ("ALK_BOXD_SNAPSHOT_DIGEST", DIGEST + "\n"),
    ],
)
def test_boxd_readiness_agrees_with_the_provider(boxd, settings, name, value):
    from simulate.services.harness_provider import HostedHarnessProvider

    settings.HARNESS_PUBLIC_BASE_URL = "https://api.selfhost.example"
    setattr(settings, name, value)

    # A setting the provider refuses is not reported ready anywhere.
    with pytest.raises(SandboxProviderConfigurationError):
        BoxdSandboxRuntimeProvider()
    assert "sandbox_provider_not_configured" in _preflight_codes()
    assert HostedHarnessProvider().health()["configured"] is False
