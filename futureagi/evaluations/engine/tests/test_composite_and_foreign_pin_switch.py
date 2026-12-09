"""Tests for composite child version resolution, external composites, and foreign pins."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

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
    monkeypatch.setattr(
        external_eval_module, "_send_eval_result", lambda *a, **kw: None
    )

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
def test_composite_link_own_model_beats_flagged_version_model(monkeypatch, link_config):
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


@pytest.mark.django_db
def test_composite_prepares_all_children_before_running_any_on_lookup_error(
    monkeypatch,
):
    """When a later child's version lookup fails, earlier children never run or bill."""
    from django.db import OperationalError

    org, workspace, user = _make_org_ws_user("comp-pre-err")
    parent = _make_composite_parent(org, workspace)
    child_1 = EvalTemplate.no_workspace_objects.create(
        name=f"child-pre-1-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "CHILD1 ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="CHILD1 ROW {{input}}",
        model="gpt-4o-mini",
        output_type_normalized="pass_fail",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child_1,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "CHILD1 V1 {{input}}",
            "model": "turing_flash",
        },
        criteria="CHILD1 V1 {{input}}",
        model="turing_flash",
        output_type_normalized="pass_fail",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    child_2 = EvalTemplate.no_workspace_objects.create(
        name=f"child-pre-2-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "CHILD2 ROW {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="CHILD2 ROW {{input}}",
        model="gpt-4o-mini",
        output_type_normalized="pass_fail",
        visible_ui=True,
    )
    link_1 = CompositeEvalChild.objects.create(
        parent=parent, child=child_1, order=0, weight=1.0
    )
    link_2 = CompositeEvalChild.objects.create(
        parent=parent, child=child_2, order=1, weight=1.0
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data="Yes")
    run_calls = []
    real_run_eval_func = evals_module.run_eval_func

    def spy_run_eval_func(*args, **kwargs):
        run_calls.append(args[2].name)
        return real_run_eval_func(*args, **kwargs)

    monkeypatch.setattr(evals_module, "run_eval_func", spy_run_eval_func)

    real_resolve = instance_module.resolve_version

    def fail_on_child_2(eval_template, *args, **kwargs):
        if getattr(eval_template, "pk", None) == child_2.pk:
            raise OperationalError("synthetic child-2 lookup failure")
        return real_resolve(eval_template, *args, **kwargs)

    monkeypatch.setattr(instance_module, "resolve_version", fail_on_child_2)

    with (
        override_settings(**{SETTING_NAME: 1}),
        pytest.raises(OperationalError, match="synthetic child-2 lookup failure"),
    ):
        execute_composite_children_sync(
            parent=parent,
            child_links=[link_1, link_2],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert run_calls == []
    assert captured_logs == []
    assert created == []

    # With switch OFF, composite setup makes no version lookup and both children run.
    monkeypatch.setattr(instance_module, "resolve_version", real_resolve)
    with override_settings(**{SETTING_NAME: 0}):
        outcome_off = execute_composite_children_sync(
            parent=parent,
            child_links=[link_1, link_2],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )
    assert len(outcome_off.child_results) == 2
    assert all(cr.status == "completed" for cr in outcome_off.child_results)
    assert len(captured_logs) == 2


@pytest.mark.django_db
def test_composite_prepares_all_children_before_running_any_on_foreign_pin(
    monkeypatch,
):
    """When a later child carries a foreign template pin, earlier children never run or bill."""
    from model_hub.services.eval_template_as_of import ForeignTemplatePinError

    org, workspace, user = _make_org_ws_user("comp-pre-fpin")
    parent = _make_composite_parent(org, workspace)
    child_1 = EvalTemplate.no_workspace_objects.create(
        name=f"child-fpin-1-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "CHILD1 {{input}}",
            "model": "turing_flash",
        },
        criteria="CHILD1 {{input}}",
        model="turing_flash",
        output_type_normalized="pass_fail",
        visible_ui=True,
    )
    child_2 = EvalTemplate.no_workspace_objects.create(
        name=f"child-fpin-2-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "CHILD2 {{input}}",
            "model": "turing_flash",
        },
        criteria="CHILD2 {{input}}",
        model="turing_flash",
        output_type_normalized="pass_fail",
        visible_ui=True,
    )
    foreign_tpl = EvalTemplate.no_workspace_objects.create(
        name=f"foreign-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        criteria="FOREIGN {{input}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    foreign_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=foreign_tpl,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
        },
        criteria="FOREIGN V1 {{input}}",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    link_1 = CompositeEvalChild.objects.create(
        parent=parent, child=child_1, order=0, weight=1.0
    )
    link_2 = CompositeEvalChild.objects.create(
        parent=parent,
        child=child_2,
        pinned_version=foreign_v1,
        order=1,
        weight=1.0,
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data="Yes")
    run_calls = []
    real_run_eval_func = evals_module.run_eval_func

    def spy_run_eval_func(*args, **kwargs):
        run_calls.append(args[2].name)
        return real_run_eval_func(*args, **kwargs)

    monkeypatch.setattr(evals_module, "run_eval_func", spy_run_eval_func)

    with (
        override_settings(**{SETTING_NAME: 1}),
        pytest.raises(ForeignTemplatePinError),
    ):
        execute_composite_children_sync(
            parent=parent,
            child_links=[link_1, link_2],
            mapping={"input": "hello"},
            config={},
            org=org,
            workspace=workspace,
            model="gpt-4o",
        )

    assert run_calls == []
    assert captured_logs == []
    assert created == []


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_composite_execute_view_axis_validation_uses_resolved_version_copy(
    auth_client, organization, workspace, user, monkeypatch, enabled
):
    """Composite execute view validates child axis against the resolved version when on."""
    # Silent mismatch: row is pass_fail, saved default version is percentage (score).
    parent_silent = EvalTemplate.no_workspace_objects.create(
        name=f"comp-axis-silent-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
        pass_threshold=0.5,
        config={"aggregation": "weighted_avg"},
        visible_ui=True,
    )
    child_silent = EvalTemplate.no_workspace_objects.create(
        name=f"child-axis-silent-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW PASS_FAIL {{input}}",
            "model": "turing_small",
        },
        criteria="ROW PASS_FAIL {{input}}",
        model="turing_small",
        output_type_normalized="pass_fail",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child_silent,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "V1 SCORE {{input}}",
            "model": "turing_flash",
        },
        criteria="V1 SCORE {{input}}",
        model="turing_flash",
        output_type_normalized="percentage",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )
    CompositeEvalChild.objects.create(
        parent=parent_silent, child=child_silent, order=0, weight=1.0
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data="Yes")
    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with override_settings(**{SETTING_NAME: enabled}):
        resp_silent = auth_client.post(
            f"/model-hub/eval-templates/{parent_silent.id}/composite/execute/",
            {"mapping": {"input": "hello"}, "model": "gpt-4o"},
            format="json",
        )

    if enabled:
        assert resp_silent.status_code == 400, resp_silent.data
        assert "Pass/Fail" in str(resp_silent.data)
        assert captured_logs == []
        assert created == []
        assert len(resolve_calls) == 1
    else:
        assert resp_silent.status_code == 200, resp_silent.data
        assert len(captured_logs) == 1
        assert created[0].kwargs["rule_prompt"] == "ROW PASS_FAIL {{input}}"

    # Loud mismatch: draft row is percentage (score), saved default version is pass_fail.
    parent_loud = EvalTemplate.no_workspace_objects.create(
        name=f"comp-axis-loud-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
        pass_threshold=0.5,
        config={"aggregation": "weighted_avg"},
        visible_ui=True,
    )
    child_loud = EvalTemplate.no_workspace_objects.create(
        name=f"child-axis-loud-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "ROW SCORE DRAFT {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW SCORE DRAFT {{input}}",
        model="gpt-4o-mini",
        output_type_normalized="percentage",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child_loud,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 PASS_FAIL {{input}}",
            "model": "turing_flash",
        },
        criteria="V1 PASS_FAIL {{input}}",
        model="turing_flash",
        output_type_normalized="pass_fail",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )
    CompositeEvalChild.objects.create(
        parent=parent_loud, child=child_loud, order=0, weight=1.0
    )

    captured_logs.clear()
    created.clear()
    resolve_calls.clear()

    with override_settings(**{SETTING_NAME: enabled}):
        resp_loud = auth_client.post(
            f"/model-hub/eval-templates/{parent_loud.id}/composite/execute/",
            {"mapping": {"input": "hello"}, "model": "gpt-4o"},
            format="json",
        )

    if enabled:
        assert resp_loud.status_code == 200, resp_loud.data
        assert len(created) == 1
        assert created[0].kwargs["rule_prompt"] == "V1 PASS_FAIL {{input}}"
        assert created[0].kwargs["model"] == "turing_flash"
        assert len(resolve_calls) == 1
    else:
        assert resp_loud.status_code == 400, resp_loud.data
        assert "Pass/Fail" in str(resp_loud.data)
        assert captured_logs == []
        assert created == []
        assert resolve_calls == []


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_composite_adhoc_execute_view_axis_validation_uses_resolved_version_copy(
    auth_client, organization, workspace, user, monkeypatch, enabled
):
    """Ad-hoc composite execute view validates child axis against the resolved version when on."""
    # Silent mismatch: row is pass_fail, saved default version is percentage (score).
    child_silent = EvalTemplate.no_workspace_objects.create(
        name=f"adhoc-axis-silent-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ADHOC ROW PASS_FAIL {{input}}",
            "model": "turing_small",
        },
        criteria="ADHOC ROW PASS_FAIL {{input}}",
        model="turing_small",
        output_type_normalized="pass_fail",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child_silent,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "ADHOC V1 SCORE {{input}}",
            "model": "turing_flash",
        },
        criteria="ADHOC V1 SCORE {{input}}",
        model="turing_flash",
        output_type_normalized="percentage",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data="Yes")
    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with override_settings(**{SETTING_NAME: enabled}):
        resp_silent = auth_client.post(
            "/model-hub/eval-templates/composite/execute-adhoc/",
            {
                "child_template_ids": [str(child_silent.id)],
                "composite_child_axis": "pass_fail",
                "mapping": {"input": "hello"},
                "model": "gpt-4o",
            },
            format="json",
        )

    if enabled:
        assert resp_silent.status_code == 400, resp_silent.data
        assert "Pass/Fail" in str(resp_silent.data)
        assert captured_logs == []
        assert created == []
        assert len(resolve_calls) == 1
    else:
        assert resp_silent.status_code == 200, resp_silent.data
        assert len(captured_logs) == 1
        assert created[0].kwargs["rule_prompt"] == "ADHOC ROW PASS_FAIL {{input}}"

    # Loud mismatch: draft row is percentage (score), saved default version is pass_fail.
    child_loud = EvalTemplate.no_workspace_objects.create(
        name=f"adhoc-axis-loud-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "ADHOC ROW SCORE DRAFT {{input}}",
            "model": "gpt-4o-mini",
        },
        criteria="ADHOC ROW SCORE DRAFT {{input}}",
        model="gpt-4o-mini",
        output_type_normalized="percentage",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=child_loud,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ADHOC V1 PASS_FAIL {{input}}",
            "model": "turing_flash",
        },
        criteria="ADHOC V1 PASS_FAIL {{input}}",
        model="turing_flash",
        output_type_normalized="pass_fail",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    captured_logs.clear()
    created.clear()
    resolve_calls.clear()

    with override_settings(**{SETTING_NAME: enabled}):
        resp_loud = auth_client.post(
            "/model-hub/eval-templates/composite/execute-adhoc/",
            {
                "child_template_ids": [str(child_loud.id)],
                "composite_child_axis": "pass_fail",
                "mapping": {"input": "hello"},
                "model": "gpt-4o",
            },
            format="json",
        )

    if enabled:
        assert resp_loud.status_code == 200, resp_loud.data
        assert len(created) == 1
        assert created[0].kwargs["rule_prompt"] == "ADHOC V1 PASS_FAIL {{input}}"
        assert created[0].kwargs["model"] == "turing_flash"
        assert len(resolve_calls) == 1
    else:
        assert resp_loud.status_code == 400, resp_loud.data
        assert "Pass/Fail" in str(resp_loud.data)
        assert captured_logs == []
        assert created == []
        assert resolve_calls == []


@pytest.mark.django_db
def test_composite_soft_deleted_pin_switch_off_keeps_base_behavior(monkeypatch):
    """With switch off, a soft-deleted child pin still drives overlay, model, threshold, and stamp."""
    org, workspace, user = _make_org_ws_user("comp-delpin-off")
    parent = _make_composite_parent(
        org,
        workspace,
        aggregation_enabled=True,
        aggregation_function="pass_rate",
        pass_threshold=0.5,
    )
    child = EvalTemplate.no_workspace_objects.create(
        name=f"child-delpin-off-{uuid.uuid4().hex[:8]}",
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
        pass_threshold=0.1,
        visible_ui=True,
    )
    v_del = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "DELETED PIN {{input}}",
            "model": "turing_small",
        },
        criteria="DELETED PIN {{input}}",
        model="turing_small",
        output_type_normalized="percentage",
        pass_threshold=0.9,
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
            "rule_prompt": "LIVE DEFAULT {{input}}",
            "model": "turing_flash",
        },
        criteria="LIVE DEFAULT {{input}}",
        model="turing_flash",
        output_type_normalized="percentage",
        pass_threshold=0.1,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    EvalTemplateVersion.all_objects.filter(pk=v_del.pk).update(deleted=True)
    v_del.refresh_from_db()
    assert v_del.deleted is True

    link = CompositeEvalChild.objects.create(
        parent=parent,
        child=child,
        pinned_version=v_del,
        order=0,
        weight=1.0,
    )
    link.pinned_version = v_del

    captured_logs = []
    created = _patch_eval_side_effects(monkeypatch, captured_logs, return_data=0.6)
    seen_runtime_configs = []
    real_run_eval_func = evals_module.run_eval_func

    def spy_run_eval_func(runtime_config, *args, **kwargs):
        seen_runtime_configs.append(dict(runtime_config))
        return real_run_eval_func(runtime_config, *args, **kwargs)

    monkeypatch.setattr(evals_module, "run_eval_func", spy_run_eval_func)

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
    assert len(seen_runtime_configs) == 1
    assert seen_runtime_configs[0].get("criteria") == "DELETED PIN {{input}}"
    assert seen_runtime_configs[0].get("rule_prompt") == "DELETED PIN {{input}}"
    assert created[0].kwargs["model"] == "turing_small"
    # Threshold reads deleted pin (0.9): score 0.6 fails (< 0.9), whereas row/default (0.1) would pass.
    assert outcome.child_results[0].score == 0.6
    assert outcome.aggregate_score == 0.0
    assert outcome.aggregate_pass is False
    # Stamp records the handed-in deleted pin as at base.
    assert len(captured_logs) == 1
    assert captured_logs[0]["config"].get("version_id") == str(v_del.id)
    assert captured_logs[0]["config"].get("version_number") == v_del.version_number


def _fail_version_reads():
    from django.db import OperationalError, connection

    table = f'"{EvalTemplateVersion._meta.db_table}"'

    def wrapper(execute, sql, params, many, context):
        if table in sql:
            raise OperationalError("synthetic version lookup outage")
        return execute(sql, params, many, context)

    return connection.execute_wrapper(wrapper)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize("pinned", [False, True])
def test_dataset_batch_rerun_version_lookup_error_logged_when_off_and_raised_when_on(
    monkeypatch, enabled, pinned
):
    """Batch dataset rerun logs and continues without a stamp when off, and fails when on."""
    from structlog.testing import capture_logs

    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.views import develop_dataset as dataset_views

    org, workspace, user = _make_org_ws_user("rerun-db-err")
    dataset = Dataset.objects.create(
        name="rerun-db-err-ds", organization=org, workspace=workspace
    )
    tpl = EvalTemplate.no_workspace_objects.create(
        name=f"rerun-db-err-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=tpl,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="rerun-db-err-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=tpl,
        pinned_version=v1 if pinned else None,
        config={"mapping": {}},
        status=StatusType.RUNNING.value,
    )
    column = Column.objects.create(
        name="rerun-db-err-col",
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

    with (
        override_settings(**{SETTING_NAME: enabled}),
        _fail_version_reads(),
        capture_logs() as records,
    ):
        dataset_views.run_evaluation_task._original_func(
            {
                "metric_ids": [str(metric.id)],
                "row_ids": [str(row.id)],
            }
        )

    if enabled or pinned:
        assert submitted_rows == []
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value
    else:
        assert len(submitted_rows) == 1
        _mid, _rid, runner_args = submitted_rows[0]
        assert "version_number" not in runner_args
        assert "version_id" not in runner_args["source_configs"]
        assert "version_number" not in runner_args["source_configs"]
        assert any(
            r.get("event") == "version_tracking_failed"
            and r.get("path") == "views.develop_dataset.run_evaluation_task"
            for r in records
        )


@pytest.mark.django_db(transaction=True)
def test_dataset_batch_rerun_keeps_pinned_version_join_when_on(monkeypatch):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.views import develop_dataset as dataset_views

    org, workspace, user = _make_org_ws_user("rerun-pin-join")
    dataset = Dataset.objects.create(
        name="rerun-pin-join-ds", organization=org, workspace=workspace
    )
    tpl = EvalTemplate.no_workspace_objects.create(
        name=f"rerun-pin-join-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=tpl,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="rerun-pin-join-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=tpl,
        pinned_version=v1,
        config={"mapping": {}},
        status=StatusType.RUNNING.value,
    )
    column = Column.objects.create(
        name="rerun-pin-join-col",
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
    version_table = f'"{EvalTemplateVersion._meta.db_table}"'

    with (
        override_settings(**{SETTING_NAME: 1}),
        CaptureQueriesContext(connection) as queries,
    ):
        dataset_views.run_evaluation_task._original_func(
            {
                "metric_ids": [str(metric.id)],
                "row_ids": [str(row.id)],
            }
        )

    assert len(submitted_rows) == 1
    assert submitted_rows[0][2]["version_number"] == v1.version_number
    standalone_version_reads = [
        q["sql"] for q in queries if f"FROM {version_table}" in q["sql"]
    ]
    assert standalone_version_reads == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("pinned", [False, True])
def test_dataset_batch_rerun_row_execution_under_version_outage_when_off(
    monkeypatch, pinned
):
    """Switch off. Unpinned rows run through an outage and log it once for the
    metric; rows of a pinned metric fail if the outage starts after setup."""
    from django.db import OperationalError
    from django.db.backends.utils import CursorWrapper
    from structlog.testing import capture_logs

    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.views import develop_dataset as dataset_views
    from model_hub.views.eval_runner import EvaluationRunner

    org, workspace, user = _make_org_ws_user("rerun-row-outage")
    dataset = Dataset.objects.create(
        name="rerun-row-outage-ds", organization=org, workspace=workspace
    )
    tpl = EvalTemplate.no_workspace_objects.create(
        name=f"rerun-row-outage-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=tpl,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="rerun-row-outage-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=tpl,
        pinned_version=v1 if pinned else None,
        config={"mapping": {}},
        status=StatusType.RUNNING.value,
    )
    column = Column.objects.create(
        name="rerun-row-outage-col",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(3)]
    for row in rows:
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=column,
            value="",
            status=CellStatus.RUNNING.value,
        )

    monkeypatch.setattr(
        EvaluationRunner,
        "_process_eval_result",
        lambda self, r, mappings: ({"reason": "ok"}, CellStatus.PASS.value, "Passed"),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a, **k: SimpleNamespace(allowed=True),
        raising=False,
    )
    monkeypatch.setattr(dataset_views, "get_mixpanel_properties", lambda **k: {})
    monkeypatch.setattr(dataset_views, "track_mixpanel_event", lambda *a, **k: None)

    version_table = f'"{EvalTemplateVersion._meta.db_table}"'
    orig_execute = CursorWrapper.execute

    outage = {"on": not pinned}

    def _failing_execute(self, sql, params=None):
        if outage["on"] and isinstance(sql, str) and version_table in sql:
            raise OperationalError("synthetic version lookup outage")
        return orig_execute(self, sql, params)

    run_row = dataset_views._run_dataset_evaluation_row

    def _run_row_in_outage(*args):
        outage["on"] = True
        return run_row(*args)

    # Patch CursorWrapper globally so ThreadPoolExecutor row workers hit the outage too.
    monkeypatch.setattr(CursorWrapper, "execute", _failing_execute)
    monkeypatch.setattr(
        dataset_views, "_run_dataset_evaluation_row", _run_row_in_outage
    )

    with override_settings(**{SETTING_NAME: 0}), capture_logs() as records:
        dataset_views.run_evaluation_task._original_func(
            {
                "metric_ids": [str(metric.id)],
                "row_ids": [str(row.id) for row in rows],
            }
        )

    metric.refresh_from_db()
    cells = list(Cell.objects.filter(column=column))
    lookups_logged = [r for r in records if r.get("event") == "version_tracking_failed"]
    if pinned:
        assert metric.status == StatusType.FAILED.value
        assert {c.status for c in cells} == {CellStatus.ERROR.value}
    else:
        assert metric.status == StatusType.COMPLETED.value
        assert {(c.status, c.value) for c in cells} == {
            (CellStatus.PASS.value, "Passed")
        }
        assert len(lookups_logged) == 1


def _patch_composite_runner_side_effects(
    monkeypatch, captured_logs, *, return_data=0.8
):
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
            log_id=f"log-comp-runner-{len(captured_logs)}",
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
        raising=False,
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
    monkeypatch.setattr(
        "model_hub.services.experiment_utils.is_user_eval_stopped",
        lambda *_a, **_kw: False,
    )
    return created


def _make_composite_runner_fixture(
    prefix: str,
    *,
    child_count: int = 1,
    child_pinned: bool = False,
    soft_deleted_pin: bool = False,
    metric_pinned: bool = False,
    aggregation_enabled: bool = True,
    aggregation_function: str = "pass_rate",
    initial_status: str | None = None,
):
    from model_hub.models.choices import CellStatus, StatusType
    from model_hub.models.develop_dataset import Cell, Row

    org, workspace, user = _make_org_ws_user(prefix)
    dataset = Dataset.objects.create(
        name=f"{prefix}-ds", organization=org, workspace=workspace
    )
    input_col = Column.objects.create(
        name="input",
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        data_type="text",
    )
    dataset.column_order = [str(input_col.id)]
    dataset.save(update_fields=["column_order"])
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        column=input_col,
        row=row,
        value="hello",
        status=CellStatus.PASS.value,
    )

    parent = _make_composite_parent(
        org,
        workspace,
        aggregation_enabled=aggregation_enabled,
        aggregation_function=aggregation_function,
        pass_threshold=0.5,
    )
    parent_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=parent,
        config_snapshot={"aggregation": aggregation_function},
        criteria="",
        model="gpt-4o-mini",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    child_versions = []
    for idx in range(child_count):
        child = EvalTemplate.no_workspace_objects.create(
            name=f"{prefix}-child-{idx}-{uuid.uuid4().hex[:8]}",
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
            pass_threshold=0.1,
            visible_ui=True,
        )
        v_pin = EvalTemplateVersion.objects.create_version(
            eval_template=child,
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "score",
                "required_keys": ["input"],
                "rule_prompt": "PINNED {{input}}",
                "model": "turing_small",
            },
            criteria="PINNED {{input}}",
            model="turing_small",
            output_type_normalized="percentage",
            pass_threshold=0.9,
            user=user,
            organization=org,
            workspace=workspace,
            make_default=not soft_deleted_pin,
        )
        if soft_deleted_pin:
            EvalTemplateVersion.objects.create_version(
                eval_template=child,
                config_snapshot={
                    "eval_type_id": "CustomPromptEvaluator",
                    "output": "score",
                    "required_keys": ["input"],
                    "rule_prompt": "LIVE DEFAULT {{input}}",
                    "model": "turing_flash",
                },
                criteria="LIVE DEFAULT {{input}}",
                model="turing_flash",
                output_type_normalized="percentage",
                pass_threshold=0.1,
                user=user,
                organization=org,
                workspace=workspace,
                make_default=True,
            )
            EvalTemplateVersion.all_objects.filter(pk=v_pin.pk).update(deleted=True)
            v_pin.refresh_from_db()
        CompositeEvalChild.objects.create(
            parent=parent,
            child=child,
            pinned_version=v_pin if child_pinned else None,
            order=idx,
            weight=1.0,
        )
        child_versions.append(v_pin)

    metric = UserEvalMetric.objects.create(
        name=f"{prefix}-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        user=user,
        template=parent,
        pinned_version=parent_v1 if metric_pinned else None,
        config={"mapping": {"input": str(input_col.id)}},
        status=initial_status or StatusType.NOT_STARTED.value,
    )
    return SimpleNamespace(
        org=org,
        workspace=workspace,
        user=user,
        dataset=dataset,
        row=row,
        parent=parent,
        parent_v1=parent_v1,
        child_versions=child_versions,
        metric=metric,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("metric_pinned", [False, True])
def test_composite_runner_unpinned_children_survive_switch_off_version_outage(
    monkeypatch, metric_pinned
):
    from structlog.testing import capture_logs

    from model_hub.models.choices import CellStatus, StatusType
    from model_hub.models.develop_dataset import Cell
    from model_hub.models.evaluation import (
        Evaluation,
    )
    from model_hub.models.evaluation import (
        StatusChoices as EvaluationStatusChoices,
    )
    from model_hub.tasks.composite_runner import CompositeEvaluationRunner
    from tfc.middleware.workspace_context import get_current_workspace

    assert get_current_workspace() is None
    fx = _make_composite_runner_fixture(
        "comp-outage-unpinned",
        child_pinned=False,
        metric_pinned=metric_pinned,
    )
    captured_logs = []
    _patch_composite_runner_side_effects(monkeypatch, captured_logs, return_data=0.8)

    with (
        override_settings(**{SETTING_NAME: 0}),
        _fail_version_reads(),
        capture_logs() as records,
    ):
        runner = CompositeEvaluationRunner(user_eval_metric_id=fx.metric.id)
        runner.run_prompt(row_ids=[fx.row.id])

    assert runner.user_eval_metric is not None
    assert runner.user_eval_metric.status == StatusType.COMPLETED.value
    fx.metric.refresh_from_db()
    assert fx.metric.status == StatusType.COMPLETED.value

    eval_col = Column.objects.get(
        dataset=fx.dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(fx.metric.id),
        deleted=False,
    )
    cell = Cell.objects.get(dataset=fx.dataset, column=eval_col, row=fx.row)
    assert cell.status == CellStatus.PASS.value

    parent_eval = Evaluation.objects.get(
        eval_template=fx.parent, parent_evaluation__isnull=True
    )
    child_eval = Evaluation.objects.get(parent_evaluation=parent_eval)
    assert parent_eval.status == EvaluationStatusChoices.COMPLETED
    assert child_eval.status == EvaluationStatusChoices.COMPLETED

    assert any(
        r.get("event") == "version_tracking_failed"
        and r.get("path") == "views.utils.evals.run_eval_func"
        for r in records
    )


@pytest.mark.django_db
@pytest.mark.parametrize("soft_deleted_pin", [False, True])
def test_composite_runner_mid_run_outage_completes_with_cached_child_pin(
    monkeypatch, soft_deleted_pin
):
    from model_hub.models.choices import CellStatus, StatusType
    from model_hub.models.develop_dataset import Cell
    from model_hub.tasks.composite_runner import CompositeEvaluationRunner

    fx = _make_composite_runner_fixture(
        "comp-mid-outage-pin",
        child_pinned=True,
        soft_deleted_pin=soft_deleted_pin,
        metric_pinned=True,
    )
    child_v1 = fx.child_versions[0]

    captured_logs = []
    created = _patch_composite_runner_side_effects(
        monkeypatch, captured_logs, return_data=0.6
    )
    seen_runtime_configs = []
    real_run_eval_func = evals_module.run_eval_func

    def spy_run_eval_func(runtime_config, *args, **kwargs):
        seen_runtime_configs.append(dict(runtime_config))
        return real_run_eval_func(runtime_config, *args, **kwargs)

    monkeypatch.setattr(evals_module, "run_eval_func", spy_run_eval_func)

    with override_settings(**{SETTING_NAME: 0}):
        runner = CompositeEvaluationRunner(user_eval_metric_id=fx.metric.id)
        with _fail_version_reads():
            runner.run_prompt(row_ids=[fx.row.id])

    assert runner.user_eval_metric is not None
    assert runner.user_eval_metric.status == StatusType.COMPLETED.value
    fx.metric.refresh_from_db()
    assert fx.metric.status == StatusType.COMPLETED.value

    assert len(created) == 1
    assert created[0].kwargs["model"] == "turing_small"
    assert len(seen_runtime_configs) == 1
    assert seen_runtime_configs[0].get("criteria") == "PINNED {{input}}"
    assert seen_runtime_configs[0].get("rule_prompt") == "PINNED {{input}}"
    assert len(captured_logs) == 1
    assert captured_logs[0]["config"].get("version_id") == str(child_v1.id)
    assert captured_logs[0]["config"].get("version_number") == child_v1.version_number

    eval_col = Column.objects.get(
        dataset=fx.dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(fx.metric.id),
        deleted=False,
    )
    cell = Cell.objects.get(dataset=fx.dataset, column=eval_col, row=fx.row)
    assert cell.status == CellStatus.PASS.value
    # Score 0.6 < pinned threshold 0.9 -> fails pass_rate (row threshold 0.1 would pass).
    assert json.loads(cell.value_infos)["aggregate_pass"] is False


@pytest.mark.django_db
def test_composite_runner_error_path_under_outage_marks_error_and_stops_cells(
    monkeypatch,
):
    from model_hub.models.choices import CellStatus, StatusType
    from model_hub.models.develop_dataset import Cell
    from model_hub.tasks.composite_runner import CompositeEvaluationRunner

    fx = _make_composite_runner_fixture(
        "comp-err-outage",
        child_pinned=False,
        metric_pinned=True,
        initial_status=StatusType.RUNNING.value,
    )
    assert fx.metric.organization_id == fx.dataset.organization_id
    eval_col = Column.objects.create(
        name=fx.metric.name,
        dataset=fx.dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(fx.metric.id),
        data_type="text",
    )
    running_cell = Cell.objects.create(
        dataset=fx.dataset,
        column=eval_col,
        row=fx.row,
        value="",
        status=CellStatus.RUNNING.value,
    )

    with override_settings(**{SETTING_NAME: 0}):
        runner = CompositeEvaluationRunner(user_eval_metric_id=fx.metric.id)
        monkeypatch.setattr(
            runner,
            "_get_or_create_column",
            MagicMock(side_effect=RuntimeError("synthetic composite failure")),
        )
        with _fail_version_reads():
            with pytest.raises(RuntimeError, match="synthetic composite failure"):
                runner.run_prompt(row_ids=[fx.row.id])

    assert runner.user_eval_metric is not None
    assert runner.user_eval_metric.status == StatusType.ERROR.value
    fx.metric.refresh_from_db()
    assert fx.metric.status == StatusType.ERROR.value
    running_cell.refresh_from_db()
    assert running_cell.status == CellStatus.ERROR.value


@pytest.mark.django_db
@pytest.mark.parametrize(
    "enabled,child_pinned",
    [(1, False), (1, True), (0, True)],
)
def test_composite_runner_load_raises_loudly_on_outage_when_on_or_child_pinned(
    enabled, child_pinned
):
    from django.db import OperationalError

    from model_hub.models.choices import StatusType
    from model_hub.tasks.composite_runner import CompositeEvaluationRunner

    fx = _make_composite_runner_fixture(
        "comp-load-outage",
        child_pinned=child_pinned,
        metric_pinned=False,
        initial_status=StatusType.RUNNING.value,
    )

    with (
        override_settings(**{SETTING_NAME: enabled}),
        _fail_version_reads(),
        pytest.raises(OperationalError),
    ):
        CompositeEvaluationRunner(user_eval_metric_id=fx.metric.id)

    fx.metric.refresh_from_db()
    assert fx.metric.status == StatusType.RUNNING.value


@pytest.mark.django_db
def test_composite_runner_load_query_plan_and_batch_prefetch():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from model_hub.tasks.composite_runner import CompositeEvaluationRunner

    version_table = f'"{EvalTemplateVersion._meta.db_table}"'
    fx_pinned = _make_composite_runner_fixture(
        "comp-qplan-pinned", child_count=2, child_pinned=True
    )
    fx_unpinned = _make_composite_runner_fixture(
        "comp-qplan-unpinned", child_count=2, child_pinned=False
    )

    with (
        override_settings(**{SETTING_NAME: 1}),
        CaptureQueriesContext(connection) as q_on,
    ):
        runner_on = CompositeEvaluationRunner(user_eval_metric_id=fx_pinned.metric.id)
    assert [q["sql"] for q in q_on if f"FROM {version_table}" in q["sql"]] == []
    with CaptureQueriesContext(connection) as q_on_access:
        assert [link.pinned_version_id for link in runner_on.children] == [
            v.id for v in fx_pinned.child_versions
        ]
        _ = [link.pinned_version for link in runner_on.children]
    assert len(q_on_access) == 0

    with (
        override_settings(**{SETTING_NAME: 0}),
        CaptureQueriesContext(connection) as q_off_pinned,
    ):
        runner_off_pinned = CompositeEvaluationRunner(
            user_eval_metric_id=fx_pinned.metric.id
        )
    standalone_off_pinned = [
        q["sql"] for q in q_off_pinned if f"FROM {version_table}" in q["sql"]
    ]
    assert len(standalone_off_pinned) == 1
    assert [
        q["sql"]
        for q in q_off_pinned
        if "JOIN" in q["sql"] and version_table in q["sql"]
    ] == []
    with CaptureQueriesContext(connection) as q_off_access:
        _ = [link.pinned_version for link in runner_off_pinned.children]
    assert len(q_off_access) == 0

    with (
        override_settings(**{SETTING_NAME: 0}),
        CaptureQueriesContext(connection) as q_off_unpinned,
    ):
        CompositeEvaluationRunner(user_eval_metric_id=fx_unpinned.metric.id)
    assert [q["sql"] for q in q_off_unpinned if version_table in q["sql"]] == []
