"""SDK evaluation and async evaluation helpers require an explicit or request
organization and never fall back to the legacy ``User.organization`` FK.
"""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.tests.legacy_org_helpers import (
    key_headers,
    member_of_b_with_fk_a,
    org_with_workspace,
    user_key,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation
from sdk.utils import async_evaluations, evaluations
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    restored_workspace_context,
)

NEW_EVAL_URL = "/sdk/api/v1/new-eval/"
PROTECT_URL = "/sdk/api/v1/eval/"
TEMPLATE_NAME = "require-request-org-template"


@pytest.fixture
def orgs(db):
    org_a, ws_a = org_with_workspace("Legacy Org A")
    org_b, ws_b = org_with_workspace("Working Org B")
    return org_a, ws_a, org_b, ws_b


def _template(organization, workspace, eval_id):
    template = EvalTemplate.no_workspace_objects.create(
        name=TEMPLATE_NAME,
        description="Template scoped to one organization and workspace",
        eval_id=eval_id,
        eval_tags=["test"],
        config={
            "eval_type_id": "TestEval",
            "required_keys": ["input", "output"],
            "optional_keys": [],
        },
        owner="user",
        organization=organization,
        workspace=workspace,
    )
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=organization, workspace=workspace
    )
    template.refresh_from_db()
    return template


def _engine_result():
    from evaluations.engine import EvalResult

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


@pytest.fixture
def billing(monkeypatch):
    check = MagicMock(return_value=SimpleNamespace(allowed=True))
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.metering", SimpleNamespace(check_usage=check)
    )

    def _new_ledger(*_args, **_kwargs):
        return SimpleNamespace(
            status=APICallStatusChoices.PROCESSING.value,
            config="{}",
            cost=0,
            deducted_cost=0,
            log_id="ledger-row",
            save=MagicMock(),
        )

    log = MagicMock(side_effect=_new_ledger)
    monkeypatch.setattr(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request", log
    )
    return check, log


@pytest.mark.django_db
class TestSdkEvaluationHelpersRequireRequestOrganization:
    def test_evaluation_organization_raises_without_explicit_or_request_org(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        assert user.organization_id == org_a.id

        clear_workspace_context()
        with pytest.raises(ValueError, match="organization is required"):
            evaluations._evaluation_organization(user)

        assert evaluations._evaluation_organization(user, org_b) == org_b
        with restored_workspace_context(workspace=ws_b, organization=org_b, user=user):
            assert evaluations._evaluation_organization(user) == org_b

    def test_run_eval_cost_log_and_protect_raise_without_request_org(
        self, orgs, billing
    ):
        org_a, ws_a, org_b, ws_b = orgs
        check_usage, ledger = billing
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        template = _template(org_b, ws_b, eval_id=994001)
        inputs = {"input": "hello", "output": "world"}

        clear_workspace_context()
        with patch("evaluations.engine.run_eval") as engine_run:
            with pytest.raises(ValueError, match="organization is required"):
                evaluations._log_and_deduct_cost_for_standalone_eval(
                    user, template, False, inputs, workspace=ws_b
                )

            with pytest.raises(ValueError, match="organization is required"):
                evaluations._run_eval(template, inputs, None, user, ws_b)

            with pytest.raises(ValueError, match="organization is required"):
                evaluations._run_protect(
                    {"input": "hello"},
                    {},
                    False,
                    template.eval_id,
                    user,
                    "sdk-eval-id",
                    workspace=ws_b,
                )

        engine_run.assert_not_called()
        check_usage.assert_not_called()
        ledger.assert_not_called()

    def test_create_evaluation_raises_without_request_org(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        template = _template(org_b, ws_b, eval_id=994002)
        result = {
            "failure": False,
            "data": {"input": "hello", "output": "world"},
            "value": "Pass",
            "output": "Pass/Fail",
            "reason": "ok",
            "metadata": {},
        }

        clear_workspace_context()
        with pytest.raises(ValueError, match="organization is required"):
            evaluations._create_evaluation(
                eval_template=template,
                inputs={"input": "hello", "output": "world"},
                user=user,
                eval_config={},
                result=result,
                error_localizer_enabled=False,
                trace_eval=False,
                custom_eval_name=None,
                span_id=None,
                workspace=ws_b,
            )

        assert not Evaluation.no_workspace_objects.filter(
            user=user, eval_template=template
        ).exists()

    def test_async_evaluation_helpers_raise_without_request_org(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        template = _template(org_b, ws_b, eval_id=994003)

        clear_workspace_context()
        with patch(
            "tfc.temporal.evaluations.start_evaluation_workflow"
        ) as start_workflow:
            with pytest.raises(ValueError, match="request organization is required"):
                async_evaluations._handle_single_async_eval(
                    eval_template=template,
                    inputs={"input": "hello", "output": "world"},
                    model=None,
                    user=user,
                    workspace=ws_b,
                    span_id=None,
                    custom_eval_name=None,
                    trace_eval=False,
                    eval_config={},
                )

            with pytest.raises(ValueError, match="request organization is required"):
                async_evaluations._handle_async_eval(
                    eval_template=template,
                    inputs={"input": "hello", "output": "world"},
                    model=None,
                    user=user,
                    workspace=ws_b,
                    span_id=None,
                    custom_eval_name=None,
                    trace_eval=False,
                    is_batched=False,
                    eval_config={},
                )

            with pytest.raises(ValueError, match="request organization is required"):
                async_evaluations._handle_async_eval(
                    eval_template=template,
                    inputs={"input": ["hello", "hi"], "output": ["world", "there"]},
                    model=None,
                    user=user,
                    workspace=ws_b,
                    span_id=None,
                    custom_eval_name=None,
                    trace_eval=False,
                    is_batched=True,
                    eval_config={},
                )

        start_workflow.assert_not_called()
        assert not Evaluation.no_workspace_objects.filter(
            user=user, eval_template=template
        ).exists()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestSdkEvaluationHttpEndpointsFollowRequestOrganization:
    @pytest.mark.parametrize(
        ("inputs", "expected_count"),
        [
            ({"input": "hello", "output": "world"}, 1),
            ({"input": ["hello", "hi"], "output": ["world", "there"]}, 2),
        ],
        ids=["single", "batched"],
    )
    def test_http_async_new_eval_records_working_org_never_legacy_fk_org(
        self, orgs, inputs, expected_count, django_capture_on_commit_callbacks
    ):
        org_a, ws_a, org_b, ws_b = orgs
        _template(org_a, ws_a, eval_id=994010)
        template_b = _template(org_b, ws_b, eval_id=994011)
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        key = user_key(user, org_b, ws_b)

        clear_workspace_context()
        try:
            with (
                patch(
                    "tfc.temporal.evaluations.start_evaluation_workflow"
                ) as start_workflow,
                patch(
                    "tfc.temporal.evaluations.start_evaluation_batch_workflow"
                ) as start_batch_workflow,
                patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
                django_capture_on_commit_callbacks(execute=True),
            ):
                response = APIClient().post(
                    NEW_EVAL_URL,
                    {
                        "eval_name": TEMPLATE_NAME,
                        "inputs": inputs,
                        "is_async": True,
                    },
                    format="json",
                    **key_headers(key),
                )
        finally:
            clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        created = list(
            Evaluation.no_workspace_objects.filter(user=user, eval_template=template_b)
        )
        assert len(created) == expected_count
        assert all(row.organization_id == org_b.id for row in created)
        assert all(row.workspace_id == ws_b.id for row in created)
        assert not Evaluation.no_workspace_objects.filter(
            user=user, organization=org_a
        ).exists()
        if expected_count == 1:
            assert start_workflow.call_count == 1
            start_batch_workflow.assert_not_called()
        else:
            start_workflow.assert_not_called()
            start_batch_workflow.assert_called_once()
            assert (
                len(start_batch_workflow.call_args.kwargs["evaluation_ids"])
                == expected_count
            )

    def test_http_sync_new_eval_and_protect_use_working_org_never_legacy_fk_org(
        self, orgs, billing, monkeypatch
    ):
        org_a, ws_a, org_b, ws_b = orgs
        check_usage, ledger = billing
        _template(org_a, ws_a, eval_id=994020)
        template_b = _template(org_b, ws_b, eval_id=994021)
        user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        key = user_key(user, org_b, ws_b)
        monkeypatch.setattr(
            "tfc.ee_gates.turing_oss_gate_response",
            lambda *_args, **_kw: None,
        )
        monkeypatch.setattr(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            lambda *args, **kwargs: {"total_cost": 0.0},
        )
        engine_requests = []

        def fake_engine(request):
            engine_requests.append(request)
            return _engine_result()

        clear_workspace_context()
        try:
            with (
                patch("evaluations.engine.run_eval", side_effect=fake_engine),
                patch("sdk.utils.evaluations.trigger_inline_eval"),
                patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
            ):
                sync_response = APIClient().post(
                    NEW_EVAL_URL,
                    {
                        "eval_name": TEMPLATE_NAME,
                        "inputs": {"input": "hello", "output": "world"},
                        "is_async": False,
                    },
                    format="json",
                    **key_headers(key),
                )
                protect = APIClient().post(
                    PROTECT_URL,
                    {
                        "inputs": [{"input": "hello"}],
                        "config": {str(template_b.eval_id): {}},
                        "protect_flash": True,
                    },
                    format="json",
                    **key_headers(key),
                )
        finally:
            clear_workspace_context()

        assert sync_response.status_code == status.HTTP_200_OK, sync_response.content
        assert protect.status_code == status.HTTP_200_OK, protect.content
        assert [str(req.organization_id) for req in engine_requests] == [
            str(org_b.id),
            str(org_b.id),
        ]
        assert check_usage.call_count == 2
        assert [call.args[0] for call in check_usage.call_args_list] == [
            str(org_b.id),
            str(org_b.id),
        ]
        assert ledger.call_count == 2
        assert [call.kwargs["organization"] for call in ledger.call_args_list] == [
            org_b,
            org_b,
        ]
        assert Evaluation.no_workspace_objects.filter(
            user=user, organization=org_b, eval_template=template_b
        ).exists()
        assert not Evaluation.no_workspace_objects.filter(
            user=user, organization=org_a
        ).exists()
