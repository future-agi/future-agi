"""Tests for composite child version resolution, external composites, and foreign pins."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine import instance as instance_module
from model_hub.models.choices import OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.utils import composite_execution
from model_hub.utils.composite_execution import execute_composite_children_sync
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.utils import evals as evals_module
from tfc.constants.api_calls import APICallStatusChoices
from tfc.constants.roles import OrganizationRoles
from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
from tracer.utils import external_eval as external_eval_module

SETTING_NAME = "EVAL_BUILD_FROM_VERSION_ENABLED"

LANGFUSE_CREDS = {
    "langfuse_secret_key": "sk-lf-test",
    "langfuse_public_key": "pk-lf-test",
    "langfuse_host": "http://langfuse.test",
}


def _make_org_ws_user(prefix: str):
    tag = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{prefix}-org-{tag}")
    user = User.objects.create_user(
        email=f"{prefix}-{tag}@example.invalid",
        password="testpassword123",
        name=f"{prefix} tester",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix}-ws-{tag}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return org, workspace, user


def _make_composite_parent(
    org,
    workspace,
    *,
    aggregation_enabled: bool = False,
    aggregation_function: str = "weighted_avg",
    pass_threshold: float = 0.5,
):
    return EvalTemplate.no_workspace_objects.create(
        name=f"comp-parent-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=aggregation_enabled,
        aggregation_function=aggregation_function,
        pass_threshold=pass_threshold,
        config={"aggregation": aggregation_function},
        visible_ui=True,
    )


def _patch_eval_side_effects(monkeypatch, captured_logs, *, return_data="Yes"):
    created = []

    class _SpyEvaluator:
        cost = {"total_cost": 0}
        token_usage = {}

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.run_kwargs = None
            created.append(self)

        def run(self, **kwargs):
            self.run_kwargs = kwargs
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": return_data,
                        "failure": False,
                        "reason": "ok",
                        "runtime": 0.01,
                        "model": self.kwargs.get("model", "turing_large"),
                        "metrics": (
                            [{"value": return_data}]
                            if isinstance(return_data, (int, float))
                            and not isinstance(return_data, bool)
                            else None
                        ),
                        "metadata": None,
                    }
                ]
            )

    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        captured_logs.append(
            {"api_call_type": api_call_type, "config": dict(config or {})}
        )
        return SimpleNamespace(
            log_id=f"log-comp-{len(captured_logs)}",
            config=json.dumps(config or {}, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    monkeypatch.setattr(
        evals_module, "log_and_deduct_cost_for_api_request", _fake_log_and_deduct
    )
    monkeypatch.setattr(
        evals_module, "CustomPromptEvaluator", _SpyEvaluator, raising=False
    )
    monkeypatch.setattr(
        "evaluations.engine.registry.get_eval_class", lambda _eval_id: _SpyEvaluator
    )
    monkeypatch.setattr(
        instance_module,
        "_get_credentials",
        lambda *_a, **_kw: ("sk-test", "openai"),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_kw: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.resolve_preview_examples",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "model_hub.views.eval_runner.EvaluationRunner._feedback_examples",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "model_hub.utils.composite_execution._log_composite_usage",
        lambda **_kw: "comp-parent-log-1",
    )
    return created


# =============================================================================
# 1. Seven failing-first tests for composite children, external composites,
#    and foreign template pins (setting ON)
# =============================================================================


@pytest.mark.django_db
def test_composite_unpinned_child_builds_flagged_version_model_not_row_and_stamps_version(
    monkeypatch,
):
    org, workspace, user = _make_org_ws_user("comp-unpin-mod")
    parent = _make_composite_parent(org, workspace)
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-row-a-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_flash",
        },
        criteria="V1 {{input}}",
        model="turing_flash",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent, child=child, order=0, weight=1.0
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs)
    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert outcome.child_results[0].status == "completed"
    assert len(created) == 1
    assert created[0].kwargs["model"] == "turing_flash"
    assert created[0].kwargs["rule_prompt"] == "V1 {{input}}"
    assert captured_logs[0]["config"]["version_id"] == str(v1.id)
    assert captured_logs[0]["config"]["version_number"] == v1.version_number
    assert resolve_calls == [v1]


@pytest.mark.django_db
def test_composite_unpinned_child_with_empty_row_model_builds_version_not_caller_model(
    monkeypatch,
):
    org, workspace, user = _make_org_ws_user("comp-empty-row")
    parent = _make_composite_parent(org, workspace)
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-empty-row-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
        },
        criteria="ROW {{input}}",
        model="",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_flash",
        },
        criteria="V1 {{input}}",
        model="turing_flash",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent, child=child, order=0, weight=1.0
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert outcome.child_results[0].status == "completed"
    assert len(created) == 1
    assert created[0].kwargs["model"] == "turing_flash"
    assert captured_logs[0]["config"]["version_id"] == str(v1.id)
    assert captured_logs[0]["config"]["version_number"] == v1.version_number


@pytest.mark.django_db
def test_composite_unpinned_child_scores_from_flagged_version_not_row(monkeypatch):
    org, workspace, user = _make_org_ws_user("comp-score")
    parent = _make_composite_parent(org, workspace)
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-score-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "turing_large",
        },
        criteria="ROW {{input}}",
        model="turing_large",
        output_type_normalized="pass_fail",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_large",
        },
        criteria="V1 {{input}}",
        model="turing_large",
        output_type_normalized="percentage",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent, child=child, order=0, weight=1.0
    )

    captured_logs = []
    _patch_eval_side_effects(monkeypatch, captured_logs, return_data=0.6)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="turing_large",
        )

    assert outcome.child_results[0].status == "completed"
    # V1's output_type_normalized="percentage" keeps 0.6; row's "pass_fail" gives 1.0.
    assert outcome.child_results[0].score == 0.6


@pytest.mark.django_db
def test_composite_unpinned_child_aggregation_threshold_uses_flagged_version_once(
    monkeypatch,
):
    org, workspace, user = _make_org_ws_user("comp-thresh")
    parent = _make_composite_parent(
        org,
        workspace,
        aggregation_enabled=True,
        aggregation_function="pass_rate",
        pass_threshold=0.5,
    )
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-thresh-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "turing_large",
        },
        criteria="ROW {{input}}",
        model="turing_large",
        output_type_normalized="percentage",
        pass_threshold=0.9,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_large",
        },
        criteria="V1 {{input}}",
        model="turing_large",
        output_type_normalized="percentage",
        pass_threshold=0.4,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent, child=child, order=0, weight=1.0
    )

    captured_logs = []
    _patch_eval_side_effects(monkeypatch, captured_logs, return_data=0.6)
    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="turing_large",
        )

    assert outcome.child_results[0].status == "completed"
    assert outcome.child_results[0].score == 0.6
    # 0.6 >= 0.4 (V1 pass_threshold) -> pass_rate 1.0; row's 0.9 would give 0.0.
    assert outcome.aggregate_score == 1.0
    assert outcome.aggregate_pass is True
    assert resolve_calls == [v1]


@pytest.mark.django_db
def test_composite_soft_deleted_pin_leaks_nothing_into_run_model_threshold_or_stamp(
    monkeypatch,
):
    org, workspace, user = _make_org_ws_user("comp-del-pin")
    parent = _make_composite_parent(
        org,
        workspace,
        aggregation_enabled=True,
        aggregation_function="pass_rate",
        pass_threshold=0.5,
    )
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-del-pin-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        output_type_normalized="percentage",
        pass_threshold=0.85,
        visible_ui=True,
    )
    v1_deleted = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "DELETED PIN {{input}}",
            "model": "gpt-4o",
            "deleted_pin_marker": "LEAKED",
        },
        criteria="DELETED PIN {{input}}",
        model="gpt-4o",
        output_type_normalized="percentage",
        pass_threshold=0.95,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=False,
    )
    v2_default = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "V2 DEFAULT {{input}}",
            "model": "turing_flash",
        },
        criteria="V2 DEFAULT {{input}}",
        model="turing_flash",
        output_type_normalized="percentage",
        pass_threshold=0.35,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    EvalTemplateVersion.all_objects.filter(id=v1_deleted.id).update(deleted=True)
    v1_deleted.refresh_from_db()

    link = CompositeEvalChild.objects.create(
        parent=parent,
        child=child,
        pinned_version=v1_deleted,
        order=0,
        weight=1.0,
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data=0.6)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o-mini",
        )

    assert outcome.child_results[0].status == "completed"
    assert len(created) == 1
    assert created[0].kwargs["model"] == "turing_flash"
    assert created[0].kwargs["rule_prompt"] == "V2 DEFAULT {{input}}"
    assert "deleted_pin_marker" not in captured_logs[0]["config"]
    assert captured_logs[0]["config"].get("criteria") != "DELETED PIN {{input}}"
    assert captured_logs[0]["config"]["version_id"] == str(v2_default.id)
    assert captured_logs[0]["config"]["version_number"] == v2_default.version_number
    # 0.6 >= 0.35 (V2 default threshold) -> pass_rate 1.0; deleted V1's 0.95 gives 0.0.
    assert outcome.aggregate_score == 1.0
    assert outcome.aggregate_pass is True


@pytest.mark.django_db
def test_external_composite_pre_billing_model_check_judges_version_model_not_row(
    monkeypatch,
):
    org, workspace, user = _make_org_ws_user("ext-comp-mod")
    parent_a = _make_composite_parent(org, workspace)
    # Direction A: row holds an unknown Jev model; saved V1 holds a valid model.
    child_a = EvalTemplate.no_workspace_objects.create(
        name=f"ext-child-a-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "jev-9.9.9",
        },
        criteria="ROW {{input}}",
        model="jev-9.9.9",
        visible_ui=True,
    )
    v1_a = EvalTemplateVersion.objects.create_version(
        eval_template=child_a,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="V1 {{input}}",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    CompositeEvalChild.objects.create(
        parent=parent_a, child=child_a, order=0, weight=1.0
    )
    ext_cfg_a = ExternalEvalConfig.objects.create(
        organization=org,
        workspace=workspace,
        eval_template=parent_a,
        name="ext-comp-a",
        config={},
        mapping={"input": "hello"},
        model=None,
        platform="langfuse",
        credentials=dict(LANGFUSE_CREDS),
        status=StatusChoices.PENDING,
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs)
    billed_parent = []
    monkeypatch.setattr(
        external_eval_module,
        "_log_and_deduct_cost_for_external_eval",
        lambda cfg, **kw: billed_parent.append(cfg.id),
    )
    monkeypatch.setattr(external_eval_module, "_send_eval_result", lambda *a, **kw: None)

    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with override_settings(**{SETTING_NAME: 1}):
        external_eval_module._execute_composite_on_external_platform(ext_cfg_a)

    assert len(created) == 1
    assert created[0].kwargs["model"] == "gpt-4o-mini"
    assert billed_parent == [ext_cfg_a.id]
    assert resolve_calls == [v1_a]

    # Direction B: row holds a valid model; saved V1 holds an unknown Jev model.
    parent_b = _make_composite_parent(org, workspace)
    child_b = EvalTemplate.no_workspace_objects.create(
        name=f"ext-child-b-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child_b,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "jev-9.9.9",
        },
        criteria="V1 {{input}}",
        model="jev-9.9.9",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    CompositeEvalChild.objects.create(
        parent=parent_b, child=child_b, order=0, weight=1.0
    )
    ext_cfg_b = ExternalEvalConfig.objects.create(
        organization=org,
        workspace=workspace,
        eval_template=parent_b,
        name="ext-comp-b",
        config={},
        mapping={"input": "hello"},
        model=None,
        platform="langfuse",
        credentials=dict(LANGFUSE_CREDS),
        status=StatusChoices.PENDING,
    )

    billed_parent.clear()
    with (
        override_settings(**{SETTING_NAME: 1}),
        pytest.raises(ValueError, match="JEV_MODEL_UNKNOWN"),
    ):
        external_eval_module._execute_composite_on_external_platform(ext_cfg_b)

    assert billed_parent == []


@pytest.mark.django_db
@pytest.mark.parametrize("via_initialize", [True, False])
def test_dataset_column_with_foreign_template_pin_fails_by_name_when_switch_on(
    via_initialize,
):
    org, workspace, user = _make_org_ws_user("foreign-pin")
    dataset = Dataset.objects.create(
        name="foreign-pin-ds", organization=org, workspace=workspace
    )
    template_a = EvalTemplate.no_workspace_objects.create(
        name=f"tpl-a-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "A {{input}}",
            "model": "turing_large",
        },
        criteria="A {{input}}",
        model="turing_large",
    )
    template_a_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template_a,
        config_snapshot=dict(template_a.config),
        criteria="A V1 {{input}}",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    template_b = EvalTemplate.no_workspace_objects.create(
        name=f"tpl-b-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "B {{input}}",
            "model": "turing_large",
        },
        criteria="B {{input}}",
        model="turing_large",
    )
    # Template B also has its own V1 so a number-only lookup would silently run it.
    EvalTemplateVersion.objects.create_version(
        eval_template=template_b,
        config_snapshot=dict(template_b.config),
        criteria="B V1 {{input}}",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="foreign-pin-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template_b,
        pinned_version=template_a_v1,
        config={"mapping": {}},
    )
    Column.objects.create(
        name="score",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )

    with override_settings(**{SETTING_NAME: 1}):
        runner = EvaluationRunner(
            user_eval_metric_id=metric.id,
            is_only_eval=True,
            update_metric_status=False,
        )
        if via_initialize:
            runner._initialize_eval_metric(update_status=False)
        with pytest.raises(ValueError) as exc_info:
            runner.load_user_eval_metric()

    err = exc_info.value
    assert type(err).__name__ == "ForeignTemplatePinError"
    assert str(template_a.id) in str(err)
    assert str(template_b.id) in str(err)


# =============================================================================
# 2. Pin tests: link model wins, live pin wins, versionless child runs row,
#    and switch OFF reads live row with zero composite version lookups
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize(
    "link_config",
    [
        {"run_config": {"model": "turing_small"}},
        {"model": "turing_small"},
    ],
)
def test_composite_link_own_model_beats_flagged_version_model(
    monkeypatch, link_config
):
    org, workspace, user = _make_org_ws_user("comp-link-win")
    parent = _make_composite_parent(org, workspace)
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-link-win-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_flash",
        },
        criteria="V1 {{input}}",
        model="turing_flash",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent,
        child=child,
        config=link_config,
        order=0,
        weight=1.0,
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert outcome.child_results[0].status == "completed"
    assert len(created) == 1
    assert created[0].kwargs["model"] == "turing_small"


@pytest.mark.django_db
def test_composite_live_pinned_child_builds_its_pin_over_default_and_row(monkeypatch):
    org, workspace, user = _make_org_ws_user("comp-live-pin")
    parent = _make_composite_parent(
        org,
        workspace,
        aggregation_enabled=True,
        aggregation_function="pass_rate",
        pass_threshold=0.5,
    )
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-live-pin-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        output_type_normalized="percentage",
        pass_threshold=0.9,
        visible_ui=True,
    )
    v1_pin = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "V1 PIN {{input}}",
            "model": "turing_small",
        },
        criteria="V1 PIN {{input}}",
        model="turing_small",
        output_type_normalized="percentage",
        pass_threshold=0.35,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=False,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "V2 DEFAULT {{input}}",
            "model": "turing_flash",
        },
        criteria="V2 DEFAULT {{input}}",
        model="turing_flash",
        output_type_normalized="percentage",
        pass_threshold=0.95,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent,
        child=child,
        pinned_version=v1_pin,
        order=0,
        weight=1.0,
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data=0.6)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert outcome.child_results[0].status == "completed"
    assert len(created) == 1
    assert created[0].kwargs["model"] == "turing_small"
    assert created[0].kwargs["rule_prompt"] == "V1 PIN {{input}}"
    assert captured_logs[0]["config"]["version_id"] == str(v1_pin.id)
    assert captured_logs[0]["config"]["version_number"] == v1_pin.version_number
    assert outcome.aggregate_score == 1.0
    assert outcome.aggregate_pass is True


@pytest.mark.django_db
def test_composite_versionless_child_runs_from_row(monkeypatch):
    org, workspace, _user = _make_org_ws_user("comp-no-ver")
    parent = _make_composite_parent(org, workspace)
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-no-ver-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW ONLY {{input}}",
            "model": "turing_small",
        },
        criteria="ROW ONLY {{input}}",
        model="turing_small",
        visible_ui=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent, child=child, order=0, weight=1.0
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs)

    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with override_settings(**{SETTING_NAME: 1}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert outcome.child_results[0].status == "completed"
    assert len(created) == 1
    assert created[0].kwargs["model"] == "turing_small"
    assert created[0].kwargs["rule_prompt"] == "ROW ONLY {{input}}"
    assert len(resolve_calls) == 1


@pytest.mark.django_db
def test_composite_and_external_switch_off_read_row_and_make_no_composite_version_lookup(
    monkeypatch,
):
    org, workspace, user = _make_org_ws_user("comp-off")
    parent = _make_composite_parent(
        org,
        workspace,
        aggregation_enabled=True,
        aggregation_function="pass_rate",
        pass_threshold=0.5,
    )
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-off-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        output_type_normalized="deterministic",
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.2, "No": 0.0},
        pass_threshold=0.9,
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_flash",
        },
        criteria="V1 {{input}}",
        model="turing_flash",
        output_type_normalized="deterministic",
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.85, "No": 0.0},
        pass_threshold=0.1,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent, child=child, order=0, weight=1.0
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data="Yes")

    # With switch OFF, composite_execution itself makes no version lookup of
    # its own that can fail; only run_eval_func resolves once for usage-log
    # stamping (preserving base behavior).
    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with override_settings(**{SETTING_NAME: 0}):
        prepared_tpl, prepared_ver = composite_execution.prepare_composite_child(
            link, org=org
        )
    assert prepared_tpl is link.child
    assert prepared_ver is None
    assert resolve_calls == []

    with override_settings(**{SETTING_NAME: 0}):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert outcome.child_results[0].status == "completed"
    assert len(created) == 1
    assert created[0].kwargs["model"] == "gpt-4o-mini"
    assert created[0].kwargs["rule_prompt"] == "ROW {{input}}"
    assert outcome.child_results[0].score == 0.2
    assert outcome.aggregate_score == 0.0
    assert outcome.aggregate_pass is False
    assert len(resolve_calls) == 1

    # Switch OFF with empty row model falls back to caller model C.
    child.model = ""
    child.config = {k: v for k, v in child.config.items() if k != "model"}
    child.save(update_fields=["model", "config"])
    link.child.refresh_from_db()
    created.clear()
    with override_settings(**{SETTING_NAME: 0}):
        outcome_empty = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )
    assert outcome_empty.child_results[0].status == "completed"
    assert created[0].kwargs["model"] == "gpt-4o"

    # External composite pre-billing check with switch OFF judges the live row
    # without calling resolve_version.
    child.model = "jev-9.9.9"
    child.config = {**child.config, "model": "jev-9.9.9"}
    child.save(update_fields=["model", "config"])
    ext_cfg = ExternalEvalConfig.objects.create(
        organization=org,
        workspace=workspace,
        eval_template=parent,
        name="ext-comp-off",
        config={},
        mapping={"input": "hello"},
        model=None,
        platform="langfuse",
        credentials=dict(LANGFUSE_CREDS),
        status=StatusChoices.PENDING,
    )
    resolve_calls.clear()
    with (
        override_settings(**{SETTING_NAME: 0}),
        pytest.raises(ValueError, match="JEV_MODEL_UNKNOWN"),
    ):
        external_eval_module._execute_composite_on_external_platform(ext_cfg)
    assert resolve_calls == []


@pytest.mark.django_db(transaction=True)
def test_dataset_rerun_foreign_pin_fails_before_queuing_rows(monkeypatch, caplog):
    """Batch dataset rerun must reject a foreign pin instead of passing its version_number."""
    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.views import develop_dataset as dataset_views

    org, workspace, user = _make_org_ws_user("rerun-foreign-pin")
    dataset = Dataset.objects.create(
        name="rerun-foreign-ds", organization=org, workspace=workspace
    )
    tpl_a = EvalTemplate.no_workspace_objects.create(
        name=f"rerun-tpl-a-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="A",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=tpl_a,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="A v1",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=False,
    )
    tpl_a_v2 = EvalTemplateVersion.objects.create_version(
        eval_template=tpl_a,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="A v2",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    tpl_b = EvalTemplate.no_workspace_objects.create(
        name=f"rerun-tpl-b-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="B",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=tpl_b,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="B v1",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=False,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=tpl_b,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="B v2",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    metric = UserEvalMetric.objects.create(
        name="rerun-foreign-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=tpl_b,
        pinned_version=tpl_a_v2,
        config={"mapping": {}},
        status=StatusType.RUNNING.value,
    )
    column = Column.objects.create(
        name="rerun-foreign-col",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=column,
        value="",
        status=CellStatus.RUNNING.value,
    )

    submitted_rows = []
    monkeypatch.setattr(
        dataset_views,
        "_run_dataset_evaluation_row",
        lambda metric_id, row_id, runner_args: submitted_rows.append(
            (metric_id, row_id, dict(runner_args))
        ),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a, **k: SimpleNamespace(allowed=True),
        raising=False,
    )
    monkeypatch.setattr(dataset_views, "get_mixpanel_properties", lambda **k: {})
    monkeypatch.setattr(dataset_views, "track_mixpanel_event", lambda *a, **k: None)

    with override_settings(**{SETTING_NAME: 1}):
        dataset_views.run_evaluation_task._original_func(
            {
                "metric_ids": [str(metric.id)],
                "row_ids": [str(row.id)],
            }
        )

    assert submitted_rows == [], (
        f"Foreign pin must fail rerun setup before queueing rows, got {submitted_rows!r}"
    )
    metric.refresh_from_db()
    assert metric.status == StatusType.FAILED.value
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)
    assert cell.status == CellStatus.ERROR.value
    assert "ForeignTemplatePinError" in caplog.text
