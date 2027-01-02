"""Pure unit tests for locked-version train/test split planning (no database)."""

from __future__ import annotations

import uuid

import pytest

from simulate.services.harness_versioning.locked_versions import (
    Task,
    plan_splits,
    target_test_size,
)

pytestmark = pytest.mark.unit


def _tasks(sizes):
    return [
        Task(f"{name}-{index}", f"{name}-{index}", name)
        for name, size in sizes.items()
        for index in range(size)
    ]


def _tests_by_category(assign, names):
    return {
        name: sum(
            1
            for key, split in assign.items()
            if key.startswith(f"{name}-") and split == "test"
        )
        for name in names
    }


class TestTestTarget:
    @pytest.mark.parametrize(
        ("scorable", "expected"),
        [
            (10, 3),
            (11, 4),
            (20, 6),
            (100, 30),
            (200, 60),
            (250, 60),
            (300, 60),
            (500, 100),
        ],
    )
    def test_thirty_percent_small_twenty_percent_large(self, scorable, expected):
        assert target_test_size(scorable) == expected


class TestPlanSplits:
    def test_named_categories_take_seats_before_the_pool(self):
        # Five categories of two and six single-task ones: N = 16, target 5.
        sizes = dict.fromkeys("abcde", 2) | {f"solo{i}": 1 for i in range(6)}

        plan = plan_splits(_tasks(sizes), {}, "env")

        assert plan.test_target == 5
        assert _tests_by_category(plan.assign, "abcde") == dict.fromkeys("abcde", 1)
        assert not any(
            split == "test"
            for key, split in plan.assign.items()
            if key.startswith("solo")
        )

    def test_first_lock_follows_category_sizes(self):
        plan = plan_splits(_tasks({"a": 20, "b": 15, "c": 4, "d": 1}), {}, "env")

        tests = {
            name: sum(
                1
                for key, split in plan.assign.items()
                if key.startswith(f"{name}-") and split == "test"
            )
            for name in "abcd"
        }
        assert plan.test_target == 12
        assert (plan.train, plan.test) == (28, 12)
        assert tests == {"a": 6, "b": 5, "c": 1, "d": 0}

    def test_a_lone_single_task_category_stays_in_train(self):
        # One single-task category alone forms a group of one and keeps its train task.
        plan = plan_splits(_tasks({"a": 14, "lonely": 1}), {}, "env")

        assert plan.assign["lonely-0"] == "train"
        assert plan.test == target_test_size(15)

    def test_single_task_categories_split_as_one_group(self):
        # Three single-task categories pool into one group of three: it is covered like
        # any category of two or more, and keeps at least one train task.
        sizes = {"a": 14, "s1": 1, "s2": 1, "s3": 1}

        plan = plan_splits(_tasks(sizes), {}, "env")

        pooled = [plan.assign[f"s{i}-0"] for i in (1, 2, 3)]
        assert pooled.count("test") == 1
        assert plan.test == target_test_size(17)

    def test_every_category_keeps_a_train_task(self):
        plan = plan_splits(_tasks({"a": 2, "b": 2, "c": 2, "d": 2, "e": 2}), {}, "env")

        for name in "abcde":
            assert "train" in {
                plan.assign[f"{name}-0"],
                plan.assign[f"{name}-1"],
            }

    def test_the_same_tasks_always_get_the_same_splits(self):
        tasks = _tasks({"a": 30, "b": 10})

        assert (
            plan_splits(tasks, {}, "env").assign
            == plan_splits(list(reversed(tasks)), {}, "env").assign
        )

    def test_membership_depends_on_task_keys_not_unrelated_row_ids(self):
        # Two runs with completely unrelated row UUIDs for the same keys and fixed seed
        # must choose the exact same test keys.
        seed = "fixed-env-seed-42"
        specs = [(f"refund-{i}", "refunds") for i in range(12)] + [
            (f"billing-{i}", "billing") for i in range(8)
        ]
        first_tasks = [Task(uuid.uuid4(), key, cat) for key, cat in specs]
        second_tasks = [Task(uuid.uuid4(), key, cat) for key, cat in reversed(specs)]

        first_plan = plan_splits(first_tasks, {}, seed)
        second_plan = plan_splits(second_tasks, {}, seed)

        first_test_keys = {
            task.key
            for task in first_tasks
            if first_plan.assign[task.scenario_id] == "test"
        }
        second_test_keys = {
            task.key
            for task in second_tasks
            if second_plan.assign[task.scenario_id] == "test"
        }

        assert len(first_test_keys) == target_test_size(len(specs)) == 6
        assert first_test_keys == second_test_keys

    def test_growth_keeps_old_splits_and_only_new_tasks_fill_seats(self):
        first = plan_splits(_tasks({"a": 40}), {}, "env")
        grown = _tasks({"a": 60})

        second = plan_splits(grown, dict(first.assign), "env")

        assert set(second.assign) == {f"a-{index}" for index in range(40, 60)}
        assert second.test == target_test_size(60)
        assert sum(1 for split in second.assign.values() if split == "test") == (
            target_test_size(60) - first.test
        )

    def test_a_first_lock_puts_every_category_in_test(self):
        plan = plan_splits(_tasks({"a": 14, "b": 2, "c": 2, "d": 2}), {}, "env")

        assert (plan.train, plan.test) == (14, 6)
        assert _tests_by_category(plan.assign, "abcd") == {
            "a": 3,
            "b": 1,
            "c": 1,
            "d": 1,
        }

    def test_growth_never_takes_the_suite_past_its_target(self):
        first = plan_splits(_tasks({"a": 100, "b": 100}), {}, "env")
        assert first.test == 60

        second = plan_splits(_tasks({"a": 100, "b": 200}), dict(first.assign), "env")

        # Retained test tasks already fill the target of 300: the new ones train.
        assert (second.train, second.test, second.test_target) == (240, 60, 60)
        assert set(second.assign.values()) == {"train"}

    def test_a_new_category_on_a_full_split_takes_one_test_task(self):
        # Option C: a category with no test task takes one seat from its new tasks even
        # when the target is met, while the split stays within 30% of N. Nothing moves.
        first = plan_splits(_tasks({"a": 100, "b": 100}), {}, "env")

        second = plan_splits(
            _tasks({"a": 100, "b": 100, "c": 50}), dict(first.assign), "env"
        )

        assert second.test_target == 60
        assert second.test == 61
        assert _tests_by_category(second.assign, "c") == {"c": 1}
        assert all(
            second.assign.get(key, split) == split
            for key, split in first.assign.items()
        )

    def test_each_new_category_on_a_full_split_takes_one(self):
        first = plan_splits(_tasks({"a": 100, "b": 100}), {}, "env")

        second = plan_splits(
            _tasks({"a": 100, "b": 100, "c": 20, "d": 20, "e": 20}),
            dict(first.assign),
            "env",
        )

        assert second.test == 63
        assert _tests_by_category(second.assign, "cde") == dict.fromkeys("cde", 1)

    def test_a_growing_target_absorbs_the_coverage_seats(self):
        first = plan_splits(_tasks({"a": 100, "b": 100}), {}, "env")
        covered = plan_splits(
            _tasks({"a": 100, "b": 100, "c": 50}), dict(first.assign), "env"
        )
        assigned = {**first.assign, **covered.assign}

        # N = 400: target 80. The 61 retained tests count towards it.
        third = plan_splits(
            _tasks({"a": 100, "b": 100, "c": 50, "d": 150}), assigned, "env"
        )

        assert third.test == third.test_target == 80

    def test_the_30_percent_cap_binds_coverage(self):
        # 40 tasks in 15 categories: the cap is ceil(0.3 × 40) = 12, so 12 are covered.
        sizes = {"big": 12} | {f"c{i}": 2 for i in range(14)}

        plan = plan_splits(_tasks(sizes), {}, "env")

        assert plan.test == 12
        covered = [
            name for name in sizes if _tests_by_category(plan.assign, [name])[name]
        ]
        assert len(covered) == 12

    def test_coverage_never_takes_a_category_s_only_train_task(self):
        # Four pairs: 8 tasks, cap ceil(0.3 × 8) = 3. Each pair keeps a train task.
        plan = plan_splits(_tasks({f"p{i}": 2 for i in range(4)}), {}, "env")

        assert plan.test == 3
        for i in range(4):
            assert "train" in {plan.assign[f"p{i}-0"], plan.assign[f"p{i}-1"]}

    def test_an_all_assigned_train_category_stays_uncovered(self):
        first = plan_splits(_tasks({"a": 100, "b": 100}), {}, "env")
        trained = {f"b-{i}": "train" for i in range(100)}
        assigned = {**first.assign, **trained}

        # b has no new tasks: nothing can move, so b stays without a test task.
        again = plan_splits(_tasks({"a": 100, "b": 100}), assigned, "env")

        assert again.assign == {}

    def test_growth_fills_the_target_from_the_new_tasks(self):
        first = plan_splits(_tasks({"a": 40}), {}, "env")

        second = plan_splits(_tasks({"a": 40, "b": 60}), dict(first.assign), "env")

        assert second.test == target_test_size(100) == 30
        assert _tests_by_category(second.assign, "ab") == {"a": 0, "b": 18}

    def test_a_test_task_never_moves_to_train(self):
        first = plan_splits(_tasks({"a": 40}), {}, "env")
        tested = {key for key, split in first.assign.items() if split == "test"}

        # Every train task is removed; the test tasks stay in test.
        kept = [task for task in _tasks({"a": 40}) if task.key in tested]
        second = plan_splits(kept, dict(first.assign), "env")

        assert second.assign == {}
        assert (second.train, second.test) == (0, len(tested))
