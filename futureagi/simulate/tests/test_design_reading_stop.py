import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services import agent_reading_sandbox, sandbox_stop_watch
from simulate.services.agent_reading_sandbox import (
    READING_STOPPED,
    _reading_stopped,
    _sandbox,
)
from simulate.services.harness_design_review import close_open_review
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.sandbox_stop_watch import stop_when_unwanted
from simulate.tasks.harness_agent_versions import (
    _read_contract,
    read_agent_for_design_review,
)
from simulate.tests.test_agent_reading_jobs import ORG, _Provider
from simulate.tests.test_agent_reading_jobs import (
    simulator as simulator,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_design_review_reading import _reading, _runtime
from simulate.tests.test_harness_design_review_reading import (
    review_on as review_on,  # noqa: F401 - fixture
)

READ = "simulate.services.agent_reading_sandbox.read_version_contract"
ACTIVITY_INFO = "tfc.logging.temporal.context.try_activity_info"


@pytest.fixture(autouse=True)
def quick_checks(monkeypatch):
    monkeypatch.setattr(sandbox_stop_watch, "CHECK_INTERVAL_SECONDS", 0.01)


class _CountingProvider(_Provider):
    def __init__(self):
        super().__init__()
        self.deletes = 0

    def delete(self, sandbox, **kwargs):
        self.deletes += 1
        super().delete(sandbox, **kwargs)


def _watchers():
    return [t for t in threading.enumerate() if t.name.startswith("sandbox-stop-")]


def _until(condition, seconds=2.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


class TestStopWhenUnwanted:
    def test_a_sandbox_no_longer_wanted_is_deleted_and_marked_stopped(self):
        provider = _CountingProvider()

        with stop_when_unwanted(provider, provider.sandbox, lambda: False) as stopped:
            assert stopped.wait(2)

        assert provider.deletes == 1

    def test_a_wanted_sandbox_is_left_running_and_its_watcher_ends_with_it(self):
        provider = _CountingProvider()

        with stop_when_unwanted(provider, provider.sandbox, lambda: True) as stopped:
            assert not stopped.wait(0.1)

        _until(lambda: not _watchers())
        assert provider.deletes == 0

    def test_without_a_check_nothing_watches_the_sandbox(self):
        provider = _CountingProvider()

        with stop_when_unwanted(provider, provider.sandbox, None) as stopped:
            assert not _watchers()
            assert not stopped.wait(0.05)

        assert provider.deletes == 0

    def test_a_check_that_fails_is_tried_again(self):
        provider = _CountingProvider()
        answers = iter([RuntimeError("database away")])

        def still_wanted():
            error = next(answers, None)
            if error is not None:
                raise error
            return False

        with stop_when_unwanted(provider, provider.sandbox, still_wanted) as stopped:
            assert stopped.wait(2)

        assert provider.deletes == 1


@pytest.mark.django_db
class TestReadingSandbox:
    def test_a_reading_stopped_while_it_runs_ends_with_reading_stopped(
        self,
        simulator,
        monkeypatch,  # noqa: F811
    ):
        provider = _CountingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        wanted = [True]

        with pytest.raises(HostedHarnessError) as stopped:
            with _sandbox(
                b"source",
                {"job_id": "job-1"},
                {},
                still_wanted=lambda: wanted[0],
                organization_id=ORG,
            ):
                wanted[0] = False
                _until(lambda: provider.deleted)

        assert (stopped.value.code, stopped.value.retryable) == (READING_STOPPED, False)
        assert provider.deletes == 2

    def test_a_reading_stopped_before_its_sandbox_starts_starts_none(
        self,
        simulator,
        monkeypatch,  # noqa: F811
    ):
        provider = _CountingProvider()
        provider.create = None
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        with pytest.raises(HostedHarnessError) as stopped:
            with _sandbox(
                b"source",
                {"job_id": "job-1"},
                {},
                still_wanted=lambda: False,
                organization_id=ORG,
            ):
                pass

        assert stopped.value.code == READING_STOPPED
        assert provider.deletes == 0

    def test_a_wanted_reading_finishes_and_its_sandbox_is_deleted_once(
        self,
        simulator,
        monkeypatch,  # noqa: F811
    ):
        provider = _CountingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        with _sandbox(
            b"source",
            {"job_id": "job-1"},
            {},
            still_wanted=lambda: True,
            organization_id=ORG,
        ):
            time.sleep(0.05)

        assert provider.deletes == 1


class TestDesignReading:
    def test_a_stopped_reading_is_not_retried_even_with_attempts_left(self):
        info = SimpleNamespace(attempt=1, workflow_run_id="run-1")

        with (
            patch(ACTIVITY_INFO, return_value=info),
            patch(READ, side_effect=_reading_stopped()),
        ):
            outcome = _read_contract("version-1", environment_id="job-1")

        assert (outcome.status, outcome.code, outcome.retryable) == (
            "failed",
            READING_STOPPED,
            False,
        )

    def test_the_reading_stops_once_its_build_is_stopped(
        self,
        user,
        workspace,
        review_on,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        runtime = _runtime()
        job = _reading(user, workspace, runtime, django_capture_on_commit_callbacks)
        seen = []

        def read(version_id, **kwargs):
            still_wanted = kwargs["still_wanted"]
            seen.append(still_wanted())
            assert close_open_review(job)
            job.save(update_fields=["payload", "updated_at"])
            seen.append(still_wanted())
            raise _reading_stopped()

        with (
            patch("simulate.tasks.harness_agent_versions.close_old_connections"),
            patch(READ, side_effect=read),
        ):
            outcome = read_agent_for_design_review._original_func(str(job.id))

        assert seen == [True, False]
        assert outcome == "closed"
