"""Regressions for asynchronous ownership and composite billing follow-ups."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

import model_hub.tasks  # noqa: F401 -- initialize task imports before eval helpers
from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.tasks import user_evaluation as tasks
from tracer.models.eval_task import EvalTask, EvalTaskCost
from tracer.models.observation_span import EvalLogger
from tracer.services.eval_tasks.entries import writing_onto_entry
from tracer.services.eval_tasks.gates import UpstreamPending

pytestmark = pytest.mark.django_db


@pytest.fixture
def owned_localizer(monkeypatch, project, custom_eval_config, organization, workspace):
    owner = EvalTask.objects.create(project=project, status="running")
    entry = EvalLogger(
        eval_task_id=str(owner.id),
        custom_eval_config=custom_eval_config,
        target_type="span",
        observation_span_id=uuid4(),
        trace_id=uuid4(),
        config_hash="config",
        status="completed",
        output_metadata={"_execution_generation": "G1", "unrelated": "keep"},
    )
    EvalLogger.all_objects.bulk_create([entry])
    task = ErrorLocalizerTask.objects.create(
        source="observe",
        source_id=entry.id,
        status="running",
        eval_template=custom_eval_config.eval_template,
        organization=organization,
        workspace=workspace,
        metadata=tasks._task_localizer_metadata(entry),
        input_data={"text": "hello"},
        input_types={"text": "text"},
        eval_result=False,
        rule_prompt="rule",
    )
    localizer = Mock(cost={"total_cost": 0.25})
    localizer.localize_errors.return_value = SimpleNamespace(
        analysis={"segments": ["failed"]},
        selected_key="text",
    )
    factory = Mock(return_value=localizer)
    monkeypatch.setattr(tasks, "ErrorLocalizer", factory)
    monkeypatch.setattr(tasks, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        tasks, "should_run_error_localizer", lambda *a, **kw: (True, None)
    )
    monkeypatch.setattr(tasks, "_has_localized_segments", lambda _: True)
    monkeypatch.setattr(tasks, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(tasks, "refund_cost_for_api_call", None)
    monkeypatch.setattr("ee.usage.services.metering.check_usage", None)
    monkeypatch.setattr("ee.usage.services.emitter.emit", Mock())
    return SimpleNamespace(
        owner=owner, entry=entry, task=task, factory=factory, localizer=localizer
    )


def run_localizer(case):
    tasks.process_single_error_localization._original_func(
        str(case.task.id), case.task.metadata["usage_event_id"]
    )
    case.task.refresh_from_db()


@pytest.mark.parametrize("stale_read", [False, True])
def test_old_localizer_cannot_publish_or_rewind_new_generation(
    owned_localizer, monkeypatch, stale_read
):
    case = owned_localizer
    snapshot = EvalLogger.objects.get(id=case.entry.id)

    def rerun_during_paid_call():
        EvalLogger.all_objects.filter(id=case.entry.id).update(
            output_metadata={"_execution_generation": "G2", "unrelated": "new"},
        )
        if stale_read:
            # Reproduce the old replica/stale-instance read in the publisher.
            monkeypatch.setattr(EvalLogger.objects, "get", lambda **kw: snapshot)
        return SimpleNamespace(analysis={"old": "analysis"}, selected_key="text")

    case.localizer.localize_errors.side_effect = rerun_during_paid_call
    run_localizer(case)
    case.entry.refresh_from_db()
    assert case.entry.output_metadata == {
        "_execution_generation": "G2",
        "unrelated": "new",
    }
    charge = EvalTaskCost.objects.get(task_id=case.owner.id)
    assert str(charge.billable_run_id) == case.task.metadata["usage_event_id"]
    assert charge.cost == Decimal("0.25")


def test_current_localizer_merges_only_result_keys(owned_localizer):
    case = owned_localizer
    run_localizer(case)
    case.entry.refresh_from_db()
    assert case.task.status == "completed"
    assert case.entry.output_metadata == {
        "_execution_generation": "G1",
        "unrelated": "keep",
        "error_analysis": {"segments": ["failed"]},
        "selected_input_key": "text",
        "input_data": {"text": "hello"},
        "input_types": {"text": "text"},
    }


def test_upstream_wait_terminates_on_last_temporal_attempt(
    owned_localizer, monkeypatch
):
    from temporalio import activity

    case = owned_localizer
    case.owner.run_condition = {"task_id": str(uuid4()), "eval_config_id": str(uuid4())}
    case.owner.save(update_fields=["run_condition"])
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    for attempt in (1, 2):
        monkeypatch.setattr(
            activity, "info", lambda attempt=attempt: SimpleNamespace(attempt=attempt)
        )
        with pytest.raises(UpstreamPending):
            run_localizer(case)
    monkeypatch.setattr(activity, "info", lambda: SimpleNamespace(attempt=3))
    run_localizer(case)
    assert case.task.status == "skipped"
    assert case.task.error_message == "upstream result missing"
    case.factory.assert_not_called()
    assert not EvalTaskCost.objects.filter(task_id=case.owner.id).exists()


@pytest.mark.parametrize("missing", ["entry", "owner"])
@pytest.mark.parametrize("deleted", [False, True])
def test_missing_or_deleted_owner_terminalizes_without_paid_call(
    owned_localizer, missing, deleted
):
    case = owned_localizer
    obj = case.entry if missing == "entry" else case.owner
    manager = EvalLogger.all_objects if missing == "entry" else EvalTask.all_objects
    if deleted:
        manager.filter(pk=obj.pk).update(deleted=True)
    else:
        manager.filter(pk=obj.pk).delete()
    run_localizer(case)
    assert case.task.status == "skipped"
    assert "missing" in case.task.error_message
    case.factory.assert_not_called()
    assert not EvalTaskCost.objects.filter(task_id=case.owner.id).exists()


@pytest.mark.parametrize(
    "default,active,same_org",
    [(True, True, True), (False, True, True), (True, False, True), (True, True, False)],
)
def test_legacy_null_workspace_adopts_only_active_same_org_default(
    owned_localizer, workspace, organization, default, active, same_org
):
    case = owned_localizer
    workspace.is_default = default
    workspace.is_active = active
    workspace.save(update_fields=["is_default", "is_active"])
    ErrorLocalizerTask.all_objects.filter(pk=case.task.pk).update(workspace=None)
    if not same_org:
        from accounts.models.organization import Organization

        other = Organization.objects.create(name="Other localization organization")
        ErrorLocalizerTask.all_objects.filter(pk=case.task.pk).update(
            organization=other
        )
    # Workers do not inherit the API request's workspace scope.
    from tfc.middleware.workspace_context import clear_workspace_context

    clear_workspace_context()
    run_localizer(case)
    if default and active and same_org:
        assert case.task.status == "completed"
        assert case.task.workspace_id == workspace.id
        case.localizer.localize_errors.assert_called_once()
        assert EvalTaskCost.objects.filter(task_id=case.owner.id).count() == 1
    else:
        assert case.task.status == "skipped"
        case.factory.assert_not_called()
        assert not EvalTaskCost.objects.filter(task_id=case.owner.id).exists()


@pytest.mark.parametrize(
    "reported", [{}, None, {"total_cost": None}, {"total_cost": 0}]
)
def test_composite_missing_cost_uses_same_token_price_for_event_and_ledger(
    monkeypatch, custom_eval_config, organization, workspace, reported
):
    from model_hub.views.utils import evals

    template = custom_eval_config.eval_template
    evaluator = SimpleNamespace(
        cost=reported,
        token_usage={"prompt_tokens": 10, "completion_tokens": 2},
        run=lambda **kw: SimpleNamespace(
            eval_results=[
                {
                    "data": {"input": "hello"},
                    "failure": None,
                    "reason": "ok",
                    "runtime": 0.01,
                    "model": "turing_large",
                    "metrics": None,
                    "metadata": {},
                }
            ]
        ),
    )
    monkeypatch.setattr(
        evals.EvaluationRunner, "_create_eval_instance", lambda *a, **kw: evaluator
    )
    monkeypatch.setattr(
        evals.EvaluationRunner, "map_fields", lambda *a, **kw: {"input": "hello"}
    )
    monkeypatch.setattr(evals.EvaluationRunner, "format_output", lambda *a, **kw: 0.7)
    monkeypatch.setattr(
        evals.GroundTruthService, "resolve_preview_examples", lambda **kw: []
    )
    monkeypatch.setattr(
        evals,
        "log_and_deduct_cost_for_api_request",
        lambda **kw: SimpleNamespace(
            log_id=str(uuid4()),
            config=json.dumps({}),
            status="processing",
            save=Mock(),
        ),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a, **kw: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get_eval_per_run_fee",
        lambda self: 0.003,
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
        lambda *a: {"total_cost": 0.1, "pricing_source": "test"},
    )
    emit = Mock()
    monkeypatch.setattr("ee.usage.services.emitter.emit", emit)
    owner_id, entry_id = uuid4(), uuid4()
    with writing_onto_entry(str(entry_id), task_id=str(owner_id), config_hash="config"):
        output = evals.run_eval_func(
            {"config": {}, "params": {}},
            {"input": "hello"},
            template,
            organization,
            model="turing_large",
            workspace=workspace,
            source="tracer_composite",
            usage_step={"evaluated": str(entry_id), "run": "run", "evaluator": "child"},
        )
    assert output["output"] == 0.7
    row = EvalTaskCost.objects.get(task_id=owner_id)
    assert row.cost == Decimal("0.103")
    emit.assert_called_once()
    event = emit.call_args.args[0]
    assert Decimal(event.properties["raw_cost_usd"]) == row.cost
    assert str(event.event_id) == str(row.billable_run_id)
    assert event.properties["llm_cost_source"] == "token_pricing"


def test_run_eval_func_emits_before_log_write_failure(
    monkeypatch, custom_eval_config, organization, workspace
):
    from model_hub.views.utils import evals

    template = custom_eval_config.eval_template
    evaluator = SimpleNamespace(
        cost={"total_cost": 0.1},
        token_usage={"prompt_tokens": 10, "completion_tokens": 2},
        run=lambda **kw: SimpleNamespace(
            eval_results=[
                {
                    "data": {"input": "hello"},
                    "failure": None,
                    "reason": "ok",
                    "runtime": 0.01,
                    "model": "turing_large",
                    "metrics": None,
                    "metadata": {},
                }
            ]
        ),
    )
    monkeypatch.setattr(
        evals.EvaluationRunner, "_create_eval_instance", lambda *a, **kw: evaluator
    )
    monkeypatch.setattr(
        evals.EvaluationRunner, "map_fields", lambda *a, **kw: {"input": "hello"}
    )
    monkeypatch.setattr(evals.EvaluationRunner, "format_output", lambda *a, **kw: 0.7)
    monkeypatch.setattr(
        evals.GroundTruthService, "resolve_preview_examples", lambda **kw: []
    )
    monkeypatch.setattr(
        evals,
        "log_and_deduct_cost_for_api_request",
        lambda **kw: SimpleNamespace(
            log_id=str(uuid4()),
            config=json.dumps({}),
            status="processing",
            save=Mock(side_effect=RuntimeError("log unavailable")),
        ),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a, **kw: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get_eval_per_run_fee",
        lambda self: 0.003,
    )
    emit = Mock()
    monkeypatch.setattr("ee.usage.services.emitter.emit", emit)
    owner_id, entry_id = uuid4(), uuid4()
    with writing_onto_entry(str(entry_id), task_id=str(owner_id), config_hash="config"):
        with pytest.raises(RuntimeError, match="log unavailable"):
            evals.run_eval_func(
                {"config": {}, "params": {}},
                {"input": "hello"},
                template,
                organization,
                model="turing_large",
                workspace=workspace,
                source="tracer_composite",
                usage_step={
                    "evaluated": str(entry_id),
                    "run": "run",
                    "evaluator": "child",
                },
            )
    row = EvalTaskCost.objects.get(task_id=owner_id)
    # The spend is in the ledger, so its usage event must go out too.
    emit.assert_called_once()
    assert str(emit.call_args.args[0].event_id) == str(row.billable_run_id)
