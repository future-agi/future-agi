"""Regression tests ensuring pinning cancels and supersedes in-flight moves."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob
from simulate.services.agent_versions import set_environment_policy
from simulate.services.harness_agent_versions import (
    HAND_MOVE_KEY,
    POLICY_FOLLOW,
    POLICY_KEY,
    POLICY_PINNED,
)
from simulate.services.harness_versioning.validation import (
    agent_move,
    complete_move,
    finish_validation,
)
from simulate.services.harness_versioning.versions import move_agent_default
from simulate.tests.harness_validation import settle_validations
from simulate.tests.test_harness_pair_validation import (
    _activations,
    _job_metadata,
    _move_job,
    _ready,
    _with_a2,
)
from simulate.tests.test_harness_pair_validation import (  # noqa: F401 - fixtures
    certify_on as certify_on,
)
from simulate.tests.test_harness_pair_validation import (  # noqa: F401 - fixtures
    tools_read as tools_read,
)


def _mock_locked_env(
    *,
    version_id: uuid.UUID,
    policy: str = POLICY_FOLLOW,
    hand_at: str | None = None,
):
    metadata: dict = {POLICY_KEY: policy}
    if hand_at is not None:
        metadata[HAND_MOVE_KEY] = {"at": hand_at, "by": None, "to": str(version_id)}
    env = MagicMock()
    env.id = uuid.uuid4()
    env.agent_version_id = version_id
    env.environment_version_id = uuid.uuid4()
    env.suite_version_id = uuid.uuid4()
    env.workspace_id = None
    env.state = "completed"
    env.payload = {"metadata": metadata}
    return env


class TestSetEnvironmentPolicyDropsWaitingMovesUnit:
    def test_pinning_to_current_version_drops_waiting_moves(self):
        v1_id = uuid.uuid4()
        definition_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4())
        locked = _mock_locked_env(version_id=v1_id, policy=POLICY_FOLLOW)
        target = SimpleNamespace(id=v1_id)

        env_qs = MagicMock()
        env_qs.filter.return_value.first.return_value = locked
        ver_qs = MagicMock()
        ver_qs.first.return_value = target

        with (
            patch(
                "simulate.services.agent_versions.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.agent_versions.HostedHarnessJob.no_workspace_objects.select_for_update",
                return_value=env_qs,
            ),
            patch(
                "simulate.services.harness_versioning.read.environment_agent_definition_id",
                return_value=definition_id,
            ),
            patch(
                "simulate.services.agent_versions.AgentVersion.no_workspace_objects.filter",
                return_value=ver_qs,
            ),
            patch(
                "simulate.services.agent_versions.record_hand_move",
            ) as recorded,
            patch(
                "simulate.services.harness_versioning.validation.drop_waiting_moves",
            ) as dropped,
            patch(
                "simulate.services.harness_versioning.versions.move_default",
            ) as moved,
        ):
            result = set_environment_policy(
                locked, policy=POLICY_PINNED, version_id=v1_id, user=user
            )

        assert result is locked
        assert locked.payload["metadata"][POLICY_KEY] == POLICY_PINNED
        recorded.assert_called_once_with(locked, user, v1_id)
        dropped.assert_called_once_with(locked, v1_id)
        moved.assert_not_called()

    def test_pinning_without_version_id_drops_waiting_moves(self):
        v1_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4())
        locked = _mock_locked_env(version_id=v1_id, policy=POLICY_FOLLOW)

        env_qs = MagicMock()
        env_qs.filter.return_value.first.return_value = locked

        with (
            patch(
                "simulate.services.agent_versions.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.agent_versions.HostedHarnessJob.no_workspace_objects.select_for_update",
                return_value=env_qs,
            ),
            patch(
                "simulate.services.harness_versioning.read.environment_agent_definition_id",
                return_value=uuid.uuid4(),
            ),
            patch(
                "simulate.services.agent_versions.record_hand_move",
            ) as recorded,
            patch(
                "simulate.services.harness_versioning.validation.drop_waiting_moves",
            ) as dropped,
        ):
            set_environment_policy(locked, policy=POLICY_PINNED, user=user)

        recorded.assert_called_once_with(locked, user, v1_id)
        dropped.assert_called_once_with(locked, v1_id)

    def test_following_when_already_on_production_drops_waiting_moves(self):
        v2_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4())
        locked = _mock_locked_env(version_id=v2_id, policy=POLICY_PINNED)
        production = SimpleNamespace(id=v2_id)

        env_qs = MagicMock()
        env_qs.filter.return_value.first.return_value = locked
        ver_qs = MagicMock()
        ver_qs.order_by.return_value.first.return_value = production

        with (
            patch(
                "simulate.services.agent_versions.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.agent_versions.HostedHarnessJob.no_workspace_objects.select_for_update",
                return_value=env_qs,
            ),
            patch(
                "simulate.services.harness_versioning.read.environment_agent_definition_id",
                return_value=uuid.uuid4(),
            ),
            patch(
                "simulate.services.agent_versions.AgentVersion.no_workspace_objects.filter",
                return_value=ver_qs,
            ),
            patch(
                "simulate.services.agent_versions.stamp_requested_at",
            ),
            patch(
                "simulate.services.harness_versioning.validation.drop_waiting_moves",
            ) as dropped,
        ):
            set_environment_policy(locked, policy=POLICY_FOLLOW, user=user)

        dropped.assert_called_once_with(locked, v2_id)


@pytest.mark.django_db
class TestCompleteMoveRespectsPinHandMoveUnit:
    def _run_complete_move(self, locked, target_version, move):
        ver_qs = MagicMock()
        ver_qs.first.return_value = target_version
        with (
            patch(
                "simulate.services.harness_versioning.validation.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_versioning.versions.lock_environment",
                return_value=locked,
            ),
            patch(
                "simulate.services.harness_versioning.validation.AgentVersion.no_workspace_objects.filter",
                return_value=ver_qs,
            ),
            patch(
                "simulate.services.hosted_harness.agent_version_pickable",
                return_value=True,
            ),
            patch(
                "simulate.services.harness_agent_versions._busy",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.versions.move_agent",
            ) as moved,
            patch(
                "simulate.services.harness_versioning.validation._replay_after_move",
            ) as replayed,
            patch(
                "simulate.services.harness_versioning.validation._user",
                return_value=None,
            ),
        ):
            outcome = complete_move(
                locked,
                move,
                pair=(locked.environment_version_id, locked.suite_version_id),
            )
        return outcome, moved, replayed

    def test_stale_hand_move_is_superseded_after_later_pin(self):
        v1_id = uuid.uuid4()
        v3 = SimpleNamespace(id=uuid.uuid4(), agent_definition_id=uuid.uuid4())
        earlier = (timezone.now() - timedelta(minutes=2)).isoformat()
        locked = _mock_locked_env(
            version_id=v1_id, policy=POLICY_FOLLOW, hand_at=earlier
        )
        move = agent_move("hand", locked, v3)

        later = (timezone.now() + timedelta(seconds=5)).isoformat()
        locked.payload["metadata"][POLICY_KEY] = POLICY_PINNED
        locked.payload["metadata"][HAND_MOVE_KEY] = {
            "at": later,
            "by": str(uuid.uuid4()),
            "to": str(v1_id),
        }

        outcome, moved, replayed = self._run_complete_move(locked, v3, move)

        assert outcome == "superseded"
        moved.assert_not_called()
        replayed.assert_not_called()

    def test_stale_hand_move_is_superseded_when_hand_move_appears_from_none(self):
        v1_id = uuid.uuid4()
        v2 = SimpleNamespace(id=uuid.uuid4(), agent_definition_id=uuid.uuid4())
        locked = _mock_locked_env(version_id=v1_id, policy=POLICY_FOLLOW, hand_at=None)
        move = agent_move("hand", locked, v2)
        assert move["from_hand_move_at"] is None

        locked.payload["metadata"][POLICY_KEY] = POLICY_PINNED
        locked.payload["metadata"][HAND_MOVE_KEY] = {
            "at": timezone.now().isoformat(),
            "by": str(uuid.uuid4()),
            "to": str(v1_id),
        }

        outcome, moved, replayed = self._run_complete_move(locked, v2, move)

        assert outcome == "superseded"
        moved.assert_not_called()
        replayed.assert_not_called()

    def test_uninterrupted_hand_move_still_activates(self):
        v1_id = uuid.uuid4()
        v2 = SimpleNamespace(id=uuid.uuid4(), agent_definition_id=uuid.uuid4())
        earlier = (timezone.now() - timedelta(minutes=2)).isoformat()
        locked = _mock_locked_env(
            version_id=v1_id, policy=POLICY_PINNED, hand_at=earlier
        )
        move = agent_move("hand", locked, v2)

        outcome, moved, replayed = self._run_complete_move(locked, v2, move)

        assert outcome == "activated"
        moved.assert_called_once()
        replayed.assert_called_once()


def _follow_production(environment, current, user):
    set_environment_policy(environment, policy=POLICY_FOLLOW, user=user)


def _pick_the_current_version(environment, current, user):
    move_agent_default(
        environment, current.id, expected_default_id=current.id, user=user
    )


@pytest.mark.django_db
class TestPinCancelsInFlightValidationIntegration:
    def test_pinning_cancels_in_flight_hand_move_and_blocks_late_completion(
        self, user, workspace, storage
    ):
        environment, a1, a2 = _with_a2(user, workspace, storage, "pin-cancel-move")
        moved, validation = move_agent_default(
            environment, a2.id, expected_default_id=a1.id, user=user
        )
        assert validation is not None and not validation.ready
        job = _move_job(environment, a2)
        stale_move = dict(job.payload["metadata"]["validation_move"])

        set_environment_policy(
            environment, policy=POLICY_PINNED, version_id=a1.id, user=user
        )

        job.refresh_from_db()
        assert job.payload["metadata"].get("validation_move") is None
        _ready(job.assembled_bundle)

        outcome = complete_move(
            environment,
            stale_move,
            pair=(environment.environment_version_id, environment.suite_version_id),
        )
        environment.refresh_from_db()
        assert outcome == "superseded"
        assert environment.agent_version_id == a1.id
        assert environment.payload["metadata"][POLICY_KEY] == POLICY_PINNED

    def test_following_the_current_production_cancels_a_waiting_hand_move(
        self, user, workspace, storage
    ):
        environment, a1, a2 = _with_a2(user, workspace, storage, "follow-cancel-move")
        assert a1.status == "active"
        move_agent_default(environment, a2.id, expected_default_id=a1.id, user=user)
        job = _move_job(environment, a2)

        set_environment_policy(environment, policy=POLICY_FOLLOW, user=user)
        settle_validations(environment)

        environment.refresh_from_db()
        assert _job_metadata(job)["validation_move"] is None
        assert environment.agent_version_id == a1.id
        assert environment.payload["metadata"][POLICY_KEY] == POLICY_FOLLOW
        assert _activations(a2)[str(environment.id)] == "superseded"

    @pytest.mark.parametrize("keep", [_follow_production, _pick_the_current_version])
    def test_a_check_that_ended_before_the_choice_and_settles_after_it_moves_nothing(
        self, user, workspace, storage, keep
    ):
        environment, a1, a2 = _with_a2(user, workspace, storage, "ended-cancel-move")
        move_agent_default(environment, a2.id, expected_default_id=a1.id, user=user)
        job = _move_job(environment, a2)
        _ready(job.assembled_bundle)
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )

        keep(environment, a1, user)
        outcome = finish_validation(job.id)

        environment.refresh_from_db()
        assert outcome == "ready"
        assert environment.agent_version_id == a1.id
        assert _activations(a2)[str(environment.id)] == "superseded"
