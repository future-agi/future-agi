"""Retryability tests for completed undecided vs decided held-back verify runs."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.selectors import held_back as hb_mod
from simulate.services import harness_verify as hv_mod


def _frozen_held_back(suite_version_id: uuid.UUID) -> hb_mod.HeldBack:
    return hb_mod.HeldBack(
        suite_version_id=suite_version_id,
        scenario_keys=("case-b", "case-a"),
        seen_keys=("case-c",),
        read_keys=("case-c",),
        locked_version_id=None,
    )


def test_undecided_completed_verify_is_retried_on_same_frozen_cases():
    suite_id = uuid.uuid4()
    env = SimpleNamespace(id=uuid.uuid4(), suite_version_id=suite_id, payload={})
    agent_version_id = uuid.uuid4()
    chosen = _frozen_held_back(suite_id)

    old_verify = SimpleNamespace(
        id=uuid.uuid4(),
        state=hb_mod.HostedHarnessJob.State.COMPLETED,
    )
    new_verify = SimpleNamespace(
        id=uuid.uuid4(),
        state=hb_mod.HostedHarnessJob.State.QUEUED,
        payload={"metadata": {}, "retry": {}},
    )
    updated_states: list[tuple[uuid.UUID, str]] = []
    created_calls: list[dict] = []

    class _JobMgr:
        def filter(self, **kwargs):
            target_id = kwargs.get("id")

            def _update(**fields):
                updated_states.append((target_id, fields["state"]))
                if target_id == old_verify.id:
                    old_verify.state = fields["state"]
                return 1

            return SimpleNamespace(update=_update)

    def _create_run(environment, **kwargs):
        created_calls.append(kwargs)
        return new_verify, True

    with (
        patch.object(hv_mod, "ensure_held_back", return_value=chosen),
        patch.object(hv_mod, "version_verify", return_value=old_verify),
        patch.object(
            hb_mod,
            "verify_result",
            return_value={"passed": 0, "failed": 0, "total": 2},
        ),
        patch.object(
            hv_mod, "_suite_keys", return_value=["case-a", "case-b", "case-c"]
        ),
        patch.object(hv_mod, "max_executions_per_run", return_value=20),
        patch.object(hv_mod, "require_harness_call_usage"),
        patch.object(hv_mod, "advisory_xact_lock"),
        patch.object(hv_mod.transaction, "atomic", side_effect=lambda: nullcontext()),
        patch.object(hv_mod.transaction, "on_commit"),
        patch.object(hv_mod.HostedHarnessJob, "no_workspace_objects", _JobMgr()),
        patch.object(hv_mod, "create_selected_harness_run", side_effect=_create_run),
    ):
        result = hv_mod.start_verify(env, agent_version_id=agent_version_id, trials=2)

    assert result is new_verify
    assert updated_states == [(old_verify.id, hb_mod.HostedHarnessJob.State.FAILED)]
    assert len(created_calls) == 1
    assert created_calls[0]["scenario_keys"] == ["case-a", "case-b"]
    assert created_calls[0]["verify"] is True


@pytest.mark.parametrize(("passed", "failed"), [(1, 0), (0, 1), (2, 1)])
def test_decided_completed_verify_remains_strictly_final(passed, failed):
    suite_id = uuid.uuid4()
    env = SimpleNamespace(id=uuid.uuid4(), suite_version_id=suite_id, payload={})
    agent_version_id = uuid.uuid4()
    chosen = _frozen_held_back(suite_id)

    decided_verify = SimpleNamespace(
        id=uuid.uuid4(),
        state=hb_mod.HostedHarnessJob.State.COMPLETED,
    )

    with (
        patch.object(hv_mod, "ensure_held_back", return_value=chosen),
        patch.object(hv_mod, "version_verify", return_value=decided_verify),
        patch.object(
            hb_mod,
            "verify_result",
            return_value={"passed": passed, "failed": failed, "total": passed + failed},
        ),
        patch.object(hv_mod, "create_selected_harness_run") as create_mock,
    ):
        result = hv_mod.start_verify(env, agent_version_id=agent_version_id, trials=5)
        assert hb_mod.verify_is_undecided(decided_verify) is False

    assert result is decided_verify
    create_mock.assert_not_called()


def test_running_verify_is_not_retried():
    suite_id = uuid.uuid4()
    env = SimpleNamespace(id=uuid.uuid4(), suite_version_id=suite_id, payload={})
    agent_version_id = uuid.uuid4()
    chosen = _frozen_held_back(suite_id)

    live_verify = SimpleNamespace(
        id=uuid.uuid4(),
        state=hb_mod.HostedHarnessJob.State.RUNNING,
    )

    with (
        patch.object(hv_mod, "ensure_held_back", return_value=chosen),
        patch.object(hv_mod, "version_verify", return_value=live_verify),
        patch.object(hb_mod, "verify_result") as result_mock,
        patch.object(hv_mod, "create_selected_harness_run") as create_mock,
    ):
        result = hv_mod.start_verify(env, agent_version_id=agent_version_id, trials=2)

    assert result is live_verify
    result_mock.assert_not_called()
    create_mock.assert_not_called()


@pytest.mark.parametrize(
    "state",
    [hb_mod.HostedHarnessJob.State.FAILED, hb_mod.HostedHarnessJob.State.CANCELED],
)
def test_failed_and_canceled_verifies_remain_retryable(state):
    suite_id = uuid.uuid4()
    env = SimpleNamespace(id=uuid.uuid4(), suite_version_id=suite_id, payload={})
    agent_version_id = uuid.uuid4()
    chosen = _frozen_held_back(suite_id)

    prior = SimpleNamespace(id=uuid.uuid4(), state=state)
    assert hb_mod.is_verify_retryable(prior) is True

    new_verify = SimpleNamespace(
        id=uuid.uuid4(),
        state=hb_mod.HostedHarnessJob.State.QUEUED,
        payload={"metadata": {}, "retry": {}},
    )
    with (
        patch.object(hv_mod, "ensure_held_back", return_value=chosen),
        patch.object(hv_mod, "version_verify", return_value=None),
        patch.object(hv_mod, "_suite_keys", return_value=["case-a", "case-b"]),
        patch.object(hv_mod, "max_executions_per_run", return_value=20),
        patch.object(hv_mod, "require_harness_call_usage"),
        patch.object(hv_mod, "advisory_xact_lock"),
        patch.object(hv_mod.transaction, "atomic", side_effect=lambda: nullcontext()),
        patch.object(hv_mod.transaction, "on_commit"),
        patch.object(
            hv_mod, "create_selected_harness_run", return_value=(new_verify, True)
        ) as create_mock,
    ):
        result = hv_mod.start_verify(env, agent_version_id=agent_version_id, trials=2)

    assert result is new_verify
    create_mock.assert_called_once()


def test_undecided_completed_verify_stays_final_when_its_cases_were_dropped():
    suite_id = uuid.uuid4()
    env = SimpleNamespace(id=uuid.uuid4(), suite_version_id=suite_id, payload={})
    agent_version_id = uuid.uuid4()
    chosen = _frozen_held_back(suite_id)

    prior = SimpleNamespace(
        id=uuid.uuid4(),
        state=hb_mod.HostedHarnessJob.State.COMPLETED,
        payload={"metadata": {"selected_scenario_keys": ["case-a", "case-b"]}},
    )

    with (
        patch.object(hv_mod, "version_verify", return_value=prior),
        patch.object(hv_mod, "ensure_held_back", return_value=chosen),
        patch.object(
            hb_mod,
            "verify_result",
            return_value={"passed": 0, "failed": 0, "total": 2},
        ),
        patch.object(hv_mod, "_suite_keys", return_value=["case-c"]),
        patch.object(hv_mod, "create_selected_harness_run") as create_mock,
    ):
        result = hv_mod.start_verify(env, agent_version_id=agent_version_id, trials=2)

    assert result is prior
    create_mock.assert_not_called()


def test_undecided_completed_sample_verify_stays_final_after_lock_changes():
    suite_id = uuid.uuid4()
    env = SimpleNamespace(id=uuid.uuid4(), suite_version_id=suite_id, payload={})
    agent_version_id = uuid.uuid4()
    locked_chosen = hb_mod.HeldBack(
        suite_version_id=suite_id,
        scenario_keys=("case-c",),
        seen_keys=("case-a",),
        read_keys=(),
        locked_version_id=uuid.uuid4(),
    )

    prior_sample = SimpleNamespace(
        id=uuid.uuid4(),
        state=hb_mod.HostedHarnessJob.State.COMPLETED,
        payload={"metadata": {"selected_scenario_keys": ["case-a", "case-b"]}},
    )

    with (
        patch.object(hv_mod, "version_verify", return_value=prior_sample),
        patch.object(hv_mod, "ensure_held_back", return_value=locked_chosen),
        patch.object(
            hb_mod,
            "verify_result",
            return_value={"passed": 0, "failed": 0, "total": 2},
        ),
        patch.object(
            hv_mod, "_suite_keys", return_value=["case-a", "case-b", "case-c"]
        ),
        patch.object(hv_mod, "create_selected_harness_run") as create_mock,
    ):
        result = hv_mod.start_verify(env, agent_version_id=agent_version_id, trials=2)

    assert result is prior_sample
    create_mock.assert_not_called()
