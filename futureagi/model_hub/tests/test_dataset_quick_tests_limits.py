# ruff: noqa: F811
"""Try on one row is rate-limited, and its old hidden hosts are retired.

Each call stages a hidden host experiment, a dataset snapshot and a run, so a
caller (or a script) must not be able to stage them without bound. The limits
count per user and per dataset. A refused call writes and dispatches nothing.
Hosts older than seven days are soft-deleted; their runs stay readable by id.
"""

from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.services.dataset_quick_tests import (
    QUICK_TEST_RETENTION,
    retire_old_quick_tests,
)
from model_hub.tests.test_dataset_quick_tests import (  # noqa: F401
    assert_no_dispatch,
    post_quick_test,
    quick_test,
    start_quick_test,
    stored,
    world,
)
from model_hub.tests.test_experiment_v2_results_tenancy import tenants  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

ROOMY = "1000/min"


def _age(host, days):
    stamp = timezone.now() - timedelta(days=days)
    ExperimentsTable.all_objects.filter(pk=host.pk).update(created_at=stamp)
    ExperimentRun.all_objects.filter(experiment=host).update(created_at=stamp)


def _host(result):
    return ExperimentsTable.all_objects.get(pk=result["experiment_id"])


@override_settings(
    QUICK_TEST_USER_THROTTLE_RATE="2/hour", QUICK_TEST_DATASET_THROTTLE_RATE=ROOMY
)
def test_a_user_past_the_limit_gets_429_with_retry_after_and_nothing_is_written(
    world,
):
    start_quick_test(world)
    start_quick_test(world)
    before = stored()
    response, full, subset = post_quick_test(world, quick_test(world))
    assert response.status_code == 429, response.content
    assert int(response["Retry-After"]) >= 1
    body = response.json()
    assert "You have tried too many rows" in str(body)
    assert "Try again in" in str(body)
    assert_no_dispatch(full, subset)
    assert stored() == before


@override_settings(
    QUICK_TEST_USER_THROTTLE_RATE=ROOMY, QUICK_TEST_DATASET_THROTTLE_RATE="2/hour"
)
def test_a_dataset_past_the_limit_gets_429_and_nothing_is_written(world):
    start_quick_test(world)
    start_quick_test(world)
    before = stored()
    response, full, subset = post_quick_test(world, quick_test(world))
    assert response.status_code == 429, response.content
    assert int(response["Retry-After"]) >= 1
    assert "This dataset has tried too many rows" in str(response.json())
    assert_no_dispatch(full, subset)
    assert stored() == before


def test_default_limits_leave_room_for_ordinary_use(world):
    for _ in range(5):
        start_quick_test(world)


def test_old_quick_test_hosts_are_retired_and_new_ones_are_kept(world):
    old = _host(start_quick_test(world))
    new = _host(start_quick_test(world))
    _age(old, QUICK_TEST_RETENTION.days + 1)

    assert retire_old_quick_tests() == 1

    old.refresh_from_db()
    new.refresh_from_db()
    assert old.deleted is True and old.deleted_at is not None
    assert new.deleted is False


def test_retiring_touches_nothing_outside_quick_test_hosts(world):
    ordinary = world["ordinary"]
    _age(ordinary, 400)
    host = _host(start_quick_test(world))
    _age(host, 30)

    assert retire_old_quick_tests() == 1

    ordinary.refresh_from_db()
    assert ordinary.deleted is False


def test_a_retired_hosts_run_stays_readable_by_id(world):
    result = start_quick_test(world)
    _age(_host(result), 30)
    assert retire_old_quick_tests() == 1

    run = ExperimentRun.all_objects.get(pk=result["run_id"])
    assert run.deleted is False
    response = world["actor"]["client"].get(
        f"/model-hub/experiment-runs/{result['run_id']}/"
    )
    assert response.status_code == 200, response.content


def test_retiring_twice_changes_nothing_more(world):
    _age(_host(start_quick_test(world)), 30)
    assert retire_old_quick_tests() == 1
    assert retire_old_quick_tests() == 0


def test_starting_a_quick_test_retires_old_hosts_of_that_dataset(world):
    old = _host(start_quick_test(world))
    _age(old, 30)
    start_quick_test(world)
    old.refresh_from_db()
    assert old.deleted is True
