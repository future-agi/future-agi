# ruff: noqa: F811 -- pytest injects fixtures imported from a sibling test module
"""A delayed span trigger must not put an older execution back in the queue."""

import pytest

from model_hub.tasks import user_evaluation as tasks
from tracer.models.observation_span import EvalLogger
from tracer.services.eval_tasks.entries import writing_onto_entry
from tracer.tests.test_task_money_r6_followups import owned_localizer  # noqa: F401

pytestmark = pytest.mark.django_db


def refresh(case, entry, text):
    tasks._create_or_refresh_span_localization(
        eval_logger=entry,
        eval_template=case.task.eval_template,
        project=case.owner.project,
        target_workspace=case.task.workspace,
        value=False,
        mapping={"text": text},
        input_types={"text": "text"},
        eval_explanation="verdict",
        log_id=None,
        eval_config={},
    )


def test_old_trigger_cannot_replace_new_generation_inputs(owned_localizer):
    case = owned_localizer
    g1 = case.entry
    EvalLogger.objects.filter(pk=g1.pk).update(
        output_metadata={"_execution_generation": "G2"}
    )
    g2 = EvalLogger.objects.get(pk=g1.pk)
    refresh(case, g2, "current")
    with writing_onto_entry(
        str(g1.id), config_hash=g1.config_hash, output_metadata=g1.output_metadata
    ):
        refresh(case, g1, "stale")
    case.task.refresh_from_db()
    assert case.task.input_data == {"text": "current"}
    assert (
        tasks._stored_usage_event_id(case.task)
        == tasks._task_localizer_metadata(g2)["usage_event_id"]
    )


def test_new_execution_does_not_inherit_previous_analysis(owned_localizer):
    case = owned_localizer
    case.task.mark_as_completed({"segments": ["old"]}, "old_key")
    EvalLogger.objects.filter(pk=case.entry.id).update(
        output_metadata={"_execution_generation": "G2"}
    )
    case.entry.refresh_from_db()
    refresh(case, case.entry, "current")
    case.task.refresh_from_db()
    assert not case.task.error_analysis
    assert not case.task.selected_input_key


def test_same_execution_refresh_does_not_reopen_a_running_call(owned_localizer):
    case = owned_localizer
    refresh(case, case.entry, "duplicate")
    case.task.refresh_from_db()
    assert case.task.status == "running"
    assert case.task.input_data == {"text": "hello"}


def test_localizer_waits_for_new_config_hash_to_be_stamped(owned_localizer):
    case = owned_localizer
    EvalLogger.objects.filter(pk=case.entry.pk).update(status="running")
    case.entry.refresh_from_db()
    with writing_onto_entry(
        str(case.entry.id),
        config_hash="new-config",
        output_metadata=case.entry.output_metadata,
    ):
        refresh(case, case.entry, "new config")
    case.task.refresh_from_db()
    expected = tasks._stored_usage_event_id(case.task)
    tasks.process_single_error_localization._original_func(str(case.task.id), expected)
    case.task.refresh_from_db()
    assert case.task.status == "pending"
    case.factory.assert_not_called()
    EvalLogger.objects.filter(pk=case.entry.pk).update(
        status="completed", config_hash="new-config"
    )
    tasks.process_single_error_localization._original_func(str(case.task.id), expected)
    case.task.refresh_from_db()
    assert case.task.status == "completed"
    case.localizer.localize_errors.assert_called_once()
