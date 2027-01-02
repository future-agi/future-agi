"""The ask code reaches ``ee`` only through ``simulate.ee_boundary``, and each
boundary function gives the open build's answer when its ``ee`` code is absent.

Absence is simulated by setting the module to None in ``sys.modules``, which makes
its import raise ImportError exactly as on a build without ``ee/``.
"""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate import ee_boundary

SIMULATE = Path(ee_boundary.__file__).resolve().parent
ASK_MODULES = (
    "services/ask_engine.py",
    "services/ask_selection.py",
    "services/call_evidence.py",
    "services/run_asks.py",
    "selectors/run_asks.py",
    "serializers/run_ask.py",
    "views/run_asks.py",
    "models/ask.py",
    "models/eval_result_store.py",
    "migrations/0140_simulate_ask_and_eval_result.py",
)


def _ee_imports(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "ee"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if (node.module or "").split(".")[0] == "ee":
                found.append(node.module)
    return found


@pytest.mark.parametrize("module", ASK_MODULES)
def test_the_ask_code_imports_no_ee_module_but_through_the_boundary(module):
    assert _ee_imports(SIMULATE / module) == []


def _absent(*modules):
    return patch.dict("sys.modules", dict.fromkeys(modules))


def test_without_billing_nothing_is_metered():
    with _absent("ee.usage.services.metering", "ee.usage.exceptions"):
        assert ee_boundary.eval_usage_check("org", "call") is None
        assert ee_boundary.is_usage_limit(RuntimeError("no")) is False


def test_without_pricing_v2_every_organization_is_an_existing_one():
    with _absent("ee.cloud.billing.entitlements_v2"):
        assert ee_boundary.predates_pricing_v2("org") is True
    with patch.object(ee_boundary, "_ee", return_value=SimpleNamespace()):
        assert ee_boundary.predates_pricing_v2("org") is True


def test_pricing_v2_says_which_organization_is_an_existing_one():
    from django.db import OperationalError

    def predates(organization_id):
        if organization_id == "unreadable":
            raise OperationalError("no connection")
        return organization_id == "existing"

    billing = SimpleNamespace(org_predates_pricing_v2=predates)
    with patch.object(ee_boundary, "_ee", return_value=billing):
        assert ee_boundary.predates_pricing_v2("existing") is True
        assert ee_boundary.predates_pricing_v2("newer") is False
        assert ee_boundary.predates_pricing_v2("unreadable") is True


def test_without_the_agent_evaluator_nothing_is_cut_and_nothing_is_offered():
    with _absent(
        "ee.evals.llm.agent_evaluator.evaluator",
        "ee.evals.llm.agent_evaluator.context.first_message",
    ):
        assert ee_boundary.agent_message_too_large("x", {"a": "b"}, "mustache") is False
        assert ee_boundary.agent_criteria_read_context("x", None) is True


def test_the_agent_evaluators_presence_is_the_name_grading_reads():
    """Grading takes AgentEvaluator from the evaluators' package, which falls back
    to a stub on any import error of that module or of the one beside it. The
    check reads the same name, so a partial build gets the coded refusal, never
    rows failing on the stub or a 500."""
    from unittest.mock import patch

    from agentic_eval.core_evals import fi_evals
    from simulate.services.ask_selection import (
        AGENT_EVALUATOR_UNAVAILABLE,
        LaunchRefused,
        refuse_without_agent_evaluator,
    )
    from tfc.ee_stub import _ee_stub

    present = isinstance(fi_evals.AgentEvaluator, type)
    assert ee_boundary.agent_evaluator_present() is present
    with patch.object(fi_evals, "AgentEvaluator", _ee_stub("AgentEvaluator")):
        assert ee_boundary.agent_evaluator_present() is False
        with pytest.raises(LaunchRefused) as refused:
            refuse_without_agent_evaluator()
        assert refused.value.code == AGENT_EVALUATOR_UNAVAILABLE


def test_without_the_decision_models_code_nothing_is_too_large():
    template = SimpleNamespace(config={"rule_prompt": "x"}, choice_scores={})
    with _absent("ee.evals.llm.custom_prompt_evaluator.rendering", "ee.jev.mapping"):
        assert ee_boundary.decision_input_too_large("jev-latest", template, {}) is False


def test_a_failure_is_described_by_the_one_shared_describer_not_a_copy():
    from simulate.services import ask_engine
    from tfc import ee_gates

    assert not hasattr(ee_boundary, "describe_evaluator_failure")
    assert ask_engine.describe_jev_error is ee_gates.describe_jev_error
    with _absent("ee.decisions.errors", "ee.jev.errors"):
        assert ee_gates.describe_jev_error(RuntimeError("x")) is None


def test_a_module_that_is_present_but_cannot_find_its_own_dependency_is_raised(
    tmp_path, monkeypatch
):
    package = tmp_path / "boundary_probe_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "inner.py").write_text("import a_dependency_this_build_lacks\n")
    monkeypatch.syspath_prepend(str(tmp_path))

    with pytest.raises(ModuleNotFoundError) as raised:
        ee_boundary._ee("boundary_probe_pkg.inner")

    assert raised.value.name == "a_dependency_this_build_lacks"


def test_a_module_or_a_parent_package_that_is_not_there_is_absent():
    assert ee_boundary._ee("no_such_package_here.inner") is None
    assert ee_boundary._ee("no_such_package_here") is None


def test_the_agent_evaluators_deadline_is_read_from_it():
    evaluator = pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

    assert ee_boundary.agent_run_deadline_seconds() == float(
        evaluator.AGENT_RUN_TIMEOUT_SECONDS
    )
    with _absent("ee.evals.llm.agent_evaluator.evaluator"):
        assert ee_boundary.agent_run_deadline_seconds() is None


def test_with_billing_a_usage_limit_is_recognised():
    exceptions = pytest.importorskip("ee.usage.exceptions")
    refusal = exceptions.UsageLimitExceeded.__new__(exceptions.UsageLimitExceeded)

    assert ee_boundary.is_usage_limit(refusal) is True
    assert ee_boundary.is_usage_limit(RuntimeError("no")) is False


RUN_COST_MODULES = (
    "selectors/run_cost.py",
    "views/run_live.py",
)


@pytest.mark.parametrize("module", RUN_COST_MODULES)
def test_run_cost_code_imports_no_ee_module_but_through_the_boundary(module):
    assert _ee_imports(SIMULATE / module) == []


def test_without_billing_run_cost_ledger_and_rates_degrade_cleanly():
    from datetime import UTC, datetime

    with _absent("ee.usage.models.usage", "ee.usage.services.config"):
        assert ee_boundary.has_usage_billing() is False
        assert (
            ee_boundary.usage_ledger_entries_for_run(
                "org-1",
                test_execution_id="exec-1",
                harness_job_id="job-1",
                call_execution_ids=("call-1",),
            )
            == []
        )
        schedules = ee_boundary.billing_dimension_pricing_schedules(
            "org-1", ("voice_sim_minutes", "text_sim_tokens", "ai_credits")
        )
        assert set(schedules.keys()) == {
            "voice_sim_minutes",
            "text_sim_tokens",
            "ai_credits",
        }
        assert all(
            not schedule.pricing_configured and schedule.tiers == ()
            for schedule in schedules.values()
        )
        assert ee_boundary.period_usage_context_by_dimension(
            "org-1",
            period_windows={
                ("2026-12", "voice_sim_minutes"): ee_boundary.PeriodUsageWindow(
                    min_ts=datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC),
                    min_row_id=None,
                    max_ts=datetime(2026, 12, 4, 10, 10, 0, tzinfo=UTC),
                    max_row_id=None,
                )
            },
        ) == (
            {("2026-12", "voice_sim_minutes"): Decimal("0")},
            {("2026-12", "voice_sim_minutes"): []},
        )
        assert (
            ee_boundary.price_authoring_stage_credits(
                {
                    "stage": "build-environment",
                    "models": ["gemini-3.7-flash"],
                    "tokens_in": 1000,
                    "tokens_out": 200,
                }
            )
            is None
        )


def _rendered_length(criteria: str) -> int:
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    renderer = AgentEvaluator(rule_prompt=criteria, template_format="mustache")
    return len(renderer._render_prompt([], {}, []))


@pytest.mark.requires_ee
def test_the_pre_check_and_the_grading_agree_at_the_cap():
    from ee.evals.llm.agent_evaluator.context.budget import PER_MESSAGE_CHARS_CAP

    padding = _rendered_length("x") - 1
    at_cap = "x" * (PER_MESSAGE_CHARS_CAP - padding)
    assert _rendered_length(at_cap) == PER_MESSAGE_CHARS_CAP

    assert ee_boundary.agent_message_too_large(at_cap, {}, "mustache") is False
    assert ee_boundary.agent_message_too_large(at_cap + "x", {}, "mustache") is True


@pytest.mark.requires_ee
def test_the_pre_check_asks_the_function_that_fits_the_graded_message():
    from ee.evals.llm.agent_evaluator.context import first_message

    asked = []

    def refuse(**kwargs):
        asked.append(kwargs["prompt"])
        return SimpleNamespace(refused=True)

    with patch.object(first_message, "fit_first_message", refuse):
        assert ee_boundary.agent_message_too_large("short", {}, "mustache") is True
    assert len(asked) == 1 and "short" in asked[0]
