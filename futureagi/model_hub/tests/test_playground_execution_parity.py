from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.views import separate_evals as playground
from tfc.utils.evaluation_denials import EvaluationRateLimited

pytestmark = pytest.mark.unit


@pytest.fixture
def preview(monkeypatch):
    org = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())
    template = SimpleNamespace(id=uuid4(), config={}, model=None)
    runner = Mock()
    monkeypatch.setattr(playground, "run_eval_func", runner)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", Mock(return_value=template)
    )
    monkeypatch.setattr("tfc.ee_gates.ee_model_gate_for_template", lambda *_: None)
    monkeypatch.setattr(
        "model_hub.services.knowledge_base_scope.validate_scoped_knowledge_bases",
        lambda *args, **kwargs: None,
    )

    def post(**fields):
        request = APIRequestFactory().post(
            "/model-hub/eval-playground/",
            {"template_id": str(template.id), "model": "preview-model", **fields},
            format="json",
        )
        request.organization = org
        request.workspace = workspace
        force_authenticate(
            request, user=SimpleNamespace(is_authenticated=True, pk="user-1")
        )
        return playground.EvalPlayGroundAPIView.as_view()(request)

    return SimpleNamespace(
        post=post, runner=runner, template=template, org=org, workspace=workspace
    )


def test_post_passes_workspace_and_all_contexts_and_returns_feedback_log_id(preview):
    contexts = {
        "row_context": {"input": "sample row"},
        "span_context": {"name": "sample span"},
        "trace_context": {"name": "sample trace"},
        "session_context": {"name": "sample session"},
        "call_context": {"transcript": [{"content": "sample call"}]},
    }
    kb_id = uuid4()
    log_id = str(uuid4())
    preview.runner.return_value = {"output": "Passed", "log_id": log_id}

    response = preview.post(
        params={"threshold": 0.5},
        mapping={"input": "sample"},
        input_data_types={"input": "text"},
        kb_id=str(kb_id),
        error_localizer=True,
        **contexts,
    )

    assert response.status_code == 200
    assert response.data == {
        "status": True,
        "result": {"output": "Passed", "log_id": log_id},
    }
    preview.runner.assert_called_once_with(
        {"params": {"threshold": 0.5}},
        {"input": "sample"},
        preview.template,
        preview.org,
        model="preview-model",
        error_localizer=True,
        source="eval_playground",
        kb_id=kb_id,
        workspace=preview.workspace,
        input_data_types={"input": "text"},
        **contexts,
        use_working_copy=False,
        resolved_version=None,
        playground_call_id=None,
        actor_user_id="user-1",
        mapped_keys=[],
    )


@pytest.mark.requires_ee
def test_post_preserves_payment_required_details(preview):
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    preview.runner.side_effect = UsageLimitExceeded(
        CheckResult(
            allowed=False,
            error_code="FREE_TIER_LIMIT",
            reason="Free tier limit reached",
            dimension="evaluations",
            current_usage=5,
            limit=5,
        )
    )

    response = preview.post()

    assert response.status_code == 402
    assert response.data["error_code"] == "FREE_TIER_LIMIT"
    assert response.data["dimension"] == "evaluations"
    assert response.data["current_usage"] == response.data["limit"] == 5


def test_post_preserves_rate_limit_details(preview):
    preview.runner.side_effect = EvaluationRateLimited(
        details={"window": "day", "limit": 20}
    )

    response = preview.post()

    assert response.status_code == 429
    assert response.data["code"] == "rate_limited"
    assert response.data["window"] == "day"
    assert response.data["limit"] == 20
