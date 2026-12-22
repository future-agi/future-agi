"""Regression tests for promoted variation split inheritance in locked versions."""

from __future__ import annotations

import uuid

from simulate.models.harness_versioning import TaskSplit
from simulate.services.harness_versioning.locked_versions import Task, plan_splits


def test_promoted_variation_of_test_case_inherits_test_split():
    parent_id = uuid.uuid4()
    variation_id = uuid.uuid4()
    other_ids = [uuid.uuid4() for _ in range(8)]
    tasks = [
        Task(parent_id, "refund-policy", "billing"),
        Task(variation_id, "refund-policy-var1", "billing"),
        *[Task(uid, f"case-{idx}", "billing") for idx, uid in enumerate(other_ids)],
    ]
    assigned = {
        parent_id: TaskSplit.TEST,
        **dict.fromkeys(other_ids[:5], TaskSplit.TRAIN),
        **dict.fromkeys(other_ids[5:], TaskSplit.TEST),
    }

    plan = plan_splits(tasks, assigned, seed="seed-1")

    assert plan.assign[variation_id] == TaskSplit.TEST
    assert plan.splits[variation_id] == TaskSplit.TEST


def test_promoted_variation_of_train_case_inherits_train_split():
    parent_id = uuid.uuid4()
    variation_id = uuid.uuid4()
    other_ids = [uuid.uuid4() for _ in range(4)]
    tasks = [
        Task(parent_id, "order-status", "support"),
        Task(variation_id, "order-status-var2", "support"),
        *[Task(uid, f"other-{idx}", "support") for idx, uid in enumerate(other_ids)],
    ]
    assigned = {parent_id: TaskSplit.TRAIN}

    plan = plan_splits(tasks, assigned, seed="seed-2")

    assert plan.assign[variation_id] == TaskSplit.TRAIN
    assert plan.splits[variation_id] == TaskSplit.TRAIN


def test_promoted_fix_variation_of_test_case_inherits_test_split():
    parent_id = uuid.uuid4()
    variation_id = uuid.uuid4()
    other_ids = [uuid.uuid4() for _ in range(8)]
    tasks = [
        Task(parent_id, "refund-policy", "billing"),
        Task(variation_id, "refund-policy-fix1234abcd-v1", "billing"),
        *[Task(uid, f"case-{idx}", "billing") for idx, uid in enumerate(other_ids)],
    ]
    assigned = {
        parent_id: TaskSplit.TEST,
        **dict.fromkeys(other_ids[:5], TaskSplit.TRAIN),
        **dict.fromkeys(other_ids[5:], TaskSplit.TEST),
    }

    plan = plan_splits(tasks, assigned, seed="seed-3")

    assert plan.assign[variation_id] == TaskSplit.TEST
    assert plan.splits[variation_id] == TaskSplit.TEST
