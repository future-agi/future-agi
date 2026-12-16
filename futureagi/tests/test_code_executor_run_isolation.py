"""Each nsjail run of the code executor sees only its own script directory.

nsjail cannot run in CI, so these tests check the command server.py builds and
the files it stages: every run (overlapping ones too) gets a private directory,
the jail mounts that one directory alone at /sandbox, and the directory is
removed when the run ends, also on an error or a timeout.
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

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "futureagi" / "code-executor" / "server.py"

# nsjail flags that add a mount, each followed by its value.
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

# language -> (launcher, script name, eval code)
LAUNCHERS = {
    "python": ("_execute_python_nsjail", "eval.py", "def evaluate(**kw): return 1"),
    "javascript": (
        "_execute_javascript",
        "eval.js",
        "function evaluate(i) { return 1; }",
    ),
}
MARKERS = ("row of the first run", "row of the second run")
SUCCESS = '{"status": "success", "data": {"result": 1.0}}'


def load_executor():
    # server.py imports falcon at module level; the backend venv lacks it.
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    with mock.patch.dict(sys.modules, {"falcon": falcon}):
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
    monkeypatch.setattr(module, "RUN_BASE_DIR", str(tmp_path / "runs"))
    return module


def run(executor, language, marker):
    launcher, _, code = LAUNCHERS[language]
    return getattr(executor, launcher)(code, {"row": marker}, 10)


def mounts(argv):
    """(flag, value) of every mount nsjail is asked for, in order."""
    jail_args = argv[: argv.index("--")]
    return [
        (flag, value)
        for flag, value in zip(jail_args, jail_args[1:], strict=False)
        if flag in MOUNT_FLAGS
    ]


def flag_values(argv, flag):
    """Values passed to `flag` before `--` in an nsjail argv."""
    jail_args = argv[: argv.index("--")]
    return [
        value
        for opt, value in zip(jail_args, jail_args[1:], strict=False)
        if opt == flag
    ]


def own_run_dir(argv):
    """The host directory the command mounts at /sandbox."""
    sources = [
        value.rsplit(":", 1)[0]
        for flag, value in mounts(argv)
        if flag in BIND_FLAGS and value.endswith(":/sandbox")
    ]
    assert len(sources) == 1, mounts(argv)
    return sources[0]


class Jail:
    """Stands in for subprocess.run: records each nsjail command and what its
    run directory holds while the run is going."""

    def __init__(self, executor, barrier=None, error=None):
        self.executor = executor
        self.barrier = barrier
        self.error = error
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, argv, **kwargs):
        run_dir = own_run_dir(argv)
        seen = {
            "argv": list(argv),
            "run_dir": run_dir,
            "mode": stat.S_IMODE(os.stat(run_dir).st_mode),
            "files": {
                name: Path(run_dir, name).read_text() for name in os.listdir(run_dir)
            },
        }
        with self.lock:
            self.calls.append(seen)
        if self.barrier is not None:
            # Both runs are inside their jail here, at the same time.
            self.barrier.wait(timeout=10)
            seen["base_while_overlapping"] = sorted(
                os.listdir(self.executor.RUN_BASE_DIR)
            )
            self.barrier.wait(timeout=10)
        if self.error is not None:
            raise self.error
        return types.SimpleNamespace(stdout=SUCCESS, stderr="", returncode=0)


def marker_of(call, language):
    script = call["files"][LAUNCHERS[language][1]]
    found = [marker for marker in MARKERS if marker in script]
    assert len(found) == 1, found
    return found[0]


def assert_sees_only_its_own_run(executor, language, this, other):
    argv = this["argv"]
    run_dir = this["run_dir"]
    script = LAUNCHERS[language][1]

    # A private directory of its own, under the base, holding its script only.
    assert os.path.dirname(run_dir) == executor.RUN_BASE_DIR
    assert os.path.basename(run_dir).startswith("run-")
    assert this["mode"] == 0o700
    assert set(this["files"]) == {script}
    assert marker_of(other, language) not in this["files"][script]

    # The read-only root, /tmp, and this run's directory over /sandbox: no
    # other run's directory and not the base they share.
    assert mounts(argv) == [
        ("-R", "/"),
        ("-m", "none:/tmp:tmpfs:size=16777216"),
        ("-R", f"{run_dir}:/sandbox"),
    ]
    assert not any(other["run_dir"] in str(item) for item in argv)
    assert not any(
        value.split(":")[0] == executor.RUN_BASE_DIR for _, value in mounts(argv)
    )

    # The interpreter runs the script from the mounted directory.
    assert argv[-1] == f"/sandbox/{script}"
    assert argv.index("--") < len(argv) - 1


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_each_run_mounts_only_its_own_directory(executor, language):
    jail = Jail(executor)
    with mock.patch.object(executor.subprocess, "run", jail):
        for marker in MARKERS:
            result = run(executor, language, marker)
            assert result["status"] == "success", result

    first, second = jail.calls
    assert first["run_dir"] != second["run_dir"]
    assert [marker_of(call, language) for call in jail.calls] == list(MARKERS)
    assert_sees_only_its_own_run(executor, language, first, second)
    assert_sees_only_its_own_run(executor, language, second, first)
    # Removed after a successful run.
    assert os.listdir(executor.RUN_BASE_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_overlapping_runs_do_not_see_each_other(executor, language):
    jail = Jail(executor, barrier=threading.Barrier(2))
    results = []

    def one(marker):
        results.append(run(executor, language, marker))

    with mock.patch.object(executor.subprocess, "run", jail):
        threads = [threading.Thread(target=one, args=(marker,)) for marker in MARKERS]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert [result["status"] for result in results] == ["success", "success"], results
    first, second = jail.calls
    assert first["run_dir"] != second["run_dir"]
    assert {marker_of(call, language) for call in jail.calls} == set(MARKERS)
    # Both directories existed at once, on the host only.
    both = sorted(os.path.basename(call["run_dir"]) for call in jail.calls)
    assert first["base_while_overlapping"] == both
    assert second["base_while_overlapping"] == both
    assert_sees_only_its_own_run(executor, language, first, second)
    assert_sees_only_its_own_run(executor, language, second, first)
    assert os.listdir(executor.RUN_BASE_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
@pytest.mark.parametrize(
    "error, message",
    [
        (subprocess.TimeoutExpired(cmd="nsjail", timeout=15), "timed out"),
        (OSError("nsjail failed"), "nsjail failed"),
    ],
    ids=["timeout", "error"],
)
def test_run_directory_is_removed_on_timeout_and_error(
    executor, language, error, message
):
    jail = Jail(executor, error=error)
    with mock.patch.object(executor.subprocess, "run", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "error"
    assert message in result["data"].lower()
    (call,) = jail.calls
    assert not os.path.exists(call["run_dir"])
    assert os.listdir(executor.RUN_BASE_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_run_directory_is_removed_when_the_script_cannot_be_written(executor, language):
    with (
        mock.patch.object(executor, "_write_script", side_effect=OSError("disk full")),
        mock.patch.object(executor.subprocess, "run") as jail,
    ):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "error"
    assert "disk full" in result["data"]
    jail.assert_not_called()
    assert os.listdir(executor.RUN_BASE_DIR) == []


def test_the_shared_base_lies_under_the_directory_each_jail_replaces():
    executor = load_executor()
    assert executor.JAIL_SANDBOX_DIR == "/sandbox"
    assert executor.RUN_BASE_DIR != executor.JAIL_SANDBOX_DIR
    assert (
        os.path.commonpath([executor.RUN_BASE_DIR, executor.JAIL_SANDBOX_DIR])
        == executor.JAIL_SANDBOX_DIR
    )
    run_dir = os.path.join(executor.RUN_BASE_DIR, "run-example")
    argv = executor._nsjail_command(run_dir, [], ["python", "/sandbox/eval.py"])
    binds = [value for flag, value in mounts(argv) if flag in BIND_FLAGS]
    # The root first, then this run's directory over /sandbox, which hides the
    # base and every other run's directory in it.
    assert binds == ["/", f"{run_dir}:/sandbox"]
    # The old directory every run shared is gone.
    assert "/sandbox/scripts" not in SERVER.read_text()


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_runs_enforce_process_budget(executor, language):
    jail = Jail(executor)
    with mock.patch.object(executor.subprocess, "run", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "success", result
    (call,) = jail.calls
    argv = call["argv"]
    assert "--rlimit_nproc" in argv, argv
    limit_val = argv[argv.index("--rlimit_nproc") + 1]
    assert int(limit_val) == executor.FALLBACK_MAX_PROCESSES
    assert int(limit_val) > 0


def test_nsjail_isolates_network_namespace_by_default(monkeypatch):
    monkeypatch.delenv("CODE_EXECUTOR_ALLOW_NETWORK", raising=False)
    executor = load_executor()
    argv = executor._nsjail_command(
        "/sandbox/runs/run-1", [], ["python", "/sandbox/eval.py"]
    )
    jail_args = argv[: argv.index("--")]
    assert "-N" not in jail_args
    assert "--disable_clone_newnet" not in jail_args


@pytest.mark.parametrize("flag_value", ["true", "1", "yes"])
def test_nsjail_allows_network_only_when_explicitly_enabled(monkeypatch, flag_value):
    monkeypatch.setenv("CODE_EXECUTOR_ALLOW_NETWORK", flag_value)
    executor = load_executor()
    argv = executor._nsjail_command(
        "/sandbox/runs/run-1", [], ["python", "/sandbox/eval.py"]
    )
    jail_args = argv[: argv.index("--")]
    assert "-N" in jail_args


@pytest.mark.parametrize("allow_network", [None, "true"])
def test_nsjail_blocks_user_created_network_namespaces(monkeypatch, allow_network):
    if allow_network is None:
        monkeypatch.delenv("CODE_EXECUTOR_ALLOW_NETWORK", raising=False)
    else:
        monkeypatch.setenv("CODE_EXECUTOR_ALLOW_NETWORK", allow_network)
    executor = load_executor()
    argv = executor._nsjail_command(
        "/sandbox/runs/run-1", [], ["python", "/sandbox/eval.py"]
    )
    jail_args = argv[: argv.index("--")]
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
    with mock.patch.object(executor.subprocess, "run", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "success", result
    (call,) = jail.calls
    argv = call["argv"]
    jail_args = argv[: argv.index("--")]
    assert "--seccomp_string" in jail_args
    policy = jail_args[jail_args.index("--seccomp_string") + 1]
    assert policy == executor._NSJAIL_SECCOMP_POLICY


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_runs_map_unprivileged_uid_and_gid(executor, language):
    """Linux exempts uid 0 from RLIMIT_NPROC, so nsjail commands must map non-zero uid/gid."""
    jail = Jail(executor)
    with mock.patch.object(executor.subprocess, "run", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "success", result
    (call,) = jail.calls
    argv = call["argv"]
    assert "-u" in argv and "-g" in argv, argv
    uid_spec = argv[argv.index("-u") + 1]
    gid_spec = argv[argv.index("-g") + 1]
    assert ":" in uid_spec, (
        f"nsjail -u must specify inside:outside non-root mapping, got {uid_spec!r}"
    )
    assert ":" in gid_spec, (
        f"nsjail -g must specify inside:outside non-root mapping, got {gid_spec!r}"
    )
    uid_in, uid_out = (int(x) for x in uid_spec.split(":", 1))
    gid_in, gid_out = (int(x) for x in gid_spec.split(":", 1))
    assert uid_in > 0 and uid_out > 0
    assert gid_in > 0 and gid_out > 0


def test_nsjail_adds_cgroupv2_pids_limit_when_writable(executor, tmp_path, monkeypatch):
    (tmp_path / "cgroup.controllers").write_text("cpu memory pids\n")
    monkeypatch.setattr(executor, "CGROUPV2_MOUNT", str(tmp_path))
    argv = executor._nsjail_command(
        "/sandbox/runs/r1", [], ["python", "/sandbox/eval.py"]
    )
    assert "--use_cgroupv2" in argv
    assert "--cgroup_pids_max" in argv
    assert (
        int(argv[argv.index("--cgroup_pids_max") + 1])
        == executor.FALLBACK_MAX_PROCESSES
    )


def test_contained_fallback_enforces_real_rlimit_nproc_cap():
    """Verify RLIMIT_NPROC actually caps forking in a real unprivileged subprocess."""
    import subprocess
    import sys

    script = (
        "import os, resource, sys, time\n"
        "cur, mx = resource.getrlimit(resource.RLIMIT_NPROC)\n"
        "cap = min(cur, 12) if cur != resource.RLIM_INFINITY else 12\n"
        "try:\n"
        "    resource.setrlimit(resource.RLIMIT_NPROC, (cap, cap))\n"
        "except (ValueError, OSError):\n"
        "    print('SKIP')\n"
        "    sys.exit(0)\n"
        "kids = []\n"
        "for _ in range(40):\n"
        "    try:\n"
        "        pid = os.fork()\n"
        "    except OSError:\n"
        "        break\n"
        "    if pid == 0:\n"
        "        time.sleep(0.3)\n"
        "        os._exit(0)\n"
        "    kids.append(pid)\n"
        "for pid in kids:\n"
        "    os.waitpid(pid, 0)\n"
        "print(f'FORKED={len(kids)}')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    out = proc.stdout.strip()
    if out != "SKIP":
        forked = int(out.split("=", 1)[1])
        assert forked < 40, f"RLIMIT_NPROC did not cap forks: {forked}"


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_nsjail_mounts_writable_tmpfs_and_sets_tmp_cwd_and_env(
    executor, language, monkeypatch
):
    monkeypatch.setenv("HOME", "/host/home")
    monkeypatch.setenv("TMPDIR", "/host/tmp")
    monkeypatch.setenv("HOST_SECRET", "must-not-leak")
    jail = Jail(executor)
    with mock.patch.object(executor.subprocess, "run", jail):
        result = run(executor, language, MARKERS[0])

    assert result["status"] == "success", result
    (call,) = jail.calls
    argv = call["argv"]
    jail_args = argv[: argv.index("--")]
    # -T only takes a mount path (no :size=...); -m mounts the sized tmpfs at /tmp.
    assert "-T" not in jail_args
    assert "--tmpfsmount" not in jail_args
    assert ("-m", "none:/tmp:tmpfs:size=16777216") in mounts(argv)
    # Jailed process starts in /tmp, not read-only "/", and points HOME/TMPDIR there.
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
