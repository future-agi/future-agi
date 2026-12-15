"""SDK evaluations read, write and bill in the organization authentication
resolved for the request, never in the one the legacy ``User.organization``
FK names.

U's FK names A; U works in B through a user API key made in B. Before this
change the template lookup, the usage check, the cost row, the engine's
organization and the usage events all used A, on the new-eval and protect
endpoints and in the worker that runs a queued evaluation.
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
from model_hub.models.evaluation import Evaluation, StatusChoices
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.workspace_context import clear_workspace_context

NEW_EVAL_URL = "/sdk/api/v1/new-eval/"
PROTECT_URL = "/sdk/api/v1/eval/"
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


@pytest.fixture
def usage_events(monkeypatch):
    """Stand in for the billing config and the usage-event emitter, recording
    every event emitted. Without the usage package no event is emitted at
    all, so there is nothing to check."""
    pytest.importorskip("ee.usage.services.emitter")
    emitted = []
    from ee.usage.services.config import BillingConfig

    real_config = BillingConfig.get()
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get",
        lambda *args, **kwargs: SimpleNamespace(
            get_eval_per_run_fee=lambda: 0.0,
            calculate_ai_credits=lambda cost: 1.0,
            # The per-organization API rate limit reads its default from the
            # billing config after authentication (#10957): keep the real one.
            get_entitlement_default=real_config.get_entitlement_default,
        ),
    )
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event, *args, **kwargs: emitted.append(event),
    )
    return emitted


def _billed_org_ids(emitted):
    """The organization of each evaluation usage event emitted."""
    billed = []
    for event in emitted:
        properties = getattr(event, "properties", None) or {}
        if properties.get("source") == "standalone_v2":
            billed.append(event.org_id)
    return billed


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


def _recording_engine():
    """An engine stand-in and the list of requests it is given."""
    engine_requests = []

    def engine(request):
        engine_requests.append(request)
        return _engine_result()

    return engine, engine_requests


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


def _graded_new_eval(key):
    """POST one new eval with ``key``; return the response and the requests
    the engine was given."""
    engine, engine_requests = _recording_engine()
    with patch("evaluations.engine.run_eval", side_effect=engine):
        response = _post_new_eval(key)
    return response, engine_requests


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

    def test_the_usage_event_is_emitted_in_the_working_organization(
        self, orgs, billing, usage_events
    ):
        org_a, ws_a, org_b, ws_b = orgs
        _template(org_b, ws_b, eval_id=990007)
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)

        response, engine_requests = _graded_new_eval(user_key(u, org_b, ws_b))

        assert response.status_code == status.HTTP_200_OK, response.content
        assert len(engine_requests) == 1
        assert _billed_org_ids(usage_events) == [str(org_b.id)]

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

    def test_a_user_removed_from_the_fk_organization_is_billed_in_the_working_one(
        self, orgs, billing, usage_events
    ):
        org_a, ws_a, org_b, ws_b = orgs
        check_usage, ledger = billing
        _template(org_a, ws_a, eval_id=990003)
        template_b = _template(org_b, ws_b, eval_id=990006)
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)

        response, engine_requests = _graded_new_eval(user_key(u, org_b, ws_b))

        assert response.status_code == status.HTTP_200_OK, response.content
        [run] = engine_requests
        assert run.eval_template.pk == template_b.pk
        assert str(run.organization_id) == str(org_b.id)
        assert check_usage.call_args.args[0] == str(org_b.id)
        assert ledger.call_args.kwargs["organization"] == org_b
        assert _billed_org_ids(usage_events) == [str(org_b.id)]
        assert Evaluation.objects.filter(user=u, organization=org_b).exists()
        assert not Evaluation.objects.filter(user=u, organization=org_a).exists()

    def test_protect_is_billed_in_the_key_organization(
        self, orgs, billing, usage_events, monkeypatch
    ):
        org_a, ws_a, org_b, ws_b = orgs
        check_usage, ledger = billing
        template = _template(org_b, ws_b, eval_id=990004)
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        key = user_key(u, org_b, ws_b)
        monkeypatch.setattr(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            lambda *args, **kwargs: {"total_cost": 0.0},
        )
        engine, engine_requests = _recording_engine()

        clear_workspace_context()
        try:
            with (
                patch("tfc.ee_gates.turing_oss_gate_response", return_value=None),
                patch("evaluations.engine.run_eval", side_effect=engine),
                patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
            ):
                response = APIClient().post(
                    PROTECT_URL,
                    {
                        "inputs": [{"input": "hello"}],
                        "config": {str(template.eval_id): {}},
                        "protect_flash": True,
                    },
                    format="json",
                    **key_headers(key),
                )
        finally:
            clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.content
        [run] = engine_requests
        assert str(run.organization_id) == str(org_b.id)
        check_usage.assert_called_once()
        assert check_usage.call_args.args[0] == str(org_b.id)
        ledger.assert_called_once()
        assert ledger.call_args.kwargs["organization"] == org_b
        assert _billed_org_ids(usage_events) == [str(org_b.id)]

    def test_a_queued_evaluation_is_billed_in_its_stored_organization(
        self, orgs, billing, usage_events
    ):
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        org_a, ws_a, org_b, ws_b = orgs
        check_usage, ledger = billing
        template = _template(org_b, ws_b, eval_id=990005)
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        evaluation = Evaluation.objects.create(
            user=u,
            organization=org_b,
            workspace=ws_b,
            eval_template=template,
            input_data={"input": "hello", "output": "world"},
        )
        engine, engine_requests = _recording_engine()

        # A worker runs with no request, so no organization in context.
        clear_workspace_context()
        with (
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
            patch("evaluations.engine.run_eval", side_effect=engine),
            patch("tracer.utils.inline_evals.trigger_inline_eval"),
        ):
            outcome = _run_single_evaluation_sync(str(evaluation.id))

        assert outcome["status"] == StatusChoices.COMPLETED, outcome
        [run] = engine_requests
        assert str(run.organization_id) == str(org_b.id)
        check_usage.assert_called_once()
        assert check_usage.call_args.args[0] == str(org_b.id)
        ledger.assert_called_once()
        assert ledger.call_args.kwargs["organization"] == org_b
        assert _billed_org_ids(usage_events) == [str(org_b.id)]
