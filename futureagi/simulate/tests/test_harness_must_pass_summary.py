"""Must-pass protection rollup and server-side must_pass filter on scenario list."""

from __future__ import annotations

import pytest
from django.core.cache import cache
from django.utils import timezone

from simulate.models import HarnessSuiteValidation, HostedHarnessScenario
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from simulate.services.harness_scenarios import index_scenarios
from simulate.tests.test_harness_scenario_archive_api import _archive, _save
from simulate.tests.test_harness_scenario_runs import _complete_run
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import _amend
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_rollback import _built

pytestmark = pytest.mark.django_db
JOBS_BASE = "/simulate/api/harness-jobs"

PROVED_PROOF = {
    "format": 2,
    "holds": True,
    "proved": True,
    "kept_as_written": False,
    "controls": [{"name": "wrong", "why": "fails check", "failed": True}],
}
KEPT_PROOF = {
    "format": 2,
    "holds": True,
    "proved": False,
    "kept_as_written": True,
    "blocked_reason": "solution_assumed",
    "assumed": ["refund"],
}
FAILED_PROOF = {
    "format": 2,
    "holds": False,
    "proved": False,
    "kept_as_written": False,
    "blocked_reason": "no_negative_control",
}


def test_must_pass_summary_counts_total_not_protected_failing_not_proved_and_unrun(
    user, workspace, storage, auth_client
):
    from simulate.services.harness_versioning.versions import record_authoring
    from simulate.tests import test_harness_versioning_record as record_tests
    from simulate.tests.test_harness_versioning_rollback import _rows

    environment = record_tests._environment(user, workspace, "mp-summary")
    record_authoring(environment, record_tests._authoring(NAMES), origin="authoring")
    environment.refresh_from_db()
    _rows(environment)
    keys = [_key(name) for name in NAMES]
    for name in NAMES:
        _amend(auth_client, environment, name, "must_pass", True)
    _save(environment, user, key="mp-save")
    environment.refresh_from_db()

    # Case 0: active (proved) + latest run failed -> protected? active=yes, failing_now=yes
    # Case 1: kept_as_written + latest run passed -> not_protected=yes, not_proved=yes
    # Case 2: draft (proof failed) + never run -> not_protected=yes, not_proved=yes, unrun=yes
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
        defaults={
            "status": "partial",
            "proved_at": timezone.now(),
            "job": environment,
            "proofs": {
                keys[0]: PROVED_PROOF,
                keys[1]: KEPT_PROOF,
                keys[2]: FAILED_PROOF,
            },
        },
    )
    cache.clear()
    _complete_run(
        environment,
        {keys[0]: ["failed"], keys[1]: ["passed"]},
        key="mp-run-1",
    )

    response = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/", {"group_by": ""}
    )
    assert response.status_code == 200, response.content
    summary = response.json()["must_pass_summary"]
    # Case 0: active + failed -> not_protected=yes, failing_now=yes, not_proved=no
    # Case 1: kept_as_written + passed -> not_protected=yes, failing_now=no, not_proved=no (only draft is not_proved)
    # Case 2: draft + unrun -> not_protected=yes, failing_now=no, not_proved=yes, unrun=yes
    assert summary == {
        "total": 3,
        "not_protected": 3,
        "failing_now": 1,
        "not_proved": 1,
        "unrun": 1,
    }

    # Once case 0 passes in a newer run, it becomes protected (not_protected drops 3 -> 2, failing_now -> 0).
    from datetime import timedelta

    _complete_run(
        environment,
        {keys[0]: ["passed"]},
        key="mp-run-2",
        completed_at=timezone.now() + timedelta(minutes=5),
    )
    after_pass = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/", {"group_by": ""}
    ).json()["must_pass_summary"]
    assert after_pass == {
        "total": 3,
        "not_protected": 2,
        "failing_now": 0,
        "not_proved": 1,
        "unrun": 1,
    }

    # Archiving case 2 removes it from non-archived must_pass totals.
    archived = _archive(auth_client, environment, keys[2])
    assert archived.status_code == 200, archived.content
    after = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/", {"group_by": ""}
    ).json()["must_pass_summary"]
    assert after == {
        "total": 2,
        "not_protected": 1,
        "failing_now": 0,
        "not_proved": 0,
        "unrun": 0,
    }


def test_must_pass_query_filter_narrows_scenarios_list(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "mp-filter")
    first, second = _key(NAMES[0]), _key(NAMES[1])
    _amend(auth_client, environment, NAMES[0], "must_pass", True)
    _save(environment, user, key="mp-filter-save")

    only_mp = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/",
        {"group_by": "", "must_pass": "true"},
    )
    assert only_mp.status_code == 200, only_mp.content
    assert [row["scenario_key"] for row in only_mp.json()["results"]] == [first]

    non_mp = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/",
        {"group_by": "", "must_pass": "false"},
    )
    assert non_mp.status_code == 200, non_mp.content
    returned_keys = [row["scenario_key"] for row in non_mp.json()["results"]]
    assert first not in returned_keys
    assert second in returned_keys


def test_unversioned_environment_omits_must_pass_summary(user, workspace, auth_client):
    job = _job(user, workspace, SUITE)
    index_scenarios(job, SUITE)

    response = auth_client.get(f"{JOBS_BASE}/{job.id}/scenarios/", {"group_by": ""})
    assert response.status_code == 200, response.content
    assert "must_pass_summary" not in response.json()
def test_must_pass_summary_treats_stale_pass_as_not_protected():
    from simulate.selectors.harness_scenario_runs import (
        ScenarioRecentRun,
        ScenarioRunOutcome,
    )
    from simulate.services.harness_scenario_lifecycle import (
        LifecycleView,
        must_pass_summary,
    )

    active_must_pass: LifecycleView = {
        "state": "active",
        "reason": None,
        "held_by": None,
        "reason_text": None,
        "warning": None,
        "warning_text": None,
        "proof": None,
        "legacy": False,
        "must_pass": True,
    }
    stale_pass: ScenarioRecentRun = {
        "test_execution_id": "00000000-0000-0000-0000-000000000001",
        "run_number": 1,
        "outcome": ScenarioRunOutcome.PASSED,
        "passed_trials": 3,
        "failed_trials": 0,
        "inconclusive_trials": 0,
        "total_trials": 3,
        "suite_version_id": None,
        "suite_version_label": "v1",
        "agent_version_label": "v1",
        "stale": True,
        "completed_at": "2026-01-01T00:00:00+00:00",
    }
    fresh_pass: ScenarioRecentRun = {**stale_pass, "stale": False}

    stale_result = must_pass_summary(
        {"case-a": active_must_pass},
        {"case-a": [stale_pass]},
    )
    assert stale_result == {
        "total": 1,
        "not_protected": 1,
        "failing_now": 0,
        "not_proved": 0,
        "unrun": 0,
    }

    fresh_result = must_pass_summary(
        {"case-a": active_must_pass},
        {"case-a": [fresh_pass]},
    )
    assert fresh_result == {
        "total": 1,
        "not_protected": 0,
        "failing_now": 0,
        "not_proved": 0,
        "unrun": 0,
    }
