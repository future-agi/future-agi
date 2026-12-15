"""Run-plan readiness checks use stored scenario keys rather than rebuilt slugs."""

import uuid
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from simulate.models import HarnessSuiteMember, HarnessSuiteVersion
from simulate.services.harness_tool_reach import scenario_key
from simulate.services.harness_versioning.run_warnings import (
    _readiness_blocked,
    preview_run,
)
from simulate.tests.harness_validation import prove_pair
from simulate.tests.test_harness_readiness import (
    BASE,
    PASSED,
    _certify,
    _environment,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]


def test_run_plan_uses_stored_suite_member_keys_when_readiness_blocks_pair(
    auth_client, user, workspace, storage
):
    environment = _environment(user, workspace, storage, "rp-stored-keys")
    suite = environment.suite_version
    members = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version=suite,
        ).order_by("number", "scenario_key")
    )
    stored_keys = ["Billing Inquiry", "Late Refund"]
    assert len(members) == len(stored_keys)

    for member, key in zip(members, stored_keys, strict=True):
        HarnessSuiteMember.no_workspace_objects.filter(id=member.id).update(
            scenario_key=key,
            content={**(member.content or {}), "name": key, "scenario_key": key},
        )

    documents = dict(suite.documents or {})
    scenarios = [
        {**doc, "name": key, "scenario_key": key}
        for doc, key in zip(documents["scenarios"], stored_keys, strict=True)
    ]
    assert all(
        scenario_key(doc) != key
        for doc, key in zip(scenarios, stored_keys, strict=True)
    )
    HarnessSuiteVersion.no_workspace_objects.filter(id=suite.id).update(
        documents={**documents, "scenarios": scenarios}
    )
    environment.refresh_from_db()
    prove_pair(environment)
    _certify(environment, storage, checks={**PASSED, "processes": "failed"})

    with capture_logs() as logs:
        response = auth_client.get(f"{BASE}/{environment.id}/run-plan/")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["runnable"] is False
    assert body["blocked_code"] == "all_cases_blocked"
    assert body["held_back"] == len(stored_keys)
    assert body["calls"] == len(stored_keys)
    assert not any(
        entry.get("event") == "run_plan_readiness_preview_failed" for entry in logs
    )


def test_run_plan_uses_document_keys_without_members_and_respects_hidden(
    user, workspace, storage
):
    environment = _environment(user, workspace, storage, "rp-doc-keys")
    suite = environment.suite_version
    HarnessSuiteMember.no_workspace_objects.filter(suite_version=suite).delete()

    documents = dict(suite.documents or {})
    scenarios = [
        {"name": "Billing Inquiry", "instruction": "Check billing"},
        {
            "scenario_key": "Late Refund",
            "name": "Late Refund",
            "instruction": "Check refund",
        },
    ]
    HarnessSuiteVersion.no_workspace_objects.filter(id=suite.id).update(
        documents={**documents, "scenarios": scenarios}
    )
    environment.refresh_from_db()
    prove_pair(environment, keys=["Billing Inquiry", "Late Refund"])
    _certify(environment, storage, checks={**PASSED, "processes": "failed"})

    with capture_logs() as logs:
        full_plan = preview_run(environment)
        hidden_plan = preview_run(environment, hidden=("Billing Inquiry",))

    assert full_plan["runnable"] is False
    assert full_plan["blocked_code"] == "all_cases_blocked"
    assert full_plan["held_back"] == 2
    assert hidden_plan["runnable"] is False
    assert hidden_plan["blocked_code"] == "all_cases_blocked"
    assert hidden_plan["held_back"] == 1
    assert not any(
        entry.get("event") == "run_plan_readiness_preview_failed" for entry in logs
    )


def test_readiness_blocked_returns_zero_without_version_pins():
    env = SimpleNamespace(id=uuid.uuid4())
    pins = SimpleNamespace(
        agent_version=None,
        environment_version=None,
        suite_version=None,
        runtime=None,
    )
    assert _readiness_blocked(env, pins, scenario_keys=None, hidden=()) == 0
