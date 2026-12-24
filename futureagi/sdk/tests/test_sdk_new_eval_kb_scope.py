"""SDK new-eval and configure-evaluations validate KB ownership before running."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core.utils.functions import detect_input_type
from evaluations.engine import EvalResult
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation
from model_hub.services.knowledge_base_scope import (
    extract_requested_knowledge_base_ids,
)
from sdk.serializers.evaluations import ConfigureEvaluationsSerializer
from sdk.utils import evaluations as sdk_evaluations
from sdk.utils.evaluations import StandaloneEvalRequestError
from tracer.models.external_eval_config import ExternalEvalConfig

pytestmark = pytest.mark.django_db

UNUSABLE_MSG = "Knowledge base not found in this workspace."
UNUSABLE_KINDS = [
    "foreign_org",
    "foreign_workspace",
    "inactive_workspace",
    "deleted",
    "unknown",
    "malformed",
]


@pytest.fixture
def sdk_kb_env(organization, workspace, user):
    other_org = Organization.objects.create(name="SDK KB Scope Other Org")
    other_ws = Workspace.objects.create(
        name="SDK KB Scope Other Org WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    sibling_ws = Workspace.objects.create(
        name="SDK KB Scope Sibling WS",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    inactive_ws = Workspace.objects.create(
        name="SDK KB Scope Inactive WS",
        organization=organization,
        is_default=False,
        is_active=False,
        created_by=user,
    )

    def make_kb(name, **fields):
        return KnowledgeBaseFile.no_workspace_objects.create(
            name=name,
            created_by="Test User",
            **fields,
        )

    own = make_kb("SDK Own KB", organization=organization, workspace=workspace)
    own_legacy = make_kb(
        "SDK Own Legacy KB",
        organization=organization,
        workspace=workspace,
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=own_legacy.pk).update(
        workspace=None,
    )
    foreign_org = make_kb(
        "SDK Foreign Org KB",
        organization=other_org,
        workspace=other_ws,
    )
    foreign_workspace = make_kb(
        "SDK Sibling WS KB",
        organization=organization,
        workspace=sibling_ws,
    )
    inactive_workspace = make_kb(
        "SDK Inactive WS KB",
        organization=organization,
        workspace=inactive_ws,
    )
    deleted = make_kb("SDK Deleted KB", organization=organization, workspace=workspace)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)

    template = EvalTemplate.no_workspace_objects.create(
        name=f"sdk_kb_det_{uuid.uuid4().hex[:8]}",
        eval_id=998100 + int(uuid.uuid4().int % 900),
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config={
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input", "output"],
            "optional_keys": [],
        },
        criteria="Check {{input}} and {{output}}",
        choices=["yes", "no"],
    )
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=None,
        workspace=None,
    )
    template.refresh_from_db()

    llm_template = EvalTemplate.no_workspace_objects.create(
        name=f"sdk_kb_llm_{uuid.uuid4().hex[:8]}",
        eval_id=999100 + int(uuid.uuid4().int % 900),
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input", "output"],
            "optional_keys": [],
        },
        criteria="Check {{input}} and {{output}}",
        choices=["yes", "no"],
    )
    EvalTemplate.all_objects.filter(pk=llm_template.pk).update(
        organization=None,
        workspace=None,
    )
    llm_template.refresh_from_db()

    kbs = {
        "own": str(own.id),
        "own_legacy": str(own_legacy.id),
        "foreign_org": str(foreign_org.id),
        "foreign_workspace": str(foreign_workspace.id),
        "inactive_workspace": str(inactive_workspace.id),
        "deleted": str(deleted.id),
        "unknown": str(uuid.uuid4()),
        "malformed": "not-a-uuid",
    }
    return SimpleNamespace(template=template, llm_template=llm_template, kbs=kbs)


def _eval_result():
    return EvalResult(
        value=1.0,
        data={"input": "hello", "output": "world"},
        reason="ok",
        failure=None,
        runtime=0.1,
        model_used=None,
        metrics=[],
        metadata={},
        output_type="score",
    )


def _config_carriers(kb_ref):
    return [
        {"kb_id": kb_ref},
        {"knowledge_base_id": kb_ref},
        {"params": {"kb_id": kb_ref}},
        {"params": {"knowledge_base_id": kb_ref}},
        {"run_config": {"knowledge_base_id": kb_ref}},
        {"run_config": {"knowledge_bases": [kb_ref]}},
        {"run_config": {"knowledge_bases": {kb_ref: True}}},
        {"params": {"run_config": {"knowledge_bases": [kb_ref]}}},
    ]


def _bare_uuid_inputs(kb_ref):
    return [
        {"input": kb_ref, "output": "world"},
        {"input": f'"{kb_ref}"', "output": "world"},
        {"input": json.dumps([kb_ref]), "output": "world"},
        {"input": [kb_ref], "output": ["world"]},
        {"input": [[kb_ref]], "output": [["world"]]},
    ]


@pytest.mark.parametrize("kind", ["own", "own_legacy"])
def test_new_eval_accepts_own_and_legacy_kb_ids(auth_client, sdk_kb_env, kind):
    kb_ref = sdk_kb_env.kbs[kind]
    fake_log = Mock(config="{}", status="processing", save=Mock())

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
            return_value=fake_log,
        ),
        patch("evaluations.engine.run_eval", return_value=_eval_result()) as run,
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": sdk_kb_env.template.name,
                "inputs": {"input": "hello", "output": "world"},
                "config": {"kb_id": kb_ref},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    run.assert_called_once()
    assert run.call_args.args[0].kb_id == kb_ref


@pytest.mark.parametrize("kind", UNUSABLE_KINDS)
def test_new_eval_rejects_out_of_scope_kb_across_carriers_before_billing(
    auth_client,
    sdk_kb_env,
    kind,
):
    kb_ref = sdk_kb_env.kbs[kind]
    before_eval_count = Evaluation.objects.count()

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
        ) as bill_mock,
        patch("evaluations.engine.run_eval") as run_mock,
        patch("sdk.views.evaluations._handle_async_eval") as async_mock,
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        for cfg in _config_carriers(kb_ref):
            response = auth_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": sdk_kb_env.template.name,
                    "inputs": {"input": "hello", "output": "world"},
                    "config": cfg,
                    "is_async": False,
                },
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST, cfg
            assert UNUSABLE_MSG in str(response.json()), cfg

        async_response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": sdk_kb_env.template.name,
                "inputs": {"input": "hello", "output": "world"},
                "config": {"kb_id": kb_ref},
                "is_async": True,
            },
            format="json",
        )
        assert async_response.status_code == status.HTTP_400_BAD_REQUEST
        assert UNUSABLE_MSG in str(async_response.json())

    bill_mock.assert_not_called()
    run_mock.assert_not_called()
    async_mock.assert_not_called()
    assert Evaluation.objects.count() == before_eval_count


def test_configure_evaluations_rejects_foreign_org_kb(auth_client, sdk_kb_env):
    before_count = ExternalEvalConfig.objects.count()
    response = auth_client.post(
        "/sdk/api/v1/configure-evaluations/",
        {
            "eval_config": {
                "eval_templates": sdk_kb_env.template.name,
                "inputs": {"input": "hello", "output": "world"},
                "config": {"kb_id": sdk_kb_env.kbs["foreign_org"]},
            },
            "platform": "openai",
            "custom_eval_name": "foreign-kb-config",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UNUSABLE_MSG in str(response.json())
    assert ExternalEvalConfig.objects.count() == before_count


def test_serializer_rejects_kb_without_workspace(organization, sdk_kb_env):
    request = APIRequestFactory().post("/sdk/api/v1/new-eval/")
    request.organization = organization
    request.workspace = None

    serializer = ConfigureEvaluationsSerializer(
        data={
            "eval_templates": sdk_kb_env.template.name,
            "inputs": {"input": "hello", "output": "world"},
            "config": {"kb_id": sdk_kb_env.kbs["own"]},
        },
        context={"request": request, "eval_template": sdk_kb_env.template},
    )

    assert not serializer.is_valid()
    assert UNUSABLE_MSG in str(serializer.errors)


@pytest.mark.parametrize(
    "kind",
    ["foreign_org", "foreign_workspace", "deleted", "unknown"],
)
def test_run_eval_helper_rejects_out_of_scope_kb_before_billing(
    organization,
    workspace,
    user,
    sdk_kb_env,
    kind,
):
    kb_ref = sdk_kb_env.kbs[kind]

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
        ) as bill_mock,
        patch("evaluations.engine.run_eval") as run_mock,
    ):
        for cfg in (
            {"kb_id": kb_ref},
            {"run_config": {"knowledge_bases": [kb_ref]}},
        ):
            with pytest.raises(StandaloneEvalRequestError) as exc_info:
                sdk_evaluations._run_eval(
                    eval_template=sdk_kb_env.template,
                    inputs={"input": "hello", "output": "world"},
                    model="turing_large",
                    user=user,
                    workspace=workspace,
                    eval_config=cfg,
                    organization=organization,
                )
            assert exc_info.value.status_code == 400
            assert exc_info.value.code == "knowledge_base_not_found"
            assert exc_info.value.message == UNUSABLE_MSG

    bill_mock.assert_not_called()
    run_mock.assert_not_called()


# No knowledge base has this id. Fixed, because it is part of the test names.
_DATA_ID = "7d9f1c52-3b64-4e0a-9a51-0c8e2f6b4d17"


@pytest.mark.parametrize(
    ("payload_inputs", "runs"),
    [
        # The released SDK sends a list of objects, such as conversation
        # messages or retrieved documents, as JSON text.
        (
            {
                "input": json.dumps([{"id": _DATA_ID, "content": "hi"}]),
                "output": "world",
            },
            1,
        ),
        ({"input": json.dumps({"id": _DATA_ID}), "output": "world"}, 1),
        ({"input": json.dumps(["some text", _DATA_ID]), "output": "world"}, 1),
        # A list after a text input is one value, not a batch.
        ({"input": "hello", "output": ["some text", _DATA_ID]}, 1),
        # A batch: every item is judged on its own.
        (
            {
                "input": [["some text", _DATA_ID], [_DATA_ID, "more text"]],
                "output": [["world"], ["world"]],
            },
            2,
        ),
    ],
)
def test_new_eval_reads_ids_inside_other_data_as_text(
    auth_client, sdk_kb_env, payload_inputs, runs
):
    fake_log = Mock(config="{}", status="processing", save=Mock())

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
            return_value=fake_log,
        ),
        patch("evaluations.engine.run_eval", return_value=_eval_result()) as run,
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": sdk_kb_env.template.name,
                "inputs": payload_inputs,
                "config": {},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert run.call_count == runs


@pytest.mark.parametrize(
    "value",
    [
        _DATA_ID,
        f'"{_DATA_ID}"',
        [_DATA_ID],
        json.dumps([_DATA_ID]),
        [{"id": _DATA_ID}],
        [["some text", _DATA_ID]],
        ["some text", _DATA_ID],
        json.dumps([{"id": _DATA_ID, "content": "hi"}]),
        json.dumps(["some text", _DATA_ID]),
        json.dumps([[_DATA_ID]]),
        "[]",
        "[not json",
    ],
)
def test_knowledge_base_inputs_are_the_ones_the_judge_reads(value):
    refs = extract_requested_knowledge_base_ids(
        inputs={"input": value}, detect_uuid_inputs=True
    )

    reads_as_kb = detect_input_type(value)["type"] == "knowledge_base"
    assert [str(ref) for ref in refs] == ([_DATA_ID] if reads_as_kb else [])


@pytest.mark.parametrize("kind", ["own", "own_legacy"])
def test_new_eval_accepts_own_kb_as_bare_uuid_input(auth_client, sdk_kb_env, kind):
    kb_ref = sdk_kb_env.kbs[kind]
    fake_log = Mock(config="{}", status="processing", save=Mock())

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
            return_value=fake_log,
        ),
        patch("evaluations.engine.run_eval", return_value=_eval_result()) as run,
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": sdk_kb_env.template.name,
                "inputs": {"input": kb_ref, "output": "world"},
                "config": {},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    run.assert_called_once()


@pytest.mark.parametrize(
    "kind",
    ["foreign_org", "foreign_workspace", "inactive_workspace", "deleted", "unknown"],
)
def test_new_eval_rejects_bare_uuid_kb_inputs_before_billing(
    auth_client,
    sdk_kb_env,
    kind,
):
    kb_ref = sdk_kb_env.kbs[kind]
    before_eval_count = Evaluation.objects.count()

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
        ) as bill_mock,
        patch("evaluations.engine.run_eval") as run_mock,
        patch("sdk.views.evaluations._handle_async_eval") as async_mock,
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        for payload_inputs in _bare_uuid_inputs(kb_ref):
            response = auth_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": sdk_kb_env.template.name,
                    "inputs": payload_inputs,
                    "config": {},
                    "is_async": False,
                },
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST, payload_inputs
            assert UNUSABLE_MSG in str(response.json()), payload_inputs

        async_response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": sdk_kb_env.template.name,
                "inputs": {"input": kb_ref, "output": "world"},
                "config": {},
                "is_async": True,
            },
            format="json",
        )
        assert async_response.status_code == status.HTTP_400_BAD_REQUEST
        assert UNUSABLE_MSG in str(async_response.json())

    bill_mock.assert_not_called()
    run_mock.assert_not_called()
    async_mock.assert_not_called()
    assert Evaluation.objects.count() == before_eval_count


def test_new_eval_non_deterministic_allows_uuid_input(auth_client, sdk_kb_env):
    fake_log = Mock(config="{}", status="processing", save=Mock())

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
            return_value=fake_log,
        ),
        patch("evaluations.engine.run_eval", return_value=_eval_result()) as run,
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": sdk_kb_env.llm_template.name,
                "inputs": {"input": sdk_kb_env.kbs["unknown"], "output": "world"},
                "config": {},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    run.assert_called_once()


def test_configure_evaluations_rejects_bare_uuid_kb_input(auth_client, sdk_kb_env):
    before_count = ExternalEvalConfig.objects.count()
    response = auth_client.post(
        "/sdk/api/v1/configure-evaluations/",
        {
            "eval_config": {
                "eval_templates": sdk_kb_env.template.name,
                "inputs": {"input": sdk_kb_env.kbs["foreign_org"], "output": "world"},
                "config": {},
            },
            "platform": "openai",
            "custom_eval_name": "foreign-bare-uuid-kb-config",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert UNUSABLE_MSG in str(response.json())
    assert ExternalEvalConfig.objects.count() == before_count


def test_run_eval_helper_rejects_bare_uuid_kb_input_before_billing(
    organization,
    workspace,
    user,
    sdk_kb_env,
):
    kb_ref = sdk_kb_env.kbs["foreign_org"]

    with (
        patch.object(
            sdk_evaluations,
            "_log_and_deduct_cost_for_standalone_eval",
        ) as bill_mock,
        patch("evaluations.engine.run_eval") as run_mock,
    ):
        for payload_inputs in (
            {"input": kb_ref, "output": "world"},
            {"input": f'"{kb_ref}"', "output": "world"},
            {"input": json.dumps([kb_ref]), "output": "world"},
        ):
            with pytest.raises(StandaloneEvalRequestError) as exc_info:
                sdk_evaluations._run_eval(
                    eval_template=sdk_kb_env.template,
                    inputs=payload_inputs,
                    model="turing_large",
                    user=user,
                    workspace=workspace,
                    eval_config={},
                    organization=organization,
                )
            assert exc_info.value.status_code == 400
            assert exc_info.value.code == "knowledge_base_not_found"
            assert exc_info.value.message == UNUSABLE_MSG

    bill_mock.assert_not_called()
    run_mock.assert_not_called()
