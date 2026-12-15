"""Tests covering versioned eval switch parity across runner, tracer, prompt, playground, and SDK callers."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from evaluations.engine import instance as instance_module
from evaluations.engine.instance import resolve_version
from evaluations.engine.runner import EvalResult
from model_hub.models.choices import CellStatus, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_template_as_of import (
    TemplateCopyNotSaveable,
    is_template_version_copy,
)
from model_hub.views import develop_dataset as develop_dataset_module
from model_hub.views import prompt_template as prompt_template_module
from model_hub.views import separate_evals as separate_evals_module
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.utils import evals as evals_module
from model_hub.views.utils.evals import run_eval_func
from sdk.utils import evaluations as sdk_evaluations_module
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.utils import eval as tracer_eval_module

SETTING_NAME = "EVAL_BUILD_FROM_VERSION_ENABLED"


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


def _add_owner_membership(org, workspace, user):
    """The Owner membership and default-workspace seat the product gives the
    user who creates an organization, as the root conftest ``user`` fixture
    does. A view reads the request's workspace scope through them."""
    from accounts.models.workspace import WorkspaceMembership

    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )


def _fail_version_reads():
    table = f'"{EvalTemplateVersion._meta.db_table}"'

    def wrapper(execute, sql, params, many, context):
        if table in sql:
            raise OperationalError("synthetic version lookup outage")
        return execute(sql, params, many, context)

    return connection.execute_wrapper(wrapper)


class _RecordingEvaluator:
    cost = {"total_cost": 0}
    token_usage = {}

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.run_kwargs = None

    def run(self, **kwargs):
        self.run_kwargs = kwargs
        return SimpleNamespace(
            eval_results=[
                {
                    "data": "Yes",
                    "failure": False,
                    "reason": "ok",
                    "runtime": 0.01,
                    "model": self.kwargs.get("model", "turing_large"),
                    "metrics": None,
                    "metadata": None,
                }
            ]
        )


def _patch_run_eval_func_side_effects(monkeypatch, captured_logs):
    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        captured_logs.append(
            {"api_call_type": api_call_type, "config": dict(config or {})}
        )
        return SimpleNamespace(
            log_id="log-caller-001",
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


# =============================================================================
# 1. run_eval_func switch-OFF must not overlay version snapshot in runner
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_run_eval_func_runner_effective_config_respects_switch_state(
    monkeypatch, enabled
):
    org, workspace, user = _make_org_ws_user("evalfunc-off")
    row_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "Pass/Fail",
        "required_keys": ["row_input"],
        "rule_prompt": "ROW {{row_input}}",
        "model": "turing_large",
    }
    template = EvalTemplate.no_workspace_objects.create(
        name=f"evalfunc-off-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(row_config),
        criteria="ROW {{row_input}}",
        model="turing_large",
        pass_threshold=0.5,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["v1_input"],
            "rule_prompt": "V1 {{v1_input}}",
            "model": "turing_large",
        },
        criteria="V1 {{v1_input}}",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    captured_logs = []
    created = []
    _patch_run_eval_func_side_effects(monkeypatch, captured_logs)

    class _SpyEvaluator(_RecordingEvaluator):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created.append(self)

    monkeypatch.setattr(
        evals_module, "CustomPromptEvaluator", _SpyEvaluator, raising=False
    )
    monkeypatch.setattr(
        "evaluations.engine.registry.get_eval_class",
        lambda _eval_id: _SpyEvaluator,
    )

    with override_settings(**{SETTING_NAME: enabled}):
        run_eval_func(
            {"config": {}, "params": {}},
            {"row_input": "alpha", "v1_input": "beta"},
            template,
            org,
            model="turing_large",
            workspace=workspace,
            source="eval_playground",
        )

    assert len(created) == 1
    expected_keys = ["v1_input"] if enabled else ["row_input"]
    assert created[0].run_kwargs["required_keys"] == expected_keys
    assert captured_logs[0]["config"]["version_id"] == str(v1.id)
    assert captured_logs[0]["config"]["version_number"] == v1.version_number


# =============================================================================
# 2. Observe/Tracer span, trace, and session paths + loud stamping errors
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_tracer_version_lookup_error_logged_when_off_and_raised_when_on(
    monkeypatch, enabled
):
    from structlog.testing import capture_logs

    org, workspace, user = _make_org_ws_user("tracer-stamp-err")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"tracer-stamp-err-{uuid.uuid4().hex[:8]}",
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
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria="V1 {{input}}",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    if enabled:
        with (
            override_settings(**{SETTING_NAME: 1}),
            _fail_version_reads(),
            pytest.raises(OperationalError),
        ):
            tracer_eval_module._stamp_eval_version({}, template)
        with (
            override_settings(**{SETTING_NAME: 1}),
            _fail_version_reads(),
            pytest.raises(OperationalError),
        ):
            tracer_eval_module._prepare_tracer_eval_template(template, organization=org)
    else:
        source_config = {}
        with (
            override_settings(**{SETTING_NAME: 0}),
            _fail_version_reads(),
            capture_logs() as stamp_records,
        ):
            tracer_eval_module._stamp_eval_version(source_config, template)
        assert "version_id" not in source_config
        assert "version_number" not in source_config
        assert any(
            r.get("event") == "version_tracking_failed" and r.get("path")
            for r in stamp_records
        )

        # Full tracer run path (_execute_evaluation -> _prepare_tracer_eval_template -> billing).
        billing_configs = []

        def fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
            billing_configs.append(dict(config or {}))
            return SimpleNamespace(
                log_id="log-tracer-err-off",
                config=json.dumps(config or {}, default=str),
                status=APICallStatusChoices.PROCESSING.value,
                input_token_count=0,
                save=MagicMock(),
            )

        project = SimpleNamespace(
            id=uuid.uuid4(),
            organization=org,
            workspace=workspace,
            config=[],
            save=MagicMock(),
        )
        project_version = SimpleNamespace(id=uuid.uuid4(), config=[], save=MagicMock())
        trace = SimpleNamespace(
            id=uuid.uuid4(), project=project, project_id=project.id, session=None
        )
        span = SimpleNamespace(
            id=str(uuid.uuid4()),
            trace=trace,
            trace_id=trace.id,
            project=project,
            project_id=project.id,
            project_version=project_version,
        )
        custom_cfg = SimpleNamespace(
            id=uuid.uuid4(),
            name="tracer-err-cfg",
            eval_template=template,
            model=None,
            kb_id=None,
            project_id=project.id,
            config={},
            error_localizer=False,
        )
        seen_templates = []

        def fake_run_eval(req):
            seen_templates.append(req.eval_template)
            return SimpleNamespace(
                failure=False,
                output=True,
                reason="ok",
                runtime=0.01,
                cost={"total_cost": 0},
                token_usage={},
                evaluator=SimpleNamespace(model="turing_large"),
            )

        monkeypatch.setattr(
            tracer_eval_module,
            "log_and_deduct_cost_for_api_request",
            fake_log_and_deduct,
        )
        monkeypatch.setattr(
            tracer_eval_module, "_inject_ground_truth", lambda rp, *_, **__: rp
        )
        monkeypatch.setattr(
            tracer_eval_module, "_collect_run_warnings", lambda *_, **__: []
        )
        monkeypatch.setattr(
            tracer_eval_module, "_emit_eval_billing", lambda *_, **__: None
        )
        monkeypatch.setattr(
            tracer_eval_module,
            "_persist_eval_logger",
            lambda _kw: SimpleNamespace(id=uuid.uuid4()),
        )
        monkeypatch.setattr("evaluations.engine.run_eval", fake_run_eval)
        monkeypatch.setattr(
            tracer_eval_module, "run_eval", fake_run_eval, raising=False
        )
        monkeypatch.setattr(
            "tracer.services.eval_tasks.entries.in_engine_write_mode", lambda: True
        )
        monkeypatch.setattr(
            tracer_eval_module.CustomEvalConfig.objects,
            "using",
            lambda *_: SimpleNamespace(get=lambda **_: custom_cfg),
        )

        with (
            override_settings(**{SETTING_NAME: 0}),
            _fail_version_reads(),
            capture_logs() as run_records,
        ):
            tracer_eval_module._execute_evaluation(
                span.id,
                custom_cfg.id,
                None,
                "observe",
                run_params={"input": "hello"},
                observation_span=span,
            )

        assert seen_templates == [template]
        assert len(billing_configs) == 1
        assert "version_id" not in billing_configs[0]
        assert "version_number" not in billing_configs[0]
        assert any(
            r.get("event") == "version_tracking_failed" and r.get("path")
            for r in run_records
        )


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize("pinned", [False, True])
def test_dataset_single_task_version_lookup_error_logged_when_off_and_raised_when_on(
    monkeypatch, enabled, pinned
):
    """process_evaluation_single_task -> process_single_evaluation -> EvaluationRunner
    survives a version-table outage when off (logging version_tracking_failed) and raises when on."""
    from structlog.testing import capture_logs

    from model_hub.models.choices import StatusType
    from model_hub.models.develop_dataset import Dataset
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.tasks import user_evaluation as user_eval_task_module
    from model_hub.views.eval_runner import EvaluationRunner

    org, workspace, user = _make_org_ws_user("task-db-err")
    dataset = Dataset.objects.create(
        name="task-db-err-ds", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"task-db-err-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="task-db-err-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        pinned_version=v1 if pinned else None,
        config={"mapping": {}},
    )

    captured_runners = []

    def _capture_run_prompt(self):
        captured_runners.append(
            {
                "source_configs": dict(self.source_configs or {}),
                "resolved_version": self._resolved_version,
                "version_number": self.version_number,
                "in_memory_status": self.user_eval_metric.status,
            }
        )
        return None

    monkeypatch.setattr(EvaluationRunner, "run_prompt", _capture_run_prompt)
    monkeypatch.setattr(user_eval_task_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_k: SimpleNamespace(allowed=True),
        raising=False,
    )
    monkeypatch.setattr(
        user_eval_task_module, "get_mixpanel_properties", lambda **_k: {}
    )
    monkeypatch.setattr(
        user_eval_task_module, "track_mixpanel_event", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "is_running",
        lambda *_a, **_k: False,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "mark_running",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "mark_completed",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "clear_cancel_flag",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "should_cancel",
        lambda *_a, **_k: False,
    )

    payload = {"type": "single", "eval_id": str(metric.id)}
    if enabled or pinned:
        with (
            override_settings(**{SETTING_NAME: enabled}),
            _fail_version_reads(),
            pytest.raises(OperationalError),
        ):
            user_eval_task_module.process_evaluation_single_task._original_func(payload)
        assert captured_runners == []
    else:
        with (
            override_settings(**{SETTING_NAME: 0}),
            _fail_version_reads(),
            capture_logs() as records,
        ):
            user_eval_task_module.process_evaluation_single_task._original_func(payload)
        assert len(captured_runners) == 1
        assert "version_id" not in captured_runners[0]["source_configs"]
        assert "version_number" not in captured_runners[0]["source_configs"]
        assert captured_runners[0]["resolved_version"] is None
        assert captured_runners[0]["version_number"] is None
        assert captured_runners[0]["in_memory_status"] == StatusType.RUNNING.value
        metric.refresh_from_db()
        assert metric.status == StatusType.RUNNING.value
        logged_paths = {
            r.get("path")
            for r in records
            if r.get("event") == "version_tracking_failed"
        }
        assert "tasks.user_evaluation.process_single_evaluation" in logged_paths
        assert (
            "views.eval_runner.EvaluationRunner._initialize_eval_metric" in logged_paths
        )


@pytest.mark.django_db
def test_dataset_single_task_keeps_pinned_version_join_when_on(monkeypatch):
    from django.test.utils import CaptureQueriesContext

    from model_hub.models.develop_dataset import Dataset
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.tasks import user_evaluation as user_eval_task_module

    org, workspace, user = _make_org_ws_user("task-pin-join")
    dataset = Dataset.objects.create(
        name="task-pin-join-ds", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"task-pin-join-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="task-pin-join-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        pinned_version=v1,
        config={"mapping": {}},
    )
    seen = []
    monkeypatch.setattr(user_eval_task_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        user_eval_task_module,
        "process_single_evaluation",
        lambda obj: seen.append(obj.pinned_version),
    )
    version_table = f'"{EvalTemplateVersion._meta.db_table}"'

    with (
        override_settings(**{SETTING_NAME: 1}),
        CaptureQueriesContext(connection) as queries,
    ):
        user_eval_task_module.process_evaluation_single_task._original_func(
            {"type": "single", "eval_id": str(metric.id)}
        )

    assert seen == [v1]
    standalone_version_reads = [
        q["sql"] for q in queries if f"FROM {version_table}" in q["sql"]
    ]
    assert standalone_version_reads == []


@pytest.mark.django_db(transaction=True)
def test_run_prompt_completion_survives_version_outage_when_off_pinned(monkeypatch):
    from model_hub.models.choices import StatusType
    from model_hub.models.develop_dataset import Dataset
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.views.eval_runner import EvaluationRunner

    org, workspace, user = _make_org_ws_user("run-prompt-ok")
    dataset = Dataset.objects.create(
        name="run-prompt-ok-ds", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"run-prompt-ok-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="run-prompt-ok-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        pinned_version=v1,
        config={"mapping": {}},
    )

    monkeypatch.setattr(
        EvaluationRunner, "update_cell", lambda self, row_ids=None: None
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_k: SimpleNamespace(allowed=True),
        raising=False,
    )

    with override_settings(**{SETTING_NAME: 0}):
        runner = EvaluationRunner(user_eval_metric_id=metric.id)
        # The outage starts once the run has loaded its version.
        with _fail_version_reads():
            runner.run_prompt()

    assert runner.user_eval_metric.status == StatusType.COMPLETED.value
    metric.refresh_from_db()
    assert metric.status == StatusType.COMPLETED.value


@pytest.mark.django_db(transaction=True)
def test_run_prompt_error_path_marks_error_and_stops_cells_during_version_outage_when_off_pinned(
    monkeypatch,
):
    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.views.eval_runner import EvaluationRunner

    org, workspace, user = _make_org_ws_user("run-prompt-err")
    dataset = Dataset.objects.create(
        name="run-prompt-err-ds", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"run-prompt-err-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="run-prompt-err-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        pinned_version=v1,
        config={"mapping": {}},
    )
    column = Column.objects.create(
        name="run-prompt-err-col",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )
    row = Row.objects.create(dataset=dataset, order=0)
    cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=column,
        value="",
        status=CellStatus.RUNNING.value,
    )

    def _fail_update_cell(self, row_ids=None):
        raise RuntimeError("synthetic row failure")

    monkeypatch.setattr(EvaluationRunner, "update_cell", _fail_update_cell)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_k: SimpleNamespace(allowed=True),
        raising=False,
    )

    with override_settings(**{SETTING_NAME: 0}):
        runner = EvaluationRunner(user_eval_metric_id=metric.id)
        # The outage starts once the run has loaded its version.
        with _fail_version_reads():
            with pytest.raises(RuntimeError, match="synthetic row failure"):
                runner.run_prompt()

    assert runner.user_eval_metric.status == StatusType.ERROR.value
    metric.refresh_from_db()
    assert metric.status == StatusType.ERROR.value
    cell.refresh_from_db()
    assert cell.status == CellStatus.ERROR.value


@pytest.mark.django_db
def test_check_and_update_eval_status_survives_version_outage_when_off_pinned(
    monkeypatch,
):
    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.views import eval_runner as eval_runner_module
    from model_hub.views.eval_runner import EvaluationRunner

    org, workspace, user = _make_org_ws_user("check-status-outage")
    dataset = Dataset.objects.create(
        name="check-status-ds", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"check-status-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="check-status-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        pinned_version=v1,
        config={"mapping": {}},
        status=StatusType.RUNNING.value,
    )
    column = Column.objects.create(
        name="check-status-col",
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
        value="Passed",
        status=CellStatus.PASS.value,
    )
    tracked_events = []
    monkeypatch.setattr(eval_runner_module, "get_mixpanel_properties", lambda **_k: {})
    monkeypatch.setattr(
        eval_runner_module,
        "track_mixpanel_event",
        lambda event, props: tracked_events.append(event),
    )

    with override_settings(**{SETTING_NAME: 0}):
        runner = EvaluationRunner(
            user_eval_metric_id=metric.id, update_metric_status=False
        )
        # The outage starts once the run has loaded its version.
        with _fail_version_reads():
            runner._check_and_update_eval_status(column.id)

    assert runner.user_eval_metric.status == StatusType.COMPLETED.value
    metric.refresh_from_db()
    assert metric.status == StatusType.COMPLETED.value
    assert len(tracked_events) == 1


@pytest.mark.django_db(transaction=True)
def test_run_prompt_usage_denial_survives_version_outage_when_off_pinned(monkeypatch):
    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.views.eval_runner import EvaluationRunner

    org, workspace, user = _make_org_ws_user("run-prompt-limit")
    dataset = Dataset.objects.create(
        name="run-prompt-limit-ds", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"run-prompt-limit-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="run-prompt-limit-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        pinned_version=v1,
        config={"mapping": {}},
    )
    column = Column.objects.create(
        name="run-prompt-limit-col",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )
    row = Row.objects.create(dataset=dataset, order=0)
    cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=column,
        value="",
        status=CellStatus.RUNNING.value,
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_k: SimpleNamespace(
            allowed=False,
            reason="limit",
            error_code="USAGE_LIMIT",
            dimension="evals",
            current_usage=1,
            limit=1,
            upgrade_cta=None,
        ),
        raising=False,
    )

    with override_settings(**{SETTING_NAME: 0}):
        runner = EvaluationRunner(user_eval_metric_id=metric.id)
        # The outage starts once the run has loaded its version.
        with _fail_version_reads():
            with pytest.raises(ValueError, match="limit"):
                runner.run_prompt()

    metric.refresh_from_db()
    assert metric.status == StatusType.ERROR.value
    cell.refresh_from_db()
    assert cell.status == CellStatus.ERROR.value


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "case",
    [
        "single_usage_denied",
        "single_agent_denied",
        "experiment_usage_denied",
        "single_skip_prompt",
    ],
)
def test_task_status_writes_survive_version_outage_when_off_pinned(monkeypatch, case):
    from model_hub.models.choices import SourceChoices, StatusType
    from model_hub.models.develop_dataset import Column, Dataset
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.models.run_prompt import RunPrompter
    from model_hub.tasks import user_evaluation as user_eval_task_module
    from model_hub.views.eval_runner import EvaluationRunner

    org, workspace, user = _make_org_ws_user(f"task-status-{case}")
    dataset = Dataset.objects.create(
        name=f"task-status-ds-{case}", organization=org, workspace=workspace
    )

    eval_type = "agent" if case == "single_agent_denied" else "llm"
    metric_config = {"mapping": {}}
    if case == "single_skip_prompt":
        prompter = RunPrompter.objects.create(
            dataset=dataset,
            model="gpt-4o-mini",
            name="dep-prompt",
            organization=org,
            workspace=workspace,
            status=StatusType.RUNNING.value,
        )
        prompt_col = Column.objects.create(
            name="dep-prompt-col",
            dataset=dataset,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=str(prompter.id),
            data_type="text",
        )
        metric_config = {"mapping": {"input": str(prompt_col.id)}}

    tpl = EvalTemplate.no_workspace_objects.create(
        name=f"task-status-{case}-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type=eval_type,
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    ver = EvalTemplateVersion.objects.create_version(
        eval_template=tpl,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name=f"task-status-metric-{case}",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=tpl,
        pinned_version=ver,
        config=metric_config,
    )

    denied_usage = SimpleNamespace(
        allowed=False,
        reason="limit",
        error_code="USAGE_LIMIT",
        dimension="evals",
        current_usage=1,
        limit=1,
        upgrade_cta=None,
    )
    monkeypatch.setattr(user_eval_task_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        user_eval_task_module, "get_mixpanel_properties", lambda **_k: {}
    )
    monkeypatch.setattr(
        user_eval_task_module, "track_mixpanel_event", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "is_running",
        lambda *_a, **_k: False,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "mark_running",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "mark_completed",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "clear_cancel_flag",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        user_eval_task_module.evaluation_tracker,
        "should_cancel",
        lambda *_a, **_k: False,
    )

    if case in ("single_usage_denied", "experiment_usage_denied"):
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *_a, **_k: denied_usage,
            raising=False,
        )
        task_type = "experiment" if case == "experiment_usage_denied" else "single"
        with override_settings(**{SETTING_NAME: 0}), _fail_version_reads():
            with pytest.raises(ValueError, match="limit"):
                user_eval_task_module.process_evaluation_single_task._original_func(
                    {"type": task_type, "eval_id": str(metric.id)}
                )
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value
    elif case == "single_agent_denied":
        monkeypatch.setattr(
            "tfc.capabilities.service.is_configured", lambda: True, raising=False
        )
        monkeypatch.setattr(
            "tfc.capabilities.service.check",
            lambda *_a, **_k: SimpleNamespace(allowed=False),
            raising=False,
        )
        with override_settings(**{SETTING_NAME: 0}), _fail_version_reads():
            with pytest.raises(ValueError, match="Agent evaluations are not available"):
                user_eval_task_module.process_evaluation_single_task._original_func(
                    {"type": "single", "eval_id": str(metric.id)}
                )
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value
    else:
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *_a, **_k: SimpleNamespace(allowed=True),
            raising=False,
        )
        monkeypatch.setattr(
            EvaluationRunner,
            "run_prompt",
            lambda self: (_ for _ in ()).throw(
                AssertionError(
                    "run_prompt must not run when dependent prompt is running"
                )
            ),
        )
        previous_updated_at = metric.updated_at - timedelta(minutes=5)
        UserEvalMetric.objects.filter(id=metric.id).update(
            updated_at=previous_updated_at
        )
        metric.refresh_from_db()
        previous_updated_at = metric.updated_at
        # The outage starts after the runner is built, before the skip's write.
        outage = _fail_version_reads()
        columns_used = EvaluationRunner._get_all_column_ids_being_used

        def _columns_then_outage(self):
            columns = columns_used(self)
            outage.__enter__()
            return columns

        monkeypatch.setattr(
            EvaluationRunner, "_get_all_column_ids_being_used", _columns_then_outage
        )
        with override_settings(**{SETTING_NAME: 0}):
            try:
                user_eval_task_module.process_evaluation_single_task._original_func(
                    {"type": "single", "eval_id": str(metric.id)}
                )
            finally:
                outage.__exit__(None, None, None)
        metric.refresh_from_db()
        assert metric.status == StatusType.NOT_STARTED.value
        assert metric.updated_at > previous_updated_at


@pytest.mark.django_db(transaction=True)
def test_stop_user_eval_view_survives_version_outage_when_off_pinned(monkeypatch):
    from rest_framework.test import APIClient

    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.models.evals_metric import UserEvalMetric
    from tfc.utils.distributed_state import evaluation_tracker

    org, workspace, user = _make_org_ws_user("stop-eval-outage")
    _add_owner_membership(org, workspace, user)
    dataset = Dataset.objects.create(
        name="stop-eval-outage-ds", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"stop-eval-outage-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
        criteria="ROW",
        model="turing_large",
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"eval_type_id": "CustomPromptEvaluator"},
        criteria="V1",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="stop-eval-outage-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        pinned_version=v1,
        config={"mapping": {}},
        status=StatusType.RUNNING.value,
    )
    previous_updated_at = metric.updated_at - timedelta(minutes=5)
    UserEvalMetric.objects.filter(id=metric.id).update(updated_at=previous_updated_at)
    metric.refresh_from_db()
    previous_updated_at = metric.updated_at
    eval_column = Column.objects.create(
        name="stop-eval-col",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )
    reason_column = Column.objects.create(
        name="stop-eval-reason-col",
        dataset=dataset,
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{eval_column.id}-sourceid-{metric.id}",
        data_type="text",
    )
    row = Row.objects.create(dataset=dataset, order=0)
    eval_cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=eval_column,
        value="",
        status=CellStatus.RUNNING.value,
    )
    reason_cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=reason_column,
        value="",
        status=CellStatus.RUNNING.value,
    )
    monkeypatch.setattr(evaluation_tracker, "request_cancel", lambda *_a, **_k: None)

    key = OrgApiKey.no_workspace_objects.create(
        name=f"Stop Eval Key {uuid.uuid4().hex[:8]}",
        api_key=f"stop-eval-api-{uuid.uuid4().hex}",
        secret_key=f"stop-eval-secret-{uuid.uuid4().hex}",
        type="user",
        user=user,
        organization=org,
        workspace=workspace,
        enabled=True,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    with override_settings(**{SETTING_NAME: 0}), _fail_version_reads():
        response = client.post(
            f"/model-hub/develops/{dataset.id}/stop_user_eval/{metric.id}/",
            {},
            format="json",
        )

    assert response.status_code == 200, getattr(response, "data", response.content)
    metric.refresh_from_db()
    assert metric.status == StatusType.ERROR.value
    assert metric.updated_at > previous_updated_at
    eval_cell.refresh_from_db()
    assert eval_cell.status == CellStatus.ERROR.value
    assert eval_cell.value == "Evaluation stopped by user"
    reason_cell.refresh_from_db()
    assert reason_cell.status == CellStatus.ERROR.value
    assert reason_cell.value == "Evaluation stopped by user"


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize("path", ["span", "trace", "session"])
def test_tracer_paths_respect_switch_for_validation_billing_dual_write_and_resolution(
    monkeypatch, path, enabled
):
    org, workspace, user = _make_org_ws_user(f"tracer-{path}")
    # Draft row: Jev model, choices output, draft-only required key.
    template = EvalTemplate.no_workspace_objects.create(
        name=f"tracer-{path}-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "required_keys": ["draft_only_key"],
            "rule_prompt": "ROW {{draft_only_key}}",
            "model": "jev-latest",
        },
        criteria="ROW {{draft_only_key}}",
        model="jev-latest",
        visible_ui=True,
    )
    # Saved default V1: Turing Large, numeric score output, `input` required key.
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_large",
        },
        criteria="V1 {{input}}",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    project = SimpleNamespace(
        id=uuid.uuid4(),
        organization=org,
        workspace=workspace,
        config=[],
        save=MagicMock(),
    )
    project_version = SimpleNamespace(id=uuid.uuid4(), config=[], save=MagicMock())
    trace = SimpleNamespace(
        id=uuid.uuid4(), project=project, project_id=project.id, session=None
    )
    span = SimpleNamespace(
        id=str(uuid.uuid4()),
        trace=trace,
        trace_id=trace.id,
        project=project,
        project_id=project.id,
        project_version=project_version,
    )
    session = SimpleNamespace(id=uuid.uuid4(), project=project, project_id=project.id)
    custom_cfg = SimpleNamespace(
        id=uuid.uuid4(),
        name="tracer-cfg",
        eval_template=template,
        model=None,
        kb_id=None,
        project_id=project.id,
        config={},
        error_localizer=False,
    )

    resolve_calls = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolve_calls.append(resolved)
        return resolved

    validated_templates = []
    billed_calls = []
    run_eval_requests = []
    persisted_rows = []

    def spy_validate(tpl, run_params, **kwargs):
        validated_templates.append(tpl)
        return None, dict(run_params)

    def fake_log_and_deduct(organization, api_call_type, config=None, **kwargs):
        billed_calls.append(
            {"api_call_type": api_call_type, "config": dict(config or {})}
        )
        return SimpleNamespace(
            log_id=uuid.uuid4(),
            config=json.dumps(config or {}, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            save=MagicMock(),
        )

    def fake_run_eval(request):
        run_eval_requests.append(request)
        return EvalResult(
            value={"score": 0.8, "choice": "Yes"},
            data={"score": 0.8, "choice": "Yes"},
            reason="good",
            failure=False,
            runtime=0.01,
            model_used="turing_large",
            metrics=[{"value": 0.8}],
            metadata={},
            output_type="score" if enabled else "choices",
        )

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs", spy_validate
    )
    monkeypatch.setattr(
        tracer_eval_module, "log_and_deduct_cost_for_api_request", fake_log_and_deduct
    )
    monkeypatch.setattr(
        tracer_eval_module, "_inject_ground_truth", lambda rp, *_, **__: rp
    )
    monkeypatch.setattr(
        tracer_eval_module, "_collect_run_warnings", lambda *_, **__: []
    )
    monkeypatch.setattr(tracer_eval_module, "_emit_eval_billing", lambda *_, **__: None)
    monkeypatch.setattr(
        tracer_eval_module,
        "_persist_eval_logger",
        lambda kw: persisted_rows.append(dict(kw)) or SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr("evaluations.engine.run_eval", fake_run_eval)
    monkeypatch.setattr(tracer_eval_module, "run_eval", fake_run_eval, raising=False)
    monkeypatch.setattr(
        "tracer.services.eval_tasks.entries.in_engine_write_mode", lambda: True
    )
    monkeypatch.setattr(
        tracer_eval_module.CustomEvalConfig.objects,
        "using",
        lambda *_: SimpleNamespace(get=lambda **_: custom_cfg),
    )

    with override_settings(**{SETTING_NAME: enabled}):
        if path == "span":
            tracer_eval_module._execute_evaluation(
                span.id,
                custom_cfg.id,
                None,
                "observe",
                run_params={"input": "hello"},
                observation_span=span,
            )
        elif path == "trace":
            tracer_eval_module._execute_evaluation_for_trace(
                trace=trace,
                anchor_span=span,
                custom_eval_config=custom_cfg,
                eval_task_id=None,
                run_params={"input": "hello"},
            )
        else:
            tracer_eval_module._execute_evaluation_for_session(
                trace_session=session,
                custom_eval_config=custom_cfg,
                eval_task_id=None,
                run_params={"input": "hello"},
            )

    assert resolve_calls == [v1]
    assert len(validated_templates) == 1
    assert len(billed_calls) == 1
    assert billed_calls[0]["config"]["version_id"] == str(v1.id)
    assert billed_calls[0]["config"]["version_number"] == v1.version_number
    assert len(run_eval_requests) == 1
    assert len(persisted_rows) == 1

    if enabled:
        assert is_template_version_copy(validated_templates[0])
        assert validated_templates[0].config["required_keys"] == ["input"]
        assert (
            billed_calls[0]["api_call_type"]
            == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
        )
        assert is_template_version_copy(run_eval_requests[0].eval_template)
        assert persisted_rows[0]["output_float"] == 0.8
        assert "output_str_list" not in persisted_rows[0]
    else:
        assert not is_template_version_copy(validated_templates[0])
        assert validated_templates[0].config["required_keys"] == ["draft_only_key"]
        assert (
            billed_calls[0]["api_call_type"] == APICallTypeChoices.JEV_EVALUATOR.value
        )
        assert not is_template_version_copy(run_eval_requests[0].eval_template)
        assert persisted_rows[0]["output_str_list"] == ["Yes"]
        assert "output_float" not in persisted_rows[0]


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_tracer_span_experiment_project_config_and_error_localizer_respect_switch(
    monkeypatch, enabled
):
    org, workspace, user = _make_org_ws_user("tracer-exp-el")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"tracer-exp-el-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "model": "turing_large",
        },
        choices=["DraftOnly"],
        pass_threshold=0.95,
        model="turing_large",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "required_keys": ["input"],
            "model": "turing_large",
        },
        choices=["V1ChoiceA", "V1ChoiceB"],
        choice_scores={"V1ChoiceA": 1.0, "V1ChoiceB": 0.0},
        pass_threshold=0.4,
        criteria="V1 criteria",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    project = SimpleNamespace(
        id=uuid.uuid4(),
        organization=org,
        workspace=workspace,
        config=[],
        save=MagicMock(),
    )
    project_version = SimpleNamespace(id=uuid.uuid4(), config=[], save=MagicMock())
    trace = SimpleNamespace(
        id=uuid.uuid4(), project=project, project_id=project.id, session=None
    )
    span = SimpleNamespace(
        id=str(uuid.uuid4()),
        trace=trace,
        trace_id=trace.id,
        project=project,
        project_id=project.id,
        project_version=project_version,
    )
    custom_cfg = SimpleNamespace(
        id=uuid.uuid4(),
        name="exp-cfg",
        eval_template=template,
        model="turing_large",
        kb_id=None,
        project_id=project.id,
        config={},
        error_localizer=True,
    )

    el_calls = []
    monkeypatch.setattr(tracer_eval_module, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(
        tracer_eval_module, "_inject_ground_truth", lambda rp, *_, **__: rp
    )
    monkeypatch.setattr(
        tracer_eval_module, "_collect_run_warnings", lambda *_, **__: []
    )
    monkeypatch.setattr(tracer_eval_module, "_emit_eval_billing", lambda *_, **__: None)
    monkeypatch.setattr(
        tracer_eval_module,
        "_persist_eval_logger",
        lambda kw: SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(
        "evaluations.engine.run_eval",
        lambda req: EvalResult(
            value={"score": 0.0, "choice": "V1ChoiceB"},
            data="V1ChoiceB",
            reason="failed",
            failure=True,
            runtime=0.01,
            model_used="turing_large",
            metrics=[],
            metadata={},
            output_type="choices",
        ),
    )
    monkeypatch.setattr(
        "tracer.services.eval_tasks.entries.in_engine_write_mode", lambda: True
    )
    monkeypatch.setattr(
        tracer_eval_module.CustomEvalConfig.objects,
        "using",
        lambda *_: SimpleNamespace(get=lambda **_: custom_cfg),
    )
    monkeypatch.setattr(
        "model_hub.tasks.user_evaluation.trigger_error_localization_for_span",
        lambda **kw: el_calls.append(kw),
    )

    with override_settings(**{SETTING_NAME: enabled}):
        tracer_eval_module._execute_evaluation(
            span.id,
            custom_cfg.id,
            None,
            "experiment",
            run_params={"input": "hello"},
            observation_span=span,
        )

    registered_names = [entry["name"] for entry in project.config]
    assert len(el_calls) == 1
    if enabled:
        assert "Avg. V1ChoiceA (exp-cfg)" in registered_names
        assert "Avg. V1ChoiceB (exp-cfg)" in registered_names
        assert all("DraftOnly" not in name for name in registered_names)
        assert is_template_version_copy(el_calls[0]["eval_template"])
        assert el_calls[0]["eval_template"].pass_threshold == 0.4
    else:
        assert "Avg. exp-cfg" in registered_names
        assert all("V1ChoiceA" not in name for name in registered_names)
        assert not is_template_version_copy(el_calls[0]["eval_template"])
        assert el_calls[0]["eval_template"].pass_threshold == 0.95


# =============================================================================
# 3. prompt_template.py direct EvaluationRunner path respects switch state
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_prompt_template_run_evaluation_respects_switch_state(monkeypatch, enabled):
    org, workspace, user = _make_org_ws_user("prompt-tpl")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"prompt-tpl-{uuid.uuid4().hex[:8]}",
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
        eval_template=template,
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

    created = []

    class _SpyEvaluator(_RecordingEvaluator):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created.append(self)

    monkeypatch.setattr(
        "evaluations.engine.registry.get_eval_class", lambda _id: _SpyEvaluator
    )
    monkeypatch.setattr(
        instance_module,
        "_get_credentials_and_model",
        lambda model, *_a, **_kw: ("sk-test", "openai", model),
    )
    monkeypatch.setattr(
        prompt_template_module, "log_and_deduct_cost_for_api_request", None
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "model_hub.views.eval_runner.EvaluationRunner._feedback_examples",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        prompt_template_module,
        "model_to_dict",
        lambda _obj: {"id": str(uuid.uuid4())},
    )
    monkeypatch.setattr(
        prompt_template_module.PromptVersion.objects,
        "filter",
        lambda **_kw: SimpleNamespace(
            order_by=lambda *_a: SimpleNamespace(
                first=lambda: SimpleNamespace(id=uuid.uuid4())
            )
        ),
    )

    view = prompt_template_module.PromptTemplateViewSet()
    monkeypatch.setattr(view, "_setup_eval_params", lambda **_kw: {"input": "hello"})

    fake_prompt = SimpleNamespace(
        id=uuid.uuid4(), workspace=workspace, workspace_id=workspace.id
    )
    fake_eval = SimpleNamespace(
        eval_template=template,
        config={},
        kb_id=None,
        mapping={"input": "input"},
        prompt_template=fake_prompt,
    )

    with override_settings(**{SETTING_NAME: enabled}):
        view.run_evaluation(
            evaluation=fake_eval,
            response="assistant reply",
            messages=[{"role": "user", "content": "hi"}],
            variable_combination={},
            organization_id=org.id,
            template=fake_prompt,
        )

    assert len(created) == 1
    if enabled:
        assert created[0].kwargs["model"] == "turing_flash"
        assert created[0].kwargs["rule_prompt"] == "V1 {{input}}"
    else:
        assert created[0].kwargs["model"] == "gpt-4o-mini"
        assert created[0].kwargs["rule_prompt"] == "ROW {{input}}"


# =============================================================================
# 4. Dataset error localizer respects switch state
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize(
    "row_enabled, version_enabled",
    [
        (False, True),
        (True, False),
    ],
)
def test_dataset_error_localizer_respects_switch_state(
    monkeypatch, enabled, row_enabled, version_enabled
):
    org, workspace, user = _make_org_ws_user("ds-el-ver")
    dataset = Dataset.objects.create(
        name="ds-el-ver", organization=org, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"ds-el-ver-{uuid.uuid4().hex[:8]}",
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
        pass_threshold=0.9,
        error_localizer_enabled=row_enabled,
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_large",
        },
        criteria="V1 {{input}}",
        model="turing_large",
        pass_threshold=0.35,
        error_localizer_enabled=version_enabled,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    metric = UserEvalMetric.objects.create(
        name="ds-el-metric",
        dataset=dataset,
        organization=org,
        workspace=workspace,
        template=template,
        error_localizer=False,
        config={"mapping": {}},
    )
    col = Column.objects.create(
        name="score",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=col,
        value="Failed",
        status=CellStatus.PASS.value,
    )

    el_calls = []
    monkeypatch.setattr(
        "model_hub.tasks.user_evaluation.trigger_error_localization_for_column",
        lambda **kw: el_calls.append(kw),
    )

    with override_settings(**{SETTING_NAME: enabled}):
        runner = EvaluationRunner(
            user_eval_metric_id=metric.id, is_only_eval=True, update_metric_status=False
        )
        runner.load_user_eval_metric()
        monkeypatch.setattr(runner, "_handle_api_call", lambda *_a, **_kw: None)
        monkeypatch.setattr(runner, "_emit_cell_usage", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            runner,
            "_run_evaluation",
            lambda *_a, **_kw: (
                SimpleNamespace(
                    eval_results=[
                        {
                            "data": "Failed",
                            "failure": True,
                            "reason": "no",
                            "runtime": 0.01,
                            "model": "turing_large",
                            "metrics": None,
                            "metadata": None,
                        }
                    ]
                ),
                ["input"],
                ["val"],
                {},
                _RecordingEvaluator(),
                None,
            ),
        )
        runner._process_eval_result(row, {})

    expected_called = version_enabled if enabled else row_enabled
    assert len(el_calls) == (1 if expected_called else 0)
    if expected_called:
        passed_tpl = el_calls[0]["eval_template"]
        if enabled:
            assert is_template_version_copy(passed_tpl)
            assert passed_tpl.error_localizer_enabled is True
            assert passed_tpl.pass_threshold == 0.35
            assert passed_tpl.criteria == "V1 {{input}}"
            with pytest.raises(TemplateCopyNotSaveable):
                passed_tpl.save()
        else:
            assert not is_template_version_copy(passed_tpl)
            assert passed_tpl.error_localizer_enabled is True
            assert passed_tpl.pass_threshold == 0.9
            assert passed_tpl.criteria == "ROW {{input}}"


# =============================================================================
# 5. TraceEvalView and EvalPlayGroundAPIView respect switch state
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_trace_eval_view_respects_switch_state(
    organization, workspace, user, monkeypatch, enabled
):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project
    from tracer.models.trace import Trace

    project = Project.objects.create(
        name="trace-eval-switch-proj",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.objects.create(
        project=project,
        input={"input": "hello from trace", "draft_key": "hello from draft"},
        output={"output": "world"},
    )
    # Draft row has different required_keys, choice_scores, and pass_threshold.
    template = EvalTemplate.no_workspace_objects.create(
        name=f"trace-eval-switch-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "required_keys": ["draft_key"],
            "rule_prompt": "ROW {{draft_key}}",
            "model": "turing_large",
        },
        criteria="ROW {{draft_key}}",
        model="turing_large",
        output_type_normalized="deterministic",
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.1, "No": 0.0},
        pass_threshold=0.95,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "turing_large",
        },
        criteria="V1 {{input}}",
        model="turing_large",
        output_type_normalized="deterministic",
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.8, "No": 0.0},
        pass_threshold=0.5,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    seen_calls = []

    def fake_run_eval_func(runtime_config, mapping, tpl, org, *args, **kwargs):
        seen_calls.append(
            {
                "mapping": dict(mapping),
                "template": tpl,
                "resolved_version": kwargs.get("resolved_version"),
            }
        )
        return {"output": {"output": "Yes", "reason": "ok"}}

    monkeypatch.setattr(evals_module, "run_eval_func", fake_run_eval_func)

    request = SimpleNamespace(
        data={"trace_id": str(trace.id), "model": "turing_large"},
        organization=organization,
        user=user,
    )
    with override_settings(**{SETTING_NAME: enabled}):
        resp = separate_evals_module.TraceEvalView().post(request, template.id)

    assert resp.status_code == 200, resp.data
    result = resp.data["result"]
    assert result["status"] == "completed"
    assert len(seen_calls) == 1
    if enabled:
        assert result["score"] == 0.8
        assert result["passed"] is True
        assert seen_calls[0]["mapping"] == {"input": "hello from trace"}
        assert seen_calls[0]["resolved_version"] == v1
        assert is_template_version_copy(seen_calls[0]["template"])
    else:
        assert result["score"] == 0.1
        assert result["passed"] is False
        assert seen_calls[0]["mapping"] == {"draft_key": "hello from draft"}
        assert seen_calls[0]["resolved_version"] is None
        assert not is_template_version_copy(seen_calls[0]["template"])


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_eval_playground_view_respects_switch_state(
    auth_client, organization, workspace, user, monkeypatch, enabled
):
    # Draft row rejects threshold=1 (minimum=10); saved V1 permits minimum=0.
    template = EvalTemplate.no_workspace_objects.create(
        name=f"pg-switch-val-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
            "function_params_schema": {
                "threshold": {"type": "number", "minimum": 10},
            },
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "gpt-4o-mini",
            "function_params_schema": {
                "threshold": {"type": "number", "minimum": 0},
            },
        },
        criteria="V1 {{input}}",
        model="gpt-4o-mini",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    seen_calls = []
    seen_jev_templates = []

    def fake_run_eval_func(runtime_config, mapping, tpl, org, *args, **kwargs):
        seen_calls.append(
            {
                "template": tpl,
                "resolved_version": kwargs.get("resolved_version"),
                "use_working_copy": kwargs.get("use_working_copy"),
            }
        )
        return {
            "output": "Passed",
            "ran_working_copy": bool(kwargs.get("use_working_copy")),
        }

    def spy_validate_jev_binding(tpl, **kwargs):
        seen_jev_templates.append(tpl)
        return None

    monkeypatch.setattr(separate_evals_module, "run_eval_func", fake_run_eval_func)
    monkeypatch.setattr(
        "model_hub.utils.jev_templates.validate_jev_binding", spy_validate_jev_binding
    )

    with override_settings(**{SETTING_NAME: enabled}):
        resp = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(template.id),
                "model": "gpt-4o-mini",
                "mapping": {"input": "hello"},
                "config": {"params": {"threshold": 1}},
                "use_working_copy": False,
            },
            format="json",
        )

    if enabled:
        assert resp.status_code == 200, resp.data
        assert len(seen_jev_templates) == 1
        assert is_template_version_copy(seen_jev_templates[0])
        assert len(seen_calls) == 1
        assert seen_calls[0]["resolved_version"] == v1
        assert is_template_version_copy(seen_calls[0]["template"])
    else:
        assert resp.status_code == 400
        assert len(seen_jev_templates) == 1
        assert not is_template_version_copy(seen_jev_templates[0])
        assert seen_calls == []

        with override_settings(**{SETTING_NAME: 0}):
            resp_ok = auth_client.post(
                "/model-hub/eval-playground/",
                {
                    "template_id": str(template.id),
                    "model": "gpt-4o-mini",
                    "mapping": {"input": "hello"},
                    "config": {"params": {"threshold": 15}},
                    "use_working_copy": False,
                },
                format="json",
            )
        assert resp_ok.status_code == 200, resp_ok.data
        assert len(seen_calls) == 1
        assert seen_calls[0]["resolved_version"] is None
        assert not is_template_version_copy(seen_calls[0]["template"])


# =============================================================================
# 6. resolve_version prefers live vN over soft-deleted vN deterministically
# =============================================================================


@pytest.mark.django_db
def test_resolve_version_prefers_live_row_over_soft_deleted_same_version_number():
    org, workspace, user = _make_org_ws_user("live-over-del")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"live-over-del-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        model="turing_large",
    )
    # Insert soft-deleted V1 first so natural insertion order returns it ahead of live V1.
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=False,
        deleted=True,
        config_snapshot={"rule_prompt": "deleted-v1"},
        organization=org,
        workspace=workspace,
        created_by=user,
    )
    live_v1 = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=False,
        deleted=False,
        config_snapshot={"rule_prompt": "live-v1"},
        organization=org,
        workspace=workspace,
        created_by=user,
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=2,
        is_default=True,
        deleted=False,
        config_snapshot={"rule_prompt": "default-v2"},
        organization=org,
        workspace=workspace,
        created_by=user,
    )

    with CaptureQueriesContext(connection) as captured:
        resolved = resolve_version(template, version_number=1, organization=org)

    assert resolved == live_v1
    assert any(
        "ORDER BY" in q["sql"].upper() and "DELETED" in q["sql"].upper()
        for q in captured.captured_queries
    )


# =============================================================================
# 7. SDK _run_protect respects switch state for required_keys and template copy
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_sdk_run_protect_respects_switch_state(monkeypatch, enabled):
    org, workspace, user = _make_org_ws_user("sdk-protect")
    eval_id = 987654
    template = EvalTemplate.no_workspace_objects.create(
        name=f"sdk-protect-{uuid.uuid4().hex[:8]}",
        eval_id=eval_id,
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config={
            "eval_type_id": "ProtectEvaluator",
            "required_keys": ["draft_key"],
            "output": "Pass/Fail",
        },
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "ProtectEvaluator",
            "required_keys": ["v1_key"],
            "output": "Pass/Fail",
        },
        criteria="",
        model="protect",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    seen_requests = []
    monkeypatch.setattr(
        sdk_evaluations_module,
        "_log_and_deduct_cost_for_standalone_eval",
        lambda *_a, **_kw: None,
    )

    def fake_run_eval(request):
        seen_requests.append(request)
        return EvalResult(
            value="Passed",
            data="Passed",
            reason="ok",
            failure=False,
            runtime=0.01,
            model_used="protect",
            metrics=[],
            metadata={},
            output_type="Pass/Fail",
        )

    with (
        override_settings(**{SETTING_NAME: enabled}),
        patch("evaluations.engine.run_eval", side_effect=fake_run_eval),
    ):
        sdk_evaluations_module._run_protect(
            inputs={"input": "hello"},
            config={},
            protect_flash=False,
            eval_id=eval_id,
            user=user,
            sdk_uuid=str(uuid.uuid4()),
            workspace=workspace,
        )

    assert len(seen_requests) == 1
    if enabled:
        assert seen_requests[0].inputs["v1_key"] == "hello"
        assert "draft_key" not in seen_requests[0].inputs
        assert is_template_version_copy(seen_requests[0].eval_template)
    else:
        assert seen_requests[0].inputs["draft_key"] == "hello"
        assert "v1_key" not in seen_requests[0].inputs
        assert not is_template_version_copy(seen_requests[0].eval_template)


# =============================================================================
# 8. Dataset preview views (PreviewRunEvalView & ComparePreviewRunEvalView)
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_preview_run_eval_view_respects_switch_state(
    auth_client, organization, workspace, user, monkeypatch, enabled
):
    dataset = Dataset.objects.create(
        name="preview-switch-ds", organization=organization, workspace=workspace
    )
    col = Column.objects.create(
        name="input",
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        data_type="text",
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, row=row, column=col, value="sample")

    # Draft row: DeterministicEvaluator (FutureAGI), run_prompt_column=True,
    # minimum=10. Saved V1: CustomPromptEvaluator (non-FutureAGI),
    # run_prompt_column=False, minimum=0.
    template = EvalTemplate.no_workspace_objects.create(
        name=f"preview-switch-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "DeterministicEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
            "run_prompt_column": True,
            "function_params_schema": {
                "threshold": {"type": "number", "minimum": 10},
            },
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "gpt-4o-mini",
            "run_prompt_column": False,
            "function_params_schema": {
                "threshold": {"type": "number", "minimum": 0},
            },
        },
        criteria="V1 {{input}}",
        model="gpt-4o-mini",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    seen_jev_templates = []
    seen_row_calls = []

    def spy_validate_jev_binding(tpl, **kwargs):
        seen_jev_templates.append(tpl)
        return None

    def fake_process_eval_for_single_row(
        runner,
        req_user,
        target_row,
        mappings,
        data_config,
        run_prompt_column,
        eval_class,
        eval_tpl,
        futureagi_eval,
        source,
        ds_id,
        model=None,
        runtime_config=None,
        organization=None,
    ):
        seen_row_calls.append(
            {
                "runner": runner,
                "run_prompt_column": run_prompt_column,
                "eval_class": eval_class,
                "eval_template": eval_tpl,
                "futureagi_eval": futureagi_eval,
                "runtime_config": runtime_config,
            }
        )
        return {"output": "Passed", "reason": "ok"}

    monkeypatch.setattr(
        "model_hub.utils.jev_templates.validate_jev_binding", spy_validate_jev_binding
    )
    monkeypatch.setattr(
        develop_dataset_module,
        "process_eval_for_single_row",
        fake_process_eval_for_single_row,
    )

    threshold_val = 1 if enabled else 15
    with override_settings(**{SETTING_NAME: enabled}):
        resp = auth_client.post(
            f"/model-hub/develops/{dataset.id}/preview_run_eval/",
            {
                "template_id": str(template.id),
                "model": "gpt-4o-mini",
                "config": {
                    "mapping": {"input": str(col.id)},
                    "params": {"threshold": threshold_val},
                },
            },
            format="json",
        )

    assert resp.status_code == 200, resp.data
    assert len(seen_jev_templates) == 1
    assert len(seen_row_calls) == 1
    call = seen_row_calls[0]
    if enabled:
        assert is_template_version_copy(seen_jev_templates[0])
        assert is_template_version_copy(call["eval_template"])
        assert call["eval_class"] is develop_dataset_module.CustomPromptEvaluator
        assert call["futureagi_eval"] is False
        assert call["run_prompt_column"] is False
        assert call["runner"].user_eval_metric_id == "CustomPromptEvaluator"
        assert call["runner"]._resolved_version == v1
        assert call["runtime_config"]["params"]["threshold"] == 1
    else:
        assert not is_template_version_copy(seen_jev_templates[0])
        assert not is_template_version_copy(call["eval_template"])
        assert call["eval_class"] is develop_dataset_module.DeterministicEvaluator
        assert call["futureagi_eval"] is True
        assert call["run_prompt_column"] is True
        assert call["runner"].user_eval_metric_id == "DeterministicEvaluator"
        assert getattr(call["runner"], "_resolved_version", None) is None
        assert call["runtime_config"]["params"]["threshold"] == 15


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_compare_preview_run_eval_view_respects_switch_state(
    auth_client, organization, workspace, user, monkeypatch, enabled
):
    dataset = Dataset.objects.create(
        name="cmp-preview-switch-ds", organization=organization, workspace=workspace
    )
    col = Column.objects.create(
        name="input",
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        data_type="text",
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, row=row, column=col, value="sample")

    template = EvalTemplate.no_workspace_objects.create(
        name=f"cmp-preview-switch-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "DeterministicEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "ROW {{input}}",
            "model": "gpt-4o-mini",
            "run_prompt_column": True,
        },
        criteria="ROW {{input}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "V1 {{input}}",
            "model": "gpt-4o-mini",
            "run_prompt_column": False,
        },
        criteria="V1 {{input}}",
        model="gpt-4o-mini",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    seen_row_calls = []

    def fake_process_eval_for_single_row(
        runner,
        req_user,
        target_row,
        mappings,
        data_config,
        run_prompt_column,
        eval_class,
        eval_tpl,
        futureagi_eval,
        source,
        ds_id,
        model=None,
        runtime_config=None,
        organization=None,
    ):
        seen_row_calls.append(
            {
                "runner": runner,
                "run_prompt_column": run_prompt_column,
                "eval_class": eval_class,
                "eval_template": eval_tpl,
                "futureagi_eval": futureagi_eval,
            }
        )
        return {"output": "Passed", "reason": "ok"}

    monkeypatch.setattr(
        develop_dataset_module,
        "process_eval_for_single_row",
        fake_process_eval_for_single_row,
    )

    with override_settings(**{SETTING_NAME: enabled}):
        resp = auth_client.post(
            "/model-hub/datasets/compare/preview-run-eval/",
            {
                "template_id": str(template.id),
                "model": "gpt-4o-mini",
                "dataset_ids": [str(dataset.id)],
                "dataset_info": {"base_0": {str(dataset.id): str(row.id)}},
                "config": {"mapping": {"input": col.name}},
            },
            format="json",
        )

    assert resp.status_code == 200, resp.data
    assert len(seen_row_calls) == 1
    call = seen_row_calls[0]
    if enabled:
        assert is_template_version_copy(call["eval_template"])
        assert call["eval_class"] is develop_dataset_module.CustomPromptEvaluator
        assert call["futureagi_eval"] is False
        assert call["run_prompt_column"] is False
        assert call["runner"].user_eval_metric_id == "CustomPromptEvaluator"
        assert call["runner"]._resolved_version == v1
    else:
        assert not is_template_version_copy(call["eval_template"])
        assert call["eval_class"] is develop_dataset_module.DeterministicEvaluator
        assert call["futureagi_eval"] is True
        assert call["run_prompt_column"] is True
        assert call["runner"].user_eval_metric_id == "DeterministicEvaluator"
        assert getattr(call["runner"], "_resolved_version", None) is None


# =============================================================================
# 9. SDK _run_eval and external_eval single-template path respect switch state
# =============================================================================


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_sdk_run_eval_respects_switch_state(monkeypatch, enabled):
    org, workspace, user = _make_org_ws_user("sdk-run-eval")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"sdk-run-eval-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["draft_key"],
            "rule_prompt": "ROW {{draft_key}}",
            "model": "gpt-4o-mini",
        },
        criteria="ROW {{draft_key}}",
        model="gpt-4o-mini",
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["v1_key"],
            "rule_prompt": "V1 {{v1_key}}",
            "model": "turing_flash",
        },
        criteria="V1 {{v1_key}}",
        model="turing_flash",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )

    validated_templates = []
    seen_requests = []

    def spy_validate(tpl, run_params, **kwargs):
        validated_templates.append(tpl)
        return None, dict(run_params)

    def fake_run_eval(request):
        seen_requests.append(request)
        return EvalResult(
            value="Passed",
            data="Passed",
            reason="ok",
            failure=False,
            runtime=0.01,
            model_used="turing_flash" if enabled else "gpt-4o-mini",
            metrics=[],
            metadata={},
            output_type="Pass/Fail",
        )

    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs", spy_validate
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        sdk_evaluations_module,
        "_log_and_deduct_cost_for_standalone_eval",
        lambda *_a, **_kw: None,
    )

    with (
        override_settings(**{SETTING_NAME: enabled}),
        patch("evaluations.engine.run_eval", side_effect=fake_run_eval),
    ):
        sdk_evaluations_module._run_eval(
            eval_template=template,
            inputs={"draft_key": "d", "v1_key": "v"},
            model=None,
            user=user,
            workspace=workspace,
        )

    assert len(validated_templates) == 1
    assert len(seen_requests) == 1
    if enabled:
        assert is_template_version_copy(validated_templates[0])
        assert validated_templates[0].config["required_keys"] == ["v1_key"]
        assert is_template_version_copy(seen_requests[0].eval_template)
        assert seen_requests[0].eval_template.model == "turing_flash"
    else:
        assert not is_template_version_copy(validated_templates[0])
        assert validated_templates[0].config["required_keys"] == ["draft_key"]
        assert not is_template_version_copy(seen_requests[0].eval_template)
        assert seen_requests[0].eval_template.model == "gpt-4o-mini"


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_external_eval_single_template_respects_switch_state(monkeypatch, enabled):
    from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
    from tracer.utils import external_eval as external_eval_module

    org, workspace, user = _make_org_ws_user("ext-single-sw")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"ext-single-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "DeterministicEvaluator",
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
        eval_template=template,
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
    ext_cfg = ExternalEvalConfig.objects.create(
        organization=org,
        workspace=workspace,
        eval_template=template,
        name="ext-single-cfg",
        config={},
        mapping={"input": "hello"},
        model=None,
        platform="langfuse",
        credentials={
            "langfuse_secret_key": "sk-lf-test",
            "langfuse_public_key": "pk-lf-test",
            "langfuse_host": "http://langfuse.test",
        },
        status=StatusChoices.PENDING,
    )

    logged = []
    created = []

    class _SpyEvaluator(_RecordingEvaluator):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created.append(self)

    def spy_log(cfg, is_futureagi_eval=False, emit_usage=False, eval_template=None):
        logged.append(
            {"is_futureagi_eval": is_futureagi_eval, "eval_template": eval_template}
        )
        return None

    monkeypatch.setattr(
        external_eval_module, "_log_and_deduct_cost_for_external_eval", spy_log
    )
    monkeypatch.setattr(
        external_eval_module, "_send_eval_result", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "evaluations.engine.registry.get_eval_class", lambda _id: _SpyEvaluator
    )
    monkeypatch.setattr(
        instance_module,
        "_get_credentials_and_model",
        lambda model, *_a, **_kw: ("sk-test", "openai", model),
    )
    monkeypatch.setattr(
        "model_hub.views.eval_runner.EvaluationRunner._feedback_examples",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        lambda *_a, **_kw: None,
    )

    with override_settings(**{SETTING_NAME: enabled}):
        external_eval_module._execute_evaluation_on_external_platform(ext_cfg)

    assert len(logged) == 1
    assert len(created) == 1
    if enabled:
        assert logged[0]["is_futureagi_eval"] is False
        assert is_template_version_copy(logged[0]["eval_template"])
        assert created[0].kwargs["model"] == "turing_flash"
        assert created[0].kwargs["rule_prompt"] == "V1 {{input}}"
    else:
        assert logged[0]["is_futureagi_eval"] is True
        assert not is_template_version_copy(logged[0]["eval_template"])
        assert created[0].kwargs["rule_prompt"] == "ROW {{input}}"


# =============================================================================
# build_eval_instance: built the way run_eval_func builds, without grading
# =============================================================================


class _StopBuild(Exception):
    """Raised by the spy once it has seen what the evaluator would be built from."""


def _spy_build_setup(monkeypatch):
    """Record what ``_build_eval_setup`` is handed, then stop before any build."""
    seen = []

    def _spy(config, template, org, model=None, **kwargs):
        seen.append({"template": template, **kwargs})
        raise _StopBuild

    monkeypatch.setattr(evals_module, "_build_eval_setup", _spy)
    return seen


def _version_queries(captured) -> list[str]:
    table = f'"{EvalTemplateVersion._meta.db_table}"'
    return [q["sql"] for q in captured.captured_queries if table in q["sql"]]


def _write_queries(captured) -> list[str]:
    return [
        q["sql"]
        for q in captured.captured_queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]


def _diverged_template(prefix: str):
    """A template whose row is an unsaved draft of another evaluator class, model
    and prompt than its saved default version."""
    org, workspace, user = _make_org_ws_user(prefix)
    template = EvalTemplate.no_workspace_objects.create(
        name=f"{prefix}-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "DeterministicEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["draft_key"],
            "rule_prompt": "DRAFT {{draft_key}}",
            "model": "turing_small",
        },
        criteria="DRAFT {{draft_key}}",
        model="turing_small",
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["v1_key"],
            "rule_prompt": "V1 {{v1_key}}",
            "model": "turing_large",
        },
        criteria="V1 {{v1_key}}",
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    template.refresh_from_db()
    return org, workspace, user, template, v1


def _new_default_version(template, user, org, workspace, *, prompt: str):
    return EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["v1_key"],
            "rule_prompt": prompt,
            "model": "turing_large",
        },
        criteria=prompt,
        model="turing_large",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_build_eval_instance_builds_from_the_default_version_only_when_the_switch_is_on(
    monkeypatch, enabled
):
    org, workspace, _, template, v1 = _diverged_template("build-default")
    seen = _spy_build_setup(monkeypatch)

    with (
        override_settings(**{SETTING_NAME: enabled}),
        CaptureQueriesContext(connection) as captured,
        pytest.raises(_StopBuild),
    ):
        evals_module.build_eval_instance(
            {"config": {}}, template, org, workspace=workspace
        )

    built = seen[0]["template"]
    if enabled:
        assert is_template_version_copy(built)
        assert built.config["eval_type_id"] == "CustomPromptEvaluator"
        assert built.config["rule_prompt"] == "V1 {{v1_key}}"
        assert built.model == "turing_large"
        assert seen[0].get("resolved_version") == v1
        assert len(_version_queries(captured)) == 1
    else:
        assert built is template
        assert built.config["eval_type_id"] == "DeterministicEvaluator"
        assert seen[0].get("resolved_version") is None
        assert _version_queries(captured) == []
    assert _write_queries(captured) == []


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_build_eval_instance_takes_a_pinned_version_and_refuses_another_templates(
    monkeypatch, enabled
):
    org, workspace, user, template, v1 = _diverged_template("build-pin")
    v2 = _new_default_version(template, user, org, workspace, prompt="V2 {{v1_key}}")
    _, _, other_user, other, foreign = _diverged_template("build-foreign")
    seen = _spy_build_setup(monkeypatch)
    from model_hub.services.eval_template_as_of import ForeignTemplatePinError

    with override_settings(**{SETTING_NAME: enabled}):
        with CaptureQueriesContext(connection) as captured, pytest.raises(_StopBuild):
            evals_module.build_eval_instance(
                {"config": {}}, template, org, workspace=workspace, resolved_version=v1
            )
        assert _version_queries(captured) == []
        pinned = seen[-1]
        if enabled:
            assert is_template_version_copy(pinned["template"])
            assert pinned["template"].config["rule_prompt"] == "V1 {{v1_key}}"
            assert pinned["resolved_version"] == v1
        else:
            assert pinned["template"] is template
            assert pinned["resolved_version"] is None

        for deleted in (False, True):
            foreign.deleted = deleted
            foreign.save(update_fields=["deleted"])
            if enabled:
                with pytest.raises(ForeignTemplatePinError):
                    evals_module.build_eval_instance(
                        {"config": {}},
                        template,
                        org,
                        workspace=workspace,
                        resolved_version=foreign,
                    )
            else:
                with pytest.raises(_StopBuild):
                    evals_module.build_eval_instance(
                        {"config": {}},
                        template,
                        org,
                        workspace=workspace,
                        resolved_version=foreign,
                    )
                assert seen[-1]["template"] is template
                assert seen[-1]["resolved_version"] is None

        if enabled:
            # An own pin since soft-deleted falls back to the default version.
            v1.deleted = True
            v1.save(update_fields=["deleted"])
            with pytest.raises(_StopBuild):
                evals_module.build_eval_instance(
                    {"config": {}},
                    template,
                    org,
                    workspace=workspace,
                    resolved_version=v1,
                )
            assert seen[-1]["resolved_version"] == v2
            assert seen[-1]["template"].config["rule_prompt"] == "V2 {{v1_key}}"


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_build_eval_instance_working_copy_reads_the_row_and_excludes_a_pin(
    monkeypatch, enabled
):
    org, workspace, _, template, v1 = _diverged_template("build-working")
    seen = _spy_build_setup(monkeypatch)

    with override_settings(**{SETTING_NAME: enabled}):
        with CaptureQueriesContext(connection) as captured, pytest.raises(_StopBuild):
            evals_module.build_eval_instance(
                {"config": {}},
                template,
                org,
                workspace=workspace,
                use_working_copy=True,
            )
        assert seen[-1]["template"] is template
        assert seen[-1]["use_working_copy"] is True
        assert seen[-1]["resolved_version"] is None
        assert _version_queries(captured) == []

        with pytest.raises(ValueError):
            evals_module.build_eval_instance(
                {"config": {}},
                template,
                org,
                workspace=workspace,
                use_working_copy=True,
                resolved_version=v1,
            )


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_build_eval_instance_versionless_template_and_a_version_outage(
    monkeypatch, enabled
):
    org, workspace, _, template, _ = _diverged_template("build-outage")
    versionless = EvalTemplate.no_workspace_objects.create(
        name=f"build-versionless-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["row_key"],
            "rule_prompt": "ROW {{row_key}}",
        },
        criteria="ROW {{row_key}}",
        model="turing_large",
        visible_ui=True,
    )
    seen = _spy_build_setup(monkeypatch)

    with override_settings(**{SETTING_NAME: enabled}):
        with CaptureQueriesContext(connection) as captured, pytest.raises(_StopBuild):
            evals_module.build_eval_instance(
                {"config": {}}, versionless, org, workspace=workspace
            )
        assert _write_queries(captured) == []
        assert seen[-1]["template"].config["rule_prompt"] == "ROW {{row_key}}"
        assert seen[-1]["resolved_version"] is None

        with _fail_version_reads():
            if enabled:
                # Never falls back to the row: the outage is loud.
                with pytest.raises(OperationalError):
                    evals_module.build_eval_instance(
                        {"config": {}}, template, org, workspace=workspace
                    )
            else:
                with pytest.raises(_StopBuild):
                    evals_module.build_eval_instance(
                        {"config": {}}, template, org, workspace=workspace
                    )
                assert seen[-1]["template"] is template


def _setup_args(seen_entry) -> dict:
    template = seen_entry["template"]
    version = seen_entry.get("resolved_version")
    return {
        "copy": is_template_version_copy(template),
        "config": dict(template.config or {}),
        "model": template.model,
        "resolved_version": None if version is None else version.id,
        "use_working_copy": seen_entry.get("use_working_copy", False),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize("call", ["plain", "working_copy", "pinned"])
def test_build_eval_instance_matches_run_eval_func(monkeypatch, enabled, call):
    org, workspace, user, template, v1 = _diverged_template("build-parity")
    _new_default_version(template, user, org, workspace, prompt="V2 {{v1_key}}")
    template.refresh_from_db()
    _patch_run_eval_func_side_effects(monkeypatch, [])
    seen = _spy_build_setup(monkeypatch)
    extra = {
        "plain": {},
        "working_copy": {"use_working_copy": True},
        "pinned": {"resolved_version": v1},
    }[call]

    with override_settings(**{SETTING_NAME: enabled}):
        with pytest.raises(_StopBuild):
            evals_module.build_eval_instance(
                {"config": {}}, template, org, workspace=workspace, **extra
            )
        with pytest.raises(_StopBuild):
            run_eval_func(
                {"config": {}},
                {"v1_key": "alpha"},
                template,
                org,
                model="turing_large",
                workspace=workspace,
                source="eval_playground",
                **extra,
            )

    built, graded = _setup_args(seen[0]), _setup_args(seen[1])
    assert built == graded
