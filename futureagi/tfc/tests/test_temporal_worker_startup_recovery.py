"""Temporal worker startup during a persistence outage and exit status on shutdown."""

import asyncio
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from temporalio.service import RPCError, RPCStatusCode

from tfc.management.commands import start_temporal_worker as command
from tfc.tests._temporal_worker_entry import ENTRY

# Only a hang guard: a worker that never exits fails the test. The lifecycle
# itself finishes in well under a second, but a loaded shared runner can take
# several seconds, so the guard leaves plenty of room.
WORKER_HANG_GUARD_SECONDS = 60


@pytest.fixture
def command_lifecycle(monkeypatch):
    """Run the command without changing process signal handlers or exiting."""
    handlers = {}
    exits = []
    monkeypatch.setattr(
        command.signal, "signal", lambda sig, fn: handlers.update({sig: fn})
    )
    monkeypatch.setattr(command.os, "_exit", exits.append)
    monkeypatch.setattr(command, "disable_litellm_logging_worker", lambda: None)
    # No DB in these tests; a connection left open by an earlier test would
    # otherwise make close_old_connections() touch the database.
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr("tfc.telemetry.temporal.init_otel_for_temporal", lambda _: None)
    monkeypatch.setattr(
        "tfc.telemetry.temporal.get_interceptors_for_client", lambda: []
    )
    monkeypatch.setattr("tfc.logging.temporal.configure_temporal_logging", lambda: None)
    monkeypatch.setattr(
        "tfc.temporal.get_workflows_and_activities_for_queue", lambda _: ([], [])
    )

    def run():
        command.Command().handle(
            task_queue="tasks_s",
            all_queues=False,
            temporal_host="localhost:7233",
            namespace="default",
            graceful_timeout=1,
            max_concurrent_activities=1,
            max_concurrent_workflow_tasks=2,
            target_memory_usage=None,
            target_cpu_usage=None,
            reload_dispatcher=False,
        )

    return handlers, exits, run


@pytest.fixture
def worker_command(command_lifecycle, monkeypatch):
    """Exercise worker startup and shutdown with a synthetic Temporal service."""
    handlers, exits, run = command_lifecycle

    class BoundedRunner(asyncio.Runner):
        def run(self, coro, **kwargs):
            async def bounded():
                async with asyncio.timeout(WORKER_HANG_GUARD_SECONDS):
                    return await coro

            return super().run(bounded(), **kwargs)

    monkeypatch.setattr(command.asyncio, "Runner", BoundedRunner)
    wait_for = asyncio.wait_for

    async def fast_retry(awaitable, timeout):
        return await wait_for(awaitable, timeout=min(timeout, 0.01))

    monkeypatch.setattr(command.asyncio, "wait_for", fast_retry)
    namespace = SimpleNamespace(
        calls=0,
        ready=False,
        stop=False,
        fatal=False,
        starts=0,
        exits=exits,
        handlers=handlers,
        client=None,
        outage=(RPCStatusCode.UNAVAILABLE, "synthetic persistence outage"),
    )

    async def describe(request, **kwargs):
        namespace.calls += 1
        assert request.namespace == "default"
        assert kwargs["retry"] is False
        if namespace.stop:
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        if namespace.calls < 3:
            status, message = namespace.outage
            raise RPCError(message, status, b"")
        namespace.ready = True
        return Mock()

    client = SimpleNamespace(
        namespace="default",
        workflow_service=SimpleNamespace(describe_namespace=describe),
    )
    namespace.client = client
    monkeypatch.setattr(
        "temporalio.client.Client.connect", AsyncMock(return_value=client)
    )

    class Worker:
        def __init__(self, **kwargs):
            self.stopped = asyncio.Event()

        async def run(self):
            namespace.starts += 1
            if not namespace.ready:
                raise RuntimeError(
                    "Worker validation failed: synthetic persistence outage"
                )
            if namespace.fatal:
                raise ValueError("synthetic deterministic worker error")
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            await self.stopped.wait()

        async def shutdown(self):
            self.stopped.set()

        async def __aenter__(self):
            # The old command leaves a failed worker task unobserved and waits
            # forever for shutdown. BoundedRunner turns that into a test failure.
            await self.run()
            return self

        async def __aexit__(self, *args):
            await self.shutdown()

    monkeypatch.setattr("temporalio.worker.Worker", Worker)
    return namespace, run


@pytest.mark.parametrize(
    "status,message",
    [
        # Persistence refuses connections.
        (RPCStatusCode.UNAVAILABLE, "synthetic persistence outage"),
        # Persistence hangs: the probe's own client timeout fires.
        (RPCStatusCode.CANCELLED, "Timeout expired"),
        (RPCStatusCode.DEADLINE_EXCEEDED, "synthetic deadline"),
    ],
    ids=["refused", "hung", "deadline"],
)
def test_worker_waits_for_persistence_and_starts_after_restoration(
    worker_command, status, message
):
    namespace, run = worker_command
    namespace.outage = (status, message)
    run()
    assert namespace.calls == 3
    assert namespace.starts == 1
    assert namespace.exits == [0]


def test_shutdown_during_startup_outage_does_not_start_workers(worker_command):
    namespace, run = worker_command
    namespace.stop = True
    run()
    assert namespace.calls == 1
    assert namespace.starts == 0
    assert namespace.exits == [0]


def test_permanent_namespace_error_fails_without_starting_workers(worker_command):
    namespace, run = worker_command
    namespace.outage = (RPCStatusCode.NOT_FOUND, "synthetic unknown namespace")
    with pytest.raises(RPCError):
        run()
    assert namespace.calls == 1
    assert namespace.starts == 0
    assert namespace.exits == [1]


def test_fatal_worker_failure_reaches_supervisor_instead_of_silent_idle(worker_command):
    namespace, run = worker_command
    namespace.fatal = True
    with pytest.raises(ExceptionGroup) as caught:
        run()
    assert any(isinstance(exc, ValueError) for exc in caught.value.exceptions)
    assert namespace.exits == [1]


def test_queued_product_events_are_flushed_before_the_forced_exit(
    worker_command, monkeypatch
):
    """os._exit skips atexit, so the PostHog client's queue must be flushed
    by the command itself, before it exits."""
    from analytics.posthog_util import posthog_tracker

    namespace, run = worker_command
    exits_seen_by_flush = []

    def shutdown():
        exits_seen_by_flush.append(list(namespace.exits))

    monkeypatch.setattr(posthog_tracker, "shutdown", shutdown)
    run()
    assert exits_seen_by_flush == [[]]
    assert namespace.exits == [0]


@pytest.mark.parametrize("error", [None, RuntimeError("synthetic")])
def test_waiting_usage_is_sent_before_the_forced_exit(
    worker_command, monkeypatch, error
):
    """os._exit skips atexit, where the queue is closed elsewhere."""
    namespace, run = worker_command
    exits_seen = []

    def close():
        exits_seen.append(list(namespace.exits))
        if error is not None:
            raise error

    monkeypatch.setattr("ee.usage.services.emitter.close_unsent_usage", close)
    run()
    assert exits_seen == [[]]
    assert namespace.exits == [0]


def test_a_failed_flush_neither_blocks_exit_nor_hides_the_worker_error(
    worker_command, monkeypatch
):
    from analytics.posthog_util import posthog_tracker

    namespace, run = worker_command
    namespace.fatal = True
    shutdown = Mock(side_effect=RuntimeError("synthetic flush failure"))
    monkeypatch.setattr(posthog_tracker, "shutdown", shutdown)
    with pytest.raises(ExceptionGroup) as caught:
        run()
    assert any(isinstance(exc, ValueError) for exc in caught.value.exceptions)
    shutdown.assert_called_once_with()
    assert namespace.exits == [1]


@pytest.mark.parametrize("fatal,expected", [(False, 0), (True, 1)])
def test_an_error_raised_by_the_flush_helper_still_forces_the_exit(
    command_lifecycle, monkeypatch, fatal, expected
):
    """A flush failure must preserve the status of the completed worker run."""
    _, exits, run = command_lifecycle
    worker_error = ValueError("synthetic worker failure")
    runner = Mock(spec=asyncio.Runner)

    def finish(coro):
        # Supply the worker's outcome independently of startup and its deadline.
        coro.close()
        if fatal:
            raise worker_error

    runner.run.side_effect = finish
    monkeypatch.setattr(command.asyncio, "Runner", lambda: runner)
    flush_error = RuntimeError("Runner is closed")

    def raising_helper(log):
        runner.close.assert_called_once_with()
        raise flush_error

    monkeypatch.setattr(command, "_flush_product_analytics", raising_helper)
    with pytest.raises(RuntimeError) as caught:
        run()
    runner.run.assert_called_once()
    assert caught.value is flush_error
    assert flush_error.__context__ is (worker_error if fatal else None)
    assert exits == [expected]


def test_a_slow_flush_is_cut_off_and_the_worker_still_exits(
    worker_command, monkeypatch
):
    """An unreachable PostHog must not hold the worker past the flush limit."""
    from analytics.posthog_util import posthog_tracker

    namespace, run = worker_command
    started = threading.Event()
    release = threading.Event()

    def shutdown():
        started.set()
        release.wait()

    monkeypatch.setattr(posthog_tracker, "shutdown", shutdown)
    monkeypatch.setattr(command, "_ANALYTICS_FLUSH_TIMEOUT_SECONDS", 0.05)
    try:
        run()
        assert started.wait(timeout=5)
        assert namespace.exits == [0]
    finally:
        release.set()


@pytest.mark.slow
@pytest.mark.parametrize("mode,expected", [("fatal", 1), ("clean", 0)])
def test_worker_process_status_reports_fatal_failure(mode, expected):
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "tfc.settings.test",
        "OTEL_ENABLED": "false",
    }
    result = subprocess.run(
        [sys.executable, "-c", ENTRY, mode],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    output = result.stdout + result.stderr
    assert "handle() returned without exiting" not in output
    assert ("worker_error" in output) == (mode == "fatal"), output[-3000:]
    assert result.returncode == expected, output[-3000:]


def test_worker_retries_transient_client_connect_runtime_error_and_starts(
    worker_command, monkeypatch
):
    namespace, run = worker_command
    connect_calls = 0

    async def flaky_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls < 3:
            raise RuntimeError("Failed client connect: transport error")
        return namespace.client

    monkeypatch.setattr("temporalio.client.Client.connect", flaky_connect)
    run()
    assert connect_calls == 3
    assert namespace.starts == 1
    assert namespace.exits == [0]


def test_shutdown_during_client_connect_outage_exits_cleanly(
    worker_command, monkeypatch
):
    namespace, run = worker_command
    connect_calls = 0

    async def failing_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        namespace.handlers[signal.SIGTERM](signal.SIGTERM, None)
        raise RuntimeError("Failed client connect: connection refused")

    monkeypatch.setattr("temporalio.client.Client.connect", failing_connect)
    run()
    assert connect_calls == 1
    assert namespace.starts == 0
    assert namespace.exits == [0]


def test_non_connect_runtime_error_fails_without_retrying(worker_command, monkeypatch):
    namespace, run = worker_command
    connect_calls = 0

    async def bad_config_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        raise RuntimeError("invalid TLS client certificate")

    monkeypatch.setattr("temporalio.client.Client.connect", bad_config_connect)
    with pytest.raises(RuntimeError, match="invalid TLS client certificate"):
        run()
    assert connect_calls == 1
    assert namespace.starts == 0
    assert namespace.exits == [1]


def test_signal_handler_after_runner_close_does_not_raise_runtime_error(worker_command):
    namespace, run = worker_command
    run()
    assert namespace.exits == [0]
    # A second SIGTERM after runner.close() must not raise RuntimeError.
    namespace.handlers[signal.SIGTERM](signal.SIGTERM, None)
