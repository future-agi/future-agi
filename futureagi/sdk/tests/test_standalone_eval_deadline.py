"""The legacy SDK guardrail has one budget and returns only complete verdicts."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentic_eval.core.llm import protect_deadline
from agentic_eval.core.llm.llm import LLM, GatewayDeadlineExceeded
from agentic_eval.core_evals.fi_utils.exceptions import UpstreamUnavailableError
from sdk.utils import evaluations as utils
from sdk.views import evaluations as views
from tfc.constants.api_calls import APICallStatusChoices
from tfc.utils.error_codes import get_error_message


@pytest.fixture
def clock(monkeypatch, settings):
    settings.SDK_EVAL_REQUEST_TIMEOUT_SECONDS = "10"
    settings.PROTECT_TIMEOUT_SECONDS = "6"
    clock = SimpleNamespace(now=100.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(views, "time", clock)
    monkeypatch.setattr(protect_deadline, "time", clock)
    return clock


@pytest.fixture
def post(monkeypatch, clock):
    """Exercise request validation, template ordering and the SDK result wrapper."""
    names = {3: "toxicity", 1: "pii", 2: "bias_detection"}
    org = SimpleNamespace(id="org")

    def template(*args, eval_id):
        return SimpleNamespace(
            id=eval_id,
            name=names[eval_id],
            config={
                "eval_type_id": "AgentEvaluator",
                "output": "Pass/Fail",
                "required_keys": ["input"],
            },
            choice_scores={},
            choices=[],
            pass_threshold=0.5,
            organization=None,
            workspace=None,
        )

    manager = views.EvalTemplate.no_workspace_objects
    rows = Mock()
    rows.values.return_value.annotate.return_value.values_list.return_value = [
        (key, 1) for key in names
    ]
    monkeypatch.setattr(manager, "filter", Mock(return_value=rows))
    monkeypatch.setattr(manager, "get", template)
    monkeypatch.setattr(
        "evaluations.engine.version_switch.build_from_version_enabled", lambda: False
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_response", lambda kind: None)
    monkeypatch.setattr(
        "tfc.middleware.workspace_context.get_current_organization", lambda: org
    )
    monkeypatch.setattr(views, "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(views, "track_mixpanel_event_in_background", Mock())
    monkeypatch.setattr(
        utils, "_log_and_deduct_cost_for_standalone_eval", Mock(return_value=None)
    )

    def send(ids=(3, 1, 2), *, flash=False):
        request = SimpleNamespace(
            method="POST",
            headers={},
            user=SimpleNamespace(id="user", organization=org),
            organization=org,
            workspace=None,
            data={
                "inputs": [{"input": "hello"}],
                "config": {str(key): {} for key in ids},
                "protect_flash": flash,
            },
        )
        return views.StandaloneEvalView().post(request)

    return send


def _assert_unavailable(response):
    assert response.status_code == 503, response.data
    expected = views.StandaloneEvalView._gm.custom_error_response(
        503,
        get_error_message("PROTECT_UPSTREAM_UNAVAILABLE"),
        code="service_unavailable",
    )
    assert response.data == expected.data
    assert response.data["code"] == "service_unavailable"
    assert "evaluations" not in response.data
    assert "completed_results" not in response.data


@pytest.mark.parametrize("ids", [(3, 1, 2), (3, 1)])
def test_slow_checks_discard_partial_and_late_final_verdicts(post, clock, ids):
    calls = []

    def slow_check(*args, deadline, **kwargs):
        calls.append((args[3], deadline.remaining()))
        clock.now += 5
        return {"output": "Passed"}

    with patch.object(views, "_run_protect", side_effect=slow_check):
        response = post(ids)

    _assert_unavailable(response)
    assert calls == [(3, 6), (1, 5)]
    assert views.track_mixpanel_event_in_background.call_count == 4


def test_setup_can_exhaust_the_request_before_any_check(post, clock):
    def slow_gate(kind):
        clock.now += 10

    with (
        patch("tfc.ee_gates.turing_oss_gate_response", slow_gate),
        patch.object(views, "_run_protect") as run,
    ):
        _assert_unavailable(post())
    run.assert_not_called()


def test_metering_delay_cannot_restart_the_clock(post, clock):
    row = Mock(config="{}")

    def slow_meter(*args, **kwargs):
        clock.now += 10
        return row

    with (
        patch.object(utils, "_log_and_deduct_cost_for_standalone_eval", slow_meter),
        patch("evaluations.engine.run_eval") as run,
    ):
        _assert_unavailable(post())
    run.assert_not_called()
    row.save.assert_called_once_with()
    assert row.status == APICallStatusChoices.ERROR.value
    assert json.loads(row.config)["output"]["output"] is None


@pytest.mark.parametrize(("budget", "status"), [(3, 503), (10, 500)])
def test_engine_timeout_depends_on_which_limit_applied(post, settings, budget, status):
    settings.SDK_EVAL_REQUEST_TIMEOUT_SECONDS = budget
    instance = Mock()
    instance.run_protect_runtime.side_effect = TimeoutError
    with (
        patch(
            "evaluations.engine.runner.create_eval_instance",
            return_value=(instance, None),
        ),
        patch("evaluations.engine.params._get_few_shot_examples", return_value=[]),
    ):
        response = post()
    assert response.status_code == status, response.data
    instance.run_protect_runtime.assert_called_once()
    assert protect_deadline.current_protect_deadline.get() is None


def test_ordered_success_preserves_the_complete_payload(post, clock):
    verdicts = [
        {"name": "toxicity", "output": "Passed"},
        {"name": "pii", "output": "Failed"},
        {"name": "bias_detection", "output": "Passed"},
    ]
    calls = []

    def check(*args, deadline, **kwargs):
        calls.append((args[3], deadline.remaining()))
        clock.now += 3
        return verdicts[len(calls) - 1]

    with patch.object(views, "_run_protect", side_effect=check):
        response = post()

    assert calls == [(3, 6), (1, 6), (2, 4)]
    assert response.status_code == 200, response.data
    assert response.data == {"status": True, "result": [{"evaluations": verdicts}]}


@pytest.mark.requires_ee
@pytest.mark.parametrize("flash", [False, True])
def test_request_deadline_reaches_the_gateway_after_setup(post, clock, flash):
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    calls = []

    def create_instance(*, model, eval_template, **kwargs):
        clock.now += 1
        evaluator = AgentEvaluator(
            rule_prompt=eval_template.name, model=model, output_type="Pass/Fail"
        )
        return evaluator, None

    def complete(payload, *, deadline_monotonic, **kwargs):
        calls.append(deadline_monotonic - clock.now)
        if len(calls) == 2:
            clock.now = deadline_monotonic
            raise GatewayDeadlineExceeded("synthetic timeout")
        clock.now += 4
        content = (
            "Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a"
            if flash
            else "<label>Passed</label>"
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=None,
        )

    with (
        patch("evaluations.engine.runner.create_eval_instance", create_instance),
        patch("evaluations.engine.params._get_few_shot_examples", return_value=[]),
        patch("ee.usage.services.config.BillingConfig.get", return_value=None),
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_try_gateway_completion", side_effect=complete),
    ):
        response = post(flash=flash)

    _assert_unavailable(response)
    assert calls == [5, 4]
    assert utils._log_and_deduct_cost_for_standalone_eval.call_count == 2
    assert protect_deadline.current_protect_deadline.get() is None


@pytest.mark.parametrize("raw", [None, "bad", "nan", "inf", "0", "-1", True])
def test_invalid_request_timeout_uses_safe_default(settings, raw):
    settings.SDK_EVAL_REQUEST_TIMEOUT_SECONDS = raw
    assert views._eval_request_timeout_seconds() == 240


def test_large_override_stays_below_the_proxy_timeout(settings):
    settings.SDK_EVAL_REQUEST_TIMEOUT_SECONDS = "3600"
    assert views._eval_request_timeout_seconds() == 270


@pytest.mark.parametrize("provider", ["protect", "protect_flash"])
def test_local_protect_timeout_uses_remaining_time_and_stops_retries(clock, provider):
    llm = LLM.__new__(LLM)
    llm.provider = provider
    llm.model_name = "toxicity"
    llm.is_judge = True
    llm.temperature = 0
    llm.max_tokens = 128
    llm.server_url = "https://example.invalid"
    llm.protect_urls = {"toxicity": llm.server_url}
    payload = {"model": "toxicity", "messages": []}
    deadline = protect_deadline.ProtectDeadline.for_check(clock.now + 3)

    def slow_post(*args, **kwargs):
        clock.now += 3
        raise TimeoutError

    with (
        protect_deadline.protect_deadline_scope(deadline),
        patch.object(llm, "_prepare_completion_payload", return_value=payload),
        patch.object(llm, "_managed_route_active", return_value=False),
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, "_should_fail_closed_on_cloud_gateway", return_value=False),
        patch("requests.post", side_effect=slow_post) as send,
        patch("agentic_eval.core.llm.llm.time.sleep") as sleep,
        patch.object(llm, "_handle_final_fallback") as fallback,
        pytest.raises(UpstreamUnavailableError),
    ):
        llm._get_completion_content([])

    send.assert_called_once()
    assert send.call_args.kwargs["timeout"] == ((3, 3) if provider == "protect" else 3)
    sleep.assert_not_called()
    fallback.assert_not_called()
    assert protect_deadline.current_protect_deadline.get() is None
