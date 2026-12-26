"""Eval playground endpoints validate KB ownership before running or queueing."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import EvalTemplateType, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate, Feedback
from model_hub.views import separate_evals as playground

pytestmark = pytest.mark.django_db

UNUSABLE_MSG = "Knowledge base not found in this workspace."
UNUSABLE_KINDS = ["foreign_org", "foreign_workspace", "deleted", "unknown"]


@pytest.fixture
def playground_kbs(organization, workspace, user):
    other_org = Organization.objects.create(name="Playground KB Scope Other Org")
    other_ws = Workspace.objects.create(
        name="Playground KB Scope Other WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    sibling_ws = Workspace.objects.create(
        name="Playground KB Scope Sibling WS",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )

    def make_kb(name, **fields):
        return KnowledgeBaseFile.no_workspace_objects.create(
            name=name,
            created_by="Test User",
            **fields,
        )

    own = make_kb("Playground Own KB", organization=organization, workspace=workspace)
    own_legacy = make_kb(
        "Playground Legacy KB",
        organization=organization,
        workspace=workspace,
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=own_legacy.pk).update(
        workspace=None,
    )
    foreign_org = make_kb(
        "Playground Foreign KB",
        organization=other_org,
        workspace=other_ws,
    )
    foreign_workspace = make_kb(
        "Playground Sibling KB",
        organization=organization,
        workspace=sibling_ws,
    )
    deleted = make_kb(
        "Playground Deleted KB",
        organization=organization,
        workspace=workspace,
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)

    template = EvalTemplate.no_workspace_objects.create(
        name=f"pg_kb_det_{uuid.uuid4().hex[:8]}",
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config={
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input"],
        },
        criteria="Check {{input}}",
        choices=["yes", "no"],
    )
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=None,
        workspace=None,
    )
    template.refresh_from_db()

    llm_template = EvalTemplate.no_workspace_objects.create(
        name=f"pg_kb_llm_{uuid.uuid4().hex[:8]}",
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
        },
        criteria="Check {{input}}",
        choices=["yes", "no"],
    )
    EvalTemplate.all_objects.filter(pk=llm_template.pk).update(
        organization=None,
        workspace=None,
    )
    llm_template.refresh_from_db()

    kbs = {
        "own": own.id,
        "own_legacy": own_legacy.id,
        "foreign_org": foreign_org.id,
        "foreign_workspace": foreign_workspace.id,
        "deleted": deleted.id,
        "unknown": uuid.uuid4(),
    }
    return SimpleNamespace(template=template, llm_template=llm_template, kbs=kbs)


def _playground_run_result():
    return {
        "output": "Passed",
        "reason": "ok",
        "model": "",
        "metadata": {},
        "output_type": "Pass/Fail",
        "log_id": None,
    }


def _playground_payloads(template_id, kb_uuid):
    kb_str = str(kb_uuid)
    base = {
        "template_id": str(template_id),
        "model": "",
        "mapping": {"input": "hello"},
    }
    return [
        {**base, "kb_id": kb_str},
        {**base, "config": {"kb_id": kb_str}},
        {**base, "config": {"knowledge_base_id": kb_str}},
        {**base, "config": {"config": {"knowledge_base_id": kb_str}}},
        {**base, "config": {"run_config": {"knowledge_bases": [kb_str]}}},
        {**base, "params": {"kb_id": kb_str}},
        {
            "template_id": str(template_id),
            "model": "",
            "mapping": {"input": kb_str},
            "input_data_types": {"input": "knowledge_base"},
        },
    ]


def _bare_uuid_playground_payloads(template_id, kb_uuid):
    kb_str = str(kb_uuid)
    base = {"template_id": str(template_id), "model": ""}
    return [
        {**base, "mapping": {"input": kb_str}},
        {
            **base,
            "mapping": {"input": kb_str},
            "input_data_types": {"input": "text"},
        },
        {**base, "mapping": {"input": f'"{kb_str}"'}},
        {**base, "mapping": {"input": json.dumps([kb_str])}},
        {**base, "mapping": {}, "config": {"input": kb_str}},
    ]


@pytest.mark.parametrize("kind", ["own", "own_legacy"])
def test_eval_playground_accepts_own_and_legacy_kb(auth_client, playground_kbs, kind):
    kb_uuid = playground_kbs.kbs[kind]
    run_mock = Mock(return_value=_playground_run_result())

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(playground_kbs.template.id),
                "model": "",
                "kb_id": str(kb_uuid),
                "mapping": {"input": "hello"},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    run_mock.assert_called_once()
    assert run_mock.call_args.kwargs["kb_id"] == kb_uuid


@pytest.mark.parametrize("kind", UNUSABLE_KINDS)
def test_eval_playground_rejects_out_of_scope_kb_across_carriers(
    auth_client,
    playground_kbs,
    kind,
):
    kb_uuid = playground_kbs.kbs[kind]
    run_mock = Mock(return_value=_playground_run_result())

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        for payload in _playground_payloads(playground_kbs.template.id, kb_uuid):
            response = auth_client.post(
                "/model-hub/eval-playground/",
                payload,
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST, payload
            assert UNUSABLE_MSG in str(response.data), payload

    run_mock.assert_not_called()


def test_eval_playground_rejects_kb_without_ws(organization, user, playground_kbs):
    run_mock = Mock(return_value=_playground_run_result())
    request = APIRequestFactory().post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(playground_kbs.template.id),
            "model": "",
            "kb_id": str(playground_kbs.kbs["own"]),
            "mapping": {"input": "hello"},
        },
        format="json",
    )
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        response = playground.EvalPlayGroundAPIView.as_view()(request)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UNUSABLE_MSG in str(response.data)
    run_mock.assert_not_called()


@pytest.mark.requires_ee
@pytest.mark.parametrize("kind", ["foreign_org", "deleted"])
def test_eval_playground_feedback_recalculate_rejects_out_of_scope_kb(
    auth_client,
    organization,
    workspace,
    playground_kbs,
    kind,
):
    usage_models = pytest.importorskip(
        "ee.usage.models.usage",
        reason="requires ee/",
    )
    kb_uuid = playground_kbs.kbs[kind]
    log_config = {
        "required_keys": ["input"],
        "mappings": {"input": "hello"},
        "input_data_types": {"input": "text"},
        "kb_id": str(kb_uuid),
        "model": "",
    }
    log = usage_models.APICallLog.objects.create(
        organization=organization,
        workspace=workspace,
        status=usage_models.APICallStatusChoices.SUCCESS.value,
        cost=0,
        source=SourceChoices.EVAL_PLAYGROUND.value,
        source_id=str(playground_kbs.template.id),
        config=json.dumps(log_config),
    )

    embedder = Mock()
    queued = Mock()
    with (
        patch.object(playground, "EmbeddingManager", return_value=embedder),
        patch.object(playground.run_eval_func_task, "delay", queued),
    ):
        response = auth_client.post(
            "/model-hub/eval-playground/feedback/",
            {
                "log_id": str(log.log_id),
                "action_type": "recalculate",
                "value": "failed",
            },
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UNUSABLE_MSG in str(response.data)
    queued.assert_not_called()
    embedder.data_formatter.assert_not_called()
    assert not Feedback.objects.filter(source_id=str(log.log_id)).exists()


def test_test_evaluation_template_rejects_foreign_org_kb(auth_client, playground_kbs):
    foreign_kb = str(playground_kbs.kbs["foreign_org"])
    run_mock = Mock(return_value=_playground_run_result())

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        response = auth_client.post(
            "/model-hub/test-evaluation/",
            {
                "name": "Foreign KB Test Eval",
                "output_type": "Pass/Fail",
                "template_type": EvalTemplateType.FUTUREAGI.value,
                "model": "",
                "required_keys": ["input"],
                "input_data_types": {"input": "knowledge_base"},
                "config": {"mapping": {"input": foreign_kb}},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UNUSABLE_MSG in str(response.data)
    run_mock.assert_not_called()


@pytest.mark.parametrize("kind", ["own", "own_legacy"])
def test_eval_playground_accepts_own_kb_as_bare_uuid_mapping(
    auth_client,
    playground_kbs,
    kind,
):
    kb_uuid = playground_kbs.kbs[kind]
    run_mock = Mock(return_value=_playground_run_result())

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(playground_kbs.template.id),
                "model": "",
                "mapping": {"input": str(kb_uuid)},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    run_mock.assert_called_once()


@pytest.mark.parametrize("kind", UNUSABLE_KINDS)
def test_eval_playground_rejects_bare_uuid_kb_inputs(
    auth_client,
    playground_kbs,
    kind,
):
    kb_uuid = playground_kbs.kbs[kind]
    run_mock = Mock(return_value=_playground_run_result())

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        for payload in _bare_uuid_playground_payloads(
            playground_kbs.template.id,
            kb_uuid,
        ):
            response = auth_client.post(
                "/model-hub/eval-playground/",
                payload,
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST, payload
            assert UNUSABLE_MSG in str(response.data), payload

    run_mock.assert_not_called()


def test_eval_playground_non_deterministic_allows_uuid_mapping(
    auth_client,
    playground_kbs,
):
    run_mock = Mock(return_value=_playground_run_result())

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(playground_kbs.llm_template.id),
                "model": "",
                "mapping": {"input": str(playground_kbs.kbs["unknown"])},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    run_mock.assert_called_once()


@pytest.mark.requires_ee
@pytest.mark.parametrize("is_futureagi_eval", [True, None])
def test_eval_playground_feedback_recalculate_rejects_bare_uuid_kb(
    auth_client,
    organization,
    workspace,
    playground_kbs,
    is_futureagi_eval,
):
    usage_models = pytest.importorskip(
        "ee.usage.models.usage",
        reason="requires ee/",
    )
    foreign_kb = str(playground_kbs.kbs["foreign_org"])
    log_config: dict[str, object] = {
        "required_keys": ["input"],
        "mappings": {"input": foreign_kb},
        "input_data_types": {"input": "text"},
        "model": "",
    }
    if is_futureagi_eval is not None:
        log_config["is_futureagi_eval"] = is_futureagi_eval
    log = usage_models.APICallLog.objects.create(
        organization=organization,
        workspace=workspace,
        status=usage_models.APICallStatusChoices.SUCCESS.value,
        cost=0,
        source=SourceChoices.EVAL_PLAYGROUND.value,
        source_id=str(playground_kbs.template.id),
        config=json.dumps(log_config),
    )

    embedder = Mock()
    queued = Mock()
    with (
        patch.object(playground, "EmbeddingManager", return_value=embedder),
        patch.object(playground.run_eval_func_task, "delay", queued),
    ):
        response = auth_client.post(
            "/model-hub/eval-playground/feedback/",
            {
                "log_id": str(log.log_id),
                "action_type": "recalculate",
                "value": "failed",
            },
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UNUSABLE_MSG in str(response.data)
    queued.assert_not_called()
    embedder.data_formatter.assert_not_called()
    assert not Feedback.objects.filter(source_id=str(log.log_id)).exists()


@pytest.mark.requires_ee
@pytest.mark.parametrize("is_futureagi_eval", [True, None])
def test_eval_playground_feedback_recalculate_reads_other_uuid_inputs_as_text(
    auth_client,
    organization,
    workspace,
    playground_kbs,
    is_futureagi_eval,
):
    # Only a deterministic evaluator reads a bare id as a knowledge base; for
    # any other template an order or trace id is plain input.
    usage_models = pytest.importorskip(
        "ee.usage.models.usage",
        reason="requires ee/",
    )
    log_config: dict[str, object] = {
        "required_keys": ["input"],
        "mappings": {"input": str(uuid.uuid4())},
        "input_data_types": {"input": "text"},
        "model": "",
    }
    if is_futureagi_eval is not None:
        log_config["is_futureagi_eval"] = is_futureagi_eval
    log = usage_models.APICallLog.objects.create(
        organization=organization,
        workspace=workspace,
        status=usage_models.APICallStatusChoices.SUCCESS.value,
        cost=0,
        source=SourceChoices.EVAL_PLAYGROUND.value,
        source_id=str(playground_kbs.llm_template.id),
        config=json.dumps(log_config),
    )

    queued = Mock()
    with (
        patch.object(playground, "EmbeddingManager", return_value=Mock()),
        patch.object(playground.run_eval_func_task, "delay", queued),
    ):
        response = auth_client.post(
            "/model-hub/eval-playground/feedback/",
            {
                "log_id": str(log.log_id),
                "action_type": "recalculate",
                "value": "failed",
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    queued.assert_called_once()


def test_test_evaluation_template_rejects_bare_uuid_foreign_kb(
    auth_client,
    playground_kbs,
):
    foreign_kb = str(playground_kbs.kbs["foreign_org"])
    run_mock = Mock(return_value=_playground_run_result())

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch.object(playground, "run_eval_func", run_mock),
    ):
        response = auth_client.post(
            "/model-hub/test-evaluation/",
            {
                "name": "Foreign Bare UUID KB Test Eval",
                "output_type": "Pass/Fail",
                "template_type": EvalTemplateType.FUTUREAGI.value,
                "model": "",
                "required_keys": ["input"],
                "input_data_types": {},
                "config": {"mapping": {"input": foreign_kb}},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UNUSABLE_MSG in str(response.data)
    run_mock.assert_not_called()
