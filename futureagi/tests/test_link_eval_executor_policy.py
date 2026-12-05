"""Link checks stay offline inside the real executor child, without host policy."""

import importlib.util
import os
import resource
import signal
import subprocess
import sys
import textwrap
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAMES = ("contains_valid_link", "no_invalid_links")


def load_executor():
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    with mock.patch.dict(sys.modules, {"falcon": falcon}):
        spec = importlib.util.spec_from_file_location(
            "link_policy_executor", ROOT / "futureagi/code-executor/server.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def guarded_code(name):
    path = ROOT / "futureagi/model_hub/system_evals/function" / (name + ".yaml")
    code = textwrap.dedent(path.read_text().split("  code: |\n", 1)[1])
    # Patch inside the subprocess, not in its parent. Assertions after evaluate
    # catch an attempted call even if the evaluator swallows the raised error.
    return code + textwrap.dedent("""
        import http.client
        import urllib.request
        from contextlib import ExitStack
        from unittest import mock

        shipped_evaluate = evaluate
        def evaluate(**kwargs):
            with ExitStack() as stack:
                calls = [stack.enter_context(mock.patch(target,
                    side_effect=AssertionError("must stay offline"))) for target in (
                    "socket.socket", "socket.create_connection", "socket.getaddrinfo",
                    "socket.gethostbyname", "socket.gethostbyname_ex",
                    "http.client.HTTPConnection", "http.client.HTTPSConnection",
                    "urllib.request.urlopen",
                )]
                result = shipped_evaluate(**kwargs)
                for call in calls:
                    call.assert_not_called()
                return result
    """)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "text,scores",
    [
        ("https://never-resolved.example/ok", (1.0, 1.0)),
        ("www.example.com http://example.com:5432/path", (1.0, 1.0)),
        ("http://bad-.example/ https://example.com/", (1.0, 0.0)),
        ("http://127.0.0.1/private", (0.0, 0.0)),
        ("http://private.example/private", (1.0, 1.0)),
        ("http://example.com:65536/", (0.0, 0.0)),
        ("//example.com/path", (0.0, 0.0)),
        ("Contact support@example.com; value 3.14", (0.0, 1.0)),
        (" ".join(f"https://example.com/{i}" for i in range(21)), (0.0, 0.0)),
    ],
)
def test_shipped_link_checks_are_offline_in_python_child(name, text, scores):
    executor = load_executor()
    result = executor._execute_python_fallback(
        guarded_code(name),
        {"input": None, "output": text, "expected": None, "context": None},
        10,
    )
    assert result["status"] == "success", result
    # The executor normalizes YAML `score` to its public `result` field.
    assert result["data"]["result"] == scores[NAMES.index(name)]


@pytest.mark.parametrize("setting", ["", "allowed.example"])
def test_python_child_does_not_inherit_retired_link_setting(setting):
    with mock.patch.dict(os.environ, {"LINK_EVAL_ALLOWED_HOSTS": setting}):
        executor = load_executor()
        result = executor._execute_python_fallback(
            "import os\ndef evaluate(**kwargs):\n"
            "    return {'hosts': os.environ.get('LINK_EVAL_ALLOWED_HOSTS')}\n",
            {
                "LINK_EVAL_ALLOWED_HOSTS": "other.example",
                "allowed_hosts": ["other.example"],
            },
            10,
        )
    assert result == {"status": "success", "data": {"hosts": None}}
    assert "LINK_EVAL_ALLOWED_HOSTS" not in executor.FALLBACK_ENV


def test_nsjail_does_not_forward_retired_link_setting_or_other_environment():
    with mock.patch.dict(
        os.environ,
        {
            "LINK_EVAL_ALLOWED_HOSTS": "allowed.example",
            "SYNTHETIC_SECRET": "must-not-forward",
        },
    ):
        executor = load_executor()
        with (
            mock.patch.object(executor.os, "makedirs"),
            mock.patch("builtins.open", mock.mock_open()),
            mock.patch.object(executor.os, "remove"),
            mock.patch.object(executor.subprocess, "run") as run,
        ):
            run.return_value = types.SimpleNamespace(
                stdout='{"status":"success","data":1}', stderr="", returncode=0
            )
            executor._execute_python_nsjail(
                "def evaluate(**kw): return 1", {"allowed_hosts": ["other.example"]}, 10
            )
        argv = run.call_args.args[0]
        assert not any("LINK_EVAL_ALLOWED_HOSTS" in str(item) for item in argv)
        assert "must-not-forward" not in " ".join(str(item) for item in argv)
        assert "--env" not in argv
        assert "--keep_env" not in argv


@pytest.mark.parametrize("runner", ["_execute_python_nsjail", "_execute_javascript"])
@pytest.mark.parametrize(
    "exit_code,elapsed,timed_out",
    [
        (137, 7, True),
        # 128 + SIGXCPU, also before the wall deadline.
        (128 + signal.SIGXCPU, 1, True),
        (137, 1, False),
        (1, 7, False),
        (128 + signal.SIGTERM, 7, False),
    ],
)
def test_nsjail_exit_code_mapping(runner, exit_code, elapsed, timed_out):
    """How the executor reads a given nsjail exit code and elapsed time.

    The exit codes are faked: this tests the mapping only, not which code a real
    nsjail run ends with (a jailed run is PID 1 of its PID namespace, and whether
    a CPU-limit stop shows up as 128 + SIGXCPU there is not verified).
    """
    executor = load_executor()
    result = types.SimpleNamespace(stdout="", stderr="", returncode=exit_code)
    with (
        mock.patch.object(executor, "NSJAIL_AVAILABLE", True),
        mock.patch.object(executor, "NODE_PATH", "node"),
        mock.patch.object(executor.os, "makedirs"),
        mock.patch("builtins.open", mock.mock_open()),
        mock.patch.object(executor.os, "remove"),
        mock.patch.object(executor.subprocess, "run", return_value=result),
        mock.patch.object(executor.time, "monotonic", side_effect=[100, 100 + elapsed]),
    ):
        response = getattr(executor, runner)("", {}, 7)

    assert response["status"] == "error"
    if timed_out:
        assert response["data"] == "Code evaluation timed out after 7 s."
    else:
        assert response["data"].startswith("No output.")
        assert str(exit_code) in response["data"]
        assert response["exit_code"] == exit_code


@pytest.mark.parametrize("runner", ["_execute_python_nsjail", "_execute_javascript"])
def test_nsjail_argv_sets_the_soft_cpu_limit_a_second_lower(runner):
    """nsjail's --rlimit_cpu sets both limits; the run's soft one is a second lower.

    Only the argv is checked, not how the kernel stops the jailed run.
    """
    executor = load_executor()
    result = types.SimpleNamespace(stdout="", stderr="", returncode=1)
    with (
        mock.patch.object(executor, "NSJAIL_AVAILABLE", True),
        mock.patch.object(executor, "NODE_PATH", "/usr/bin/node"),
        mock.patch.object(executor.os, "makedirs"),
        mock.patch("builtins.open", mock.mock_open()),
        mock.patch.object(executor.os, "remove"),
        mock.patch.object(executor.subprocess, "run", return_value=result) as run,
    ):
        getattr(executor, runner)("", {}, 7)

    argv = run.call_args.args[0]
    assert argv[argv.index("--rlimit_cpu") + 1] == "8"
    jailed = argv[argv.index("--") + 1 :]
    assert jailed[:5] == [
        executor.PYTHON_PATH,
        "-I",
        "-c",
        executor._CPU_SOFT_LIMIT_LAUNCHER,
        "7",
    ]
    run_path = {
        "_execute_python_nsjail": executor.PYTHON_PATH,
        "_execute_javascript": "/usr/bin/node",
    }[runner]
    assert jailed[5] == run_path


def test_the_cpu_limit_launcher_lowers_only_the_soft_limit():
    executor = load_executor()
    shown = subprocess.run(
        [sys.executable, "-I", "-c", executor._CPU_SOFT_LIMIT_LAUNCHER, "5"]
        + [sys.executable, "-I", "-c"]
        + ["import resource; print(*resource.getrlimit(resource.RLIMIT_CPU))"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    hard = resource.getrlimit(resource.RLIMIT_CPU)[1]
    assert shown == ["5", str(hard)]


@pytest.mark.parametrize("runner", ["_execute_python_fallback", "_execute_javascript"])
@pytest.mark.parametrize(
    "returncode,elapsed,timed_out",
    [
        # RLIMIT_CPU's soft limit, also before the wall clock's deadline.
        (-signal.SIGXCPU, 1, True),
        # Its hard limit, for a run that ignores SIGXCPU.
        (-signal.SIGKILL, 7, True),
        (-signal.SIGKILL, 1, False),
        (1, 7, False),
        # The run's own exit(152): not 128 + SIGXCPU without nsjail.
        (128 + signal.SIGXCPU, 1, False),
    ],
)
def test_fallback_reports_a_cpu_limit_kill(runner, returncode, elapsed, timed_out):
    executor = load_executor()
    proc = mock.Mock(pid=4321, returncode=returncode)
    with (
        mock.patch.object(executor, "NSJAIL_AVAILABLE", False),
        mock.patch.object(executor, "NODE_PATH", "node"),
        mock.patch.object(executor.subprocess, "Popen", return_value=proc),
        mock.patch.object(executor, "_kill_session"),
        mock.patch.object(executor.time, "monotonic", side_effect=[100, 100 + elapsed]),
    ):
        response = getattr(executor, runner)("", {}, 7)

    assert response["status"] == "error"
    if timed_out:
        assert response["data"] == "Code evaluation timed out after 7 s."
    else:
        assert response["data"].startswith("No output.")
        assert str(returncode) in response["data"]
        # A kill the executor did not call a timeout isn't one for the backend
        # either, at the server's execution_time for it.
        from agentic_eval.core_evals.fi_utils import sandbox

        timed = {**response, "execution_time": elapsed + 0.2}
        assert sandbox.is_timeout_result(timed, timeout=7) is False
        # The backend reads the run's exit status and stop signal from these.
        assert response["exit_code"] == returncode
        assert response["signal"] == (-returncode if returncode < 0 else None)


@pytest.mark.parametrize("runner", ["_execute_python_fallback", "_execute_javascript"])
def test_fallback_reports_a_wall_clock_timeout(runner):
    executor = load_executor()
    proc = mock.Mock(pid=4321, returncode=-signal.SIGKILL)
    proc.wait.side_effect = [subprocess.TimeoutExpired("run", 7), None]
    with (
        mock.patch.object(executor, "NSJAIL_AVAILABLE", False),
        mock.patch.object(executor, "NODE_PATH", "node"),
        mock.patch.object(executor.subprocess, "Popen", return_value=proc),
        mock.patch.object(executor, "_kill_session") as kill_session,
    ):
        response = getattr(executor, runner)("", {}, 7)

    assert response == {
        "status": "error",
        "data": "Code evaluation timed out after 7 s.",
    }
    kill_session.assert_called_once_with(4321)
