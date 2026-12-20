"""Blind test evaluation caps under a race: two starts arrive together with one place left. Real
threads, each with its own database connection and committed transactions."""

import json
import threading

import pytest
from django.db import connection
from django.test import TestCase

from simulate.models import RlEvaluation
from simulate.tests.test_rl_evaluation_policy_only import POLICY
from simulate.tests.test_rl_evaluation_policy_only import kicked as _kicked_fixture
from simulate.tests.test_rl_front_door import BASE, ENV

pytestmark = pytest.mark.django_db(transaction=True)

kicked = _kicked_fixture


@pytest.fixture(autouse=True)
def evaluations_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True


@pytest.mark.parametrize(
    "cap", ["RL_TEST_EVALUATIONS_PER_DAY", "RL_TEST_EVALUATIONS_PER_TARGET"]
)
def test_two_racing_starts_take_one_place(trainer, lock, kicked, settings, cap):
    setattr(settings, cap, 1)
    barrier = threading.Barrier(2)
    statuses = []

    def start(checkpoint_id):
        try:
            barrier.wait()
            with TestCase.captureOnCommitCallbacks(execute=False):
                response = trainer.post(
                    f"{BASE}/evaluations",
                    json.dumps(
                        {
                            "env_name": ENV,
                            "checkpoint_id": checkpoint_id,
                            "mode": "policy_only",
                            "policy": POLICY,
                        }
                    ),
                    content_type="application/json",
                )
            statuses.append(response.status_code)
        finally:
            connection.close()

    threads = [
        threading.Thread(target=start, args=(f"ckpt-{index}",)) for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert sorted(statuses) == [202, 429]
    assert RlEvaluation.no_workspace_objects.count() == 1
