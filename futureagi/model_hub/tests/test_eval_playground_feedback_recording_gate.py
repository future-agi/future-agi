"""Feedback on an eval playground run on a simulation call.

A run on a call logs the call it was checked against. Feedback on that run
saves its logged inputs as an example for later runs, and a recalculate runs
them again, so both are checked against the call as a new playground run is:
where the call's environment keeps no recordings, logged inputs or feedback
holding any recording of the call are refused with the playground's 400,
before anything is saved, embedded or queued. A logged call the caller can no
longer open (deleted since) is refused as unavailable only on the same match;
a call the organization does not hold is not checked. Logs that name no call,
and calls whose environment keeps recordings, are handled as before. The
queued recalculate sends only the arguments every release accepts and finds
the call through the log it runs again.
"""

import json
import uuid
from unittest.mock import Mock

import pytest
from rest_framework import status

from model_hub.models.choices import SourceChoices
from model_hub.models.evals_metric import Feedback
from model_hub.tests import test_eval_playground_call_recording_gate as call_gate
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    RECORDING_URL_VARIANTS,
    STEREO_URL,
)
from model_hub.views.utils.evals import PLAYGROUND_CALL_ID_LOG_KEY

usage_models = pytest.importorskip("ee.usage.models.usage", reason="requires ee/")
APICallLog = usage_models.APICallLog
APICallStatusChoices = usage_models.APICallStatusChoices
pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]


# The playground gate's own fixtures, each built as it builds them.
@pytest.fixture
def artifact_level(monkeypatch):
    return call_gate.artifact_level.__wrapped__(monkeypatch)


@pytest.fixture
def call_execution(organization, workspace):
    return call_gate._create_call(organization, workspace)


@pytest.fixture
def other_org_call(user):
    return call_gate.other_org_call.__wrapped__(user)


def _log(organization, workspace, mappings, call_id=None):
    config = {
        "required_keys": list(mappings),
        "mappings": mappings,
        "input_data_types": dict.fromkeys(mappings, "text"),
        "output": {"output": "Passed", "reason": "matched"},
        "model": "",
    }
    if call_id is not None:
        config[PLAYGROUND_CALL_ID_LOG_KEY] = str(call_id)
    return APICallLog.objects.create(
        organization=organization,
        workspace=workspace,
        status=APICallStatusChoices.SUCCESS.value,
        cost=0,
        source=SourceChoices.EVAL_PLAYGROUND.value,
        source_id=str(uuid.uuid4()),
        config=json.dumps(config),
    )


@pytest.fixture
def feedback_post(auth_client, monkeypatch, organization, workspace):
    """Post feedback on a logged run; returns the response, the queued
    recalculate and the example store."""
    embedder = Mock()
    embedder.data_formatter.return_value = ([], [])
    monkeypatch.setattr(
        "model_hub.views.separate_evals.EmbeddingManager", lambda: embedder
    )
    queued = Mock()
    monkeypatch.setattr(
        "model_hub.views.separate_evals.run_eval_func_task.delay", queued
    )

    def post(mappings, call_id=None, action_type="recalculate", explanation=None):
        log = _log(organization, workspace, mappings, call_id)
        body = {
            "log_id": str(log.log_id),
            "action_type": action_type,
            "value": "failed",
        }
        if explanation is not None:
            body["explanation"] = explanation
        response = auth_client.post(
            "/model-hub/eval-playground/feedback/", body, format="json"
        )
        return response, queued, embedder, log

    return post


def _assert_refused_before_anything(response, queued, embedder, log, text):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert text in str(response.data)
    queued.assert_not_called()
    embedder.data_formatter.assert_not_called()
    assert not Feedback.objects.filter(source_id=str(log.log_id)).exists()


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("action_type", ["recalculate", "retune"])
@pytest.mark.parametrize(
    "value",
    [RECORDING_URL, STEREO_URL, f"Listen: {RECORDING_URL_VARIANTS['percent-encoded']}"],
    ids=["recording", "stereo", "re-encoded"],
)
def test_feedback_on_a_logged_recording_is_refused_where_none_is_kept(
    feedback_post, call_execution, artifact_level, level, action_type, value
):
    artifact_level(level)

    response, queued, embedder, log = feedback_post(
        {"input_audio": value}, call_id=call_execution.id, action_type=action_type
    )

    _assert_refused_before_anything(response, queued, embedder, log, level)
    assert "artifact level" in str(response.data)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_feedback_text_holding_the_recording_is_refused_where_none_is_kept(
    feedback_post, call_execution, artifact_level, level
):
    artifact_level(level)

    response, queued, embedder, log = feedback_post(
        {"conversation": "agent: hello"},
        call_id=call_execution.id,
        explanation=f"Listen to {RECORDING_URL}",
    )

    _assert_refused_before_anything(response, queued, embedder, log, level)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_recalculate_without_the_recording_is_queued_where_none_is_kept(
    feedback_post, call_execution, artifact_level, level
):
    artifact_level(level)

    response, queued, embedder, _ = feedback_post(
        {"conversation": "agent: hello\ncustomer: a table for two"},
        call_id=call_execution.id,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    queued.assert_called_once()
    embedder.data_formatter.assert_called_once()


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_recalculate_on_a_logged_recording_is_queued_where_kept(
    feedback_post, call_execution, artifact_level, level
):
    if level is not None:
        artifact_level(level)

    response, queued, _, _ = feedback_post(
        {"input_audio": RECORDING_URL}, call_id=call_execution.id
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    queued.assert_called_once()
    assert queued.call_args.args[0] == {"input_audio": RECORDING_URL}
    _assert_queued_with_the_old_arguments(queued)


def _assert_queued_with_the_old_arguments(queued):
    # A worker on another release takes the run: only arguments every
    # release accepts are sent. The new run finds the call through the log.
    assert set(queued.call_args.kwargs) <= {"input_data_types"}
    assert len(queued.call_args.args) == 7


# --- A logged call outside the caller's scope ----------------------------------


@pytest.mark.parametrize("call_id", ["random", "not-a-call-id", "other-org"])
def test_a_logged_call_not_in_the_organization_is_allowed(
    feedback_post, other_org_call, call_id
):
    # Nothing ties the run to a recording of a call the organization holds.
    named = {
        "random": str(uuid.uuid4()),
        "not-a-call-id": "not-a-call-id",
        "other-org": str(other_org_call.id),
    }[call_id]

    response, queued, _, _ = feedback_post(
        {"input_audio": RECORDING_URL}, call_id=named
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    queued.assert_called_once()


def _delete(call):
    from simulate.models.test_execution import CallExecution

    CallExecution._base_manager.filter(id=call.id).update(deleted=True)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_deleted_call_is_refused_on_a_logged_recording_where_none_is_kept(
    feedback_post, call_execution, artifact_level, level
):
    artifact_level(level)
    _delete(call_execution)

    response, queued, embedder, log = feedback_post(
        {"input_audio": RECORDING_URL}, call_id=call_execution.id
    )

    _assert_refused_before_anything(
        response, queued, embedder, log, "selected simulation call is unavailable"
    )


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_deleted_call_is_allowed_without_a_logged_recording_where_none_is_kept(
    feedback_post, call_execution, artifact_level, level
):
    artifact_level(level)
    _delete(call_execution)

    response, queued, _, _ = feedback_post(
        {"conversation": "agent: hello"}, call_id=call_execution.id
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    queued.assert_called_once()


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_deleted_call_is_allowed_on_a_logged_recording_where_kept(
    feedback_post, call_execution, artifact_level, level
):
    if level is not None:
        artifact_level(level)
    _delete(call_execution)

    response, queued, _, _ = feedback_post(
        {"input_audio": RECORDING_URL}, call_id=call_execution.id
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    queued.assert_called_once()


def test_a_log_that_names_no_call_is_handled_as_before(feedback_post):
    response, queued, _, _ = feedback_post({"output": "wrong", "expected": "right"})

    assert response.status_code == status.HTTP_200_OK, response.data
    queued.assert_called_once()
    _assert_queued_with_the_old_arguments(queued)


# --- The queued recalculate ----------------------------------------------------


def test_the_recalculate_task_keeps_the_signature_every_release_accepts():
    import inspect

    from model_hub.views.utils.evals import run_eval_func_task

    assert list(inspect.signature(run_eval_func_task._original_func).parameters) == [
        "mappings",
        "template_id",
        "org_id",
        "model",
        "kb_id",
        "log_id",
        "workspace_id",
        "input_data_types",
    ]


@pytest.mark.parametrize("names_call", [True, False])
def test_the_recalculate_names_the_logged_call_in_its_new_log(
    organization, workspace, call_execution, monkeypatch, names_call
):
    from types import SimpleNamespace

    from model_hub.views.utils import evals as evals_module

    log = _log(
        organization,
        workspace,
        {"conversation": "agent: hello"},
        call_execution.id if names_call else None,
    )
    template = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(
        evals_module.EvalTemplate,
        "no_workspace_objects",
        SimpleNamespace(get=lambda **_: template),
    )
    run = Mock()
    monkeypatch.setattr(evals_module, "run_eval_func", run)

    evals_module.run_eval_func_task._original_func(
        {"conversation": "agent: hello"},
        str(template.id),
        str(organization.id),
        "",
        None,
        str(log.log_id),
        None,
        input_data_types={},
    )

    run.assert_called_once()
    expected = str(call_execution.id) if names_call else None
    assert run.call_args.kwargs["playground_call_id"] == expected


@pytest.mark.parametrize(
    "retried", [True, False], ids=["database-unavailable", "other-failure"]
)
def test_a_failed_log_lookup_stops_the_recalculate_before_any_log(
    organization, workspace, call_execution, monkeypatch, retried
):
    # A transient read failure must not run the recalculate as if the log
    # named no call: its new log would never be checked against the call. A
    # database error is raised again, so the activity is retried; any other
    # failure drops the recalculate.
    from types import SimpleNamespace

    from django.db import OperationalError, ProgrammingError

    from model_hub.views.utils import evals as evals_module

    error = OperationalError if retried else ProgrammingError

    log = _log(organization, workspace, {"conversation": "hi"}, call_execution.id)
    template = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(
        evals_module.EvalTemplate,
        "no_workspace_objects",
        SimpleNamespace(get=lambda **_: template),
    )

    def unavailable(**_):
        raise error("connection reset")

    monkeypatch.setattr(
        APICallLog, "no_workspace_objects", SimpleNamespace(filter=unavailable)
    )
    run = Mock()
    monkeypatch.setattr(evals_module, "run_eval_func", run)

    with pytest.raises(error):
        evals_module._logged_playground_call_id(str(log.log_id), organization)

    def recalculate():
        return evals_module.run_eval_func_task._original_func(
            {"conversation": "hi"},
            str(template.id),
            str(organization.id),
            "",
            None,
            str(log.log_id),
            None,
            input_data_types={},
        )

    if retried:
        with pytest.raises(OperationalError):
            recalculate()
    else:
        assert recalculate() is None

    run.assert_not_called()


def test_a_log_of_another_organization_names_no_call(
    organization, workspace, call_execution, other_org_call
):
    from model_hub.views.utils.evals import _logged_playground_call_id

    log = _log(organization, workspace, {"a": "b"}, call_execution.id)
    other_org = other_org_call.test_execution.run_test.organization

    assert _logged_playground_call_id(str(log.log_id), organization) == str(
        call_execution.id
    )
    assert _logged_playground_call_id(str(log.log_id), other_org) is None
    assert _logged_playground_call_id(None, organization) is None
