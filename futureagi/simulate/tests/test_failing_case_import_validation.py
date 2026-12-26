"""Regression tests for failing-case import verdict filtering and re-read compatibility."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.selectors import failing_case_evidence as fce_mod
from simulate.services.evidence_import import create_failing_case_import
from simulate.services.hosted_harness import HostedHarnessError


def _fake_execution_deps(run_id: uuid.UUID, rows: list[dict[str, object]]):
    execution = SimpleNamespace(
        id=run_id,
        run_test=SimpleNamespace(name="Reliability run"),
        created_at=None,
        started_at=None,
        completed_at=None,
    )
    fake_te = SimpleNamespace(
        no_workspace_objects=SimpleNamespace(
            filter=lambda **_kw: SimpleNamespace(select_related=lambda *_a: [execution])
        )
    )
    fake_ct = SimpleNamespace(
        SpeakerRole=SimpleNamespace(USER="user", ASSISTANT="assistant"),
        no_workspace_objects=SimpleNamespace(
            filter=lambda **_kw: SimpleNamespace(order_by=lambda *_a: [])
        ),
    )
    fake_ce = SimpleNamespace(
        no_workspace_objects=SimpleNamespace(
            filter=lambda **_kw: SimpleNamespace(only=lambda *_a: [])
        )
    )
    ctx: dict[str, dict[str, object]] = {
        str(row["scenario_key"]): {
            "sample_call_id": None,
            "failed_evals": [],
            "explanation": "",
        }
        for row in rows
    }
    return fake_te, fake_ct, fake_ce, ctx


def test_create_failing_case_import_refuses_passed_scenario_keys_without_mocking_selector():
    run_id = uuid.uuid4()
    env = SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), workspace_id=uuid.uuid4()
    )
    run = SimpleNamespace(id=run_id)
    user = SimpleNamespace(id=uuid.uuid4())
    rows = [
        {"scenario_key": "failed-case", "verdict": "failed", "scenario_name": "Failed"},
        {"scenario_key": "passed-case", "verdict": "passed", "scenario_name": "Passed"},
    ]
    fake_te, fake_ct, fake_ce, ctx = _fake_execution_deps(run_id, rows)

    fake_runs_qs = MagicMock()
    fake_runs_qs.filter.return_value.exists.return_value = True

    with (
        patch(
            "simulate.selectors.runs.user_environment_runs",
            return_value=fake_runs_qs,
        ),
        patch.object(fce_mod, "TestExecution", fake_te),
        patch.object(fce_mod, "CallTranscript", fake_ct),
        patch.object(fce_mod, "CallExecution", fake_ce),
        patch.object(fce_mod, "build_run_reliability", return_value={"rows": rows}),
        patch.object(fce_mod, "_failing_trial_context", return_value=ctx),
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


def test_failing_case_evidence_default_reread_keeps_existing_passed_or_not_scored_cases():
    run_id = uuid.uuid4()
    rows = [
        {"scenario_key": "now-passed", "verdict": "passed", "scenario_name": "Passed"},
        {
            "scenario_key": "now-unscored",
            "verdict": "not_scored",
            "scenario_name": "Unscored",
        },
    ]
    fake_te, fake_ct, fake_ce, ctx = _fake_execution_deps(run_id, rows)
    cases = [
        SimpleNamespace(
            source_id=f"{run_id}:now-passed",
            source_run_id=run_id,
            source_scenario_key="now-passed",
        ),
        SimpleNamespace(
            source_id=f"{run_id}:now-unscored",
            source_run_id=run_id,
            source_scenario_key="now-unscored",
        ),
    ]

    with (
        patch.object(fce_mod, "TestExecution", fake_te),
        patch.object(fce_mod, "CallTranscript", fake_ct),
        patch.object(fce_mod, "CallExecution", fake_ce),
        patch.object(fce_mod, "build_run_reliability", return_value={"rows": rows}),
        patch.object(fce_mod, "_failing_trial_context", return_value=ctx),
    ):
        reread = fce_mod.failing_case_evidence(cases)
        strict = fce_mod.failing_case_evidence(cases, failing_only=True)

    assert set(reread.keys()) == {f"{run_id}:now-passed", f"{run_id}:now-unscored"}
    assert strict == {}
