"""DirectEvaluator never falls back to platform credentials when a judge cannot run."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.litellm_models import MissingProviderKeyError
from ee.agenthub.fix_your_agent.direct_evaluator import (
    JUDGE_UNAVAILABLE,
    DirectEvaluator,
    JudgeUnavailableError,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services.provider_key_auth import ProviderKeyRejectedError
from tfc.utils.evaluation_denials import NothingMeasured

pytestmark = pytest.mark.requires_ee

PLATFORM_KEY_SENTINEL = "sk-platform-sentinel-never-use"
ORG_SECRET_SENTINEL = "sk-org-secret-never-echo"


def _eval_config(
    name: str = "Relevance",
    *,
    eval_type_id: str = "CustomPromptEvaluator",
    model: str = "gpt-4o",
) -> SimpleNamespace:
    template = SimpleNamespace(
        id=f"tpl-{name}",
        name=name,
        model=model,
        config={
            "output": "score",
            "eval_type_id": eval_type_id,
            "rule_prompt": "Judge {{input}}",
            "required_keys": ["input"],
        },
        choice_scores=None,
        choices=[],
        multi_choice=False,
        output_type_normalized="percentage",
    )
    return SimpleNamespace(
        name=name,
        eval_template=template,
        model=model,
        mapping={"input": "q"},
        config={},
    )


def _evaluator(
    configs: list[SimpleNamespace],
    *,
    organization: object = None,
    workspace: object = None,
) -> DirectEvaluator:
    evaluator = DirectEvaluator.__new__(DirectEvaluator)
    evaluator.user_eval_configs = configs
    evaluator.organization = organization
    evaluator.workspace = workspace
    evaluator.eval_source = "dataset_optimization"
    evaluator.execution_model = "gpt-4o"
    evaluator.template_variables = None
    evaluator.initial_agent_prompt = ""
    evaluator.max_parallel_evals = 2
    return evaluator


def _rows() -> list[dict[str, object]]:
    return [{"agent_prompt": "Answer {{q}}", "input": {"q": "hello"}}]


@pytest.mark.unit
@pytest.mark.parametrize(
    "error, organization",
    [
        (MissingProviderKeyError("openai"), SimpleNamespace(id="org-1")),
        (
            ValueError("No API key found for organization org-1"),
            SimpleNamespace(id="org-1"),
        ),
        (AttributeError("'NoneType' object has no attribute 'id'"), None),
    ],
    ids=["missing-provider-key", "no-api-key-value-error", "missing-organization"],
)
def test_missing_org_credential_returns_no_verdict_and_never_uses_platform_key(
    monkeypatch, error, organization
):
    import agentic_eval.core_evals.fi_evals as fi_evals

    monkeypatch.setenv("OPENAI_API_KEY", PLATFORM_KEY_SENTINEL)
    fallback = MagicMock()
    monkeypatch.setattr(fi_evals, "CustomPromptEvaluator", fallback, raising=False)
    runner = MagicMock(side_effect=error)
    evaluator = _evaluator([_eval_config()], organization=organization)

    with (
        patch("model_hub.views.utils.evals.run_eval_func", runner),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="candidate answer"),
        ),
    ):
        (result,) = evaluator.evaluate(_rows())

    fallback.assert_not_called()
    assert runner.call_count == 1
    assert result.measured is False
    expected_reason = "Judge unavailable: organization judge credential is missing"
    assert result.metadata["individual_scores"] == [
        (None, f"Not measured: Relevance ({expected_reason})")
    ]
    assert result.metadata["not_measured"] == [
        {"eval": "Relevance", "reason": expected_reason, "position": 0}
    ]
    assert result.metadata["not_measured_code"] == JUDGE_UNAVAILABLE
    assert expected_reason in result.reason
    assert PLATFORM_KEY_SENTINEL not in result.reason


@pytest.mark.unit
@pytest.mark.parametrize(
    "error, expected_reason",
    [
        (
            ProviderKeyRejectedError("openai"),
            "Judge unavailable: organization judge credential failed",
        ),
        (
            litellm.AuthenticationError(
                message=f"Invalid API key {ORG_SECRET_SENTINEL}",
                llm_provider="openai",
                model="gpt-4o",
            ),
            "Judge unavailable: organization judge credential failed",
        ),
        (
            RuntimeError(f"upstream error body {ORG_SECRET_SENTINEL}"),
            "Judge unavailable: organization judge call failed",
        ),
    ],
    ids=["provider-key-rejected", "litellm-auth-error", "runner-runtime-error"],
)
def test_failing_org_credential_returns_no_verdict_and_never_uses_platform_key(
    monkeypatch, error, expected_reason
):
    import agentic_eval.core_evals.fi_evals as fi_evals

    monkeypatch.setenv("OPENAI_API_KEY", PLATFORM_KEY_SENTINEL)
    fallback = MagicMock()
    monkeypatch.setattr(fi_evals, "CustomPromptEvaluator", fallback, raising=False)
    runner = MagicMock(side_effect=error)
    evaluator = _evaluator(
        [_eval_config()],
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1"),
    )

    with (
        patch("model_hub.views.utils.evals.run_eval_func", runner),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="candidate answer"),
        ),
    ):
        (result,) = evaluator.evaluate(_rows())

    fallback.assert_not_called()
    assert runner.call_count == 1
    assert result.measured is False
    assert result.metadata["individual_scores"] == [
        (None, f"Not measured: Relevance ({expected_reason})")
    ]
    assert result.metadata["not_measured"] == [
        {"eval": "Relevance", "reason": expected_reason, "position": 0}
    ]
    assert result.metadata["not_measured_code"] == JUDGE_UNAVAILABLE
    assert ORG_SECRET_SENTINEL not in result.reason
    assert PLATFORM_KEY_SENTINEL not in result.reason


@pytest.mark.unit
@pytest.mark.parametrize(
    "error",
    [MissingProviderKeyError("openai"), ProviderKeyRejectedError("openai")],
    ids=["missing", "rejected"],
)
def test_run_eval_with_config_raises_judge_unavailable_without_direct_fallback(
    monkeypatch, error
):
    monkeypatch.setenv("OPENAI_API_KEY", PLATFORM_KEY_SENTINEL)
    evaluator = _evaluator([], organization=SimpleNamespace(id="org-1"))
    with (
        patch("model_hub.views.utils.evals.run_eval_func", side_effect=error),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(evaluator, "_run_eval_direct") as direct_fallback,
        pytest.raises(JudgeUnavailableError) as raised,
    ):
        evaluator._run_eval_with_config(_eval_config(), {"q": "hello"}, "out", "p")

    direct_fallback.assert_not_called()
    assert raised.value.code == JUDGE_UNAVAILABLE
    assert "judge unavailable" in str(raised.value).lower()


@pytest.mark.unit
def test_managed_ai_judge_path_still_runs_through_run_eval_func():
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")
    config = _eval_config(name="ManagedJudge", model="turing_large")
    runner = MagicMock(return_value={"output": 0.85, "reason": "managed verdict"})
    evaluator = _evaluator([config], organization=org, workspace=workspace)

    with (
        patch("model_hub.views.utils.evals.run_eval_func", runner),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="candidate answer"),
        ),
    ):
        (result,) = evaluator.evaluate(_rows())

    assert result.measured is True
    assert result.score == 0.85
    assert result.reason == "managed verdict"
    assert runner.call_args.kwargs["org"] is org
    assert runner.call_args.kwargs["workspace"] is workspace
    assert runner.call_args.kwargs["model"] == "turing_large"


@pytest.mark.unit
def test_unavailable_judge_leaves_sibling_measured_eval_intact(monkeypatch):
    import agentic_eval.core_evals.fi_evals as fi_evals

    monkeypatch.setenv("OPENAI_API_KEY", PLATFORM_KEY_SENTINEL)
    fallback = MagicMock()
    monkeypatch.setattr(fi_evals, "CustomPromptEvaluator", fallback, raising=False)

    def runner(**kwargs):
        if kwargs["template"].name == "Unavailable":
            raise MissingProviderKeyError("openai")
        return {"output": 0.8, "reason": "ok"}

    evaluator = _evaluator(
        [_eval_config("Healthy"), _eval_config("Unavailable")],
        organization=SimpleNamespace(id="org-1"),
    )
    with (
        patch("model_hub.views.utils.evals.run_eval_func", side_effect=runner),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="candidate answer"),
        ),
    ):
        (result,) = evaluator.evaluate(_rows())

    fallback.assert_not_called()
    assert result.measured is True
    assert result.score == 0.8
    expected = "Judge unavailable: organization judge credential is missing"
    assert result.metadata["individual_scores"] == [
        (0.8, "ok"),
        (None, f"Not measured: Unavailable ({expected})"),
    ]
    assert result.metadata["not_measured"] == [
        {"eval": "Unavailable", "reason": expected, "position": 1}
    ]


@pytest.mark.unit
def test_all_rows_judge_unavailable_stops_baseline_with_nothing_measured():
    pytest.importorskip("optuna")
    from ee.agenthub.fix_your_agent.fix_your_agent import _stop_if_nothing_measured

    evaluator = _evaluator([_eval_config()], organization=SimpleNamespace(id="org-1"))
    with (
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=MissingProviderKeyError("openai"),
        ),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="candidate answer"),
        ),
    ):
        results = evaluator.evaluate(_rows())

    with pytest.raises(NothingMeasured) as stopped:
        _stop_if_nothing_measured(results)

    assert stopped.value.code == JUDGE_UNAVAILABLE
    assert "Judge unavailable" in str(stopped.value)


@pytest.mark.django_db
def test_real_run_eval_func_missing_org_key_never_falls_back_to_platform_env_key(
    monkeypatch, organization, workspace
):
    import agentic_eval.core_evals.fi_evals as fi_evals
    from ee.usage.models.usage import APICallLog

    monkeypatch.setenv("OPENAI_API_KEY", PLATFORM_KEY_SENTINEL)
    template = EvalTemplate.objects.create(
        name=f"no-fallback-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        model="gpt-4o",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["input"],
            "rule_prompt": "Judge {{input}}",
        },
        output_type_normalized="percentage",
        choice_scores=None,
    )
    eval_config = SimpleNamespace(
        name=template.name,
        eval_template=template,
        model="gpt-4o",
        mapping={"input": "q"},
        config={},
    )
    evaluator = _evaluator([], organization=organization, workspace=workspace)

    with (
        patch.object(fi_evals, "CustomPromptEvaluator") as direct_judge,
        patch.object(litellm, "completion") as completion,
        pytest.raises(JudgeUnavailableError) as raised,
    ):
        evaluator._run_eval_with_config(eval_config, {"q": "hello"}, "answer", "prompt")

    direct_judge.assert_not_called()
    completion.assert_not_called()
    assert raised.value.code == JUDGE_UNAVAILABLE
    assert "missing" in str(raised.value).lower()
    assert APICallLog.objects.filter(organization=organization).count() == 0
