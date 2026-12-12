"""Validations write the release checks: reference passes, wrong answer fails, hidden checks kept."""

from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HarnessSuiteVersion,
    HostedHarnessScenario,
)
from simulate.services.harness_readiness.release import (
    record_proof_release_checks,
    record_release_check,
    release_checks,
)
from simulate.tests.test_harness_affected_scenarios import _suite, _ten
from simulate.tests.test_harness_readiness import BASE, PASSED, _built, _environment
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]
FAILED_CONTROL = {"name": "twice", "failed": True, "assumed": []}


def _entry(**fields):
    return {
        "format": 2,
        "holds": True,
        "proved": True,
        "ready": True,
        "solvable": True,
        "assumed": [],
        **fields,
    }


def _record(environment, proofs):
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
        defaults={"status": "passed", "proved_at": timezone.now(), "proofs": proofs},
    )
    record_proof_release_checks(environment.environment_version)
    environment.environment_version.refresh_from_db()
    return release_checks(environment.environment_version)["checks"]


def _two_cases(environment):
    _suite(environment, _ten()[:2], proved=False)
    keys = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version=environment.suite_version
        ).values_list("scenario_key", flat=True)
    )
    return keys


def test_reference_and_wrong_answer_written(user, workspace, storage):
    environment = _environment(user, workspace, storage, "rc-written")
    first, second = _two_cases(environment)

    passed = _record(
        environment,
        {
            first: _entry(outcome="change", controls=[FAILED_CONTROL]),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL]),
        },
    )
    assert (passed["reference_passes"], passed["wrong_answer_fails"]) == (
        "passed",
        "passed",
    )

    failed = _record(
        environment,
        {
            first: _entry(
                solvable=False,
                proved=False,
                controls=[{"name": "twice", "failed": False, "assumed": []}],
            ),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL]),
        },
    )
    assert (failed["reference_passes"], failed["wrong_answer_fails"]) == (
        "failed",
        "failed",
    )

    pending = _record(
        environment,
        {
            first: _entry(
                assumed=["place_order"],
                proved=False,
                outcome="change",
                controls=[FAILED_CONTROL],
            ),
            second: {"holds": True},
        },
    )
    assert (pending["reference_passes"], pending["wrong_answer_fails"]) == (
        "pending",
        "pending",
    )

    # Every case has a format-2 proof, but one solution never ran: the reference is not
    # shown to pass (LC-4).
    assumed = _record(
        environment,
        {
            first: _entry(
                assumed=["place_order"],
                proved=False,
                kept_as_written=True,
                outcome="change",
                controls=[FAILED_CONTROL],
            ),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL]),
        },
    )
    assert assumed["reference_passes"] == "pending"


def test_record_release_check_keeps_other_keys(user, workspace, storage):
    environment = _environment(user, workspace, storage, "rc-keys")
    version = environment.environment_version
    HarnessEnvironmentVersion._base_manager.filter(id=version.id).update(
        documents={
            **(version.documents or {}),
            "release_checks": {"hidden_checks_kept": "passed"},
        }
    )

    record_release_check(version.id, "reference_passes", "passed", job_id=None)
    written = HarnessEnvironmentVersion._base_manager.get(id=version.id).documents[
        "release_checks"
    ]
    assert written == {"hidden_checks_kept": "passed", "reference_passes": "passed"}

    record_release_check(version.id, "reference_passes", None, job_id=None)
    cleared = HarnessEnvironmentVersion._base_manager.get(id=version.id).documents[
        "release_checks"
    ]
    assert cleared == {"hidden_checks_kept": "passed"}


def test_hidden_checks_kept_from_the_leak_scan(user, workspace, storage):
    environment = _environment(user, workspace, storage, "rc-leaks")
    first, second = _two_cases(environment)

    passed = _record(
        environment,
        {
            first: _entry(outcome="change", controls=[FAILED_CONTROL], leaks=[]),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL], leaks=[]),
        },
    )
    assert passed["hidden_checks_kept"] == "passed"

    failed = _record(
        environment,
        {
            first: _entry(
                outcome="change",
                controls=[FAILED_CONTROL],
                leaks=[
                    {
                        "who": "agent",
                        "field": "prompt",
                        "grader_field": "solution",
                        "excerpt": "issue_refund",
                    }
                ],
            ),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL], leaks=[]),
        },
    )
    assert failed["hidden_checks_kept"] == "failed"

    missing_key = _record(
        environment,
        {
            first: _entry(outcome="change", controls=[FAILED_CONTROL]),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL], leaks=[]),
        },
    )
    assert missing_key["hidden_checks_kept"] == "pending"

    stub = _record(
        environment,
        {
            first: _entry(
                solvable=False,
                proved=False,
                ready=False,
                leaks=[],
                blocked_reason="validation_incomplete",
                outcome="change",
                controls=[],
            ),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL], leaks=[]),
        },
    )
    assert stub["hidden_checks_kept"] == "pending"


def test_a_proved_version_lists_ready(user, workspace, storage, auth_client):
    environment = _environment(user, workspace, storage, "rc-lists-ready")
    first, second = _two_cases(environment)
    _built(environment, checks=PASSED)
    _record(
        environment,
        {
            first: _entry(outcome="change", controls=[FAILED_CONTROL], leaks=[]),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL], leaks=[]),
        },
    )

    body = auth_client.get(f"{BASE}/{environment.id}/versions/").json()
    assert body["environment"][0]["release_checks"] == {
        "status": "ready",
        "checks": {
            "starts": "passed",
            "resets": "passed",
            "reference_passes": "passed",
            "wrong_answer_fails": "passed",
            "hidden_checks_kept": "passed",
        },
    }

    _built(environment, checks={**PASSED, "reset_equivalence": "not_applicable"})
    body = auth_client.get(f"{BASE}/{environment.id}/versions/").json()
    assert body["environment"][0]["release_checks"]["checks"]["resets"] == (
        "not_applicable"
    )
    assert body["environment"][0]["release_checks"]["status"] == "ready"


def test_proof_checks_come_from_the_default_suite(user, workspace, storage):
    environment = _environment(user, workspace, storage, "rc-default-suite")
    first, second = _two_cases(environment)
    version = environment.environment_version

    # Clear the validation created by _environment and seed stale checks to confirm
    # they are cleared when the default suite has no validation on this version.
    HarnessSuiteValidation.no_workspace_objects.filter(
        environment_version=version
    ).delete()
    HarnessEnvironmentVersion._base_manager.filter(id=version.id).update(
        documents={
            **(version.documents or {}),
            "release_checks": {
                "reference_passes": "passed",
                "wrong_answer_fails": "passed",
                "hidden_checks_kept": "passed",
            },
        }
    )

    other_suite = HarnessSuiteVersion.no_workspace_objects.create(
        job=environment,
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        status="active",
        origin="manual",
        hash="sha256:" + "a" * 64,
        archive_object_key="harness-drafts/other.tar.gz",
        archive_sha256="",
        archive_size=0,
    )
    other_keys = ["other-case-1", "other-case-2"]
    for number, key in enumerate(other_keys, start=1):
        scenario = HostedHarnessScenario.no_workspace_objects.create(
            job=environment, scenario_key=key, number=100 + number
        )
        HarnessSuiteMember.no_workspace_objects.create(
            suite_version=other_suite,
            scenario=scenario,
            scenario_key=key,
            number=number,
            content={"name": key, "persona": {"name": f"caller of {key}"}},
        )

    other_proved_at = timezone.now()
    HarnessSuiteValidation.no_workspace_objects.create(
        suite_version=other_suite,
        environment_version=version,
        status="passed",
        proved_at=other_proved_at,
        proofs={
            other_keys[0]: _entry(
                outcome="change", controls=[FAILED_CONTROL], leaks=[]
            ),
            other_keys[1]: _entry(
                outcome="no_change", controls=[FAILED_CONTROL], leaks=[]
            ),
        },
    )

    record_proof_release_checks(version)
    checks = release_checks(HarnessEnvironmentVersion._base_manager.get(id=version.id))[
        "checks"
    ]
    assert (
        checks["reference_passes"],
        checks["wrong_answer_fails"],
        checks["hidden_checks_kept"],
    ) == ("pending", "pending", "pending")

    # Once the default suite is validated on this version, checks follow it (not the other suite).
    HarnessSuiteValidation.no_workspace_objects.create(
        suite_version=environment.suite_version,
        environment_version=version,
        status="failed",
        proved_at=other_proved_at - timedelta(seconds=10),
        proofs={
            first: _entry(
                solvable=False,
                proved=False,
                outcome="change",
                controls=[FAILED_CONTROL],
                leaks=[],
            ),
            second: _entry(outcome="no_change", controls=[FAILED_CONTROL], leaks=[]),
        },
    )
    record_proof_release_checks(version)
    checks = release_checks(HarnessEnvironmentVersion._base_manager.get(id=version.id))[
        "checks"
    ]
    assert (
        checks["reference_passes"],
        checks["wrong_answer_fails"],
        checks["hidden_checks_kept"],
    ) == ("failed", "pending", "pending")

    # Only when the environment has no default suite does it fall back to the newest validation.
    environment.suite_version = None
    environment.save(update_fields=["suite_version"])
    reloaded = HarnessEnvironmentVersion._base_manager.select_related("job").get(
        id=version.id
    )
    record_proof_release_checks(reloaded)
    checks = release_checks(HarnessEnvironmentVersion._base_manager.get(id=version.id))[
        "checks"
    ]
    assert (
        checks["reference_passes"],
        checks["wrong_answer_fails"],
        checks["hidden_checks_kept"],
    ) == ("passed", "passed", "passed")
