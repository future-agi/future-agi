"""Unit tests for run_billed_eval and standalone billing organization overrides."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sdk.utils import evaluations
from tfc.constants.api_calls import APICallStatusChoices


@pytest.fixture(autouse=True)
def _no_usage_events(monkeypatch):
    try:
        import ee.usage.services.config  # noqa: F401
    except ImportError:
        return
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", Mock(return_value=None)
    )


def _template() -> SimpleNamespace:
    return SimpleNamespace(
        id="template-id",
        name="Template",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
    )


def _engine_result() -> SimpleNamespace:
    return SimpleNamespace(
        data=None,
        failure=None,
        reason="ok",
        runtime=0.0,
        model_used=None,
        metrics=None,
        metadata=None,
        output_type="",
        value="Passed",
        cost={},
        token_usage={},
    )


@pytest.fixture
def usage_emit(monkeypatch) -> Mock:
    """Stub billing config, engine and cost log; return the usage-event emit mock."""
    pytest.importorskip("ee.usage.services.emitter")
    pytest.importorskip("ee.usage.schemas.events")
    emit_mock = Mock()
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get",
        Mock(
            return_value=SimpleNamespace(
                get_eval_per_run_fee=lambda: 0,
                calculate_ai_credits=lambda cost: 1,
            )
        ),
    )
    monkeypatch.setattr("ee.usage.services.emitter.emit", emit_mock)
    monkeypatch.setattr(evaluations, "_emit_jev_usage", Mock(return_value=False))
    monkeypatch.setattr(
        evaluations,
        "_log_and_deduct_cost_for_standalone_eval",
        Mock(return_value=None),
    )
    monkeypatch.setattr(
        "evaluations.engine.run_eval", Mock(return_value=_engine_result())
    )
    return emit_mock


@pytest.mark.unit
class TestRunBilledEval:
    def test_run_billed_eval_bills_given_organization(self, monkeypatch):
        recorded: dict = {}

        def fake_log(*args, **kwargs):
            recorded["args"] = args
            recorded["kwargs"] = kwargs
            return None

        def fake_run_eval(request):
            recorded["request"] = request
            return _engine_result()

        monkeypatch.setattr(
            evaluations, "_log_and_deduct_cost_for_standalone_eval", fake_log
        )
        monkeypatch.setattr("evaluations.engine.run_eval", fake_run_eval)

        organization = SimpleNamespace(id="org-id")
        result = evaluations.run_billed_eval(
            _template(),
            {},
            None,
            organization,
            None,
            None,
            reference_id="node-1",
            source="agent_playground",
            version_number=3,
        )

        assert recorded["args"][0] is None
        assert recorded["kwargs"]["organization"] is organization
        assert recorded["kwargs"]["reference_id"] == "node-1"
        assert recorded["kwargs"]["source"] == "agent_playground"
        assert recorded["request"].organization_id == "org-id"
        assert recorded["request"].version_number == 3
        assert result["value"] == "Passed"

    def test_run_eval_bills_the_given_organization(self, monkeypatch):
        recorded: dict = {}

        def fake_log(*args, **kwargs):
            recorded["args"] = args
            recorded["kwargs"] = kwargs
            return None

        def fake_run_eval(request):
            recorded["request"] = request
            return _engine_result()

        monkeypatch.setattr(
            evaluations, "_log_and_deduct_cost_for_standalone_eval", fake_log
        )
        monkeypatch.setattr("evaluations.engine.run_eval", fake_run_eval)

        org = SimpleNamespace(id="org-id")
        user = SimpleNamespace(
            id="user-id", organization=SimpleNamespace(id="home-org")
        )
        evaluations._run_eval(_template(), {}, None, user, None, organization=org)

        assert recorded["kwargs"]["organization"] is org
        assert recorded["kwargs"]["reference_id"] == "user-id"
        assert recorded["kwargs"]["source"] == "standalone_v2"
        assert recorded["request"].version_number is None

    def test_log_and_deduct_uses_organization_override(self, monkeypatch):
        pytest.importorskip("ee.usage.services.metering")

        deduct_mock = Mock(
            return_value=SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)
        )
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", deduct_mock
        )
        monkeypatch.setattr(evaluations, "raise_if_rate_limited", lambda row: None)
        monkeypatch.setattr(
            evaluations, "_get_api_call_type", lambda *a, **kw: "dataset_evaluation"
        )
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *a, **kw: SimpleNamespace(allowed=True),
        )

        org = SimpleNamespace(id="org-id")
        evaluations._log_and_deduct_cost_for_standalone_eval(
            None,
            _template(),
            False,
            {"output": "x"},
            organization=org,
            reference_id="node-1",
            source="agent_playground",
        )

        deduct_kwargs = deduct_mock.call_args.kwargs
        assert deduct_kwargs["organization"] is org
        assert deduct_kwargs["source"] == "agent_playground"
        assert deduct_kwargs["config"]["reference_id"] == "node-1"
        assert deduct_kwargs["config"]["source"] == "agent_playground"

    def test_usage_event_uses_given_organization_and_source(self, usage_emit):
        evaluations.run_billed_eval(
            _template(),
            {},
            None,
            SimpleNamespace(id="org-id"),
            None,
            None,
            reference_id="node-1",
            source="agent_playground",
        )

        assert usage_emit.call_count == 1
        event = usage_emit.call_args.args[0]
        assert event.org_id == "org-id"
        assert event.properties["source"] == "agent_playground"

    def test_run_eval_usage_event_keeps_standalone_source(self, usage_emit):
        evaluations._run_eval(
            _template(),
            {},
            None,
            SimpleNamespace(id="user-id"),
            None,
            organization=SimpleNamespace(id="user-org"),
        )

        assert usage_emit.call_count == 1
        event = usage_emit.call_args.args[0]
        assert event.org_id == "user-org"
        assert event.properties["source"] == "standalone_v2"
