"""Tests for persisting value and note edits on submit_feedback_action_type."""

import uuid

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

import model_hub.tasks  # noqa: F401 -- initialize the existing task import cycle
from accounts.models.organization_membership import OrganizationMembership
from model_hub.models.choices import FeedbackSourceChoices
from model_hub.models.evals_metric import Feedback
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.utils.eval import evaluate_observation_span_observe

pytestmark = pytest.mark.django_db(transaction=True)

ENDPOINT = "/tracer/observation-span/submit_feedback_action_type/"


def _make_feedback(span, config, user):
    return Feedback.objects.create(
        source=FeedbackSourceChoices.OBSERVE.value,
        source_id=str(span.pk),
        value="passed",
        explanation="original eval explanation",
        feedback_improvement="old note",
        eval_template=config.eval_template,
        user=user,
        custom_eval_config_id=config.pk,
        organization=span.project.organization,
        workspace=span.project.workspace,
    )


def _setup_observe(observation_span, custom_eval_config):
    project = observation_span.project
    project.trace_type = "observe"
    project.save(update_fields=["trace_type"])
    trace = observation_span.trace
    trace.project_version = None
    trace.save(update_fields=["project_version"])
    return observation_span, custom_eval_config


def test_retune_edit_saves_value_and_note(
    observation_span, custom_eval_config, user, auth_client
):
    feedback = _make_feedback(observation_span, custom_eval_config, user)
    response = auth_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "feedback_id": str(feedback.pk),
            "action_type": "retune",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    feedback.refresh_from_db()
    assert feedback.action_type == "retune"
    assert feedback.value == "failed"
    assert feedback.feedback_improvement == "new note"
    assert feedback.explanation == "original eval explanation"


def test_action_without_edit_fields_keeps_value_and_note(
    observation_span, custom_eval_config, user, auth_client
):
    feedback = _make_feedback(observation_span, custom_eval_config, user)
    response = auth_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "feedback_id": str(feedback.pk),
            "action_type": "retune",
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    feedback.refresh_from_db()
    assert feedback.action_type == "retune"
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"


def test_non_author_edit_changes_nothing(observation_span, custom_eval_config, user):
    feedback = _make_feedback(observation_span, custom_eval_config, user)
    User = get_user_model()
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        organization=observation_span.project.organization,
        workspace=observation_span.project.workspace,
    )
    OrganizationMembership.objects.create(
        user=other_user,
        organization=observation_span.project.organization,
    )
    other_client = APIClient()
    other_client.force_authenticate(user=other_user)

    response = other_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "feedback_id": str(feedback.pk),
            "action_type": "retune",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == 400
    feedback.refresh_from_db()
    assert feedback.action_type is None
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"


def test_retune_edit_out_of_scope_config_changes_nothing(
    observation_span, custom_eval_config, user, auth_client
):
    feedback = _make_feedback(observation_span, custom_eval_config, user)
    response = auth_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(uuid.uuid4()),
            "feedback_id": str(feedback.pk),
            "action_type": "retune",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == 400
    feedback.refresh_from_db()
    assert feedback.action_type is None
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"


def test_refused_recalculate_keeps_value_and_note(
    observation_span, custom_eval_config, user, auth_client
):
    feedback = _make_feedback(observation_span, custom_eval_config, user)
    task = EvalTask.objects.create(
        name="Running task",
        project=observation_span.project,
        organization=observation_span.project.organization,
        workspace=observation_span.project.workspace,
        created_by=user,
    )
    EvalLogger.objects.create(
        observation_span=observation_span,
        trace=observation_span.trace,
        custom_eval_config=custom_eval_config,
        eval_task=task,
        status=EvalEntryStatus.RUNNING,
        organization=observation_span.project.organization,
        workspace=observation_span.project.workspace,
    )

    response = auth_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "feedback_id": str(feedback.pk),
            "action_type": "recalculate",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == 400
    feedback.refresh_from_db()
    assert feedback.action_type is None
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"


def test_accepted_recalculate_saves_value_and_note(
    observation_span,
    custom_eval_config,
    user,
    auth_client,
    monkeypatch,
    stub_run_eval,
    stub_cost_log,
):
    span, config = _setup_observe(observation_span, custom_eval_config)
    monkeypatch.setattr(
        "tracer.views.observation_span.track_mixpanel_event", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "tracer.views.observation_span.evaluate_observation_span_observe",
        evaluate_observation_span_observe._original_func,
    )
    assert evaluate_observation_span_observe._original_func(span.id, config.id) is True
    feedback = _make_feedback(span, config, user)

    response = auth_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(span.pk),
            "custom_eval_config_id": str(config.pk),
            "feedback_id": str(feedback.pk),
            "action_type": "recalculate",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    feedback.refresh_from_db()
    assert feedback.action_type == "recalculate"
    assert feedback.value == "failed"
    assert feedback.feedback_improvement == "new note"


def test_failed_recalculate_keeps_edit_and_restores_result(
    observation_span,
    custom_eval_config,
    user,
    auth_client,
    monkeypatch,
    stub_run_eval,
    stub_cost_log,
):
    span, config = _setup_observe(observation_span, custom_eval_config)
    monkeypatch.setattr(
        "tracer.views.observation_span.track_mixpanel_event", lambda *a, **k: None
    )
    assert evaluate_observation_span_observe._original_func(span.id, config.id) is True
    previous = EvalLogger.objects.get(observation_span=span, custom_eval_config=config)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("recompute exploded")

    monkeypatch.setattr(
        "tracer.views.observation_span.evaluate_observation_span_observe", _boom
    )
    feedback = _make_feedback(span, config, user)

    response = auth_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(span.pk),
            "custom_eval_config_id": str(config.pk),
            "feedback_id": str(feedback.pk),
            "action_type": "recalculate",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == 400
    previous.refresh_from_db()
    assert previous.deleted is False
    assert (
        EvalLogger.objects.filter(
            observation_span=span, custom_eval_config=config
        ).count()
        == 1
    )
    feedback.refresh_from_db()
    assert feedback.action_type == "recalculate"
    assert feedback.value == "failed"
    assert feedback.feedback_improvement == "new note"


def test_blank_value_rejected(observation_span, custom_eval_config, user, auth_client):
    feedback = _make_feedback(observation_span, custom_eval_config, user)
    response = auth_client.post(
        ENDPOINT,
        {
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "feedback_id": str(feedback.pk),
            "action_type": "retune",
            "value": "",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == 400
    feedback.refresh_from_db()
    assert feedback.action_type is None
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"
