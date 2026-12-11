"""Seeing and moving tasks between train and test before an environment is locked."""

import pytest

from simulate.models import HarnessTaskSplit, HostedHarnessScenario
from simulate.tests.test_harness_locked_versions import (
    BASE,
    _environment,
    _lock,
    _scenarios,
    _splits,
    _suite,
)
from simulate.tests.test_harness_versioning_backfill import _RealisticStorage

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture
def storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


def _board(auth_client, environment):
    response = auth_client.get(f"{BASE}/{environment.id}/versions/lock-split/")
    assert response.status_code == 200, response.content
    return response.json()


def _choose(auth_client, environment, key, split):
    scenario = HostedHarnessScenario.all_objects.get(job=environment, scenario_key=key)
    return auth_client.post(
        f"{BASE}/{environment.id}/versions/lock-split/choose/",
        {"scenario_id": str(scenario.id), "split": split},
        format="json",
    )


def _by_key(board):
    return {task["key"]: (task["split"], task["source"]) for task in board["tasks"]}


class TestSplitBoard:
    def test_lists_every_task_with_the_lock_s_own_pick(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))

        board = _board(auth_client, environment)

        assert board["locked_version"] is None
        assert len(board["tasks"]) == 20
        assert {source for _, source in _by_key(board).values()} == {"planned"}
        counts = [split for split, _ in _by_key(board).values()]
        assert (counts.count("train"), counts.count("test")) == (14, 6)
        assert (board["preview"]["train"], board["preview"]["test"]) == (14, 6)

    def test_a_moved_task_shows_as_chosen_and_the_counts_follow(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))
        planned = _by_key(_board(auth_client, environment))
        train_key = next(key for key, (split, _) in planned.items() if split == "train")

        response = _choose(auth_client, environment, train_key, "test")

        assert response.status_code == 200, response.content
        board = response.json()
        assert _by_key(board)[train_key] == ("test", "chosen")
        assert board["preview"]["test"] == 7
        assert board["preview"]["train"] == 13

    def test_the_lock_fixes_the_chosen_split(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))
        planned = _by_key(_board(auth_client, environment))
        test_key = next(key for key, (split, _) in planned.items() if split == "test")
        assert _choose(auth_client, environment, test_key, "train").status_code == 200

        assert _lock(auth_client, environment).status_code == 200

        assert _splits(environment)[test_key] == "train"
        board = _board(auth_client, environment)
        assert board["locked_version"] is not None
        assert {source for _, source in _by_key(board).values()} == {"fixed"}

    def test_a_locked_pair_refuses_every_move(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))
        assert _lock(auth_client, environment).status_code == 200

        response = _choose(auth_client, environment, "s0", "test")

        assert response.status_code == 409
        assert response.json()["error"] == "version_already_locked"

    def test_a_task_an_earlier_lock_fixed_never_moves(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))
        assert _lock(auth_client, environment).status_code == 200
        fixed = _splits(environment)
        # A new version adds tasks; the old ones keep their fixed split.
        _suite(environment, _scenarios(20) + _scenarios(5, prefix="n"))
        key = "s0"
        other = "test" if fixed[key] == "train" else "train"

        response = _choose(auth_client, environment, key, other)

        assert response.status_code == 409
        assert response.json()["error"] == "split_fixed"
        assert _by_key(_board(auth_client, environment))[key] == (fixed[key], "fixed")
        assert _choose(auth_client, environment, "n0", "test").status_code == 200

    def test_moving_too_many_to_train_makes_the_lock_refuse(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))
        planned = _by_key(_board(auth_client, environment))
        test_keys = [key for key, (split, _) in planned.items() if split == "test"]
        for key in test_keys[:3]:
            assert _choose(auth_client, environment, key, "train").status_code == 200

        board = _board(auth_client, environment)
        response = _lock(auth_client, environment)

        assert board["preview"]["can_lock"] is False
        assert board["preview"]["refusal"]["code"] == "lock_too_few_test"
        assert response.status_code == 422
        assert not HarnessTaskSplit.no_workspace_objects.exists()

    def test_null_gives_the_task_back_to_the_lock_s_pick(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))
        planned = _by_key(_board(auth_client, environment))
        key = next(key for key, (split, _) in planned.items() if split == "train")
        assert _choose(auth_client, environment, key, "test").status_code == 200

        response = _choose(auth_client, environment, key, None)

        assert response.status_code == 200
        assert _by_key(response.json())[key] == planned[key]

    def test_a_task_outside_the_default_pair_is_not_found(
        self, auth_client, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage)
        _suite(environment, _scenarios(20))
        _suite(environment, _scenarios(19))

        response = _choose(auth_client, environment, "s19", "test")

        assert response.status_code == 404
        assert response.json()["error"] == "task_not_found"
