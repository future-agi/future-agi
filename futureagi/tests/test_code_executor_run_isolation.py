"""Each nsjail run of the code executor sees only its own script directory.

nsjail cannot run in CI, so these tests check the command server.py builds and
the files it stages: every run (overlapping ones too) gets an unguessable script
file under JAIL_SCRIPTS_DIR, the jail mounts an empty tmpfs over JAIL_SCRIPTS_DIR
and binds only that one file at /sandbox/scripts/run.{py,js}, and removes the host
script file when the run ends (including on error or timeout).
"""

import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path
from unittest import mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "futureagi" / "code-executor" / "server.py"

MOUNT_FLAGS = {
    "-R",
    "-B",
    "-T",
    "-m",
    "--bindmount",
    "--bindmount_ro",
    "--tmpfsmount",
    "--mount",
}
BIND_FLAGS = {"-R", "-B", "--bindmount", "--bindmount_ro"}

LAUNCHERS = {
    "python": (
        "_execute_python_nsjail",
        "/sandbox/scripts/run.py",
        "def evaluate(**kw): return 1",
    ),
    "javascript": (
        "_execute_javascript",
        "/sandbox/scripts/run.js",
        "function evaluate(i) { return 1; }",
    ),
}
MARKERS = ("row of the first run", "row of the second run")
SUCCESS = '{"status": "success", "data": {"result": 1.0}}'


def load_executor():
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    falcon.HTTP_503 = "503 Service Unavailable"
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", SERVER.parent / "egress_guard.py"
    )
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    with mock.patch.dict(sys.modules, {"falcon": falcon, "egress_guard": guard}):
        spec = importlib.util.spec_from_file_location("run_isolation_executor", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


@pytest.fixture()
def executor(tmp_path, monkeypatch):
    module = load_executor()
    monkeypatch.setattr(module, "NSJAIL_PATH", "/usr/local/bin/nsjail")
    monkeypatch.setattr(module, "NSJAIL_AVAILABLE", True)
    monkeypatch.setattr(module, "NODE_PATH", "/usr/bin/node")
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    monkeypatch.setattr(module, "JAIL_SCRIPTS_DIR", str(scripts_dir))
    executor_dir = tmp_path / "executor"
    (executor_dir / "__pycache__").mkdir(parents=True)
    (executor_dir / "config").mkdir()
    for name in ("server.py", "executor_init.py", "executor_health.py"):
        (executor_dir / name).touch()
        cache = Path(importlib.util.cache_from_source(str(executor_dir / name)))
        cache.touch()
    monkeypatch.setattr(module, "__file__", str(executor_dir / "server.py"))
    monkeypatch.setattr(module, "CONFIG_DIR", str(executor_dir / "config"))
    monkeypatch.setattr(module, "TERMINATION_LOG", str(tmp_path / "termination-log"))
    monkeypatch.setattr(module, "OLD_FILES", False)
    monkeypatch.setattr(module, "_prepare_network", lambda: None)
    monkeypatch.setattr(module, "FALLBACK_ALLOWED", True)
    monkeypatch.setattr(module, "EVAL_UID", os.getuid())
    return module


def run(executor, language, marker):
    launcher, _, code = LAUNCHERS[language]
    return getattr(executor, launcher)(code, {"row": marker}, 10)


def mounts(argv):
    jail_args = argv[: argv.index("--")]
    return [
        (flag, value)
        for flag, value in zip(jail_args, jail_args[1:], strict=False)
        if flag in MOUNT_FLAGS
    ]


def flag_values(argv, flag):
    jail_args = argv[: argv.index("--")]
    return [
        value
        for opt, value in zip(jail_args, jail_args[1:], strict=False)
        if opt == flag
    ]


def own_script_bind(argv, jail_script):
    sources = [
        value.rsplit(":", 1)[0]
        for flag, value in mounts(argv)
        if flag in BIND_FLAGS and value.endswith(f":{jail_script}")
    ]
    assert len(sources) == 1, mounts(argv)
    return sources[0]


class Jail:
    """Stands in for _run_nsjail_bounded: records each nsjail command and what
    its run directory holds while the run is going."""

    def __init__(self, executor, barrier=None, error=None):
        self.executor = executor
        self.barrier = barrier
        self.error = error
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, argv, **kwargs):
        suffix = ".js" if any(a.endswith("/run.js") for a in argv) else ".py"
        jail_script = f"{self.executor.JAIL_SCRIPTS_DIR}/run{suffix}"
        script_path = own_script_bind(argv, jail_script)
        seen = {
            "argv": list(argv),
            "script_path": script_path,
            "mode": stat.S_IMODE(os.stat(script_path).st_mode),
            "text": Path(script_path).read_text(),
        }
        with self.lock:
            self.calls.append(seen)
        if self.barrier is not None:
            self.barrier.wait(timeout=10)
            seen["scripts_while_overlapping"] = sorted(
                os.listdir(self.executor.JAIL_SCRIPTS_DIR)
            )
            self.barrier.wait(timeout=10)
        if self.error is not None:
            raise self.error
        return (SUCCESS, "", 0, False)


def marker_of(call):
    found = [marker for marker in MARKERS if marker in call["text"]]
    assert len(found) == 1, found
    return found[0]


def assert_sees_only_its_own_run(executor, language, this, other):
    argv = this["argv"]
    script_path = this["script_path"]
    jail_script = f"{executor.JAIL_SCRIPTS_DIR}/run" + (
        ".js" if language == "javascript" else ".py"
    )
    assert os.path.dirname(script_path) == executor.JAIL_SCRIPTS_DIR
    assert Path(script_path).parent == Path(executor.JAIL_SCRIPTS_DIR)
    assert this["mode"] in (0o600, 0o644)
    assert marker_of(this) in this["text"]
    assert marker_of(other) not in this["text"]
    hidden = []
    executor_dir = Path(executor.__file__).parent
    for name in ("server.py", "executor_init.py", "executor_health.py"):
        hidden.append(("-R", f"/dev/null:/sandbox/{name}"))
        cache = Path(importlib.util.cache_from_source(str(executor_dir / name)))
        hidden.append(("-R", f"/dev/null:/sandbox/{cache.relative_to(executor_dir)}"))
    hidden.append(("-m", "none:/sandbox/config:tmpfs:size=4096,mode=0555"))
    assert mounts(argv) == [
        ("-R", "/"),
        *hidden,
        ("-m", "none:/tmp:tmpfs:size=16777216"),
        ("-m", "none:/dev/shm:tmpfs:size=16777216"),
        ("-m", f"none:{executor.JAIL_SCRIPTS_DIR}:tmpfs:size=65536"),
        ("-R", f"{script_path}:{jail_script}"),
        ("-m", "none:/proc:tmpfs:size=4096"),
        ("-R", "/proc/cpuinfo"),
        ("-R", "/proc/meminfo"),
    ]
    assert not any(other["script_path"] in str(item) for item in argv)
    command = argv[argv.index("--") + 1 :]
    assert command[-1] == jail_script
    assert script_path not in command
    assert argv.index("--") < len(argv) - 1


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_each_run_mounts_only_its_own_script(executor, language):
    jail = Jail(executor)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        for marker in MARKERS:
            result = run(executor, language, marker)
            assert result["status"] == "success", result

    first, second = jail.calls
    assert first["script_path"] != second["script_path"]
    assert [marker_of(call) for call in jail.calls] == list(MARKERS)
    assert_sees_only_its_own_run(executor, language, first, second)
    assert_sees_only_its_own_run(executor, language, second, first)
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_overlapping_runs_do_not_see_each_other(executor, language):
    jail = Jail(executor, barrier=threading.Barrier(2))
    results = []

    def one(marker):
        results.append(run(executor, language, marker))

    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        threads = [threading.Thread(target=one, args=(marker,)) for marker in MARKERS]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert [result["status"] for result in results] == ["success", "success"], results
    first, second = jail.calls
    assert first["script_path"] != second["script_path"]
    assert {marker_of(call) for call in jail.calls} == set(MARKERS)
    both = sorted(os.path.basename(call["script_path"]) for call in jail.calls)
    assert first["scripts_while_overlapping"] == both
    assert second["scripts_while_overlapping"] == both
    assert_sees_only_its_own_run(executor, language, first, second)
    assert_sees_only_its_own_run(executor, language, second, first)
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
@pytest.mark.parametrize(
    "error, message",
    [
        (subprocess.TimeoutExpired(cmd="nsjail", timeout=15), "timed out"),
        (OSError("nsjail failed"), "error"),
    ],
    ids=["timeout", "error"],
)
def test_run_script_is_removed_on_timeout_and_error(executor, language, error, message):
    jail = Jail(executor, error=error)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "error"
    assert message in result["data"].lower()
    (call,) = jail.calls
    assert not os.path.exists(call["script_path"])
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_script_directory_remains_empty_when_the_script_cannot_be_written(
    executor, language
):
    with (
        mock.patch.object(
            executor, "_write_run_script", side_effect=OSError("disk full")
        ),
        mock.patch.object(executor, "_run_nsjail_bounded") as jail,
    ):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "error"
    assert "disk full" in result["data"]
    jail.assert_not_called()
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_runs_enforce_process_budget(executor, language):
    jail = Jail(executor)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "success", result
    (call,) = jail.calls
    argv = call["argv"]
    assert "--rlimit_nproc" in argv, argv
    limit_val = argv[argv.index("--rlimit_nproc") + 1]
    assert int(limit_val) == executor.FALLBACK_MAX_PROCESSES
    assert int(limit_val) > 0


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_isolates_network_namespace_by_default(monkeypatch, tmp_path, language):
    monkeypatch.delenv("CODE_EXECUTOR_ALLOW_NETWORK", raising=False)
    executor = load_executor()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", True)
    monkeypatch.setattr(executor, "NSJAIL_PATH", "/usr/local/bin/nsjail")
    monkeypatch.setattr(executor, "JAIL_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(executor, "_prepare_network", lambda: None)
    monkeypatch.setattr(executor, "NODE_PATH", "/usr/bin/node")
    jail = Jail(executor)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        run(executor, language, MARKERS[0])
    jail_args = jail.calls[0]["argv"][: jail.calls[0]["argv"].index("--")]
    assert "-N" not in jail_args
    assert "--iface_no_lo" in jail_args
    assert "--disable_clone_newnet" not in jail_args


@pytest.mark.parametrize("flag_value", ["true", "1", "yes"])
@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_allows_network_only_when_explicitly_enabled(
    monkeypatch, tmp_path, flag_value, language
):
    monkeypatch.setenv("CODE_EXECUTOR_ALLOW_NETWORK", flag_value)
    executor = load_executor()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", True)
    monkeypatch.setattr(executor, "NSJAIL_PATH", "/usr/local/bin/nsjail")
    monkeypatch.setattr(executor, "JAIL_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(executor, "_prepare_network", lambda: None)
    monkeypatch.setattr(executor, "NODE_PATH", "/usr/bin/node")
    jail = Jail(executor)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        run(executor, language, MARKERS[0])
    jail_args = jail.calls[0]["argv"][: jail.calls[0]["argv"].index("--")]
    assert "-N" in jail_args
    assert "--iface_no_lo" not in jail_args


@pytest.mark.parametrize(
    "compose_name", ["docker-compose.yml", "docker-compose.distributed.yml"]
)
def test_compose_passes_the_network_switch_to_the_executor(compose_name):
    """The service has no env_file, so only its environment block hands it the
    documented setting; empty keeps every run off the network."""
    compose = yaml.safe_load((ROOT / compose_name).read_text(encoding="utf-8"))
    environment = compose["services"]["code-executor"]["environment"]
    assert (
        environment["CODE_EXECUTOR_ALLOW_NETWORK"] == "${CODE_EXECUTOR_ALLOW_NETWORK:-}"
    )


@pytest.mark.parametrize("allow_network", [None, "true"])
def test_nsjail_blocks_user_created_network_namespaces(
    monkeypatch, tmp_path, allow_network
):
    if allow_network is None:
        monkeypatch.delenv("CODE_EXECUTOR_ALLOW_NETWORK", raising=False)
    else:
        monkeypatch.setenv("CODE_EXECUTOR_ALLOW_NETWORK", allow_network)
    executor = load_executor()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", True)
    monkeypatch.setattr(executor, "NSJAIL_PATH", "/usr/local/bin/nsjail")
    monkeypatch.setattr(executor, "JAIL_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(executor, "_prepare_network", lambda: None)
    jail = Jail(executor)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        executor._execute_python_nsjail("def evaluate(**kw): return 1", {}, 10)
    jail_args = jail.calls[0]["argv"][: jail.calls[0]["argv"].index("--")]
    assert "--seccomp_string" in jail_args
    policy = jail_args[jail_args.index("--seccomp_string") + 1]
    assert "unshare" in policy
    assert "setns" in policy
    assert "clone_flags" in policy
    assert "SYSCALL[435]" in policy
    assert "0x50000000" in policy
    assert "DEFAULT ALLOW" in policy


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_runs_apply_namespace_seccomp_policy(executor, language):
    jail = Jail(executor)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "success", result
    (call,) = jail.calls
    argv = call["argv"]
    jail_args = argv[: argv.index("--")]
    assert "--seccomp_string" in jail_args
    policy = jail_args[jail_args.index("--seccomp_string") + 1]
    assert policy == executor._NSJAIL_SECCOMP_POLICY


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_mounts_writable_tmpfs_and_sets_tmp_cwd_and_env(
    executor, language, monkeypatch
):
    monkeypatch.setenv("HOME", "/host/home")
    monkeypatch.setenv("TMPDIR", "/host/tmp")
    monkeypatch.setenv("HOST_SECRET", "must-not-leak")
    jail = Jail(executor)
    with mock.patch.object(executor, "_run_nsjail_bounded", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "success", result
    (call,) = jail.calls
    argv = call["argv"]
    jail_args = argv[: argv.index("--")]
    assert "-T" not in jail_args
    assert "--tmpfsmount" not in jail_args
    assert ("-m", "none:/tmp:tmpfs:size=16777216") in mounts(argv)
    assert flag_values(argv, "-D") == ["/tmp"]
    assert flag_values(argv, "-E") == ["TMPDIR=/tmp", "HOME=/tmp"]
    assert "-e" not in jail_args
    assert "--keep_env" not in jail_args
    assert "/host/home" not in " ".join(jail_args)
    assert "/host/tmp" not in " ".join(jail_args)
    assert "must-not-leak" not in " ".join(jail_args)


def test_fallback_eval_writes_temp_files_when_cwd_and_home_are_readonly(
    monkeypatch, tmp_path
):
    readonly_dir = tmp_path / "readonly"
    readonly_dir.mkdir()
    writable_tmp = tmp_path / "writable-tmp"
    writable_tmp.mkdir()
    readonly_dir.chmod(0o555)
    try:
        monkeypatch.chdir(readonly_dir)
        monkeypatch.setenv("HOME", str(readonly_dir))
        monkeypatch.setenv("TMPDIR", str(writable_tmp))
        monkeypatch.setattr(tempfile, "tempdir", None)

        executor = load_executor()
        monkeypatch.setattr(executor, "_prepare_network", lambda: None)
        monkeypatch.setattr(executor, "_network_command", lambda argv: argv)
        monkeypatch.setattr(executor, "FALLBACK_ALLOWED", True)
        monkeypatch.setattr(executor, "EVAL_UID", os.getuid())
        code = (
            "import os, tempfile\n"
            "def evaluate(**kwargs):\n"
            "    with tempfile.NamedTemporaryFile(mode='w', delete=False) as tmp:\n"
            "        tmp.write('ok')\n"
            "        tmp_path = tmp.name\n"
            "    with open('relative.txt', 'w') as rel:\n"
            "        rel.write('ok')\n"
            "    home_file = os.path.expanduser('~/home.txt')\n"
            "    with open(home_file, 'w') as home:\n"
            "        home.write('ok')\n"
            "    return {\n"
            "        'result': 1.0,\n"
            "        'paths': [\n"
            "            os.path.realpath(tmp_path),\n"
            "            os.path.realpath('relative.txt'),\n"
            "            os.path.realpath(home_file),\n"
            "        ],\n"
            "    }\n"
        )
        result = executor._execute_python_fallback(code, {}, 10)
    finally:
        readonly_dir.chmod(0o755)

    assert result["status"] == "success", result
    written = result["data"]["paths"]
    assert len(written) == 3
    expected_root = os.path.realpath(writable_tmp)
    for path in written:
        assert os.path.commonpath([path, expected_root]) == expected_root
        assert not os.path.exists(path)


def test_fallback_eval_caps_memory_when_run_without_nsjail(monkeypatch):
    executor = load_executor()
    assert executor.FALLBACK_PYTHON_AS_MB == 1024
