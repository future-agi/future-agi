"""Unit tests for the rolling 24-hour held-back verify budget per environment."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.services import harness_verify
from simulate.services.hosted_harness import HostedHarnessError


def _make_verify_job(state: str = HostedHarnessJob.State.QUEUED):
    return SimpleNamespace(
        id=uuid.uuid4(),
        state=state,
        failure=None,
        payload={"metadata": {}},
        save=MagicMock(),
    )


def _make_env():
    env_id = uuid.uuid4()
    return SimpleNamespace(id=env_id, pk=env_id, refresh_from_db=MagicMock())


def _chosen():
    return SimpleNamespace(
        scenario_keys=["scn-1", "scn-2"],
        suite_version_id=uuid.uuid4(),
        locked_version_id=None,
        read_keys=(),
    )


def _select_for_update_manager(env):
    manager = MagicMock()
    manager.select_for_update.return_value.get.return_value = env
    return manager


@pytest.mark.unit
class TestStartVerifyDailyBudget:
    def test_refuses_new_verify_when_daily_budget_exhausted(self, settings) -> None:
        settings.HARNESS_VERIFY_DAILY_LIMIT = 3
        env = _make_env()
        agent_version_id = uuid.uuid4()
        create_mock = MagicMock()
        lock_calls: list[str] = []

        with (
            patch.object(harness_verify, "force_primary", return_value=nullcontext()),
            patch.object(
                harness_verify,
                "_unread_selection",
                return_value=(_chosen(), ["scn-1", "scn-2"]),
            ),
            patch.object(harness_verify, "version_verify", return_value=None),
            patch.object(harness_verify, "max_executions_per_run", return_value=20),
            patch.object(harness_verify, "require_harness_call_usage"),
            patch.object(
                harness_verify, "advisory_xact_lock", side_effect=lock_calls.append
            ),
            patch.object(
                harness_verify.transaction, "atomic", return_value=nullcontext()
            ),
            patch.object(harness_verify, "_verify_budget_used", return_value=3),
            patch.object(harness_verify, "create_selected_harness_run", create_mock),
        ):
            with pytest.raises(HostedHarnessError) as exc_info:
                harness_verify.start_verify(
                    env, agent_version_id=agent_version_id, trials=1
                )

        assert exc_info.value.code == "verify_budget_exceeded"
        assert exc_info.value.status_code == 429
        create_mock.assert_not_called()
        assert lock_calls == [
            f"harness-verify-budget:{env.id}",
            f"harness-verify:{env.id}:{agent_version_id}",
        ]

    def test_records_verify_budget_metadata_when_within_limit(self, settings) -> None:
        settings.HARNESS_VERIFY_DAILY_LIMIT = 5
        env = _make_env()
        agent_version_id = uuid.uuid4()
        new_run = _make_verify_job()
        create_mock = MagicMock(return_value=(new_run, True))

        with (
            patch.object(harness_verify, "force_primary", return_value=nullcontext()),
            patch.object(
                harness_verify,
                "_unread_selection",
                return_value=(_chosen(), ["scn-1", "scn-2"]),
            ),
            patch.object(
                harness_verify.HostedHarnessJob,
                "no_workspace_objects",
                _select_for_update_manager(env),
            ),
            patch.object(harness_verify, "version_verify", return_value=None),
            patch.object(harness_verify, "max_executions_per_run", return_value=20),
            patch.object(harness_verify, "require_harness_call_usage"),
            patch.object(harness_verify, "advisory_xact_lock"),
            patch.object(
                harness_verify.transaction, "atomic", return_value=nullcontext()
            ),
            patch.object(harness_verify.transaction, "on_commit"),
            patch.object(harness_verify, "_verify_budget_used", return_value=2),
            patch.object(harness_verify, "create_selected_harness_run", create_mock),
        ):
            result = harness_verify.start_verify(
                env, agent_version_id=agent_version_id, trials=1
            )

        assert result is new_run
        assert new_run.payload["metadata"][harness_verify.VERIFY_BUDGET_USED_KEY] == 3
        assert new_run.payload["metadata"][harness_verify.VERIFY_BUDGET_LIMIT_KEY] == 5
        new_run.save.assert_called_once_with(update_fields=["payload", "updated_at"])

    def test_existing_verify_still_returned_when_budget_exhausted(
        self, settings
    ) -> None:
        settings.HARNESS_VERIFY_DAILY_LIMIT = 1
        env = _make_env()
        agent_version_id = uuid.uuid4()
        existing = _make_verify_job(HostedHarnessJob.State.RUNNING)
        create_mock = MagicMock()

        with (
            patch.object(harness_verify, "force_primary", return_value=nullcontext()),
            patch.object(harness_verify, "version_verify", return_value=existing),
            patch.object(harness_verify, "_verify_budget_used", return_value=1),
            patch.object(harness_verify, "create_selected_harness_run", create_mock),
        ):
            result = harness_verify.start_verify(
                env, agent_version_id=agent_version_id, trials=1
            )

        assert result is existing
        create_mock.assert_not_called()

    def test_zero_limit_disables_verify_budget_cap(self, settings) -> None:
        settings.HARNESS_VERIFY_DAILY_LIMIT = 0
        env = _make_env()
        agent_version_id = uuid.uuid4()
        new_run = _make_verify_job()
        create_mock = MagicMock(return_value=(new_run, True))
        budget_used_mock = MagicMock(return_value=999)

        with (
            patch.object(harness_verify, "force_primary", return_value=nullcontext()),
            patch.object(
                harness_verify,
                "_unread_selection",
                return_value=(_chosen(), ["scn-1", "scn-2"]),
            ),
            patch.object(
                harness_verify.HostedHarnessJob,
                "no_workspace_objects",
                _select_for_update_manager(env),
            ),
            patch.object(harness_verify, "version_verify", return_value=None),
            patch.object(harness_verify, "max_executions_per_run", return_value=20),
            patch.object(harness_verify, "require_harness_call_usage"),
            patch.object(harness_verify, "advisory_xact_lock"),
            patch.object(
                harness_verify.transaction, "atomic", return_value=nullcontext()
            ),
            patch.object(harness_verify.transaction, "on_commit"),
            patch.object(harness_verify, "_verify_budget_used", budget_used_mock),
            patch.object(harness_verify, "create_selected_harness_run", create_mock),
        ):
            result = harness_verify.start_verify(
                env, agent_version_id=agent_version_id, trials=1
            )

        assert result is new_run
        budget_used_mock.assert_not_called()
        assert harness_verify.VERIFY_BUDGET_USED_KEY not in new_run.payload["metadata"]
