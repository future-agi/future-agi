"""What an SDK evaluation is limited, logged and billed as.

The endpoints, the engine, the evaluators and the cost rows are real. Only the
model gateway, the usage limiter and the event stream are stood in for.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from agentic_eval.core.llm.llm import LLM
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

V1_EVAL_URL = "/sdk/api/v1/eval/"
NEW_EVAL_URL = "/sdk/api/v1/new-eval/"

TOXICITY, TONE, IS_JSON = 992001, 992002, 992003


def _template(name, eval_id, eval_type_id, *, eval_type="agent", **config):
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        eval_id=eval_id,
        eval_type=eval_type,
        owner=OwnerChoices.SYSTEM.value,
        criteria="Judge {{input}}",
        choices=["Passed", "Failed"],
        config={
            "eval_type_id": eval_type_id,
            "required_keys": ["input"],
            "output": "Pass/Fail",
            "rule_prompt": "Judge {{input}}",
            **config,
        },
    )
    # Saving fills in the test's organization; a built-in template has none.
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    return template


@pytest.fixture
def toxicity():
    return _template("toxicity", TOXICITY, "AgentEvaluator")


@pytest.fixture
def tone():
    return _template("tone", TONE, "AgentEvaluator")


@pytest.fixture
def is_json():
    """A built-in code check: it runs in the process and calls no model."""
    return _template(
        "is_json",
        IS_JSON,
        "IsJson",
        eval_type="code",
        required_keys=["text"],
        function_eval=True,
        config={},
    )


@pytest.fixture
def sdk(api_client, organization, user, workspace, monkeypatch):
    from accounts.models import OrgApiKey
    from ee.usage.models.usage import APICallLog
    from ee.usage.utils.usage_entries import create_usage_entries

    create_usage_entries()
    key, _ = OrgApiKey.objects.get_or_create(
        organization=organization,
        user=user,
        defaults={
            "workspace": workspace,
            "api_key": f"synthetic_key_{uuid.uuid4().hex[:8]}",
            "secret_key": f"synthetic_secret_{uuid.uuid4().hex[:8]}",
            "name": "Synthetic key",
            "enabled": True,
            "type": "user",
        },
    )
    api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_for_template", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_response", lambda *_a, **_kw: None
    )
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_a, **_kw: None)
    monkeypatch.setattr("tfc.capabilities.service.is_configured", lambda: False)
    monkeypatch.setattr(
        "sdk.views.evaluations.track_mixpanel_event_in_background",
        lambda *_a, **_kw: None,
    )
    # Few-shot retrieval reads ClickHouse and closes every Django connection,
    # which would drop the test's transaction.
    monkeypatch.setattr(
        "evaluations.engine.params._get_few_shot_examples", lambda *_a, **_kw: []
    )

    events, checked, gateway_models = [], [], []

    def allow(_org_id, event_type, *_a, **_kw):
        checked.append(event_type)
        return SimpleNamespace(allowed=True, reason="")

    def gateway(payload, **_kwargs):
        gateway_models.append(payload["model"])
        content = (
            "Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a"
            if payload["model"] == "protect_flash"
            else "<label>Passed</label><explanation>Fine.</explanation>"
        )
        message = SimpleNamespace(content=content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    monkeypatch.setattr("ee.usage.services.metering.check_usage", allow)
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    with (
        patch.object(LLM, "_init_client", return_value=None),
        patch.object(LLM, "_try_gateway_completion", side_effect=gateway),
    ):
        yield SimpleNamespace(
            post=lambda url, body: api_client.post(url, body, format="json"),
            events=events,
            checked=checked,
            gateway_models=gateway_models,
            organization=organization,
            workspace=workspace,
            user=user,
            logged=lambda: [
                (row.api_call_type.name, row.status)
                for row in APICallLog.no_workspace_objects.filter(
                    organization=organization
                ).order_by("created_at")
            ],
        )


def _guard(sdk, *eval_ids, text="{}", **body):
    return sdk.post(
        V1_EVAL_URL,
        {
            "inputs": [{"input": text}],
            "config": {str(eval_id): {} for eval_id in eval_ids},
            **body,
        },
    )


def _billed(sdk):
    return [(event.event_type, event.amount) for event in sdk.events]


@pytest.mark.parametrize("protect_flash", [False, True])
def test_a_code_check_run_as_a_guardrail_is_one_code_check(sdk, is_json, protect_flash):
    response = _guard(sdk, IS_JSON, protect_flash=protect_flash)

    assert response.status_code == 200, response.content
    assert response.json()["result"][0]["evaluations"][0]["output"] == "Passed"
    assert sdk.gateway_models == []
    assert _billed(sdk) == [("code_evaluator", 1)]
    assert sdk.events[0].org_id == str(sdk.organization.id)
    assert sdk.events[0].properties["count_is_runs"] is True
    assert sdk.checked == ["code_evaluator"]
    assert sdk.logged() == [("code_evaluator", "success")]


@pytest.mark.parametrize(
    ("protect_flash", "event_type"),
    [(False, "protect_evaluator"), (True, "protect_flash_evaluator")],
)
def test_a_protect_rule_run_as_a_guardrail_is_one_protect_check(
    sdk, toxicity, protect_flash, event_type
):
    response = _guard(sdk, TOXICITY, protect_flash=protect_flash)

    assert response.status_code == 200, response.content
    assert len(sdk.gateway_models) == 1
    assert _billed(sdk) == [(event_type, 1)]
    assert sdk.checked == [event_type]
    assert sdk.logged() == [(event_type, "success")]


def test_a_guardrail_whose_charge_is_lost_answers_and_leaves_a_trace(
    sdk, toxicity, monkeypatch
):
    def down(_event):
        raise RuntimeError("stream down")

    monkeypatch.setattr("ee.usage.services.emitter.emit", down)
    with capture_logs() as logs:
        response = _guard(sdk, TOXICITY)

    assert response.status_code == 200, response.content
    [lost] = [e for e in logs if e["event"] == "eval_usage_emit_failed"]
    assert lost["template_id"] == str(toxicity.id)


@pytest.mark.parametrize("order", [(TOXICITY, TONE), (TONE, TOXICITY)])
def test_an_unsupported_rule_refuses_the_request_before_any_rule_is_billed(
    sdk, toxicity, tone, order
):
    response = _guard(sdk, *order)

    assert response.status_code == 400, response.content
    assert "Unsupported Protect rule: tone" in response.json()["message"]
    assert sdk.gateway_models == []
    assert _billed(sdk) == []
    assert sdk.logged() == []


def test_a_code_check_beside_a_protect_rule_is_not_refused(sdk, toxicity, is_json):
    response = _guard(sdk, TOXICITY, IS_JSON)

    assert response.status_code == 200, response.content
    assert sorted(_billed(sdk)) == [("code_evaluator", 1), ("protect_evaluator", 1)]


def test_protect_flash_runs_any_rule_of_a_request_with_several(sdk, toxicity, tone):
    response = _guard(sdk, TOXICITY, TONE, protect_flash=True)

    assert response.status_code == 200, response.content
    assert _billed(sdk) == [("protect_flash_evaluator", 1)] * 2


@pytest.mark.parametrize(
    ("body", "template_model", "ran", "event_type"),
    [
        ({"model": "protect"}, None, "protect_toxicity", "protect_evaluator"),
        ({"model": "protect_toxicity"}, None, "protect_toxicity", "protect_evaluator"),
        (
            {"config": {"run_config": {"model": "protect"}}},
            None,
            "protect_toxicity",
            "protect_evaluator",
        ),
        ({}, "protect", "protect_toxicity", "protect_evaluator"),
        ({}, "protect_flash", "protect_flash", "protect_flash_evaluator"),
    ],
    ids=["model", "metric-alias", "run-setting", "template-model", "template-flash"],
)
def test_a_protect_model_is_a_protect_check_however_it_is_chosen(
    sdk, toxicity, body, template_model, ran, event_type
):
    if template_model:
        toxicity.config = {**toxicity.config, "model": template_model}
        EvalTemplate.no_workspace_objects.filter(pk=toxicity.pk).update(
            config=toxicity.config
        )

    response = sdk.post(
        NEW_EVAL_URL, {"eval_name": "toxicity", "inputs": {"input": "hello"}, **body}
    )

    assert response.status_code == 200, response.content
    assert sdk.gateway_models == [ran]
    assert _billed(sdk) == [(event_type, 1)]
    assert sdk.checked == [event_type]
    assert sdk.logged() == [(event_type, "success")]


@pytest.mark.parametrize("inputs", ["hello", ["hello", "bye"]], ids=["one", "batch"])
@pytest.mark.parametrize("model", ["protect", "protect_toxicity"])
@pytest.mark.parametrize("run_config", ["x", ["x"], 5])
def test_a_run_setting_that_is_not_an_object_is_refused_and_not_billed(
    sdk, toxicity, run_config, model, inputs
):
    response = sdk.post(
        NEW_EVAL_URL,
        {
            "eval_name": "toxicity",
            "inputs": {"input": inputs},
            "model": model,
            "config": {"run_config": run_config},
        },
    )

    assert response.status_code == 400, response.content
    assert sdk.gateway_models == []
    assert _billed(sdk) == []
    assert sdk.logged() == [("protect_evaluator", "error")]


def _finished_run():
    return SimpleNamespace(
        data={},
        failure=False,
        reason="ok",
        runtime=1,
        model_used=None,
        metrics=None,
        metadata=None,
        output_type="Pass/Fail",
        value="Passed",
        cost={},
        token_usage={},
        evaluator=SimpleNamespace(),
    )


def _run_judge(sdk, template, model, inputs=None, eval_config=None):
    """One standalone run whose engine is stood in for by a finished run."""
    from sdk.utils.evaluations import _run_eval

    with patch("evaluations.engine.run_eval", return_value=_finished_run()):
        _run_eval(
            template,
            {"input": "hello", **(inputs or {})},
            model,
            sdk.user,
            sdk.workspace,
            eval_config,
            organization=sdk.organization,
        )


def test_a_protect_rule_run_on_a_judge_model_stays_a_judge_run(sdk, toxicity):
    _run_judge(sdk, toxicity, "turing_large")

    assert _billed(sdk) == [("turing_large_evaluator", 1)]
    assert sdk.checked == ["turing_large_evaluator"]


def test_a_run_setting_that_replaces_protect_with_a_judge_is_a_judge_run(sdk, toxicity):
    _run_judge(
        sdk,
        toxicity,
        "protect",
        eval_config={"params": {"run_config": {"model": "turing_small"}}},
    )

    assert _billed(sdk) == [("turing_small_evaluator", 1)]
    assert sdk.checked == ["turing_small_evaluator"]
    assert sdk.logged() == [("turing_small_evaluator", "success")]


def test_an_input_called_call_type_does_not_make_a_judge_run_a_protect_check(sdk):
    judge = _template("my-judge", 992010, "CustomPromptEvaluator", eval_type="llm")
    _run_judge(sdk, judge, "turing_large", {"call_type": "protect"})

    assert _billed(sdk) == [("turing_large_evaluator", 1)]
    assert sdk.checked == ["turing_large_evaluator"]


def test_a_decision_model_keeps_its_own_label_whatever_the_inputs_say(sdk, toxicity):
    _run_judge(sdk, toxicity, "jev-latest", {"call_type": "protect"})

    assert sdk.checked == ["jev_evaluator"]


@pytest.mark.parametrize("name", ["exact_match", "bleu", "isjson"])
@pytest.mark.parametrize(
    ("eval_type_id", "eval_type"),
    [("AgentEvaluator", "agent"), ("CustomPromptEvaluator", "llm")],
)
def test_a_judge_named_like_a_code_check_is_a_judge_run(
    sdk, name, eval_type_id, eval_type
):
    judge = _template(name, 992011, eval_type_id, eval_type=eval_type)
    _run_judge(sdk, judge, "turing_large")

    assert _billed(sdk) == [("turing_large_evaluator", 1)]
    assert sdk.events[0].properties["unit"] == "run"


def test_a_code_check_is_known_by_its_type_under_any_name(sdk):
    check = _template(
        "my-check",
        992012,
        "CustomCodeEval",
        eval_type="llm",
        code="def evaluate(**kwargs):\n    return True\n",
    )
    _run_judge(sdk, check, None)

    assert _billed(sdk) == [("code_evaluator", 1)]
    assert sdk.events[0].properties["unit"] == "check"
