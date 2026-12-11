"""Workspace scoping for eval playground template access checks."""

import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices, SourceChoices
from model_hub.models.evals_metric import EvalTemplate, Feedback
from model_hub.views import separate_evals as playground
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.error_codes import get_error_message

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

PLAYGROUND_URL = "/model-hub/eval-playground/"
SDK_CODE_URL = "/model-hub/eval-sdk-code/"
FEEDBACK_URL = "/model-hub/eval-playground/feedback/"


@pytest.fixture(autouse=True)
def _reset_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _create_template(
    *,
    name,
    organization=None,
    workspace=None,
    owner=OwnerChoices.USER.value,
):
    clear_workspace_context()
    tpl = EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=owner,
        eval_type="code",
        config={},
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )
    expected_ws = workspace.pk if workspace is not None else None
    assert tpl.workspace_id == expected_ws
    return tpl


@pytest.fixture
def playground_runner(monkeypatch):
    monkeypatch.setattr("tfc.ee_gates.ee_model_gate_for_template", lambda *_: None)
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)
    return run_eval


def _post_playground(auth_client, template_id):
    return auth_client.post(
        PLAYGROUND_URL,
        {
            "template_id": str(template_id),
            "model": "",
            "mapping": {"output": "ok"},
            "config": {"params": {}},
        },
        format="json",
    )


def _get_sdk_code(auth_client, template_id):
    return auth_client.get(
        SDK_CODE_URL,
        {
            "template_id": str(template_id),
            "model": "gpt-4o-mini",
            "mapping": json.dumps({"output": "ok"}),
        },
    )


def test_eval_playground_refuses_other_workspace_template_and_allows_own_legacy_system(
    auth_client, user, organization, workspace, playground_runner
):
    assert workspace.is_default
    other_ws = Workspace.objects.create(
        name="Other Non-Default Eval Workspace",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    other_org = Organization.objects.create(name="Foreign Eval Playground Org")
    own_tpl = _create_template(
        name="own-ws-tpl", organization=organization, workspace=workspace
    )
    legacy_tpl = _create_template(
        name="legacy-org-tpl", organization=organization, workspace=None
    )
    system_tpl = _create_template(
        name="system-tpl",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )
    other_ws_tpl = _create_template(
        name="other-ws-tpl", organization=organization, workspace=other_ws
    )
    foreign_org_tpl = _create_template(
        name="foreign-org-tpl", organization=other_org, workspace=None
    )

    for allowed_tpl in (own_tpl, legacy_tpl, system_tpl):
        playground_runner.reset_mock()
        resp = _post_playground(auth_client, allowed_tpl.id)
        assert resp.status_code == status.HTTP_200_OK, resp.data
        playground_runner.assert_called_once()

    missing_msg = get_error_message("MISSING_EVAL_TEMPLATE")
    refused_bodies = []
    for blocked_id in (other_ws_tpl.id, foreign_org_tpl.id, uuid4()):
        playground_runner.reset_mock()
        resp = _post_playground(auth_client, blocked_id)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert missing_msg in str(resp.data)
        playground_runner.assert_not_called()
        refused_bodies.append(resp.data)

    assert refused_bodies[0] == refused_bodies[1] == refused_bodies[2]


def test_eval_playground_non_default_workspace_isolates_templates(
    auth_client, user, organization, workspace, playground_runner
):
    ws_a = Workspace.objects.create(
        name="Playground Non-Default A",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    ws_b = Workspace.objects.create(
        name="Playground Non-Default B",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    ws_a_tpl = _create_template(
        name="ws-a-tpl", organization=organization, workspace=ws_a
    )
    ws_b_tpl = _create_template(
        name="ws-b-tpl", organization=organization, workspace=ws_b
    )
    default_tpl = _create_template(
        name="default-ws-tpl", organization=organization, workspace=workspace
    )
    legacy_tpl = _create_template(
        name="legacy-ws-tpl", organization=organization, workspace=None
    )
    system_tpl = _create_template(
        name="system-ws-tpl",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )

    missing_msg = get_error_message("MISSING_EVAL_TEMPLATE")
    auth_client.set_workspace(ws_a)
    try:
        for allowed_tpl in (ws_a_tpl, system_tpl):
            playground_runner.reset_mock()
            resp = _post_playground(auth_client, allowed_tpl.id)
            assert resp.status_code == status.HTTP_200_OK, resp.data
            playground_runner.assert_called_once()

        for blocked_tpl in (ws_b_tpl, default_tpl, legacy_tpl):
            playground_runner.reset_mock()
            resp = _post_playground(auth_client, blocked_tpl.id)
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
            assert missing_msg in str(resp.data)
            playground_runner.assert_not_called()
    finally:
        auth_client.set_workspace(workspace)


def test_eval_sdk_code_scopes_template_to_caller_workspace(
    auth_client, user, organization, workspace
):
    ws_a = Workspace.objects.create(
        name="SDK Code Non-Default A",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    ws_b = Workspace.objects.create(
        name="SDK Code Non-Default B",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    own_default = _create_template(
        name="sdk-default-tpl", organization=organization, workspace=workspace
    )
    legacy_tpl = _create_template(
        name="sdk-legacy-tpl", organization=organization, workspace=None
    )
    system_tpl = _create_template(
        name="sdk-system-tpl",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )
    ws_a_tpl = _create_template(
        name="sdk-ws-a-tpl", organization=organization, workspace=ws_a
    )
    ws_b_tpl = _create_template(
        name="sdk-ws-b-tpl", organization=organization, workspace=ws_b
    )

    missing_msg = get_error_message("MISSING_EVAL_TEMPLATE")
    for allowed_tpl in (own_default, legacy_tpl, system_tpl):
        resp = _get_sdk_code(auth_client, allowed_tpl.id)
        assert resp.status_code == status.HTTP_200_OK, resp.data

    other_resp = _get_sdk_code(auth_client, ws_a_tpl.id)
    unknown_resp = _get_sdk_code(auth_client, uuid4())
    assert other_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert other_resp.data == unknown_resp.data
    assert missing_msg in str(other_resp.data)

    auth_client.set_workspace(ws_a)
    try:
        for allowed_tpl in (ws_a_tpl, system_tpl):
            resp = _get_sdk_code(auth_client, allowed_tpl.id)
            assert resp.status_code == status.HTTP_200_OK, resp.data

        for blocked_tpl in (ws_b_tpl, own_default, legacy_tpl):
            resp = _get_sdk_code(auth_client, blocked_tpl.id)
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
            assert missing_msg in str(resp.data)
    finally:
        auth_client.set_workspace(workspace)


def test_eval_playground_feedback_links_only_workspace_accessible_template(
    auth_client, monkeypatch, user, organization, workspace
):
    other_ws = Workspace.objects.create(
        name="Feedback Other Workspace",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    own_tpl = _create_template(
        name="feedback-own-tpl", organization=organization, workspace=workspace
    )
    other_ws_tpl = _create_template(
        name="feedback-other-ws-tpl", organization=organization, workspace=other_ws
    )

    logs_by_id = {}

    class _FakeLogDoesNotExist(Exception):
        pass

    class _FakeLogManager:
        def get(self, *, log_id, organization):
            log = logs_by_id.get((str(log_id), organization.id))
            if log is None:
                raise _FakeLogDoesNotExist
            return log

    class _FakeEmbeddingManager:
        def data_formatter(self, *args, **kwargs):
            return [], []

        def close(self):
            return None

    fake_log_model = SimpleNamespace(
        DoesNotExist=_FakeLogDoesNotExist,
        objects=_FakeLogManager(),
    )
    monkeypatch.setattr(playground, "APICallLog", fake_log_model)
    monkeypatch.setattr(playground, "EmbeddingManager", _FakeEmbeddingManager)

    log_config = json.dumps(
        {
            "required_keys": ["output"],
            "mappings": {"output": "sample"},
            "input_data_types": {"output": "text"},
        }
    )
    own_log_id = str(uuid4())
    other_log_id = str(uuid4())
    logs_by_id[(own_log_id, organization.id)] = SimpleNamespace(
        log_id=own_log_id, source_id=str(own_tpl.id), config=log_config
    )
    logs_by_id[(other_log_id, organization.id)] = SimpleNamespace(
        log_id=other_log_id, source_id=str(other_ws_tpl.id), config=log_config
    )

    own_resp = auth_client.post(
        FEEDBACK_URL,
        {
            "log_id": own_log_id,
            "action_type": "retune",
            "value": "passed",
            "explanation": "own workspace template",
        },
        format="json",
    )
    assert own_resp.status_code == status.HTTP_200_OK, own_resp.data
    own_feedback = Feedback.objects.get(
        source=SourceChoices.EVAL_PLAYGROUND.value,
        source_id=own_log_id,
        organization=organization,
    )
    assert own_feedback.eval_template_id == own_tpl.id

    other_resp = auth_client.post(
        FEEDBACK_URL,
        {
            "log_id": other_log_id,
            "action_type": "retune",
            "value": "passed",
            "explanation": "other workspace template",
        },
        format="json",
    )
    assert other_resp.status_code == status.HTTP_200_OK, other_resp.data
    other_feedback = Feedback.objects.get(
        source=SourceChoices.EVAL_PLAYGROUND.value,
        source_id=other_log_id,
        organization=organization,
    )
    assert other_feedback.eval_template_id is None
