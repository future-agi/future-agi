"""Regression tests for agent_policy pinning on manual non-production default moves."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.services import agent_versions
from simulate.services.agent_versions import set_environment_policy, set_production
from simulate.services.harness_agent_versions import (
    HAND_MOVE_KEY,
    POLICY_FOLLOW,
    POLICY_PINNED,
    environment_policy,
    make_production,
    mirror_default_status,
)
from simulate.services.harness_versioning import validation
from simulate.services.harness_versioning.versions import (
    move_agent,
    move_agent_default,
)
from simulate.tests.test_agent_lifecycle_fixes import (
    _checked,
    _major_change,
    _outcomes,
)
from simulate.tests.test_agent_overview_api import _environment
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_harness_connected_versions import (
    _built_from,
    _completed,
    _following,
    _passed,
    _pinned,
    _runtime,
)
from simulate.tests.test_harness_connected_versions import (
    agent as agent,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_connected_versions import (
    versioning_on as versioning_on,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.django_db

NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"


@pytest.fixture
def older(agent):
    return _passed(agent)


@pytest.fixture
def production(agent, older):
    version = _checked(agent, older, "b")
    with patch(NUDGE):
        set_production(version)
    return version


def _on(agent, version, built_from):
    return _built_from(
        _completed(_environment(agent, 1), version), built_from, source_agent()
    )


def _pick(environment, version, user):
    with patch(NUDGE):
        return move_agent_default(
            environment,
            version.id,
            expected_default_id=environment.agent_version_id,
            user=user,
        )


def _waiting(waiting):
    def validating(caller, locked, version, **move):
        waiting.append(validation.agent_move(caller, locked, version, **move))
        return object()

    return patch.object(validation, "gate_agent_move", side_effect=validating)


def _land(environment, move):
    with patch(NUDGE):
        return validation.complete_move(
            environment,
            move,
            pair=(environment.environment_version_id, environment.suite_version_id),
        )


def _hand_moved_to(environment):
    return (environment.payload["metadata"].get(HAND_MOVE_KEY) or {}).get("to")


def test_manual_default_to_older_version_pins_and_resists_next_promotion(
    agent, user, older, production
):
    environment = _following(_on(agent, production, older))

    _moved, started = _pick(environment, older, user)

    assert started is None
    environment.refresh_from_db()
    assert environment.agent_version_id == older.id
    assert environment_policy(environment) == POLICY_PINNED
    assert _hand_moved_to(environment) == str(older.id)

    newer = _checked(agent, production, "c")
    assert newer.id != production.id
    with patch(NUDGE):
        moved = set_production(newer)

    environment.refresh_from_db()
    newer.refresh_from_db()
    assert moved == []
    assert newer.status == "active"
    assert environment.agent_version_id == older.id
    assert environment_policy(environment) == POLICY_PINNED
    assert _outcomes(newer) == {str(environment.id): "pinned"}


@pytest.mark.parametrize(
    ("chosen", "expected"),
    [(_following, POLICY_FOLLOW), (_pinned, POLICY_PINNED)],
)
def test_hand_move_to_production_preserves_the_policy(
    agent, user, older, production, chosen, expected
):
    environment = chosen(_on(agent, older, older))

    _pick(environment, production, user)

    environment.refresh_from_db()
    assert environment.agent_version_id == production.id
    assert environment_policy(environment) == expected
    assert _hand_moved_to(environment) == str(production.id)


def test_automatic_move_leaves_follow_policy_intact(agent, older, production):
    environment = _following(_on(agent, production, older))

    move_agent(environment, older)

    environment.refresh_from_db()
    assert environment.agent_version_id == older.id
    assert environment_policy(environment) == POLICY_FOLLOW
    assert _hand_moved_to(environment) is None


def test_follow_production_stays_on_follow_when_production_moves_while_it_waits(
    agent, user, older, production
):
    environment = _pinned(_on(agent, older, older))
    waiting = []
    with patch(NUDGE), _waiting(waiting):
        set_environment_policy(environment, policy=POLICY_FOLLOW, user=user)
    newest = _checked(agent, production, "c", _major_change())
    with patch(NUDGE):
        set_production(newest)
    production.refresh_from_db()
    assert production.status == "archived"
    [move] = waiting

    assert _land(environment, move) == "activated"

    environment.refresh_from_db()
    assert environment.agent_version_id == production.id
    assert environment_policy(environment) == POLICY_FOLLOW


def _production_moves_to(version):
    stamp = agent_versions.stamp_requested_at

    def moved_meanwhile(*args):
        make_production(version)
        stamp(*args)

    return patch.object(
        agent_versions, "stamp_requested_at", side_effect=moved_meanwhile
    )


def test_follow_production_stays_on_follow_when_production_moves_under_it(
    agent, user, older, production
):
    environment = _pinned(_on(agent, older, older))
    newest = _checked(agent, production, "c")

    with patch(NUDGE), _production_moves_to(newest):
        set_environment_policy(environment, policy=POLICY_FOLLOW, user=user)

    environment.refresh_from_db()
    production.refresh_from_db()
    assert production.status == "archived"
    assert environment.agent_version_id == production.id
    assert environment_policy(environment) == POLICY_FOLLOW

    with patch(NUDGE):
        set_production(newest)

    environment.refresh_from_db()
    assert environment.agent_version_id == newest.id
    assert environment_policy(environment) == POLICY_FOLLOW


def test_a_waiting_follow_lands_on_follow_when_production_moved_under_it(
    agent, user, older, production
):
    environment = _pinned(_on(agent, older, older))
    newest = _checked(agent, production, "c")
    waiting = []

    with patch(NUDGE), _waiting(waiting), _production_moves_to(newest):
        set_environment_policy(environment, policy=POLICY_FOLLOW, user=user)
    [move] = waiting

    assert _land(environment, move) == "activated"

    environment.refresh_from_db()
    production.refresh_from_db()
    assert production.status == "archived"
    assert environment.agent_version_id == production.id
    assert environment_policy(environment) == POLICY_FOLLOW


def test_a_hand_pick_of_a_non_production_version_pins_when_it_lands_after_waiting(
    agent, user, older, production
):
    environment = _following(_on(agent, production, older))
    waiting = []
    with _waiting(waiting):
        _pick(environment, older, user)
    environment.refresh_from_db()
    assert environment.agent_version_id == production.id
    assert environment_policy(environment) == POLICY_FOLLOW
    [move] = waiting

    assert _land(environment, move) == "activated"

    environment.refresh_from_db()
    assert environment.agent_version_id == older.id
    assert environment_policy(environment) == POLICY_PINNED


@pytest.mark.parametrize(
    ("caller", "expected"),
    [
        ("land", POLICY_FOLLOW),
        ("no_change", POLICY_FOLLOW),
        ("hand", POLICY_PINNED),
    ],
)
def test_a_move_saved_without_pins_pins_only_for_a_hand_pick(
    agent, user, older, production, caller, expected
):
    environment = _following(_on(agent, production, older))
    move = validation.agent_move(caller, environment, older, user=user)
    del move["pins"]

    assert _land(environment, move) == "activated"

    environment.refresh_from_db()
    assert environment.agent_version_id == older.id
    assert environment_policy(environment) == expected


def test_a_build_in_another_environment_never_pins_a_shared_agents_follower(
    agent, user, older
):
    asked_for = _checked(agent, older, "b")
    built_elsewhere = _checked(agent, asked_for, "c")
    environment = _following(_on(agent, older, older))
    for version in (older, asked_for):
        runtime = _runtime(version)
        runtime.agent_payload = {
            **runtime.agent_payload,
            "definition_owner": "environment",
            "requested_by_environments": [str(environment.id)],
        }
        runtime.save(update_fields=["agent_payload", "updated_at"])
    mirror_default_status(asked_for)
    mirror_default_status(built_elsewhere)
    asked_for.refresh_from_db()
    assert asked_for.status == "archived"

    _pick(environment, asked_for, user)

    environment.refresh_from_db()
    assert environment.agent_version_id == asked_for.id
    assert _hand_moved_to(environment) == str(asked_for.id)
    assert environment_policy(environment) == POLICY_FOLLOW
