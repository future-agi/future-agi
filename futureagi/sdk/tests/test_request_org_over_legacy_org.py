"""SDK evaluations read, write and bill in the organization authentication
resolved for the request, never in the one the legacy ``User.organization``
FK names.

U's FK names A; U works in B through a user API key made in B. Before this
change the template lookup, the usage check, the cost row, the engine's
organization and the usage events all used A.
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
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.workspace_context import clear_workspace_context

NEW_EVAL_URL = "/sdk/api/v1/new-eval/"
CICD_URL = "/sdk/api/v1/evaluate-pipeline/"
TEMPLATE_NAME = "request-org-template"


@pytest.fixture
def orgs(db):
    org_a, ws_a = org_with_workspace("Legacy Org A")
    org_b, ws_b = org_with_workspace("Working Org B")
    return org_a, ws_a, org_b, ws_b


def _template(organization, workspace, eval_id):
    template = EvalTemplate.no_workspace_objects.create(
        name=TEMPLATE_NAME,
        description="Same name in both organizations",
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
    # The create signal may fill these from context; keep them as given.
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=organization, workspace=workspace
    )
    return template


@pytest.fixture
def billing(monkeypatch):
    """Stand in for metering and the cost ledger, recording the organization
    each is asked about."""
    check = MagicMock(return_value=SimpleNamespace(allowed=True))
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.metering", SimpleNamespace(check_usage=check)
    )
    ledger = SimpleNamespace(
        status=APICallStatusChoices.PROCESSING.value,
        config="{}",
        cost=0,
        deducted_cost=0,
        log_id="ledger-row",
        save=MagicMock(),
    )
    log = MagicMock(return_value=ledger)
    monkeypatch.setattr(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request", log
    )
    return check, log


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


def _post_new_eval(key):
    clear_workspace_context()
    try:
        return APIClient().post(
            NEW_EVAL_URL,
            {
                "eval_name": TEMPLATE_NAME,
                "inputs": {"input": "hello", "output": "world"},
            },
            format="json",
            **key_headers(key),
        )
    finally:
        clear_workspace_context()


@pytest.mark.integration
@pytest.mark.django_db
class TestSdkEvaluationFollowsTheRequestOrganization:
    def test_reads_writes_and_billing_stay_in_the_working_organization(
        self, orgs, billing
    ):
        org_a, ws_a, org_b, ws_b = orgs
        check_usage, ledger = billing
        template_a = _template(org_a, ws_a, eval_id=990001)
        template_b = _template(org_b, ws_b, eval_id=990002)
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        key = user_key(u, org_b, ws_b)
        engine_requests = []

        def engine(request):
            engine_requests.append(request)
            return _engine_result()

        with patch("evaluations.engine.run_eval", side_effect=engine):
            response = _post_new_eval(key)

        assert response.status_code == status.HTTP_200_OK, response.content
        # Read: B's template, never A's of the same name.
        [run] = engine_requests
        assert run.eval_template.pk == template_b.pk
        assert run.eval_template.pk != template_a.pk
        assert str(run.organization_id) == str(org_b.id)
        # Billing: the usage check and the cost row are B's.
        check_usage.assert_called_once()
        assert check_usage.call_args.args[0] == str(org_b.id)
        ledger.assert_called_once()
        assert ledger.call_args.kwargs["organization"] == org_b
        # Write: the stored evaluation is B's.
        assert Evaluation.objects.filter(user=u, organization=org_b).exists()
        assert not Evaluation.objects.filter(user=u, organization=org_a).exists()

    def test_ci_runs_are_read_in_the_working_organization(self, orgs):
        from model_hub.models.ai_model import AIModel
        from tracer.models.eval_ci_cd import EvaluationRun
        from tracer.models.project import Project

        org_a, ws_a, org_b, ws_b = orgs
        runs = {}
        for organization, workspace in ((org_a, ws_a), (org_b, ws_b)):
            project = Project.no_workspace_objects.create(
                name="pipeline",
                organization=organization,
                workspace=workspace,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            )
            runs[organization.id] = EvaluationRun.no_workspace_objects.create(
                project=project,
                version="v1",
                organization=organization,
                workspace=workspace,
            )
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        key = user_key(u, org_b, ws_b)

        clear_workspace_context()
        try:
            response = APIClient().get(
                CICD_URL,
                {"project_name": "pipeline", "versions": "v1"},
                **key_headers(key),
            )
        finally:
            clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        [run] = response.json()["result"]["evaluation_runs"]
        assert run["id"] == str(runs[org_b.id].id)

    def test_a_user_removed_from_the_fk_organization_gets_nothing_there(
        self, orgs, billing
    ):
        org_a, ws_a, org_b, ws_b = orgs
        check_usage, ledger = billing
        _template(org_a, ws_a, eval_id=990003)
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
        key_in_a = user_key(u, org_a, ws_a)

        with patch("evaluations.engine.run_eval") as engine:
            response = _post_new_eval(key_in_a)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        engine.assert_not_called()
        check_usage.assert_not_called()
        ledger.assert_not_called()
        assert not Evaluation.objects.filter(user=u).exists()
