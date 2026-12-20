"""When the hosted source processor gives no usable answer, the log says why.

The exit code is read before the response file: a processor that died is
reported with its exit code, and the response is not read. An empty or
unreadable response is reported as such. Each report carries a short,
redacted tail of the processor's stderr and nothing from the request or the
response. The caller still gets the same retryable error.
"""

import json
import logging
from types import SimpleNamespace

import pytest

from simulate.services import alk_source_bridge
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import SandboxProviderError
from simulate.tests.sandbox_reads import Oversized, Read, reading_exec

pytestmark = pytest.mark.django_db

PAYLOAD = {"version": "environment-sources.request.v1", "operation": "prepare"}
RESPONSE_PATH = "/work/source-response.json"
GOOD_RESPONSE = json.dumps(
    {
        "version": "environment-sources.response.v1",
        "ok": True,
        "operation": "prepare",
        "result": {"draft": {}},
    }
).encode()


class _Sandbox:
    """Serves ``body`` as the response file through bounded reads; None is absent."""

    def __init__(self, exit_code, body, stderr=""):
        self.reads = []
        self.deleted = False
        self.exec_calls = []
        run = SimpleNamespace(exit_code=exit_code, stderr=stderr)
        files = {} if body is None else {RESPONSE_PATH: body}
        self.fs = SimpleNamespace(
            upload_file=lambda data, path: None, download_file=self._download
        )

        def _run(command, env=None, timeout=0, **kwargs):
            self.exec_calls.append((command, env, timeout))
            return run

        self.process = SimpleNamespace(exec=reading_exec(files, _run, reads=self.reads))

    def _download(self, path, timeout):
        raise AssertionError(f"{path} was downloaded whole")

    def delete(self):
        self.deleted = True


@pytest.fixture
def run_processor(settings, monkeypatch, caplog):
    settings.ALK_HARNESS_SANDBOX_URL = ""
    monkeypatch.setattr(alk_source_bridge, "_alk_source_overlay", lambda: None)
    caplog.set_level(logging.WARNING, logger=alk_source_bridge.__name__)

    def run(exit_code, body, stderr=""):
        sandbox = _Sandbox(exit_code, body, stderr)
        provider = SimpleNamespace(
            runtime_name="test-runtime",
            create_timeout_seconds=5,
            create=lambda spec, timeout: sandbox,
        )
        monkeypatch.setattr(alk_source_bridge, "get_sandbox_provider", lambda: provider)
        return sandbox

    return run


def _failure_logs(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Environment source processor failed")
    ]


def test_a_processor_that_died_is_logged_with_its_exit_code(run_processor, caplog):
    sandbox = run_processor(
        2, b"", stderr="ModuleNotFoundError: No module named 'fi.alk.studio'"
    )

    with pytest.raises(HostedHarnessError) as caught:
        alk_source_bridge.execute_source_request(PAYLOAD)

    assert caught.value.code == "source_processor_failed"
    assert caught.value.status_code == 502
    assert caught.value.retryable is False
    [message] = _failure_logs(caplog)
    assert "exited with an error" in message
    assert "exit code 2" in message
    assert "ModuleNotFoundError" in message
    assert sandbox.reads == []
    assert sandbox.deleted


@pytest.mark.parametrize(
    ("body", "reason", "expected_code"),
    [
        (b"", "wrote no response", "source_processor_empty_response"),
        (b"  \n", "wrote no response", "source_processor_empty_response"),
        (
            b"Traceback (most recent call last)",
            "unreadable response",
            "source_processor_invalid",
        ),
    ],
)
def test_an_empty_or_unreadable_response_is_logged(
    run_processor, caplog, body, reason, expected_code
):
    run_processor(0, body, stderr="processor stderr line")

    with pytest.raises(HostedHarnessError) as caught:
        alk_source_bridge.execute_source_request(PAYLOAD)

    assert caught.value.code == expected_code
    assert caught.value.status_code == 502
    assert caught.value.retryable is False
    [message] = _failure_logs(caplog)
    assert reason in message
    assert "exit code 0" in message
    assert "processor stderr line" in message


def test_the_logged_stderr_is_redacted_and_only_its_tail(run_processor, caplog):
    stderr = "x" * 5000 + "\nAuthorization: Bearer abcdef0123456789secret\nlast line"
    run_processor(3, b"", stderr=stderr)

    with pytest.raises(HostedHarnessError):
        alk_source_bridge.execute_source_request(PAYLOAD)

    [message] = _failure_logs(caplog)
    assert "abcdef0123456789secret" not in message
    assert "last line" in message
    assert message.count("x") <= alk_source_bridge.STDERR_TAIL_CHARS


@pytest.mark.parametrize(
    "body",
    [None, SandboxProviderError("read failed")],
    ids=["absent", "provider-error"],
)
def test_the_response_is_read_no_further_than_the_cap(
    run_processor, caplog, monkeypatch, body
):
    monkeypatch.setattr(alk_source_bridge, "MAX_RESPONSE_BYTES", 64)
    sandbox = run_processor(0, body)

    with pytest.raises(HostedHarnessError) as caught:
        alk_source_bridge.execute_source_request(PAYLOAD)

    assert caught.value.code == "source_processor_unavailable"
    assert caught.value.retryable
    assert _failure_logs(caplog) == []
    assert sandbox.reads == [Read("head", RESPONSE_PATH, 65)]
    assert sandbox.deleted


def test_an_oversized_response_fails_fast_and_is_not_retryable(
    run_processor, caplog, monkeypatch
):
    monkeypatch.setattr(alk_source_bridge, "MAX_RESPONSE_BYTES", 64)
    sandbox = run_processor(0, Oversized(4096), stderr="oversized payload")

    with pytest.raises(HostedHarnessError) as caught:
        alk_source_bridge.execute_source_request(PAYLOAD)

    assert caught.value.code == "source_response_too_large"
    assert caught.value.status_code == 413
    assert caught.value.retryable is False
    [message] = _failure_logs(caplog)
    assert "exceeded the maximum size" in message
    # One read of at most the cap plus one byte, never a whole download.
    assert sandbox.reads == [Read("head", RESPONSE_PATH, 65)]
    assert sandbox.deleted


def test_a_good_response_is_returned_and_nothing_is_logged(run_processor, caplog):
    run_processor(0, GOOD_RESPONSE)

    response = alk_source_bridge.execute_source_request(PAYLOAD)

    assert response["ok"] is True
    assert _failure_logs(caplog) == []


@pytest.mark.parametrize("exit_code", [124, 137])
def test_a_processor_over_its_time_limit_fails_with_a_timeout_reason(
    run_processor, caplog, exit_code
):
    sandbox = run_processor(exit_code, b"", stderr="still parsing")

    with pytest.raises(HostedHarnessError) as caught:
        alk_source_bridge.execute_source_request(PAYLOAD)

    assert caught.value.code == "source_read_timed_out"
    assert caught.value.status_code == 504
    assert caught.value.retryable is False
    [message] = _failure_logs(caplog)
    assert "exceeded its time limit" in message
    assert f"exit code {exit_code}" in message
    assert sandbox.reads == []
    assert sandbox.deleted


def test_the_processor_command_has_a_time_limit(run_processor):
    sandbox = run_processor(0, GOOD_RESPONSE)

    alk_source_bridge.execute_source_request(PAYLOAD)

    assert len(sandbox.exec_calls) == 1
    command, _env, exec_timeout = sandbox.exec_calls[0]
    assert command.startswith(
        f"timeout --kill-after=10 {alk_source_bridge.READ_LIMIT_SECONDS} "
    )
    assert alk_source_bridge.READ_LIMIT_SECONDS < exec_timeout
