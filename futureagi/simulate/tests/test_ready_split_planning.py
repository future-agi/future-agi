"""Release split parsing and planning, independent of database persistence."""

import json
from uuid import uuid4

import pytest

from simulate.models import HarnessSuiteRelease, HostedHarnessJob
from simulate.services.harness_versioning.locked_versions import (
    ReadyLine,
    Task,
    _ready_plan,
)
from simulate.services.harness_versioning.ready_splits import suite_splits
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    resolve_run_pins,
)


def test_version_picks_stay_disabled_when_versioning_is_off(settings):
    settings.HARNESS_VERSIONING_ENABLED = False
    environment = HostedHarnessJob(
        payload={"metadata": {"release_composition": {"suite": {"digest": "ready"}}}}
    )
    with pytest.raises(HostedHarnessError) as refused:
        resolve_run_pins(environment, picks=VersionPicks(suite_version_id=uuid4()))
    assert refused.value.code == "version_not_pickable"


@pytest.mark.parametrize(
    "body",
    [b"not-json", b"[]", b"{}", b'{"splits": []}', b'{"splits":{"a":"other"}}'],
)
def test_invalid_declared_splits_refuse_locking(body):
    with pytest.raises(HostedHarnessError) as refused:
        suite_splits("retail", {}, {"splits.json": body}.get)
    assert refused.value.code == "lock_not_ready"


def test_declared_split_is_used_without_replanning():
    declared = {"one": "test", "two": "train"}
    files = {"splits.json": json.dumps({"splits": declared}).encode()}
    assert suite_splits("retail", {}, files.get) == declared


def test_missing_scenario_cannot_silently_change_the_fallback_split():
    manifest = {"scenarios": [{"key": "one", "path": "scenarios/one"}]}
    with pytest.raises(HostedHarnessError) as refused:
        suite_splits("retail", manifest, {}.get)
    assert refused.value.code == "lock_not_ready"


def test_fallback_is_order_independent_and_excludes_unscored_scenarios():
    entries = [{"key": f"s{i}", "path": f"scenarios/s{i}"} for i in range(20)]
    files = {
        "sub_goals.json": b'{"sub_goals":[{"name":"resolved"}]}',
        **{
            f"{entry['path']}/scenario.json": json.dumps(
                {"use_case": "retail", "sub_goals": ["resolved"]}
            ).encode()
            for entry in entries
        },
        "scenarios/unscored/scenario.json": b'{"sub_goals":["unknown"]}',
    }
    entries.append({"key": "unscored", "path": "scenarios/unscored"})
    first = suite_splits("retail", {"scenarios": entries}, files.get)
    second = suite_splits("retail", {"scenarios": entries[::-1]}, files.get)
    assert first == second
    assert len(first) == 20
    assert list(first.values()).count("test") == 6
    assert "unscored" not in first


def test_fallback_excludes_scenarios_when_catalogue_has_only_worker_sub_goals():
    entries = [{"key": "worker_only", "path": "scenarios/worker_only"}]
    files = {
        "sub_goals.json": b'{"sub_goals":[{"name":"w_check","subject":"worker:refund"}]}',
        "scenarios/worker_only/scenario.json": b'{"sub_goals":["w_check"]}',
    }
    assert suite_splits("retail", {"scenarios": entries}, files.get) == {}


def test_existing_assignments_never_move_and_added_scenarios_are_train():
    ready_test, legacy_train, added, unscored = [
        Task(uuid4(), key, "retail") for key in ("test", "legacy", "added", "unscored")
    ]
    line = ReadyLine(
        release=HarnessSuiteRelease(),
        splits={"test": "test", "legacy": "test"},
        keys=frozenset({"test", "legacy", "unscored"}),
        comparable=True,
    )
    plan = _ready_plan(
        [ready_test, legacy_train, added, unscored],
        {legacy_train.scenario_id: "train"},
        line,
    )
    assert plan.splits == {
        ready_test.scenario_id: "test",
        legacy_train.scenario_id: "train",
        added.scenario_id: "train",
    }
    assert legacy_train.scenario_id not in plan.assign
    assert (plan.train, plan.test) == (2, 1)
