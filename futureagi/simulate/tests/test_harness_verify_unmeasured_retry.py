from __future__ import annotations

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.models import HostedHarnessJob
from simulate.services import harness_verify


def _make_verify_job(state: str):
    return SimpleNamespace(
        id=uuid.uuid4(),
        state=state,
        failure=None,
        payload={"metadata": {}},
        save=MagicMock(),
    )


def test_completed_verify_with_zero_conclusive_trials_is_retried_on_same_cases():
    env_id = uuid.uuid4()
    env = SimpleNamespace(id=env_id, pk=env_id, refresh_from_db=MagicMock())
    agent_version_id = uuid.uuid4()
    suite_version_id = uuid.uuid4()
    chosen = SimpleNamespace(
        scenario_keys=["scn-1", "scn-2"],
        suite_version_id=suite_version_id,
        locked_version_id=None,
        read_keys=(),
    )
    empty_completed = _make_verify_job(HostedHarnessJob.State.COMPLETED)
    new_run = _make_verify_job(HostedHarnessJob.State.QUEUED)
    create_mock = MagicMock(return_value=(new_run, True))
    fake_mgr = MagicMock()
    fake_mgr.select_for_update.return_value.get.return_value = env

    with (
        patch.object(harness_verify, "ensure_held_back", return_value=chosen),
        patch.object(
            harness_verify,
            "_unread_selection",
            return_value=(chosen, ["scn-1", "scn-2"]),
        ),
        patch.object(
            harness_verify,
            "HostedHarnessJob",
            SimpleNamespace(
                State=HostedHarnessJob.State,
                no_workspace_objects=fake_mgr,
            ),
        ),
        patch.object(harness_verify, "version_verify", return_value=empty_completed),
        patch.object(
            harness_verify, "_all_verify_executions_sealed", return_value=True
        ),
        patch.object(harness_verify, "_unmeasured_verify_retry_count", return_value=0),
        patch.object(
            harness_verify,
            "verify_result",
            return_value={"passed": 0, "failed": 0, "total": 2, "rate": None},
        ),
        patch.object(harness_verify, "_suite_keys", return_value={"scn-1", "scn-2"}),
        patch.object(harness_verify, "max_executions_per_run", return_value=20),
        patch.object(harness_verify, "require_harness_call_usage"),
        patch.object(harness_verify, "advisory_xact_lock"),
        patch.object(harness_verify.transaction, "atomic", return_value=nullcontext()),
        patch.object(harness_verify.transaction, "on_commit"),
        patch.object(harness_verify, "create_selected_harness_run", create_mock),
    ):
        result = harness_verify.start_verify(
            env, agent_version_id=agent_version_id, trials=3
        )

    assert result is new_run
    assert empty_completed.state == HostedHarnessJob.State.FAILED
    assert empty_completed.failure["code"] == "nothing_measured"
    empty_completed.save.assert_called_once_with(
        update_fields=["state", "failure", "updated_at"]
    )
    create_mock.assert_called_once()
    assert create_mock.call_args.kwargs["scenario_keys"] == ["scn-1", "scn-2"]


def test_completed_verify_with_conclusive_trials_stays_final():
    env = SimpleNamespace(id=uuid.uuid4())
    agent_version_id = uuid.uuid4()
    chosen = SimpleNamespace(
        scenario_keys=["scn-1"],
        suite_version_id=uuid.uuid4(),
        locked_version_id=None,
        read_keys=(),
    )
    decided = _make_verify_job(HostedHarnessJob.State.COMPLETED)
    create_mock = MagicMock()

    with (
        patch.object(harness_verify, "ensure_held_back", return_value=chosen),
        patch.object(harness_verify, "version_verify", return_value=decided),
        patch.object(
            harness_verify, "_all_verify_executions_sealed", return_value=True
        ),
        patch.object(
            harness_verify,
            "verify_result",
            return_value={"passed": 1, "failed": 0, "total": 1, "rate": 1.0},
        ),
        patch.object(harness_verify, "create_selected_harness_run", create_mock),
    ):
        result = harness_verify.start_verify(
            env, agent_version_id=agent_version_id, trials=3
        )

    assert result is decided
    decided.save.assert_not_called()
    create_mock.assert_not_called()


def test_completed_verify_with_unsealed_executions_or_retry_cap_stays_final():
    env = SimpleNamespace(id=uuid.uuid4())
    agent_version_id = uuid.uuid4()
    chosen = SimpleNamespace(
        scenario_keys=["scn-1"],
        suite_version_id=uuid.uuid4(),
        locked_version_id=None,
        read_keys=(),
    )
    existing = _make_verify_job(HostedHarnessJob.State.COMPLETED)
    create_mock = MagicMock()

    # 1. Unsealed executions (grading not settled) -> stays final, not reopened.
    with (
        patch.object(harness_verify, "ensure_held_back", return_value=chosen),
        patch.object(harness_verify, "version_verify", return_value=existing),
        patch.object(
            harness_verify, "_all_verify_executions_sealed", return_value=False
        ),
        patch.object(harness_verify, "create_selected_harness_run", create_mock),
    ):
        assert (
            harness_verify.start_verify(
                env, agent_version_id=agent_version_id, trials=5
            )
            is existing
        )

    # 2. Retry cap already reached -> stays final, prevents unbounded paid retries.
    with (
        patch.object(harness_verify, "ensure_held_back", return_value=chosen),
        patch.object(harness_verify, "version_verify", return_value=existing),
        patch.object(
            harness_verify, "_all_verify_executions_sealed", return_value=True
        ),
        patch.object(
            harness_verify,
            "verify_result",
            return_value={"passed": 0, "failed": 0, "total": 1, "rate": None},
        ),
        patch.object(
            harness_verify,
            "_unmeasured_verify_retry_count",
            return_value=harness_verify._MAX_UNMEASURED_VERIFY_RETRIES,
        ),
        patch.object(harness_verify, "create_selected_harness_run", create_mock),
    ):
        assert (
            harness_verify.start_verify(
                env, agent_version_id=agent_version_id, trials=5
            )
            is existing
        )

    existing.save.assert_not_called()
    create_mock.assert_not_called()
