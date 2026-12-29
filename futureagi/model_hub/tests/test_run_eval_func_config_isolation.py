"""`run_eval_func` must hand the evaluator set-up a copy of the caller's nested
settings; the fake records what it was built with."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import model_hub.views.utils.evals as evals_module
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = [pytest.mark.unit, pytest.mark.django_db, pytest.mark.requires_ee]


@pytest.fixture
def template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="config-isolation-judge",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "v1",
            "output": "Pass/Fail",
            "config": {},
        },
    )


@pytest.fixture
def fake_evaluator(monkeypatch):
    """Install a fresh evaluator fake per test so `seen` starts empty."""

    class FakeEvaluator:
        seen: list[dict] = []
        run_error: Exception | None = None

        def __init__(self, **kwargs):
            type(self).seen.append(dict(kwargs))

        def run(self, **_kwargs):
            if type(self).run_error is not None:
                raise type(self).run_error
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"input": "hello"},
                        "failure": None,
                        "reason": "ok",
                        "runtime": 0.01,
                        "model": "turing_large",
                        "metrics": None,
                        "metadata": None,
                    }
                ]
            )

    # run_eval_func looks the class up in its own module globals before the
    # registry, so the fake has to live there.
    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", FakeEvaluator)
    _install_run_eval_func_patches(monkeypatch)
    return FakeEvaluator


def _install_run_eval_func_patches(monkeypatch):
    # Everything around the evaluator set-up would bill or call out; the set-up itself stays real.
    from tfc.constants.api_calls import APICallStatusChoices

    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        return SimpleNamespace(
            log_id="log-001",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        _fake_log_and_deduct,
    )
    # Imported inside run_eval_func on every call, so patch the source module.
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "hello"},
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.format_output",
        lambda *_args, **_kwargs: 0.9,
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda template, run_kwargs, **_kw: (None, run_kwargs),
    )


@pytest.mark.parametrize(
    "nested",
    [
        pytest.param({}, id="empty-nested-config"),
        # run_eval_func pops `mapping` from the nested dict, so a copy taken
        # after that pop would still change the caller's dict.
        pytest.param({"mapping": {"k": "v"}}, id="nested-mapping"),
    ],
)
def test_run_eval_func_leaves_caller_config_untouched(
    nested, template, organization, workspace, fake_evaluator
):
    caller = {"config": nested, "run_config": {}}
    before = copy.deepcopy(caller)

    evals_module.run_eval_func(
        caller, {"input": "x"}, template, organization, workspace=workspace
    )

    assert caller == before
    assert len(fake_evaluator.seen) == 1
    assert fake_evaluator.seen[-1]["rule_prompt"] == "v1"


def test_run_eval_func_leaves_caller_config_untouched_on_error(
    template, organization, workspace, fake_evaluator
):
    fake_evaluator.run_error = RuntimeError("judge unavailable")
    caller = {"config": {}, "run_config": {}}
    before = copy.deepcopy(caller)

    with pytest.raises(RuntimeError, match="judge unavailable"):
        evals_module.run_eval_func(
            caller, {"input": "x"}, template, organization, workspace=workspace
        )

    assert caller == before
    # The set-up ran before the failure, so its writes had a chance to leak.
    assert len(fake_evaluator.seen) == 1


def test_run_eval_func_still_honours_text_stored_by_the_caller(
    template, organization, workspace, fake_evaluator
):
    caller = {"config": {"rule_prompt": "draft"}, "run_config": {}}
    before = copy.deepcopy(caller)

    evals_module.run_eval_func(
        caller, {"input": "x"}, template, organization, workspace=workspace
    )

    assert fake_evaluator.seen[-1]["rule_prompt"] == "draft"
    assert caller == before


def test_run_eval_func_does_not_record_trace_or_project_from_caller_config(
    template, organization, workspace, fake_evaluator, monkeypatch
):
    """The usage log's top-level ``trace_id`` and ``project_id`` join it to a
    span. A run through ``run_eval_func`` does not take them from the caller's
    runtime config; its other keys are still recorded."""
    from tfc.constants.api_calls import APICallStatusChoices

    logged_configs = []
    rows = []

    def _recording_log_and_deduct(organization, api_call_type, config=None, **_kw):
        logged_configs.append(copy.deepcopy(config))
        row = SimpleNamespace(
            log_id="log-002",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )
        rows.append(row)
        return row

    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        _recording_log_and_deduct,
    )
    caller = {
        "config": {},
        "run_config": {"temperature": 0},
        "trace_id": "11111111-1111-4111-8111-111111111111",
        "project_id": "22222222-2222-4222-8222-222222222222",
    }
    before = copy.deepcopy(caller)

    evals_module.run_eval_func(
        caller, {"input": "x"}, template, organization, workspace=workspace
    )

    assert len(logged_configs) == 1
    assert "trace_id" not in logged_configs[0]
    assert "project_id" not in logged_configs[0]
    assert logged_configs[0]["run_config"] == {"temperature": 0}

    [row] = rows
    assert row.status == APICallStatusChoices.SUCCESS.value
    saved = json.loads(row.config)
    assert "trace_id" not in saved
    assert "project_id" not in saved
    assert saved["run_config"] == {"temperature": 0}
    assert saved["reference_id"] == str(template.id)

    assert caller == before


def test_run_eval_func_records_its_own_fields_over_caller_keys(
    template, organization, workspace, fake_evaluator, monkeypatch
):
    """Keys ``run_eval_func`` builds itself (source, reference_id, mappings,
    required_keys, ...) are written over the caller's runtime config, so a
    caller key with the same name does not replace them. A caller's
    ``dataset_id`` and ``input_tokens`` are not recorded. Other caller keys
    are still recorded."""
    from tfc.constants.api_calls import APICallStatusChoices

    logged_configs = []
    rows = []

    def _recording_log_and_deduct(organization, api_call_type, config=None, **_kw):
        logged_configs.append(copy.deepcopy(config))
        row = SimpleNamespace(
            log_id="log-003",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )
        rows.append(row)
        return row

    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        _recording_log_and_deduct,
    )
    caller = {
        "config": {},
        "run_config": {"temperature": 0},
        "dataset_id": "33333333-3333-4333-8333-333333333333",
        "input_tokens": 987654,
        "source": "caller-source",
        "reference_id": "caller-reference",
        "is_futureagi_eval": "caller-flag",
        "mappings": {"input": "caller-mapping"},
        "required_keys": ["caller-key"],
        "error_localizer": "caller-value",
        "trace_id": "11111111-1111-4111-8111-111111111111",
        "project_id": "22222222-2222-4222-8222-222222222222",
        "custom_setting": "kept",
    }
    before = copy.deepcopy(caller)

    evals_module.run_eval_func(
        caller, {"input": "x"}, template, organization, workspace=workspace
    )

    [logged] = logged_configs
    assert logged["source"] == "eval_playground"
    assert logged["reference_id"] == str(template.id)
    assert isinstance(logged["is_futureagi_eval"], bool)
    assert logged["mappings"] == {"input": "x"}
    assert logged["required_keys"] == ["input"]
    assert logged["error_localizer"] is False
    assert "dataset_id" not in logged
    assert "input_tokens" not in logged
    assert "trace_id" not in logged
    assert "project_id" not in logged
    assert logged["custom_setting"] == "kept"
    assert logged["run_config"] == {"temperature": 0}

    [row] = rows
    assert row.status == APICallStatusChoices.SUCCESS.value
    saved = json.loads(row.config)
    assert saved["source"] == "eval_playground"
    assert saved["reference_id"] == str(template.id)
    assert "dataset_id" not in saved
    assert "input_tokens" not in saved
    assert "trace_id" not in saved
    assert "project_id" not in saved
    assert saved["custom_setting"] == "kept"

    assert caller == before


def test_a_run_refused_for_two_models_is_refused_before_anything_is_logged(
    template, organization, workspace, monkeypatch
):
    """The caller names a Jev model, the template and the run setting an
    ordinary one: the engine refuses the build, before the usage check, the
    row and any usage event."""
    from unittest.mock import patch

    from ee.decisions.errors import DecisionMappingError

    template.config = {**template.config, "model": "gpt-4o"}
    template.save(update_fields=["config"])
    with (
        patch("tfc.ee_gates._jev_denied_off_cloud", return_value=False),
        patch.object(evals_module, "log_and_deduct_cost_for_api_request") as logged,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        with pytest.raises(DecisionMappingError) as refused:
            evals_module.run_eval_func(
                config={"run_config": {"model": "gpt-4o"}},
                mappings={"input": "hello"},
                template=template,
                org=organization,
                model="jev-latest",
                workspace=workspace,
            )
    assert refused.value.code == "DECISION_MODEL_CONFLICT"
    logged.assert_not_called()
    emit.assert_not_called()


def test_a_run_is_logged_by_the_model_it_is_configured_with(
    template, organization, workspace, fake_evaluator, monkeypatch
):
    """The caller names a Jev model and the run setting an ordinary one, on a
    code evaluator, which is handed no model: the run is logged as the code
    check that it is billed as, and not as Jev."""
    template.config = {
        "eval_type_id": "CustomCodeEval",
        "code": "def evaluate(**kwargs):\n    return True\n",
        "output": "Pass/Fail",
    }
    template.save(update_fields=["config"])
    monkeypatch.setattr(evals_module, "CustomCodeEval", fake_evaluator, raising=False)
    seen = []
    logged = evals_module.log_and_deduct_cost_for_api_request

    def _record(organization, api_call_type, config=None, **kwargs):
        seen.append(api_call_type)
        return logged(organization, api_call_type, config=config, **kwargs)

    monkeypatch.setattr(evals_module, "log_and_deduct_cost_for_api_request", _record)

    evals_module.run_eval_func(
        config={"run_config": {"model": "gpt-4o"}},
        mappings={"input": "hello"},
        template=template,
        org=organization,
        model="jev-latest",
        workspace=workspace,
    )

    assert seen == ["code_evaluator"]
