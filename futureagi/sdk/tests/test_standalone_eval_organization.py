"""Standalone evals run, meter and bill in the evaluation's own organization.

The organization comes from the request (synchronous path) or from the stored
evaluation (Temporal activity), never from the user's stored organization,
which can name a different one. Each test puts the user in one organization and
the request or evaluation in another, so a run that falls back to the user's
organization fails.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from sdk.tests import test_evaluations as evaluation_fixtures
from tfc.middleware.workspace_context import restored_workspace_context

pytestmark = pytest.mark.django_db

eval_template = evaluation_fixtures.eval_template
standalone_eval_result = evaluation_fixtures.standalone_eval_result

INPUTS = {"input": "hello", "output": "world"}


@pytest.fixture
def request_org(user):
    """An organization other than the one the user is stored in, with a workspace."""
    from accounts.models import Organization
    from accounts.models.workspace import Workspace

    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"Request Org {suffix}")
    ws = Workspace.objects.create(
        name=f"Request Workspace {suffix}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return SimpleNamespace(organization=org, workspace=ws)


@pytest.fixture
def metered(monkeypatch):
    """Metering and the cost row, recorded instead of run."""
    from sdk.utils import evaluations
    from tfc.constants.api_calls import APICallStatusChoices

    check = Mock(return_value=SimpleNamespace(allowed=True, reason=""))
    log_row = Mock(
        status=APICallStatusChoices.PROCESSING.value,
        config=json.dumps({"mappings": INPUTS}),
        deducted_cost=0,
    )
    bill = Mock(return_value=log_row)
    monkeypatch.setattr("ee.usage.services.metering.check_usage", check)
    monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", bill)
    return SimpleNamespace(check=check, bill=bill, log_row=log_row)


def test_async_run_meters_and_runs_in_the_evaluation_organization(
    user,
    organization,
    request_org,
    eval_template,
    standalone_eval_result,
    metered,
):
    from model_hub.models.evaluation import Evaluation, StatusChoices
    from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

    evaluation = Evaluation.objects.create(
        user=user,
        organization=request_org.organization,
        workspace=request_org.workspace,
        eval_template=eval_template,
        input_data=INPUTS,
    )
    assert user.organization_id == organization.id
    assert evaluation.organization_id != user.organization_id

    # A worker has no request context to resolve an organization from.
    with (
        restored_workspace_context(workspace=None, organization=None, user=None),
        patch("tfc.temporal.evaluations.activities.close_old_connections"),
        patch("tracer.utils.inline_evals.trigger_inline_eval"),
        patch(
            "evaluations.engine.run_eval", return_value=standalone_eval_result
        ) as run,
    ):
        outcome = _run_single_evaluation_sync(str(evaluation.id))

    assert outcome["status"] == StatusChoices.COMPLETED
    expected_org = request_org.organization
    metered.check.assert_called_once()
    assert metered.check.call_args.args[0] == str(expected_org.id)
    metered.bill.assert_called_once()
    assert metered.bill.call_args.kwargs["organization"] == expected_org
    run.assert_called_once()
    assert run.call_args.args[0].organization_id == str(expected_org.id)


def test_sync_run_emits_the_final_usage_charge_to_the_request_organization(
    user,
    organization,
    request_org,
    eval_template,
    standalone_eval_result,
    metered,
    monkeypatch,
):
    from sdk.utils import evaluations

    class FakeBillingConfig:
        @classmethod
        def get(cls) -> "FakeBillingConfig":
            return cls()

        def get_eval_per_run_fee(self) -> float:
            return 0.0

        def calculate_ai_credits(self, cost_usd: float) -> float:
            return 1.0

    emitted = []
    monkeypatch.setattr("ee.usage.services.config.BillingConfig", FakeBillingConfig)
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event, *args, **kwargs: emitted.append(event),
    )

    with (
        restored_workspace_context(
            workspace=request_org.workspace,
            organization=request_org.organization,
            user=user,
        ),
        patch("evaluations.engine.run_eval", return_value=standalone_eval_result),
    ):
        evaluations._run_eval(
            eval_template, dict(INPUTS), None, user, request_org.workspace
        )

    # The emit sits inside a swallow-all block: an empty list means it never ran.
    assert len(emitted) == 1
    assert emitted[0].org_id == str(request_org.organization.id)
    assert emitted[0].org_id != str(organization.id)


def test_sync_run_reads_ground_truth_from_the_request_organization(
    user,
    organization,
    request_org,
    eval_template,
    standalone_eval_result,
    metered,
):
    from model_hub.models.evals_metric import EvalGroundTruth
    from model_hub.services.ground_truth_service import GroundTruthService
    from sdk.utils import evaluations

    gt = EvalGroundTruth.objects.create(
        eval_template=eval_template,
        name="request-org-gt",
        columns=["input", "expected"],
        data=[{"input": "hello", "expected": "world"}],
        row_count=1,
        variable_mapping={"input": "input"},
        role_mapping={"output": "expected"},
        embedding_status=EvalGroundTruth.EmbeddingStatus.COMPLETED,
        organization=request_org.organization,
        workspace=request_org.workspace,
        is_active=True,
        enabled=True,
    )
    blocks = [{"type": "text", "text": "hello -> world"}]

    with (
        restored_workspace_context(
            workspace=request_org.workspace,
            organization=request_org.organization,
            user=user,
        ),
        patch.object(
            GroundTruthService,
            "retrieve_few_shot",
            return_value=([{"input": "hello", "expected": "world"}], {}),
        ) as retrieve,
        patch(
            "model_hub.utils.ground_truth_retrieval.build_ground_truth_blocks",
            return_value=blocks,
        ),
        patch(
            "evaluations.engine.run_eval", return_value=standalone_eval_result
        ) as run,
    ):
        evaluations._run_eval(
            eval_template, dict(INPUTS), None, user, request_org.workspace
        )

    # A run in the wrong organization finds no ground truth and skips it silently.
    retrieve.assert_called_once()
    assert retrieve.call_args.kwargs["gt"].id == gt.id
    run.assert_called_once()
    assert run.call_args.args[0].inputs["ground_truth_blocks"] == blocks


@pytest.mark.parametrize(
    "cost,price",
    [
        ({"total_cost": 0.05}, None),
        # An evaluator that reports no cost is charged like any other run.
        (None, None),
        # A model without a known price is flagged: old plans pay nothing for it.
        ({"total_cost": None, "pricing_source": "unknown"}, "unknown"),
    ],
)
def test_standalone_eval_is_billed_as_one_run_whatever_it_cost(
    user,
    request_org,
    eval_template,
    standalone_eval_result,
    metered,
    monkeypatch,
    cost,
    price,
):
    from sdk.utils import evaluations

    standalone_eval_result.cost = cost

    class HighCreditBillingConfig:
        @classmethod
        def get(cls) -> "HighCreditBillingConfig":
            return cls()

        def get_eval_per_run_fee(self) -> float:
            return 0.0005

        def calculate_ai_credits(self, cost_usd: float) -> float:
            return 50.0

    emitted = []
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig", HighCreditBillingConfig
    )
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event, *args, **kwargs: emitted.append(event),
    )

    with (
        restored_workspace_context(
            workspace=request_org.workspace,
            organization=request_org.organization,
            user=user,
        ),
        patch("evaluations.engine.run_eval", return_value=standalone_eval_result),
    ):
        evaluations._run_eval(
            eval_template, dict(INPUTS), None, user, request_org.workspace
        )

    assert len(emitted) == 1
    standalone_event = emitted[0]
    assert standalone_event.amount == 1
    assert standalone_event.properties["unit"] == "run"
    assert standalone_event.properties["count_is_runs"] is True
    assert standalone_event.properties.get("pricing_source") == price


def test_protect_eval_is_billed_as_one_check_whatever_it_cost(
    user,
    request_org,
    eval_template,
    standalone_eval_result,
    metered,
    monkeypatch,
):
    from sdk.utils import evaluations

    class HighCreditBillingConfig:
        @classmethod
        def get(cls) -> "HighCreditBillingConfig":
            return cls()

        def get_eval_per_run_fee(self) -> float:
            return 0.0005

        def calculate_ai_credits(self, cost_usd: float) -> float:
            return 50.0

    emitted = []
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig", HighCreditBillingConfig
    )
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event, *args, **kwargs: emitted.append(event),
    )

    with (
        restored_workspace_context(
            workspace=request_org.workspace,
            organization=request_org.organization,
            user=user,
        ),
        patch("evaluations.engine.run_eval", return_value=standalone_eval_result),
    ):
        evaluations._run_protect(
            dict(INPUTS),
            {},
            True,
            eval_template.eval_id,
            user,
            "sdk-protect-unit-test",
            workspace=request_org.workspace,
        )

    assert len(emitted) == 1
    protect_event = emitted[0]
    assert protect_event.amount == 1
    assert protect_event.properties["unit"] == "check"
    assert protect_event.properties["count_is_runs"] is True
    assert protect_event.properties["legacy_credits"] == "50.0"


def test_protect_eval_waiver_idempotency_key_unique_per_invocation(
    user,
    request_org,
    eval_template,
    standalone_eval_result,
    metered,
    monkeypatch,
):
    from sdk.utils import evaluations
    from tfc.constants.api_calls import APICallStatusChoices

    class FeeBillingConfig:
        @classmethod
        def get(cls) -> "FeeBillingConfig":
            return cls()

        def get_eval_per_run_fee(self) -> float:
            return 0.0005

        def calculate_ai_credits(self, cost_usd: float) -> float:
            return cost_usd * 1000.0

    seen_keys: list[str] = []

    def _fake_resolve(org_id, base_fee, *, idempotency_key="", **_kw):
        seen_keys.append(idempotency_key)
        if len(seen_keys) == 1:
            return 0.0, True
        return float(base_fee), False

    monkeypatch.setattr("ee.usage.services.config.BillingConfig", FeeBillingConfig)
    monkeypatch.setattr("ee.usage.services.emitter.emit", lambda *a, **k: None)
    monkeypatch.setattr(
        "ee.usage.services.scoped_credits.resolve_eval_per_run_fee_for_org",
        _fake_resolve,
    )
    assert not hasattr(standalone_eval_result, "id")

    with (
        restored_workspace_context(
            workspace=request_org.workspace,
            organization=request_org.organization,
            user=user,
        ),
        patch("evaluations.engine.run_eval", return_value=standalone_eval_result),
    ):
        for i in range(2):
            metered.log_row.status = APICallStatusChoices.PROCESSING.value
            metered.log_row.log_id = None
            evaluations._run_protect(
                dict(INPUTS),
                {},
                True,
                eval_template.eval_id,
                user,
                f"sdk-protect-idem-{i}",
                workspace=request_org.workspace,
            )

    assert len(seen_keys) == 2
    assert seen_keys[0] != seen_keys[1]
    assert all(
        k.startswith(f"sdk_protect:{eval_template.id}:") and not k.endswith(":")
        for k in seen_keys
    )
