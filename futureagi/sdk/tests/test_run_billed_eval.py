"""Unit tests for run_billed_eval and standalone billing organization overrides."""

from __future__ import annotations

import uuid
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
        assert event.properties["workspace_id"] == ""

    def test_usage_event_names_given_workspace(self, usage_emit):
        evaluations.run_billed_eval(
            _template(),
            {},
            None,
            SimpleNamespace(id="org-id"),
            SimpleNamespace(id="ws-42"),
            None,
            reference_id="node-1",
            source="agent_playground",
        )

        assert usage_emit.call_count == 1
        assert usage_emit.call_args.args[0].properties["workspace_id"] == "ws-42"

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

    def test_usage_event_of_a_background_evaluation_can_be_counted_once(
        self, usage_emit, monkeypatch
    ):
        monkeypatch.setattr(
            evaluations, "_claim_standalone_eval_charge", Mock(return_value=True)
        )

        def event_id(evaluation_id):
            evaluations._run_eval(
                _template(),
                {},
                None,
                SimpleNamespace(id="user-id"),
                None,
                organization=SimpleNamespace(id="user-org"),
                evaluation_id=evaluation_id,
            )
            return usage_emit.call_args.args[0].event_id

        stored, other = str(uuid.uuid4()), str(uuid.uuid4())
        first = event_id(stored)

        # The billing consumer reads only a UUID.
        assert str(uuid.UUID(first)) == first
        assert event_id(stored) == first
        assert event_id(other) != first
        assert event_id(None) != event_id(None)


PER_RUN_FEE = 0.0005
UNKNOWN_COST = {
    "total_cost": None,
    "prompt_cost": None,
    "completion_cost": None,
    "pricing_source": "unknown",
}


@pytest.fixture
def fee_billing(monkeypatch) -> Mock:
    """A billing config with a per-run fee; return the usage-event emit mock."""
    pytest.importorskip("ee.usage.services.emitter")
    pytest.importorskip("ee.usage.schemas.events")
    emit_mock = Mock()
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get",
        Mock(
            return_value=SimpleNamespace(
                get_eval_per_run_fee=lambda: PER_RUN_FEE,
                calculate_ai_credits=lambda usd: usd * 100,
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
    return emit_mock


def _assert_fee_only(event, *, flagged):
    assert event.amount == 1  # one run
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)
    if flagged:
        assert event.properties["pricing_source"] == "unknown"
    else:
        assert "pricing_source" not in event.properties


@pytest.mark.unit
class TestUnknownPriceFlag:
    @pytest.mark.parametrize(
        "cost, flagged",
        [(UNKNOWN_COST, True), ({}, False), ({"total_cost": None}, False)],
        ids=["unknown", "empty", "no-total"],
    )
    def test_run_billed_eval_flags_only_an_unknown_cost(
        self, monkeypatch, fee_billing, cost, flagged
    ):
        result = _engine_result()
        result.cost = dict(cost)
        monkeypatch.setattr("evaluations.engine.run_eval", Mock(return_value=result))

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

        fee_billing.assert_called_once()
        _assert_fee_only(fee_billing.call_args.args[0], flagged=flagged)

    @pytest.mark.parametrize(
        "cost, flagged",
        [(UNKNOWN_COST, True), ({}, False), ({"total_cost": None}, False)],
        ids=["unknown", "empty", "no-total"],
    )
    def test_run_protect_flags_only_an_unknown_cost(
        self, monkeypatch, fee_billing, cost, flagged
    ):
        pytest.importorskip("ee.protect.helper")
        template = SimpleNamespace(id="template-id", name="toxicity", config={})
        result = _engine_result()
        result.metadata = {
            "token_usage": {"prompt_tokens": 100, "completion_tokens": 20}
        }
        monkeypatch.setattr(
            evaluations.EvalTemplate,
            "no_workspace_objects",
            SimpleNamespace(get=lambda *_args, **_kwargs: template),
        )
        monkeypatch.setattr(
            evaluations,
            "_evaluation_organization",
            lambda _user: SimpleNamespace(id="org-id"),
        )
        monkeypatch.setattr(
            "evaluations.engine.version_switch.build_from_version_enabled",
            lambda: False,
        )
        monkeypatch.setattr("evaluations.engine.run_eval", Mock(return_value=result))
        monkeypatch.setattr(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            Mock(return_value=dict(cost)),
        )

        formatted = evaluations._run_protect(
            {"input": "text"},
            {},
            False,
            1,
            SimpleNamespace(id="user-id"),
            "sdk-eval-id",
        )

        assert formatted["eval_id"] == "sdk-eval-id"
        fee_billing.assert_called_once()
        _assert_fee_only(fee_billing.call_args.args[0], flagged=flagged)
