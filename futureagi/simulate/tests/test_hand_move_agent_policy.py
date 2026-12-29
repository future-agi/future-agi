"""Regression tests for agent_policy pinning on manual non-production default moves."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import AgentVersion
from simulate.services.harness_agent_versions import (
    HAND_MOVE_KEY,
    POLICY_FOLLOW,
    POLICY_KEY,
    POLICY_PINNED,
    environment_policy,
    hand_move,
)
from simulate.services.harness_versioning.versions import (
    _move_agent_default,
    move_agent,
)


def _mock_environment(*, policy: str, version_id: uuid.UUID):
    env = MagicMock()
    env.id = uuid.uuid4()
    env.organization_id = uuid.uuid4()
    env.agent_version_id = version_id
    env.agent_version = SimpleNamespace(id=version_id, version_number=2)
    env.environment_version = None
    env.suite_version = None
    env.payload = {"metadata": {POLICY_KEY: policy}}
    return env


class TestHandMovePolicyUnit:
    def test_hand_move_to_non_production_switches_follow_to_pinned(self):
        v2_id = uuid.uuid4()
        v1 = SimpleNamespace(id=uuid.uuid4(), version_number=1)
        env = _mock_environment(policy=POLICY_FOLLOW, version_id=v2_id)
        user = SimpleNamespace(id=uuid.uuid4())

        with (
            patch(
                "simulate.services.harness_versioning.versions._is_production_version",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_agent_versions.mirror_default_status",
            ),
        ):
            move_agent(env, v1, moved=hand_move(user, v1.id))

        assert env.agent_version is v1
        assert environment_policy(env) == POLICY_PINNED
        assert env.payload["metadata"][POLICY_KEY] == POLICY_PINNED
        assert env.payload["metadata"][HAND_MOVE_KEY]["to"] == str(v1.id)
        env.save.assert_called_once()
        assert "payload" in env.save.call_args.kwargs["update_fields"]

    def test_hand_move_to_production_preserves_follow_policy(self):
        v1_id = uuid.uuid4()
        v2 = SimpleNamespace(id=uuid.uuid4(), version_number=2)
        env = _mock_environment(policy=POLICY_FOLLOW, version_id=v1_id)
        user = SimpleNamespace(id=uuid.uuid4())

        with (
            patch(
                "simulate.services.harness_versioning.versions._is_production_version",
                return_value=True,
            ),
            patch(
                "simulate.services.harness_agent_versions.mirror_default_status",
            ),
        ):
            move_agent(env, v2, moved=hand_move(user, v2.id))

        assert env.agent_version is v2
        assert environment_policy(env) == POLICY_FOLLOW
        assert env.payload["metadata"][POLICY_KEY] == POLICY_FOLLOW
        assert env.payload["metadata"][HAND_MOVE_KEY]["to"] == str(v2.id)

    def test_automatic_production_move_leaves_follow_policy_intact(self):
        v1_id = uuid.uuid4()
        v2 = SimpleNamespace(id=uuid.uuid4(), version_number=2)
        env = _mock_environment(policy=POLICY_FOLLOW, version_id=v1_id)

        with (
            patch(
                "simulate.services.harness_versioning.versions._is_production_version",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_agent_versions.mirror_default_status",
            ),
        ):
            move_agent(env, v2, moved=None)

        assert environment_policy(env) == POLICY_FOLLOW
        assert HAND_MOVE_KEY not in env.payload["metadata"]

    def test_hand_move_on_pinned_environment_to_production_stays_pinned(self):
        v1_id = uuid.uuid4()
        v2 = SimpleNamespace(id=uuid.uuid4(), version_number=2)
        env = _mock_environment(policy=POLICY_PINNED, version_id=v1_id)
        user = SimpleNamespace(id=uuid.uuid4())

        with (
            patch(
                "simulate.services.harness_versioning.versions._is_production_version",
                return_value=True,
            ),
            patch(
                "simulate.services.harness_agent_versions.mirror_default_status",
            ),
        ):
            move_agent(env, v2, moved=hand_move(user, v2.id))

        assert environment_policy(env) == POLICY_PINNED

    def test_keeping_non_production_default_by_hand_pins_follow_environment(self):
        v1_id = uuid.uuid4()
        env = _mock_environment(policy=POLICY_FOLLOW, version_id=v1_id)
        user = SimpleNamespace(id=uuid.uuid4())

        with (
            patch(
                "simulate.services.harness_agent_versions.require_agent_pick",
            ),
            patch(
                "simulate.services.harness_versioning.validation.drop_waiting_moves",
            ) as dropped,
            patch(
                "simulate.services.harness_versioning.versions._is_production_version",
                return_value=False,
            ),
        ):
            locked, validation = _move_agent_default(env, v1_id, v1_id, user)

        assert locked is env
        assert validation is None
        dropped.assert_called_once_with(env, v1_id)
        assert environment_policy(env) == POLICY_PINNED
        assert env.payload["metadata"][HAND_MOVE_KEY]["to"] == str(v1_id)
        env.save.assert_called_once_with(update_fields=["payload", "updated_at"])

    def test_keeping_production_default_by_hand_preserves_follow_policy(self):
        v2_id = uuid.uuid4()
        env = _mock_environment(policy=POLICY_FOLLOW, version_id=v2_id)
        user = SimpleNamespace(id=uuid.uuid4())

        with (
            patch(
                "simulate.services.harness_agent_versions.require_agent_pick",
            ),
            patch(
                "simulate.services.harness_versioning.validation.drop_waiting_moves",
            ) as dropped,
            patch(
                "simulate.services.harness_versioning.versions._is_production_version",
                return_value=True,
            ),
        ):
            locked, validation = _move_agent_default(env, v2_id, v2_id, user)

        assert locked is env
        assert validation is None
        dropped.assert_called_once_with(env, v2_id)
        assert environment_policy(env) == POLICY_FOLLOW
        env.save.assert_not_called()


@pytest.mark.django_db
class TestHandMovePolicyIntegration:
    def test_manual_default_to_older_version_pins_and_resists_next_promotion(
        self, agent, user
    ):
        from simulate.services.harness_agent_versions import set_production
        from simulate.services.harness_versioning.versions import move_agent_default
        from simulate.tests.test_harness_connected_versions import (
            _built_from,
            _compatible_draft,
            _completed,
            _environment,
            _following,
            _passed,
            _runtime,
            source_agent,
        )

        nudge = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
        v1 = _passed(agent)
        v2 = _compatible_draft(agent, v1)
        with patch(nudge):
            set_production(v2)
        env = _following(
            _built_from(_completed(_environment(agent, 1), v2), v1, source_agent())
        )
        assert environment_policy(env) == POLICY_FOLLOW
        assert env.agent_version_id == v2.id

        with patch(nudge):
            moved, validation = move_agent_default(
                env, v1.id, expected_default_id=v2.id, user=user
            )
        assert validation is None
        moved.refresh_from_db()
        assert moved.agent_version_id == v1.id
        assert environment_policy(moved) == POLICY_PINNED
        assert moved.payload["metadata"][POLICY_KEY] == POLICY_PINNED

        v3 = _compatible_draft(agent, v2)
        with patch(nudge):
            moved_ids = set_production(v3)

        moved.refresh_from_db()
        assert str(moved.id) not in [str(one) for one in moved_ids]
        assert moved.agent_version_id == v1.id
        assert environment_policy(moved) == POLICY_PINNED
        assert AgentVersion.objects.get(id=v3.id).status == "active"
        report = _runtime(v3).preflight_report["activation"]
        assert {entry["environment_id"]: entry["outcome"] for entry in report}[
            str(moved.id)
        ] == "pinned"
