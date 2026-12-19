"""Unit tests for Report tab pass^k eligibility and excluded scenario counts."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

_FUTUREAGI_ROOT = Path(__file__).resolve().parents[2]
if str(_FUTUREAGI_ROOT) not in sys.path:
    sys.path.insert(0, str(_FUTUREAGI_ROOT))


def _ensure_standalone_stubs() -> None:
    """Stub heavy Django/model imports only when running standalone without Django configured."""
    from django.conf import settings

    if settings.configured:
        return
    settings.configure(USE_I18N=False)

    sim_models = types.ModuleType("simulate.models")
    for name in (
        "HarnessEnvironmentRelease",
        "HarnessRunManifest",
        "HarnessSuiteRelease",
        "HostedHarnessJob",
    ):
        setattr(
            sim_models,
            name,
            type(name, (), {"State": type("State", (), {"choices": ()})}),
        )
    sys.modules.setdefault("simulate.models", sim_models)
    sim_ser = types.ModuleType("simulate.serializers")
    sim_ser.__path__ = [str(_FUTUREAGI_ROOT / "simulate" / "serializers")]  # type: ignore[attr-defined]
    sys.modules.setdefault("simulate.serializers", sim_ser)

    for mod_name, attrs in (
        (
            "simulate.services.harness_releases",
            {
                "_error": None,
                "_visible": None,
                "held_composition": None,
                "scenario_folder": lambda entry, persona: (persona or {}).get(
                    "scenario_name", ""
                ),
            },
        ),
        ("simulate.services.hosted_harness", {"current_run_receipts": None}),
        (
            "simulate.services.run_reliability_v3",
            {
                "scenario_result": lambda outcomes: (
                    "passed"
                    if outcomes and all(o == "passed" for o in outcomes)
                    else "failed"
                )
            },
        ),
        ("simulate.services.run_results_v3_queries", {"run_calls_queryset": None}),
    ):
        mod = types.ModuleType(mod_name)
        for attr, val in attrs.items():
            setattr(mod, attr, val)
        sys.modules.setdefault(mod_name, mod)


_ensure_standalone_stubs()

from simulate.serializers.harness_run_report import (  # noqa: E402
    HarnessRunReportUseCaseSerializer,
)
from simulate.services.harness_run_report import (  # noqa: E402
    ENVIRONMENT_FAULT,
    _scenario,
    _summary,
)

pytestmark = pytest.mark.unit


def _make_scenario(key: str, statuses: dict[int, str], trials: int) -> dict[str, Any]:
    return _scenario(
        key,
        {"name": key, "origin": "base"},
        {"scenario_name": "support"},
        statuses,
        trials,
    )


def test_scenario_eligible_k_requires_all_trials_conclusive() -> None:
    all_passed = _make_scenario("s-pass", {1: "passed", 2: "passed"}, trials=2)
    assert all_passed["_eligible_k"] is True
    assert all_passed["passed_all"] is True

    mixed = _make_scenario("s-fail", {1: "passed", 2: "failed"}, trials=2)
    assert mixed["_eligible_k"] is True
    assert mixed["passed_all"] is False

    with_skipped = _make_scenario("s-skip", {1: "passed", 2: "skipped"}, trials=2)
    assert with_skipped["_eligible_k"] is False
    assert with_skipped["passed_all"] is False

    with_missing = _make_scenario("s-miss", {1: "passed"}, trials=2)
    assert with_missing["trials"] == ["passed", None]
    assert with_missing["_eligible_k"] is False
    assert with_missing["passed_all"] is False

    with_fault = _make_scenario("s-err", {1: "passed", 2: ENVIRONMENT_FAULT}, trials=2)
    assert with_fault["_eligible_k"] is False

    with_no_score = _make_scenario("s-ns", {1: "passed", 2: "no_score"}, trials=2)
    assert with_no_score["_eligible_k"] is False

    zero_trials = _make_scenario("s-zero", {}, trials=0)
    assert zero_trials["_eligible_k"] is False


def test_summary_excludes_skipped_and_missing_trials_from_pass_k_denominator() -> None:
    scenarios = [
        _make_scenario("s-complete", {1: "passed", 2: "passed", 3: "passed"}, trials=3),
        _make_scenario("s-skipped", {1: "passed", 2: "passed", 3: "skipped"}, trials=3),
        _make_scenario("s-missing", {1: "passed"}, trials=3),
    ]
    summary = _summary(scenarios)
    assert summary["scenarios"] == 3
    assert summary["pass_1"] == 1.0
    assert summary["pass_k"] == 1.0
    assert summary["pass_k_excluded"] == 2


def test_summary_pass_k_is_none_when_every_scenario_has_incomplete_or_skipped_trials() -> (
    None
):
    scenarios = [
        _make_scenario("s-skip", {1: "skipped", 2: "skipped"}, trials=2),
        _make_scenario("s-miss", {}, trials=2),
        _make_scenario("s-err", {1: "passed", 2: ENVIRONMENT_FAULT}, trials=2),
        _make_scenario("s-ns", {1: "passed", 2: "no_score"}, trials=2),
    ]
    summary = _summary(scenarios)
    assert summary["scenarios"] == 4
    assert summary["pass_k"] is None
    assert summary["pass_k_excluded"] == 4


def test_summary_pass_k_and_excluded_match_analytics_build_reliability() -> None:
    scenarios = [
        _make_scenario("s-all-pass", {1: "passed", 2: "passed"}, trials=2),
        _make_scenario("s-flaky", {1: "passed", 2: "failed"}, trials=2),
        _make_scenario("s-skip", {1: "passed", 2: "skipped"}, trials=2),
        _make_scenario("s-missing", {1: "passed"}, trials=2),
    ]
    summary = _summary(scenarios)
    assert summary["scenarios"] == 4
    assert summary["pass_k"] == pytest.approx(0.5)
    assert summary["pass_k_excluded"] == 2


def test_use_case_serializer_exposes_pass_k_excluded() -> None:
    scenarios = [
        _make_scenario("s-complete", {1: "passed", 2: "passed"}, trials=2),
        _make_scenario("s-skipped", {1: "passed", 2: "skipped"}, trials=2),
    ]
    payload = {"use_case": "support", "trials": 2, **_summary(scenarios)}
    serialized = HarnessRunReportUseCaseSerializer(payload).data
    assert serialized["use_case"] == "support"
    assert serialized["pass_k"] == 1.0
    assert serialized["pass_k_excluded"] == 1
