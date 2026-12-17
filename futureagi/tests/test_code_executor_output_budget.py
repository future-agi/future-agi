"""Nsjail runs enforce a single combined stdout+stderr byte budget while draining.

Children that flood stdout, stderr, or both together beyond MAX_OUTPUT_BYTES
are terminated and reaped immediately without buffering unbounded output in the
executor process, for both Python and JavaScript launchers.
"""

import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "futureagi" / "code-executor" / "server.py"

LAUNCHERS = {
    "python": ("_execute_python_nsjail", "def evaluate(**kw): return 1"),
    "javascript": ("_execute_javascript", "function evaluate(i) { return 1; }"),
}


def _load_executor():
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    falcon.HTTP_503 = "503 Service Unavailable"
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", SERVER.parent / "egress_guard.py"
    )
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    with mock.patch.dict(sys.modules, {"falcon": falcon, "egress_guard": guard}):
        spec = importlib.util.spec_from_file_location("output_budget_executor", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


@pytest.fixture()
def executor(tmp_path, monkeypatch):
    module = _load_executor()
    monkeypatch.setattr(module, "NSJAIL_PATH", "/usr/local/bin/nsjail")
    monkeypatch.setattr(module, "NSJAIL_AVAILABLE", True)
    monkeypatch.setattr(module, "NODE_PATH", "/usr/bin/node")
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    monkeypatch.setattr(module, "JAIL_SCRIPTS_DIR", str(scripts_dir))
    monkeypatch.setattr(module, "_prepare_network", lambda: None)
    monkeypatch.setattr(module, "EVAL_UID", os.getuid())
    monkeypatch.setattr(module, "MAX_OUTPUT_BYTES", 8192)
    return module


def _run_launcher(executor, language, child_code, timeout=5):
    launcher, code = LAUNCHERS[language]
    with mock.patch.object(
        executor,
        "_nsjail_command",
        return_value=[sys.executable, "-c", child_code],
    ):
        return getattr(executor, launcher)(code, {}, timeout)


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_within_budget_output_succeeds(executor, language):
    payload = json.dumps({"status": "success", "data": {"result": 42}})
    child_code = (
        f"import sys; sys.stderr.write('warn\\n'); sys.stdout.write({payload!r})"
    )
    result = _run_launcher(executor, language, child_code)
    assert result == {"status": "success", "data": {"result": 42}}


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_stdout_overflow_terminates_streaming_child_immediately(executor, language):
    child_code = (
        "import sys\n"
        "chunk = 'x' * 4096\n"
        "while True:\n"
        "    sys.stdout.write(chunk)\n"
        "    sys.stdout.flush()\n"
    )
    started = time.monotonic()
    result = _run_launcher(executor, language, child_code, timeout=15)
    elapsed = time.monotonic() - started

    assert result["status"] == "error"
    assert "output too large" in result["data"].lower()
    assert elapsed < 5.0
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_stderr_overflow_terminates_child_and_returns_error(executor, language):
    payload = json.dumps({"status": "success", "data": {"result": 1}})
    child_code = (
        "import sys\n"
        "sys.stderr.write('e' * 16384)\n"
        "sys.stderr.flush()\n"
        f"sys.stdout.write({payload!r})\n"
    )
    result = _run_launcher(executor, language, child_code, timeout=10)

    assert result["status"] == "error"
    assert "output too large" in result["data"].lower()
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_combined_stdout_and_stderr_budget_enforced(executor, language):
    # Neither stream alone exceeds MAX_OUTPUT_BYTES (8192), but together
    # 5000 + 5000 = 10000 > 8192 must trigger overflow.
    child_code = (
        "import sys, json\n"
        "sys.stderr.write('e' * 5000)\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write(json.dumps({'status': 'success', 'data': 'a' * 5000}))\n"
        "sys.stdout.flush()\n"
    )
    result = _run_launcher(executor, language, child_code, timeout=10)

    assert result["status"] == "error"
    assert "output too large" in result["data"].lower()
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []


@pytest.mark.parametrize("language", sorted(LAUNCHERS))
def test_timeout_terminates_hanging_child_and_cleans_run_dir(executor, language):
    child_code = "import time; time.sleep(30)"
    started = time.monotonic()
    with mock.patch.object(
        executor,
        "_nsjail_command",
        return_value=[sys.executable, "-c", child_code],
    ):
        launcher, code = LAUNCHERS[language]
        # Pass timeout=-4 so timeout + 5 == 1s wall-clock deadline.
        result = getattr(executor, launcher)(code, {}, -4)
    elapsed = time.monotonic() - started

    assert result["status"] == "error"
    assert "timed out" in result["data"].lower()
    assert elapsed < 5.0
    assert os.listdir(executor.JAIL_SCRIPTS_DIR) == []
