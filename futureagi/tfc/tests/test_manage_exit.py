import importlib.util
import io
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, call

import django.core.management
import pytest
from django.core.management.commands.check import Command as CheckCommand
from django.db import connections

from tfc import process_exit

BACKEND_ROOT = Path(__file__).resolve().parents[2]

# The exit hook prints, so it only arrives if stdout is flushed after the hooks.
# The worker joins the main thread, so it only finishes once the thread
# shutdown step has run.
_ENTRY = """
import atexit, os, runpy, sys, threading


class _Teardown:
    def __del__(self, write=os.write):
        write(1, b"interpreter shutdown ran\\n")


def _finish_once_main_is_leaving():
    threading.main_thread().join()
    os.write(1, b"worker finished\\n")


sys.teardown_marker = _Teardown()
atexit.register(print, "exit hooks ran")
threading.Thread(target=_finish_once_main_is_leaving).start()
sys.argv = ["manage.py", "check", "--list-tags"]
runpy.run_path("manage.py", run_name="__main__")
os.write(1, b"main returned\\n")
"""


def _load_manage():
    spec = importlib.util.spec_from_file_location(
        "_manage_under_test", BACKEND_ROOT / "manage.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def exit_steps(monkeypatch):
    steps = Mock()
    monkeypatch.setattr(connections, "close_all", steps.close)
    monkeypatch.setattr(process_exit.threading, "_shutdown", steps.threads)
    monkeypatch.setattr(process_exit.atexit, "_run_exitfuncs", steps.hooks)
    monkeypatch.setattr(process_exit.os, "_exit", steps.exit)
    return steps


@pytest.fixture
def helper(monkeypatch):
    helper = Mock()
    monkeypatch.setattr(process_exit, "exit_without_finalization", helper)
    return helper


@pytest.mark.slow
def test_normal_return_leaves_through_the_helper_without_interpreter_shutdown():
    # Inherited unbuffered output would hide a missing flush.
    env = {
        **{
            name: value
            for name, value in os.environ.items()
            if name != "PYTHONUNBUFFERED"
        },
        "DJANGO_SETTINGS_MODULE": "tfc.settings.test",
        "OTEL_ENABLED": "false",
    }
    result = subprocess.run(
        [sys.executable, "-c", _ENTRY],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-4000:]
    lines = result.stdout.splitlines()
    assert "models" in lines
    assert "worker finished" in lines
    assert "exit hooks ran" in lines
    assert "main returned" not in lines
    assert "interpreter shutdown ran" not in lines


def test_normal_return_takes_the_exit_steps_in_order(monkeypatch, exit_steps):
    ran = Mock()
    monkeypatch.setattr(django.core.management, "execute_from_command_line", ran)
    monkeypatch.setattr(sys, "argv", ["manage.py", "check"])

    _load_manage().main()

    ran.assert_called_once_with(["manage.py", "check"])
    assert exit_steps.mock_calls == [
        call.close(),
        call.threads(),
        call.hooks(),
        call.exit(0),
    ]


def test_command_error_keeps_its_status_and_normal_shutdown(monkeypatch, helper):
    def run(argv):
        CheckCommand().run_from_argv(argv)

    monkeypatch.setattr(django.core.management, "execute_from_command_line", run)
    monkeypatch.setattr(sys, "argv", ["manage.py", "check", "--tag", "no_such_tag"])

    with pytest.raises(SystemExit) as exited:
        _load_manage().main()

    assert exited.value.code == 1
    helper.assert_not_called()


def test_unexpected_error_propagates_without_the_helper(monkeypatch, helper):
    monkeypatch.setattr(
        django.core.management,
        "execute_from_command_line",
        Mock(side_effect=RuntimeError("refused")),
    )
    monkeypatch.setattr(sys, "argv", ["manage.py", "check"])

    with pytest.raises(RuntimeError, match="refused"):
        _load_manage().main()

    helper.assert_not_called()


class _ClosedPipe(io.StringIO):
    def flush(self):
        raise BrokenPipeError


def test_helper_still_exits_when_stdout_cannot_flush(monkeypatch, exit_steps):
    stderr = Mock()
    monkeypatch.setattr(sys, "stdout", _ClosedPipe())
    monkeypatch.setattr(sys, "stderr", stderr)

    process_exit.exit_without_finalization(3)

    stderr.flush.assert_called_once_with()
    assert exit_steps.mock_calls == [
        call.close(),
        call.threads(),
        call.hooks(),
        call.exit(3),
    ]


def test_a_failed_flush_after_success_exits_120_not_0(monkeypatch, exit_steps):
    # Lost output is not success: CPython exits 120 when its final flush fails.
    monkeypatch.setattr(sys, "stdout", _ClosedPipe())
    monkeypatch.setattr(sys, "stderr", Mock())

    process_exit.exit_without_finalization(0)

    assert exit_steps.mock_calls == [
        call.close(),
        call.threads(),
        call.hooks(),
        call.exit(120),
    ]


def test_a_missing_stdout_still_exits_with_the_code(monkeypatch, exit_steps):
    # A process started with its stdout closed has sys.stdout None.
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", Mock())

    process_exit.exit_without_finalization(0)

    assert exit_steps.mock_calls == [
        call.close(),
        call.threads(),
        call.hooks(),
        call.exit(0),
    ]


def test_helper_still_exits_when_closing_connections_fails(exit_steps):
    exit_steps.close.side_effect = RuntimeError("database gone")

    process_exit.exit_without_finalization(0)

    assert exit_steps.mock_calls == [
        call.close(),
        call.threads(),
        call.hooks(),
        call.exit(0),
    ]
