"""Regression tests rejecting passed scenarios in failing-case imports."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services.evidence_import import create_failing_case_import
from simulate.services.hosted_harness import HostedHarnessError


def test_create_failing_case_import_refuses_passed_scenario_keys():
    run_id = uuid.uuid4()
    env = SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), workspace_id=uuid.uuid4()
    )
    run = SimpleNamespace(id=run_id)
    user = SimpleNamespace(id=uuid.uuid4())

    fake_runs_qs = MagicMock()
    fake_runs_qs.filter.return_value.exists.return_value = True

    with (
        patch(
            "simulate.selectors.runs.user_environment_runs",
            return_value=fake_runs_qs,
        ),
        patch(
            "simulate.selectors.failing_case_evidence.failing_case_evidence",
            return_value={f"{run_id}:failed-case": SimpleNamespace()},
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        create_failing_case_import(
            environment=env,
            run=run,
            scenario_keys=["failed-case", "passed-case"],
            user=user,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "evidence_cases_not_failing"
    assert "passed-case" in exc_info.value.message
    assert exc_info.value.details == {"invalid_scenario_keys": ["passed-case"]}
