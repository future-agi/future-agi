"""Tests for working-copy evaluation execution and detail unsaved-changes detection.

Test organization:
- Sections 1-7 are failing-first tests that verify the working-copy contract
  end-to-end across engine, runner, playground, usage, and detail endpoints.
- Section 8 contains baseline/regression guards (including the default
  use_working_copy=False control and unpatched-resolver live-row guards that
  protect working-copy grading once version resolution returns active versions).
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rest_framework import status

from evaluations.engine import instance as instance_module
from evaluations.engine.instance import create_eval_instance
from evaluations.engine.runner import EvalRequest, run_eval
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import (
    SAVE_ADDED_MODEL_KEY,
    differing_graded_fields,
)
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.utils import evals as evals_module
from model_hub.views.utils.evals import run_eval_func
from tfc.constants.api_calls import APICallStatusChoices


class _CapturingEvaluator:
    """Stub evaluator that captures constructor kwargs and returns a deterministic pass."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.cost = {"total_cost": 0.0}
        self.token_usage = {}

    def run(self, **run_kwargs):
        self.last_run_kwargs = run_kwargs
        return SimpleNamespace(
            eval_results=[
                {
                    "data": {"result": "Passed"},
                    "failure": False,
                    "reason": "ok",
                    "runtime": 0.01,
                    "model": self.kwargs.get("model", "turing_large"),
                    "metrics": [{"id": "score", "value": 1.0}],
                    "metadata": {},
                }
            ]
        )


def _create_llm_template(
    organization,
    workspace,
    *,
    name="working-copy-llm-eval",
    criteria="Working copy criteria for {{input}}",
    model="gpt-4o",
    pass_threshold=0.8,
    choice_scores=None,
    config_extra=None,
):
    cfg = {
        "output": "Pass/Fail",
        "eval_type_id": "CustomPromptEvaluator",
        "required_keys": ["input"],
        "template_format": "mustache",
        "rule_prompt": criteria,
    }
    if config_extra:
        cfg.update(config_extra)
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        criteria=criteria,
        model=model,
        description="Initial description",
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=pass_threshold,
        choice_scores=choice_scores,
        config=cfg,
    )


def _create_default_version(
    template,
    user,
    organization,
    workspace,
    *,
    criteria="Saved V1 criteria for {{input}}",
    model="turing_large",
    pass_threshold=0.5,
    choice_scores=None,
    config_snapshot=None,
):
    if config_snapshot is None:
        config_snapshot = {
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
            "template_format": "mustache",
            "rule_prompt": criteria,
        }
    return EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[{"role": "user", "name": "eval_prompt", "content": criteria}],
        config_snapshot=config_snapshot,
        criteria=criteria,
        model=model,
        pass_threshold=pass_threshold,
        choice_scores=choice_scores,
        output_type_normalized=template.output_type_normalized,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )


def _patch_metering_and_side_effects(monkeypatch, captured_configs, log_id="log-wc-1"):
    """Capture APICallLog source_config without requiring external services."""

    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        captured_configs.append(dict(config) if config else {})
        return SimpleNamespace(
            log_id=log_id,
            config=json.dumps(config or {}, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        _fake_log_and_deduct,
    )
    try:
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
        )
    except ImportError:
        pass
    monkeypatch.setattr(
        "model_hub.views.utils.evals.GroundTruthService.inject_context",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.GroundTruthService.resolve_preview_examples",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "sample"},
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.format_output",
        lambda *_args, **_kwargs: "Passed",
    )


def _make_resolve_spy(calls: list):
    def _spy(*args, **kwargs):
        calls.append((args, kwargs))
        return None

    return _spy


# =============================================================================
# 1. Failing-first: Engine create_eval_instance(use_working_copy=...)
# =============================================================================


@pytest.mark.django_db
class TestCreateEvalInstanceWorkingCopy:
    def test_use_working_copy_skips_resolve_version_and_uses_live_row(
        self, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            criteria="Edited working copy criteria {{input}}",
            model="gpt-4o",
            pass_threshold=0.9,
        )
        v1 = _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Saved V1 criteria {{input}}",
            model="turing_large",
            pass_threshold=0.3,
        )

        # Simulate a live resolver that returns V1.
        resolve_calls = []

        def _spy_resolve(eval_template, version_number=None, org=None):
            resolve_calls.append((eval_template.id, version_number))
            return v1

        monkeypatch.setattr(instance_module, "resolve_version", _spy_resolve)

        eval_inst, _criteria = create_eval_instance(
            eval_class=_CapturingEvaluator,
            eval_template=template,
            config={},
            model="turing_small",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            use_working_copy=True,
        )

        assert resolve_calls == []
        assert (
            eval_inst.kwargs["rule_prompt"] == "Edited working copy criteria {{input}}"
        )
        assert eval_inst.kwargs["model"] == "turing_small"
        assert eval_inst.kwargs["pass_threshold"] == 0.9

    def test_use_working_copy_with_version_number_raises_value_error(
        self, organization, workspace
    ):
        template = _create_llm_template(organization, workspace)

        with pytest.raises(ValueError, match="version_number"):
            create_eval_instance(
                eval_class=_CapturingEvaluator,
                eval_template=template,
                config={},
                version_number=1,
                use_working_copy=True,
            )


# =============================================================================
# 2. Failing-first: Engine EvalRequest / run_eval(use_working_copy=...)
# =============================================================================


@pytest.mark.django_db
class TestRunEvalWorkingCopy:
    def test_run_eval_forwards_use_working_copy_to_create_eval_instance(
        self, monkeypatch, organization, workspace
    ):
        template = _create_llm_template(organization, workspace)
        captured = {}

        def _fake_create_eval_instance(**kwargs):
            captured.update(kwargs)
            return _CapturingEvaluator(), template.criteria

        monkeypatch.setattr(
            "evaluations.engine.runner.get_eval_class",
            lambda _eval_type_id: _CapturingEvaluator,
        )
        monkeypatch.setattr(
            "evaluations.engine.runner.create_eval_instance",
            _fake_create_eval_instance,
        )

        req = EvalRequest(
            eval_template=template,
            inputs={"input": "hello"},
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            use_working_copy=True,
            skip_params_preparation=True,
        )
        run_eval(req)

        assert captured["use_working_copy"] is True

    def test_eval_request_default_use_working_copy_is_false(
        self, organization, workspace
    ):
        template = _create_llm_template(organization, workspace)
        req = EvalRequest(eval_template=template, inputs={"input": "hello"})
        assert req.use_working_copy is False

    def test_eval_request_rejects_use_working_copy_with_version_number(
        self, organization, workspace
    ):
        template = _create_llm_template(organization, workspace)
        with pytest.raises(ValueError, match="version_number"):
            EvalRequest(
                eval_template=template,
                inputs={"input": "hello"},
                version_number=1,
                use_working_copy=True,
            )


# =============================================================================
# 3. Failing-first: EvaluationRunner(use_working_copy=...)
# =============================================================================


@pytest.mark.django_db
class TestEvaluationRunnerWorkingCopy:
    def test_runner_rejects_use_working_copy_with_version_number(self):
        with pytest.raises(ValueError, match="version_number"):
            EvaluationRunner(
                "CustomPromptEvaluator",
                format_output=True,
                version_number=1,
                use_working_copy=True,
            )

    def test_runner_effective_config_ignores_version_snapshot_when_working_copy(
        self, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            criteria="Working copy prompt {{input}}",
            config_extra={"check_internet": True},
        )
        v1 = _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Saved V1 prompt {{input}}",
            config_snapshot={
                "output": "Pass/Fail",
                "eval_type_id": "CustomPromptEvaluator",
                "required_keys": ["input"],
                "rule_prompt": "Saved V1 prompt {{input}}",
                "check_internet": False,
            },
        )
        runner = EvaluationRunner(
            "CustomPromptEvaluator",
            format_output=True,
            use_working_copy=True,
        )
        runner.eval_template = template
        runner._resolved_version = v1

        effective = runner._get_effective_eval_config()

        assert effective["rule_prompt"] == "Working copy prompt {{input}}"
        assert effective["check_internet"] is True

    def test_runner_create_eval_instance_forwards_use_working_copy(
        self, monkeypatch, organization, workspace
    ):
        template = _create_llm_template(organization, workspace)
        captured = {}

        def _fake_create(**kwargs):
            captured.update(kwargs)
            return _CapturingEvaluator(), template.criteria

        monkeypatch.setattr(instance_module, "create_eval_instance", _fake_create)

        runner = EvaluationRunner(
            "CustomPromptEvaluator",
            format_output=True,
            organization_id=organization.id,
            workspace_id=workspace.id,
            use_working_copy=True,
        )
        runner.eval_template = template
        runner._create_eval_instance(config={}, eval_class=_CapturingEvaluator)

        assert captured["use_working_copy"] is True


# =============================================================================
# 4. Failing-first: run_eval_func working-copy stamping & response indicator
# =============================================================================


@pytest.mark.django_db
class TestRunEvalFuncWorkingCopy:
    def test_use_working_copy_stamps_working_copy_not_default_and_sets_response_flag(
        self, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(organization, workspace)
        _create_default_version(template, user, organization, workspace)
        captured_configs: list[dict] = []
        _patch_metering_and_side_effects(monkeypatch, captured_configs)

        resolve_calls: list = []
        monkeypatch.setattr(
            instance_module,
            "resolve_version",
            _make_resolve_spy(resolve_calls),
        )
        monkeypatch.setattr(
            evals_module,
            "CustomPromptEvaluator",
            _CapturingEvaluator,
            raising=False,
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _CapturingEvaluator,
        )

        result = run_eval_func(
            {"config": {}, "params": {}},
            {"input": "hello"},
            template,
            organization,
            model="turing_large",
            workspace=workspace,
            source="eval_playground",
            use_working_copy=True,
        )

        assert result["ran_working_copy"] is True
        assert resolve_calls == []
        assert len(captured_configs) == 1
        stamped = captured_configs[0]
        assert stamped["working_copy"] is True
        assert stamped["version_id"] is None
        assert stamped["version_number"] is None

    def test_use_working_copy_sets_response_flag_when_metering_absent(
        self, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(organization, workspace)
        _create_default_version(template, user, organization, workspace)
        _patch_metering_and_side_effects(monkeypatch, [])
        monkeypatch.setattr(evals_module, "log_and_deduct_cost_for_api_request", None)
        monkeypatch.setattr(
            evals_module,
            "CustomPromptEvaluator",
            _CapturingEvaluator,
            raising=False,
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _CapturingEvaluator,
        )

        result = run_eval_func(
            {"config": {}, "params": {}},
            {"input": "hello"},
            template,
            organization,
            model="turing_large",
            workspace=workspace,
            source="eval_playground",
            use_working_copy=True,
        )

        assert result["ran_working_copy"] is True

    def test_default_run_eval_func_stamps_default_version_and_sets_flag_false(
        self, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(organization, workspace)
        v1 = _create_default_version(template, user, organization, workspace)
        captured_configs: list[dict] = []
        _patch_metering_and_side_effects(monkeypatch, captured_configs)
        monkeypatch.setattr(
            evals_module,
            "CustomPromptEvaluator",
            _CapturingEvaluator,
            raising=False,
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _CapturingEvaluator,
        )

        result = run_eval_func(
            {"config": {}, "params": {}},
            {"input": "hello"},
            template,
            organization,
            model="turing_large",
            workspace=workspace,
            source="eval_playground",
        )

        assert result["ran_working_copy"] is False
        assert len(captured_configs) == 1
        stamped = captured_configs[0]
        assert stamped.get("working_copy") is not True
        assert stamped["version_id"] == str(v1.id)
        assert stamped["version_number"] == v1.version_number

    def test_run_eval_func_rejects_use_working_copy_with_resolved_version(
        self, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(organization, workspace)
        v1 = _create_default_version(template, user, organization, workspace)
        captured_configs: list[dict] = []
        _patch_metering_and_side_effects(monkeypatch, captured_configs)

        with pytest.raises(ValueError, match="resolved_version"):
            run_eval_func(
                {"config": {}, "params": {}},
                {"input": "hello"},
                template,
                organization,
                model="turing_large",
                workspace=workspace,
                use_working_copy=True,
                resolved_version=v1,
            )

        assert captured_configs == []


# =============================================================================
# 5. Failing-first: POST /model-hub/eval-playground/ API view & serializer
# =============================================================================


@pytest.mark.django_db
class TestEvalPlaygroundAPIWorkingCopy:
    URL = "/model-hub/eval-playground/"

    def test_playground_post_with_use_working_copy_true(
        self, auth_client, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(organization, workspace)
        _create_default_version(template, user, organization, workspace)
        captured_configs: list[dict] = []
        _patch_metering_and_side_effects(monkeypatch, captured_configs)
        monkeypatch.setattr(
            "tfc.ee_gates.ee_model_gate_for_template",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            evals_module,
            "CustomPromptEvaluator",
            _CapturingEvaluator,
            raising=False,
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _CapturingEvaluator,
        )
        resolve_calls: list = []
        monkeypatch.setattr(
            instance_module,
            "resolve_version",
            _make_resolve_spy(resolve_calls),
        )

        response = auth_client.post(
            self.URL,
            {
                "template_id": str(template.id),
                "model": "turing_large",
                "mapping": {"input": "hello"},
                "config": {},
                "use_working_copy": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["ran_working_copy"] is True
        assert resolve_calls == []
        assert captured_configs[0]["working_copy"] is True
        assert captured_configs[0]["version_id"] is None
        assert captured_configs[0]["version_number"] is None

    def test_playground_post_default_omitted_uses_saved_version(
        self, auth_client, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(organization, workspace)
        v1 = _create_default_version(template, user, organization, workspace)
        captured_configs: list[dict] = []
        _patch_metering_and_side_effects(monkeypatch, captured_configs)
        monkeypatch.setattr(
            "tfc.ee_gates.ee_model_gate_for_template",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            evals_module,
            "CustomPromptEvaluator",
            _CapturingEvaluator,
            raising=False,
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _CapturingEvaluator,
        )

        response = auth_client.post(
            self.URL,
            {
                "template_id": str(template.id),
                "model": "turing_large",
                "mapping": {"input": "hello"},
                "config": {},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["ran_working_copy"] is False
        assert captured_configs[0].get("working_copy") is not True
        assert captured_configs[0]["version_id"] == str(v1.id)
        assert captured_configs[0]["version_number"] == v1.version_number

    def test_playground_post_rejects_version_number_as_unknown_field(
        self, auth_client, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(organization, workspace)
        _create_default_version(template, user, organization, workspace)
        monkeypatch.setattr(
            "tfc.ee_gates.ee_model_gate_for_template",
            lambda *_a, **_kw: None,
        )

        response = auth_client.post(
            self.URL,
            {
                "template_id": str(template.id),
                "model": "turing_large",
                "mapping": {"input": "hello"},
                "config": {},
                "version_number": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "version_number" in json.dumps(response.data)


# =============================================================================
# 6. Failing-first: GET /model-hub/eval-templates/<id>/detail/ has_unsaved_changes
# =============================================================================


@pytest.mark.django_db
class TestEvalTemplateDetailHasUnsavedChanges:
    def _detail_url(self, template_id):
        return f"/model-hub/eval-templates/{template_id}/detail/"

    def test_false_when_row_matches_default_version(
        self, auth_client, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            criteria="Check {{input}}",
            model="turing_large",
            pass_threshold=0.5,
        )
        _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Check {{input}}",
            model="turing_large",
            pass_threshold=0.5,
            config_snapshot=dict(template.config),
        )

        response = auth_client.get(self._detail_url(template.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["has_unsaved_changes"] is False

    def test_false_when_only_save_added_model_key_differs(
        self, auth_client, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            criteria="Check {{input}}",
            model="turing_large",
            pass_threshold=0.5,
        )
        assert "model" not in template.config
        snapshot_with_model = {**template.config, "model": "turing_large"}
        v1 = _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Check {{input}}",
            model="turing_large",
            pass_threshold=0.5,
            config_snapshot=snapshot_with_model,
        )
        assert differing_graded_fields(template, v1) == [SAVE_ADDED_MODEL_KEY]

        response = auth_client.get(self._detail_url(template.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["has_unsaved_changes"] is False

    @pytest.mark.parametrize(
        "field_mutation",
        [
            {"criteria": "Updated working copy criteria {{input}}"},
            {"model": "gpt-4o"},
            {"pass_threshold": 0.9},
            {"choice_scores": {"Good": 0.8, "Bad": 0.2}},
            {"config_key": ("check_internet", True)},
        ],
    )
    def test_true_when_graded_field_differs_from_default_version(
        self, auth_client, organization, workspace, user, field_mutation
    ):
        initial_choice_scores = (
            {"Good": 1.0, "Bad": 0.0} if "choice_scores" in field_mutation else None
        )
        template = _create_llm_template(
            organization,
            workspace,
            criteria="Original criteria {{input}}",
            model="turing_large",
            pass_threshold=0.5,
            choice_scores=initial_choice_scores,
        )
        _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Original criteria {{input}}",
            model="turing_large",
            pass_threshold=0.5,
            choice_scores=initial_choice_scores,
            config_snapshot=dict(template.config),
        )

        if "config_key" in field_mutation:
            k, v = field_mutation["config_key"]
            template.config = {**template.config, k: v}
        else:
            for k, v in field_mutation.items():
                setattr(template, k, v)
        template.save()

        response = auth_client.get(self._detail_url(template.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["has_unsaved_changes"] is True

    def test_true_for_code_eval_when_code_differs_from_default_version(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="code-unsaved-check",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="code",
            criteria="Code eval",
            visible_ui=True,
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
            config={
                "code": "def evaluate(output=None, **kwargs):\n    return True\n",
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "required_keys": ["output"],
            },
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model="",
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        # Clean initially
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["result"]["has_unsaved_changes"] is False

        # Modify code on working copy
        template.config = {
            **template.config,
            "code": "def evaluate(output=None, **kwargs):\n    return False\n",
        }
        template.save()
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["result"]["has_unsaved_changes"] is True

    def test_false_when_only_non_graded_metadata_differs(
        self, auth_client, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            criteria="Original criteria {{input}}",
            model="turing_large",
            pass_threshold=0.5,
        )
        _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Original criteria {{input}}",
            model="turing_large",
            pass_threshold=0.5,
            config_snapshot=dict(template.config),
        )

        template.name = "renamed-metadata-only"
        template.description = "Updated description only"
        template.eval_tags = ["llm", "custom-tag"]
        template.error_localizer_enabled = True
        template.save()

        response = auth_client.get(self._detail_url(template.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["has_unsaved_changes"] is False

    def test_false_for_system_template(self, auth_client):
        system_template = EvalTemplate.no_workspace_objects.create(
            name="system-unsaved-check",
            organization=None,
            workspace=None,
            owner=OwnerChoices.SYSTEM.value,
            config={"output": "score"},
            eval_tags=["llm"],
            visible_ui=True,
        )

        response = auth_client.get(self._detail_url(system_template.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["has_unsaved_changes"] is False

    def test_false_for_composite_template(
        self, auth_client, organization, workspace, user
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name="composite-unsaved-check",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            aggregation_enabled=True,
            aggregation_function="weighted_avg",
            criteria="Working copy description",
            config={"aggregation_function": "weighted_avg"},
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"aggregation_function": "mean", "children": []},
            criteria="Old V1 description",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.get(self._detail_url(composite.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["has_unsaved_changes"] is False

    def test_false_for_unversioned_template(self, auth_client, organization, workspace):
        draft = _create_llm_template(
            organization, workspace, name="unversioned-draft-eval"
        )

        response = auth_client.get(self._detail_url(draft.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["has_unsaved_changes"] is False

    def test_lifecycle_edit_save_restore_and_set_default_flip_flag(
        self, auth_client, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            name="lifecycle-unsaved-eval",
            criteria="V1 criteria {{input}}",
            model="turing_large",
            pass_threshold=0.5,
        )
        v1 = _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="V1 criteria {{input}}",
            model="turing_large",
            pass_threshold=0.5,
            config_snapshot=dict(template.config),
        )

        # Clean initially
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.data["result"]["has_unsaved_changes"] is False

        # Edit graded field on row -> unsaved changes
        template.criteria = "V2 draft criteria {{input}}"
        template.config = {**template.config, "rule_prompt": template.criteria}
        template.save()
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.data["result"]["has_unsaved_changes"] is True

        # Save new version -> aligned again
        save_resp = auth_client.post(
            f"/model-hub/eval-templates/{template.id}/versions/create/",
            {
                "criteria": template.criteria,
                "model": template.model,
                "config_snapshot": {**template.config, "model": template.model},
            },
            format="json",
        )
        assert save_resp.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.data["result"]["has_unsaved_changes"] is False

        # Edit again -> unsaved changes, then Set Default back to V1 -> clean
        template.pass_threshold = 0.95
        template.save()
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.data["result"]["has_unsaved_changes"] is True

        set_default_resp = auth_client.put(
            f"/model-hub/eval-templates/{template.id}/versions/{v1.id}/set-default/",
            {},
            format="json",
        )
        assert set_default_resp.status_code == status.HTTP_200_OK
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.data["result"]["has_unsaved_changes"] is False

        # Edit again -> unsaved changes, then Restore V1 -> clean
        template.criteria = "Unpublished edit {{input}}"
        template.config = {**template.config, "rule_prompt": template.criteria}
        template.save()
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.data["result"]["has_unsaved_changes"] is True

        restore_resp = auth_client.post(
            f"/model-hub/eval-templates/{template.id}/versions/{v1.id}/restore/",
            {},
            format="json",
        )
        assert restore_resp.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
        resp = auth_client.get(self._detail_url(template.id))
        assert resp.data["result"]["has_unsaved_changes"] is False


# =============================================================================
# 7. Failing-first: EvalUsageStatsView surfaces working_copy runs
# =============================================================================


@pytest.mark.django_db
class TestEvalUsageStatsWorkingCopy:
    def test_usage_logs_label_working_copy_runs_distinct_from_versions_and_untracked(
        self, auth_client, monkeypatch, settings, organization, workspace, user
    ):
        from model_hub.models.choices import SourceChoices
        from model_hub.views import separate_evals as separate_evals_module

        api_call_log_model = separate_evals_module.APICallLog
        if api_call_log_model is None:
            pytest.skip("APICallLog unavailable without usage app")

        monkeypatch.setattr(settings, "EVAL_USAGE_CLICKHOUSE_ENABLED", False)
        template = _create_llm_template(
            organization, workspace, name="usage-working-copy-eval"
        )
        v1 = _create_default_version(template, user, organization, workspace)

        working_log = api_call_log_model.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config=json.dumps(
                {
                    "working_copy": True,
                    "version_id": None,
                    "version_number": None,
                    "mappings": {"input": "draft run"},
                    "output": {"output": "Passed", "reason": "ok"},
                }
            ),
        )
        versioned_log = api_call_log_model.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config=json.dumps(
                {
                    "version_id": str(v1.id),
                    "version_number": 1,
                    "mappings": {"input": "saved run"},
                    "output": {"output": "Passed", "reason": "ok"},
                }
            ),
        )
        untracked_log = api_call_log_model.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config=json.dumps(
                {
                    "mappings": {"input": "legacy run"},
                    "output": {"output": "Passed", "reason": "ok"},
                }
            ),
        )

        response = auth_client.get(
            f"/model-hub/eval-templates/{template.id}/usage/",
            {"period": "30d", "page": 0, "page_size": 25},
        )
        assert response.status_code == status.HTTP_200_OK
        rows_by_id = {row["row_id"]: row for row in response.data["result"]["table"]}

        wc_row = rows_by_id[str(working_log.log_id)]
        assert wc_row["version"]["cell_value"] == "Working copy"
        assert wc_row["detail"]["working_copy"] is True
        assert wc_row["detail"]["version_id"] is None
        assert wc_row["detail"]["version_number"] is None

        v1_row = rows_by_id[str(versioned_log.log_id)]
        assert v1_row["version"]["cell_value"] == "1"
        assert v1_row["detail"]["working_copy"] is False
        assert v1_row["detail"]["version_number"] == 1

        legacy_row = rows_by_id[str(untracked_log.log_id)]
        assert legacy_row["version"]["cell_value"] is None
        assert legacy_row["detail"]["working_copy"] is False


# =============================================================================
# 8. Regression guards (baseline behavior & unpatched-resolver live-row guards)
# =============================================================================


@pytest.mark.django_db
class TestWorkingCopyRegressionGuards:
    """Regression guards that either verify pre-existing default behavior
    (passing on the base commit) or guard live-row grading when resolve_version
    is unpatched.

    - test_guard_default_use_working_copy_false_calls_resolve_version:
      baseline control verifying default callers still invoke resolve_version.
    - test_guard_llm_working_copy_reads_live_row_fields &
      test_guard_code_working_copy_reads_live_row_code:
      while resolve_version() returns None on DB calls, these assertions pass
      against the live row once use_working_copy exists; they guard live-row
      grading once version resolution returns active rows.
    """

    @pytest.mark.parametrize("enabled", [0, 1])
    def test_guard_default_use_working_copy_false_calls_resolve_version(
        self, monkeypatch, organization, workspace, user, enabled
    ):
        from django.test import override_settings

        template = _create_llm_template(
            organization,
            workspace,
            criteria="Edited working copy criteria {{input}}",
            pass_threshold=0.9,
        )
        v1 = _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Saved V1 criteria {{input}}",
            model="turing_large",
            pass_threshold=0.3,
        )

        resolve_calls = []

        def _spy_resolve(eval_template, version_number=None, org=None):
            resolve_calls.append((eval_template.id, version_number))
            return v1

        monkeypatch.setattr(instance_module, "resolve_version", _spy_resolve)

        with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled):
            eval_inst, _criteria = create_eval_instance(
                eval_class=_CapturingEvaluator,
                eval_template=template,
                config={},
                model="turing_small",
                organization_id=str(organization.id),
                workspace_id=str(workspace.id),
            )

        assert len(resolve_calls) == (1 if enabled else 0)
        assert eval_inst.kwargs["model"] == "turing_small"
        if enabled:
            assert eval_inst.kwargs["rule_prompt"] == "Saved V1 criteria {{input}}"
            assert eval_inst.kwargs["pass_threshold"] == 0.3
        else:
            assert (
                eval_inst.kwargs["rule_prompt"]
                == "Edited working copy criteria {{input}}"
            )
            assert eval_inst.kwargs["pass_threshold"] == 0.9

    def test_guard_llm_working_copy_reads_live_row_fields(
        self, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            name="resolver-guard-llm",
            criteria="Live row prompt {{input}}",
            model="gpt-4o",
            pass_threshold=0.85,
            choice_scores={"Excellent": 1.0, "Poor": 0.0},
            config_extra={"output": "choices", "check_internet": True},
        )
        _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="Default V1 prompt {{input}}",
            model="turing_large",
            pass_threshold=0.25,
            choice_scores={"OldYes": 1.0, "OldNo": 0.0},
            config_snapshot={
                "output": "choices",
                "eval_type_id": "CustomPromptEvaluator",
                "required_keys": ["input"],
                "rule_prompt": "Default V1 prompt {{input}}",
                "check_internet": False,
            },
        )

        eval_inst, _criteria = create_eval_instance(
            eval_class=_CapturingEvaluator,
            eval_template=template,
            config={},
            model="turing_small",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            use_working_copy=True,
        )

        assert eval_inst.kwargs["rule_prompt"] == "Live row prompt {{input}}"
        assert eval_inst.kwargs["model"] == "turing_small"
        assert eval_inst.kwargs["pass_threshold"] == 0.85
        assert eval_inst.kwargs["choice_scores"] == {"Excellent": 1.0, "Poor": 0.0}

    def test_guard_code_working_copy_reads_live_row_code(
        self, organization, workspace, user
    ):
        live_code = "def evaluate(output=None, **kwargs):\n    return 1.0\n"
        v1_code = "def evaluate(output=None, **kwargs):\n    return 0.0\n"
        template = EvalTemplate.no_workspace_objects.create(
            name="resolver-guard-code",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="code",
            criteria="Code eval",
            visible_ui=True,
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
            config={
                "code": live_code,
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "required_keys": ["output"],
            },
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={
                "code": v1_code,
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "required_keys": ["output"],
            },
            criteria=v1_code,
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        eval_inst, _criteria = create_eval_instance(
            eval_class=_CapturingEvaluator,
            eval_template=template,
            config={},
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            use_working_copy=True,
        )

        assert eval_inst.kwargs["code"] == live_code


# =============================================================================
# Regression guards: editor wire payloads after server-side no-edit ruling
# =============================================================================


@pytest.mark.django_db
class TestEditorPayloadRegressionGuards:
    """Regression guards for the editor's draft/prompt-group wire payloads."""

    @staticmethod
    def _update_url(template_id) -> str:
        return f"/model-hub/eval-templates/{template_id}/update/"

    @staticmethod
    def _detail_url(template_id) -> str:
        return f"/model-hub/eval-templates/{template_id}/detail/"

    def test_legacy_template_no_edit_draft_payload_leaves_row_unchanged(
        self, auth_client, organization, workspace, user
    ):
        legacy_config = {
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
            "rule_prompt": "Check {{input}} for accuracy",
            "custom_eval": True,
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-no-edit-case-1",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            criteria="Check {{input}} for accuracy",
            model="turing_large",
            visible_ui=True,
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
            choices=["Passed", "Failed"],
            choice_scores=None,
            multi_choice=False,
            error_localizer_enabled=False,
            config=dict(legacy_config),
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(legacy_config),
            criteria=template.criteria,
            model=template.model,
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
            choice_scores=None,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        # No-edit Test sends only the draft marker with zero graded keys.
        update_resp = auth_client.put(
            self._update_url(template.id),
            {"is_draft": True},
            format="json",
        )
        assert update_resp.status_code == status.HTTP_200_OK

        template.refresh_from_db()
        assert template.config == legacy_config
        assert "template_format" not in template.config
        assert "error_localizer_enabled" not in template.config
        assert EvalTemplateVersion.objects.filter(eval_template=template).count() == 1

        detail_resp = auth_client.get(self._detail_url(template.id))
        assert detail_resp.status_code == status.HTTP_200_OK
        assert detail_resp.data["result"]["has_unsaved_changes"] is False

    def test_legacy_choices_template_no_edit_draft_payload_leaves_row_unchanged(
        self, auth_client, organization, workspace, user
    ):
        legacy_config = {
            "output": "choices",
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
            "rule_prompt": "Classify {{input}} as Positive or Negative",
            "custom_eval": True,
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-no-edit-case-2",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            criteria="Classify {{input}} as Positive or Negative",
            model="turing_large",
            visible_ui=True,
            output_type_normalized="deterministic",
            pass_threshold=0.5,
            choices=["Positive", "Negative"],
            choice_scores=None,
            multi_choice=False,
            error_localizer_enabled=False,
            config=dict(legacy_config),
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(legacy_config),
            criteria=template.criteria,
            model=template.model,
            output_type_normalized="deterministic",
            pass_threshold=0.5,
            choice_scores=None,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        update_resp = auth_client.put(
            self._update_url(template.id),
            {"is_draft": True},
            format="json",
        )
        assert update_resp.status_code == status.HTTP_200_OK

        template.refresh_from_db()
        assert template.config == legacy_config
        assert template.choices == ["Positive", "Negative"]
        assert template.choice_scores is None
        assert EvalTemplateVersion.objects.filter(eval_template=template).count() == 1

        detail_resp = auth_client.get(self._detail_url(template.id))
        assert detail_resp.status_code == status.HTTP_200_OK
        assert detail_resp.data["result"]["has_unsaved_changes"] is False

    def test_message_edit_group_payload_extracts_new_variable_into_required_keys(
        self, auth_client, organization, workspace, user
    ):
        initial_messages = [
            {"role": "system", "content": "Evaluate quality for {{input}}"},
            {"role": "user", "content": "Check this response"},
        ]
        template = _create_llm_template(
            organization,
            workspace,
            name="message-group-variable-extract",
            criteria="Evaluate quality for {{input}}",
            model="turing_large",
            pass_threshold=0.5,
            config_extra={
                "messages": initial_messages,
                "check_internet": False,
            },
        )
        _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria=template.criteria,
            model=template.model,
            config_snapshot=dict(template.config),
        )

        updated_messages = [
            {"role": "system", "content": "Evaluate quality for {{input}}"},
            {"role": "user", "content": "Compare against {{reference_context}}"},
        ]

        # Sending messages without instructions also recomputes required_keys
        # from the new messages.
        messages_only_resp = auth_client.put(
            self._update_url(template.id),
            {"messages": updated_messages, "is_draft": True},
            format="json",
        )
        assert messages_only_resp.status_code == status.HTTP_200_OK
        template.refresh_from_db()
        assert template.config["required_keys"] == ["input", "reference_context"]

        # Sending the prompt group (instructions + messages + template_format)
        # extracts variables from non-system messages even when instructions stay unchanged.
        group_resp = auth_client.put(
            self._update_url(template.id),
            {
                "instructions": "Evaluate quality for {{input}}",
                "messages": updated_messages,
                "template_format": "mustache",
                "is_draft": True,
            },
            format="json",
        )
        assert group_resp.status_code == status.HTTP_200_OK

        template.refresh_from_db()
        assert set(template.config["required_keys"]) == {
            "input",
            "reference_context",
        }
        assert EvalTemplateVersion.objects.filter(eval_template=template).count() == 1

        detail_resp = auth_client.get(self._detail_url(template.id))
        assert detail_resp.status_code == status.HTTP_200_OK
        assert detail_resp.data["result"]["has_unsaved_changes"] is True

    def test_blank_instructions_with_user_turn_message_draft_update_runs_working_copy(
        self, auth_client, monkeypatch, organization, workspace, user
    ):
        template = _create_llm_template(
            organization,
            workspace,
            name="blank-instructions-user-turn-working-copy",
            criteria="",
            model="turing_large",
            pass_threshold=0.5,
            config_extra={
                "rule_prompt": "",
                "required_keys": ["input"],
                "messages": [
                    {"role": "system", "content": ""},
                    {"role": "user", "content": "Check {{input}}"},
                ],
                "check_internet": False,
            },
        )
        _create_default_version(
            template,
            user,
            organization,
            workspace,
            criteria="",
            model="turing_large",
            pass_threshold=0.5,
            config_snapshot=dict(template.config),
        )

        updated_messages = [
            {"role": "system", "content": ""},
            {"role": "user", "content": "Grade {{answer}}"},
        ]
        update_resp = auth_client.put(
            self._update_url(template.id),
            {
                "instructions": "",
                "messages": updated_messages,
                "template_format": "mustache",
                "is_draft": True,
            },
            format="json",
        )
        assert update_resp.status_code == status.HTTP_200_OK

        template.refresh_from_db()
        assert template.config["required_keys"] == ["answer"]
        assert template.config["messages"] == updated_messages
        assert EvalTemplateVersion.objects.filter(eval_template=template).count() == 1

        detail_resp = auth_client.get(self._detail_url(template.id))
        assert detail_resp.status_code == status.HTTP_200_OK
        assert detail_resp.data["result"]["has_unsaved_changes"] is True

        captured_configs: list[dict] = []
        _patch_metering_and_side_effects(monkeypatch, captured_configs)
        monkeypatch.setattr(
            "tfc.ee_gates.ee_model_gate_for_template",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            evals_module,
            "CustomPromptEvaluator",
            _CapturingEvaluator,
            raising=False,
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _CapturingEvaluator,
        )
        resolve_calls: list = []
        monkeypatch.setattr(
            instance_module,
            "resolve_version",
            _make_resolve_spy(resolve_calls),
        )

        playground_resp = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(template.id),
                "use_working_copy": True,
                "config": {"mapping": {"answer": "42"}},
            },
            format="json",
        )
        assert playground_resp.status_code == status.HTTP_200_OK
        assert playground_resp.data["result"]["ran_working_copy"] is True
        assert resolve_calls == []
        assert len(captured_configs) == 1
        assert captured_configs[0]["working_copy"] is True
        assert captured_configs[0]["version_id"] is None
        assert captured_configs[0]["version_number"] is None
