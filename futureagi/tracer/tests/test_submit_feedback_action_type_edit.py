"""Tests for persisting edited value and note on submit_feedback_action_type."""

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from model_hub.models.choices import FeedbackSourceChoices
from model_hub.models.evals_metric import Feedback
from tracer.services.eval_tasks.recalculate import RecalculationRefused
from tracer.tests.test_observe_result_atomicity import observe, rows, run  # noqa: F401
from tracer.utils.eval import evaluate_observation_span_observe

URL = "/tracer/observation-span/submit_feedback_action_type/"

pytestmark = pytest.mark.django_db(transaction=True)


def _create_feedback(span, config, user):
    return Feedback.objects.create(
        source=FeedbackSourceChoices.OBSERVE.value,
        source_id=str(span.pk),
        value="passed",
        explanation="eval explanation",
        feedback_improvement="old note",
        eval_template=config.eval_template,
        user=user,
        custom_eval_config_id=config.pk,
        organization=span.project.organization,
        workspace=span.project.workspace,
    )


def test_retune_edit_saves_value_and_note(
    observation_span,
    custom_eval_config,
    user,
    auth_client,
):
    feedback = _create_feedback(observation_span, custom_eval_config, user)

    response = auth_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "action_type": "retune",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    feedback.refresh_from_db()
    assert feedback.value == "failed"
    assert feedback.feedback_improvement == "new note"
    assert feedback.action_type == "retune"
    assert feedback.explanation == "eval explanation"


def test_action_without_edit_fields_keeps_value_and_note(
    observation_span,
    custom_eval_config,
    user,
    auth_client,
):
    feedback = _create_feedback(observation_span, custom_eval_config, user)

    response = auth_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "action_type": "retune",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    feedback.refresh_from_db()
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"
    assert feedback.action_type == "retune"


def test_non_author_edit_changes_nothing(observation_span, custom_eval_config, user):
    feedback = _create_feedback(observation_span, custom_eval_config, user)
    other = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Other Member",
        organization=observation_span.project.organization,
    )
    other_client = APIClient()
    other_client.force_authenticate(user=other)

    response = other_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "action_type": "retune",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    feedback.refresh_from_db()
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"
    assert feedback.action_type is None


def test_retune_edit_out_of_scope_config_changes_nothing(
    observation_span,
    custom_eval_config,
    user,
    auth_client,
):
    feedback = _create_feedback(observation_span, custom_eval_config, user)

    response = auth_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(uuid.uuid4()),
            "action_type": "retune",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    feedback.refresh_from_db()
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"
    assert feedback.action_type is None


def test_refused_recalculate_keeps_value_and_note(
    observe,  # noqa: F811
    auth_client,
    user,
    monkeypatch,
):
    span, config = observe
    feedback = _create_feedback(span, config, user)
    assert run(observe) is True

    def _refuse(_eval_logger):
        raise RecalculationRefused("still evaluating")

    monkeypatch.setattr(
        "tracer.views.observation_span.begin_untasked_recalculation",
        _refuse,
    )

    response = auth_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(span.pk),
            "custom_eval_config_id": str(config.pk),
            "action_type": "recalculate",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    feedback.refresh_from_db()
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"
    assert feedback.action_type is None


def test_accepted_recalculate_saves_value_and_note(
    observe,  # noqa: F811
    auth_client,
    user,
    monkeypatch,
):
    span, config = observe
    feedback = _create_feedback(span, config, user)
    assert run(observe) is True
    monkeypatch.setattr(
        "tracer.views.observation_span.track_mixpanel_event", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "tracer.views.observation_span.evaluate_observation_span_observe",
        evaluate_observation_span_observe._original_func,
    )

    response = auth_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(span.pk),
            "custom_eval_config_id": str(config.pk),
            "action_type": "recalculate",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    feedback.refresh_from_db()
    assert feedback.value == "failed"
    assert feedback.feedback_improvement == "new note"
    assert feedback.action_type == "recalculate"


def test_failed_recalculate_keeps_edit_and_restores_result(
    observe,  # noqa: F811
    auth_client,
    user,
    monkeypatch,
):
    span, config = observe
    feedback = _create_feedback(span, config, user)
    assert run(observe) is True
    previous = rows(observe).get()
    monkeypatch.setattr(
        "tracer.views.observation_span.track_mixpanel_event", lambda *a, **k: None
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("recompute failed")

    monkeypatch.setattr(
        "tracer.views.observation_span.evaluate_observation_span_observe",
        _boom,
    )

    response = auth_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(span.pk),
            "custom_eval_config_id": str(config.pk),
            "action_type": "recalculate",
            "value": "failed",
            "explanation": "new note",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    previous.refresh_from_db()
    assert previous.deleted is False
    assert rows(observe).get().pk == previous.pk
    feedback.refresh_from_db()
    assert feedback.value == "failed"
    assert feedback.feedback_improvement == "new note"
    assert feedback.action_type == "recalculate"


def test_blank_value_rejected(observation_span, custom_eval_config, user, auth_client):
    feedback = _create_feedback(observation_span, custom_eval_config, user)

    response = auth_client.post(
        URL,
        {
            "feedback_id": str(feedback.pk),
            "observation_span_id": str(observation_span.pk),
            "custom_eval_config_id": str(custom_eval_config.pk),
            "action_type": "retune",
            "value": "",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    feedback.refresh_from_db()
    assert feedback.value == "passed"
    assert feedback.feedback_improvement == "old note"
    assert feedback.action_type is None
