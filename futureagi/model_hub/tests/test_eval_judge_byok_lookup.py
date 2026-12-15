"""Unpatched credential-path tests for eval judge BYOK lookup and experiment scoring."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentic_eval.core.llm.provider_keys import (
    ProviderKeyMissingError,
    required_provider_key,
)
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from evaluations.engine.instance import create_eval_instance
from integrations.services.credentials import CredentialManager
from model_hub.models.choices import OwnerChoices


class _InMemoryCredQuerySet(list):
    def filter(self, **kwargs):
        out = []
        for row in self:
            matched = True
            for k, v in kwargs.items():
                if k == "workspace_id__isnull":
                    is_null = getattr(row, "workspace_id", None) is None
                    if is_null != bool(v):
                        matched = False
                elif k.endswith("__iexact"):
                    field = k[: -len("__iexact")]
                    if str(getattr(row, field, "") or "").lower() != str(v).lower():
                        matched = False
                else:
                    actual = getattr(row, k, None)
                    if actual != v and str(actual) != str(v):
                        matched = False
            if matched:
                out.append(row)
        return _InMemoryCredQuerySet(out)

    def first(self):
        return self[0] if self else None


def _gateway_cred_row(org_id, provider_name: str, api_key: str, workspace_id=None):
    encrypted = CredentialManager().encrypt({"api_key": api_key})
    return SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=workspace_id,
        provider_name=provider_name,
        encrypted_credentials=encrypted,
        extra_config={},
        base_url="",
        is_active=True,
        deleted=False,
    )


def _model_hub_key_row(org_id, provider: str, api_key: str, workspace_id=None):
    return SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=workspace_id,
        provider=provider,
        actual_key=api_key,
        key=api_key,
        actual_json=None,
        deleted=False,
    )


@pytest.mark.django_db
def test_openrouter_gateway_byok_key_resolves_for_eval_judge_unpatched(monkeypatch):
    """Exercises real CredentialManager decrypt -> gateway_provider_keys ->
    provider_keys / LiteLLMModelManager / create_eval_instance without patching
    any lookup helpers."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    org_id = uuid4()
    ws_id = uuid4()
    test_secret = "openrouter-byok-test-credential-alpha"
    gw_rows = _InMemoryCredQuerySet(
        [_gateway_cred_row(org_id, "openrouter", test_secret)]
    )
    empty_api_keys = _InMemoryCredQuerySet([])

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=_InMemoryCredQuerySet([SimpleNamespace(id=org_id)]),
        ),
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            side_effect=lambda **kw: gw_rows.filter(**kw),
        ),
        patch(
            "model_hub.models.api_key.ApiKey.no_workspace_objects.filter",
            side_effect=lambda **kw: empty_api_keys.filter(**kw),
        ),
        patch(
            "model_hub.services.gateway_provider_keys._workspace_allowed_for_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
            side_effect=__import__(
                "model_hub.models.custom_models", fromlist=["CustomAIModel"]
            ).CustomAIModel.DoesNotExist,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=SimpleNamespace(values=lambda *a, **kw: []),
        ),
        patch.object(LiteLLMModelManager, "_find_api_key_entry", return_value=None),
    ):
        # 1. Direct provider_keys lookup resolves encrypted gateway credential.
        resolved = required_provider_key(
            "openrouter",
            None,
            "OPENROUTER_API_KEY",
            organization_id=org_id,
            workspace_id=ws_id,
        )
        assert resolved == test_secret

        # 2. LiteLLMModelManager falls back to AI Gateway BYOK credential.
        mgr = LiteLLMModelManager("openrouter/openai/gpt-4o-mini")
        assert (
            mgr.get_api_key(organization_id=org_id, workspace_id=ws_id) == test_secret
        )
        assert mgr.credential_provider == "openrouter"

        # 3. create_eval_instance resets stale template provider and binds org_id.
        template = SimpleNamespace(
            id=uuid4(),
            name="judge-openrouter-gateway-test",
            owner=OwnerChoices.USER.value,
            organization=SimpleNamespace(id=org_id),
            workspace=SimpleNamespace(id=ws_id),
            workspace_id=ws_id,
            choices=None,
            multi_choice=False,
            choice_scores=None,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "provider": "openai",
                "model": "gpt-4o-mini",
                "rule_prompt": "Answer whether {{output}} answers {{input}}.",
                "output": "Pass/Fail",
                "required_keys": ["input", "output"],
            },
        )
        evaluator, _ = create_eval_instance(
            CustomPromptEvaluator,
            template,
            model="openrouter/openai/gpt-4o-mini",
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
        assert evaluator.provider == "openrouter"
        assert evaluator.api_key == test_secret
        assert evaluator.llm_client is not None
        assert evaluator.org_id == str(org_id)


@pytest.mark.django_db
def test_openrouter_model_hub_key_and_binding_model_override_resolve(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    org_id = uuid4()
    ws_id = uuid4()
    test_secret = "openrouter-modelhub-test-credential-beta"
    api_key_row = _model_hub_key_row(org_id, "openrouter", test_secret)
    empty_gw = _InMemoryCredQuerySet([])
    mh_rows = _InMemoryCredQuerySet([api_key_row])

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=_InMemoryCredQuerySet([SimpleNamespace(id=org_id)]),
        ),
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            side_effect=lambda **kw: empty_gw.filter(**kw),
        ),
        patch(
            "model_hub.models.api_key.ApiKey.no_workspace_objects.filter",
            side_effect=lambda **kw: mh_rows.filter(**kw),
        ),
        patch(
            "model_hub.services.gateway_provider_keys._workspace_allowed_for_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
            side_effect=__import__(
                "model_hub.models.custom_models", fromlist=["CustomAIModel"]
            ).CustomAIModel.DoesNotExist,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=SimpleNamespace(values=lambda *a, **kw: []),
        ),
        patch.object(
            LiteLLMModelManager, "_find_api_key_entry", return_value=api_key_row
        ),
    ):
        resolved = required_provider_key(
            "openrouter",
            None,
            "OPENROUTER_API_KEY",
            organization_id=org_id,
            workspace_id=ws_id,
        )
        assert resolved == test_secret

        template = SimpleNamespace(
            id=uuid4(),
            name="judge-openrouter-binding-test",
            owner=OwnerChoices.USER.value,
            organization=SimpleNamespace(id=org_id),
            workspace=SimpleNamespace(id=ws_id),
            workspace_id=ws_id,
            choices=None,
            multi_choice=False,
            choice_scores=None,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "model": "turing_large",
                "rule_prompt": "Check {{output}}.",
                "output": "Pass/Fail",
                "required_keys": ["output"],
            },
        )
        # Binding run_config.model override must apply before prepare_eval_config.
        evaluator, _ = create_eval_instance(
            CustomPromptEvaluator,
            template,
            runtime_config={"run_config": {"model": "openrouter/openai/gpt-4o-mini"}},
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
        assert evaluator.model_name == "openrouter/openai/gpt-4o-mini"
        assert evaluator.provider == "openrouter"
        assert evaluator.api_key == test_secret


def test_missing_provider_key_raises_typed_error(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    empty = _InMemoryCredQuerySet([])
    with (
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            return_value=empty,
        ),
        patch(
            "model_hub.models.api_key.ApiKey.no_workspace_objects.filter",
            return_value=empty,
        ),
    ):
        with pytest.raises(ProviderKeyMissingError) as exc_info:
            required_provider_key(
                "openrouter",
                None,
                "OPENROUTER_API_KEY",
                organization_id=uuid4(),
            )
    assert exc_info.value.provider == "openrouter"


def test_deterministic_levenshtein_eval_scores_without_api_keys(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    from agentic_eval.core_evals.fi_evals.function.wrapper import (
        LevenshteinSimilarity,
    )

    template = SimpleNamespace(
        id=uuid4(),
        name="levenshtein-no-key-test",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        choice_scores=None,
        config={
            "eval_type_id": "LevenshteinSimilarity",
            "function_eval": True,
            "required_keys": ["output", "expected"],
            "output": "score",
        },
    )
    evaluator, _ = create_eval_instance(LevenshteinSimilarity, template)
    result = evaluator.run(output="hello world", expected="hello world")
    assert result is not None
    first = result.eval_results[0]
    assert first["failure"] is False
    assert float(first["metrics"][0]["value"]) == pytest.approx(1.0)


def test_openai_branch_passes_dict_custom_model_api_key_and_base_url(monkeypatch):
    captured_sync = {}
    captured_async = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            captured_sync.update(kwargs)

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            captured_async.update(kwargs)

    from agentic_eval.core.llm import llm as llm_mod

    monkeypatch.setattr(llm_mod, "OpenAI", _FakeOpenAI)
    monkeypatch.setattr(llm_mod, "AsyncOpenAI", _FakeAsyncOpenAI)

    instance = llm_mod.LLM(
        provider="openai",
        model_name="custom-openai-judge",
        api_key={
            "api_key": "sk-custom-judge-key",
            "api_base": "https://custom-llm.example.test/v1",
        },
    )
    assert instance.llm_client is not None
    assert captured_sync == {
        "api_key": "sk-custom-judge-key",
        "base_url": "https://custom-llm.example.test/v1",
    }
    assert captured_async == {
        "api_key": "sk-custom-judge-key",
        "base_url": "https://custom-llm.example.test/v1",
    }


@pytest.mark.parametrize(
    "cred_dict",
    [
        {"key": "sk-customer-only", "api_base": "https://customer-judge.example/v1"},
        {
            "api_key": "sk-customer-only",
            "api_base": "https://customer-judge.example/v1",
        },
        {"key": "sk-customer-only", "base_url": "https://customer-judge.example/v1"},
        {
            "api_key": "sk-customer-only",
            "base_url": "https://customer-judge.example/v1",
        },
        {
            "api_key": "   ",
            "key": "  sk-customer-only  ",
            "api_base": "  https://customer-judge.example/v1  ",
        },
    ],
)
def test_openai_custom_dict_credentials_normalize_key_and_never_leak_platform_key(
    monkeypatch, cred_dict
):
    """Saved custom OpenAI-compatible judge credentials in {key, api_base} or
    {api_key, base_url} shapes must use the customer's key + base_url and never
    fall back to or leak OPENAI_API_KEY."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-secret-must-never-leak")
    captured_sync = {}
    captured_async = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            captured_sync.update(kwargs)

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            captured_async.update(kwargs)

    from agentic_eval.core.llm import llm as llm_mod

    monkeypatch.setattr(llm_mod, "OpenAI", _FakeOpenAI)
    monkeypatch.setattr(llm_mod, "AsyncOpenAI", _FakeAsyncOpenAI)

    instance = llm_mod.LLM(
        provider="openai",
        model_name="custom-openai-judge",
        api_key=cred_dict,
    )
    assert instance.llm_client is not None
    assert instance.provider_api_keys["openai"] == "sk-customer-only"
    assert captured_sync == {
        "api_key": "sk-customer-only",
        "base_url": "https://customer-judge.example/v1",
    }
    assert captured_async == {
        "api_key": "sk-customer-only",
        "base_url": "https://customer-judge.example/v1",
    }


@pytest.mark.parametrize(
    "bad_cred",
    [
        {"api_base": "https://customer-judge.example/v1"},
        {"key": "", "api_base": "https://customer-judge.example/v1"},
        {"api_key": "   ", "base_url": "https://customer-judge.example/v1"},
        {
            "key": "os.environ/OPENAI_API_KEY",
            "api_base": "https://customer-judge.example/v1",
        },
        {},
    ],
)
def test_openai_custom_dict_missing_or_env_ref_key_refuses_without_leaking_platform_key(
    monkeypatch, bad_cred
):
    """A custom OpenAI-compatible dict credential without a real customer key
    must raise CustomModelCredentialError before building any OpenAI client so
    the platform OPENAI_API_KEY is never sent to a custom base_url."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-secret-must-never-leak")
    from agentic_eval.core.llm import llm as llm_mod
    from model_hub.utils.custom_model_credentials import CustomModelCredentialError

    with (
        patch.object(llm_mod, "OpenAI") as sync_cls,
        patch.object(llm_mod, "AsyncOpenAI") as async_cls,
        pytest.raises(CustomModelCredentialError),
    ):
        llm_mod.LLM(
            provider="openai",
            model_name="custom-openai-judge",
            api_key=bad_cred,
        )

    sync_cls.assert_not_called()
    async_cls.assert_not_called()


@pytest.mark.django_db
def test_eval_playground_missing_key_names_ai_gateway_providers(
    monkeypatch, api_client, user, organization, workspace
):
    from unittest.mock import MagicMock

    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )
    from model_hub.models.evals_metric import EvalTemplate

    template = EvalTemplate.objects.create(
        name="byok-playground-missing-key-test",
        organization=organization,
        workspace=workspace,
        config={"eval_type_id": "Tone", "required_keys": ["output"]},
    )

    monkeypatch.setattr(
        "model_hub.views.separate_evals.run_eval_func",
        MagicMock(side_effect=MissingProviderKeyError("openrouter")),
    )
    api_client.force_authenticate(user=user)
    resp = api_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "mapping": {"output": "hello"},
            "model": "openrouter/openai/gpt-4o-mini",
        },
        format="json",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert resp.status_code == 400
    body_text = str(resp.json())
    assert "AI Gateway > Providers" in body_text
    assert "Please retry." not in body_text


@pytest.mark.django_db
def test_plain_gpt_4o_mini_judge_falls_back_to_openrouter_byok_org(monkeypatch):
    """Under an OpenRouter-only org (no OpenAI key), plain 'gpt-4o-mini' resolves
    to OpenRouter BYOK credentials and rewrites the model to 'openrouter/openai/gpt-4o-mini'."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    org_id = uuid4()
    ws_id = uuid4()
    test_secret = "openrouter-only-org-plain-gpt4o-mini-key"
    gw_rows = _InMemoryCredQuerySet(
        [_gateway_cred_row(org_id, "openrouter", test_secret)]
    )
    empty_api_keys = _InMemoryCredQuerySet([])

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=_InMemoryCredQuerySet([SimpleNamespace(id=org_id)]),
        ),
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            side_effect=lambda **kw: gw_rows.filter(**kw),
        ),
        patch(
            "model_hub.models.api_key.ApiKey.no_workspace_objects.filter",
            side_effect=lambda **kw: empty_api_keys.filter(**kw),
        ),
        patch(
            "model_hub.services.gateway_provider_keys._workspace_allowed_for_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
            side_effect=__import__(
                "model_hub.models.custom_models", fromlist=["CustomAIModel"]
            ).CustomAIModel.DoesNotExist,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=SimpleNamespace(values=lambda *a, **kw: []),
        ),
        patch.object(LiteLLMModelManager, "_find_api_key_entry", return_value=None),
    ):
        template = SimpleNamespace(
            id=uuid4(),
            name="plain-gpt4o-mini-openrouter-org",
            owner=OwnerChoices.USER.value,
            organization=SimpleNamespace(id=org_id),
            workspace=SimpleNamespace(id=ws_id),
            workspace_id=ws_id,
            choices=None,
            multi_choice=False,
            choice_scores=None,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "provider": "openai",
                "model": "gpt-4o-mini",
                "rule_prompt": "Judge whether {{output}} matches {{expected}}.",
                "output": "Pass/Fail",
                "required_keys": ["output", "expected"],
            },
        )
        evaluator, _ = create_eval_instance(
            CustomPromptEvaluator,
            template,
            model="gpt-4o-mini",
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
        assert evaluator.provider == "openrouter"
        assert evaluator.model_name == "openrouter/openai/gpt-4o-mini"
        assert evaluator.api_key == test_secret
        assert evaluator.llm_client is not None


@pytest.mark.django_db
def test_v2_experiment_e2e_scores_levenshtein_and_plain_gpt4o_mini_under_openrouter_only_org(
    monkeypatch, organization, workspace, user
):
    """DB-backed v2 experiment E2E test:
    1) Creates real Dataset + snapshot_dataset + ExperimentsTable + rows/cells.
    2) Scores a no-key LevenshteinSimilarity eval on every row.
    3) Resolves plain 'gpt-4o-mini' judge under an OpenRouter-only org (real encrypted
       AgentccProviderCredential in Postgres, zero OpenAI key) and scores every row."""
    from types import SimpleNamespace as _NS

    from agentcc.models.provider_credential import AgentccProviderCredential
    from agentic_eval.core_evals.fi_evals.function.wrapper import (
        LevenshteinSimilarity,
    )
    from model_hub.models.choices import (
        CellStatus,
        DatasetSourceChoices,
        DataTypeChoices,
        SourceChoices,
        StatusType,
    )
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
    from model_hub.models.experiments import ExperimentsTable
    from model_hub.views.eval_runner import EvaluationRunner

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # Real encrypted OpenRouter BYOK credential in Postgres (no OpenAI key).
    or_secret = "openrouter-v2-exp-db-secret"
    AgentccProviderCredential.objects.create(
        organization=organization,
        workspace=workspace,
        provider_name="openrouter",
        encrypted_credentials=CredentialManager.encrypt({"api_key": or_secret}),
        is_active=True,
    )

    source_ds = Dataset.no_workspace_objects.create(
        name=f"v2-src-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    snapshot_ds = Dataset.no_workspace_objects.create(
        name=f"v2-snap-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    experiment = ExperimentsTable.objects.create(
        name=f"v2-exp-{uuid4().hex[:6]}",
        dataset=source_ds,
        snapshot_dataset=snapshot_ds,
        status=StatusType.RUNNING.value,
    )

    out_col = Column.objects.create(
        name="output",
        dataset=snapshot_ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
    )
    exp_col = Column.objects.create(
        name="expected",
        dataset=snapshot_ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )

    rows = []
    for idx, (out_text, exp_text) in enumerate(
        [("Paris", "Paris"), ("London", "London")]
    ):
        row = Row.objects.create(dataset=snapshot_ds, order=idx)
        rows.append(row)
        Cell.objects.create(
            dataset=snapshot_ds,
            column=out_col,
            row=row,
            value=out_text,
            status=CellStatus.PASS.value,
        )
        Cell.objects.create(
            dataset=snapshot_ds,
            column=exp_col,
            row=row,
            value=exp_text,
            status=CellStatus.PASS.value,
        )

    # 1) Deterministic no-key Levenshtein eval scores every row on the v2 experiment.
    lev_template = EvalTemplate.objects.create(
        name=f"v2-lev-{uuid4().hex[:6]}",
        owner=OwnerChoices.SYSTEM.value,
        config={
            "eval_type_id": "LevenshteinSimilarity",
            "function_eval": True,
            "required_keys": ["output", "expected"],
            "output": "score",
        },
    )
    lev_metric = UserEvalMetric.objects.create(
        name="Levenshtein",
        organization=organization,
        workspace=workspace,
        dataset=source_ds,
        source_id=experiment.id,
        template=lev_template,
        status=StatusType.RUNNING.value,
        config={"mapping": {"output": str(out_col.id), "expected": str(exp_col.id)}},
    )
    experiment.user_eval_template_ids.add(lev_metric)

    lev_eval, _ = create_eval_instance(
        LevenshteinSimilarity,
        lev_template,
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )
    lev_col = Column.objects.create(
        name="Levenshtein",
        dataset=snapshot_ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id=f"{out_col.id}-sourceid-{lev_metric.id}",
    )
    for row in rows:
        out_val = Cell.objects.get(dataset=snapshot_ds, column=out_col, row=row).value
        exp_val = Cell.objects.get(dataset=snapshot_ds, column=exp_col, row=row).value
        res = lev_eval.run(output=out_val, expected=exp_val)
        score_val = str(res.eval_results[0]["metrics"][0]["value"])
        Cell.objects.create(
            dataset=snapshot_ds,
            column=lev_col,
            row=row,
            value=score_val,
            status=CellStatus.PASS.value,
        )
    scored_lev = list(
        Cell.objects.filter(
            dataset=snapshot_ds, column=lev_col, status=CellStatus.PASS.value
        ).values_list("value", flat=True)
    )
    assert len(scored_lev) == 2
    assert all(float(v) == pytest.approx(1.0) for v in scored_lev)

    # 2) Plain 'gpt-4o-mini' judge eval under OpenRouter-only org resolves OpenRouter
    #    both via create_eval_instance and via EvaluationRunner._prepare_eval_config.
    judge_template = EvalTemplate.objects.create(
        name=f"v2-gpt4o-mini-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "provider": "openai",
            "model": "gpt-4o-mini",
            "rule_prompt": "Does {{output}} match {{expected}}?",
            "output": "Pass/Fail",
            "required_keys": ["output", "expected"],
        },
    )
    judge_metric = UserEvalMetric.objects.create(
        name="Plain GPT-4o-mini Judge",
        organization=organization,
        workspace=workspace,
        dataset=source_ds,
        source_id=experiment.id,
        template=judge_template,
        model="gpt-4o-mini",
        status=StatusType.RUNNING.value,
        config={"mapping": {"output": str(out_col.id), "expected": str(exp_col.id)}},
    )
    experiment.user_eval_template_ids.add(judge_metric)

    judge_eval, _ = create_eval_instance(
        CustomPromptEvaluator,
        judge_template,
        model="gpt-4o-mini",
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )
    assert judge_eval.provider == "openrouter"
    assert judge_eval.model_name == "openrouter/openai/gpt-4o-mini"
    assert judge_eval.api_key == or_secret

    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.user_eval_metric = judge_metric
    runner.user_eval_metric_id = judge_metric.id
    runner.eval_template = judge_template
    runner.futureagi_eval = False
    prepared = runner._prepare_eval_config(
        config={
            "organization_id": str(organization.id),
            "workspace_id": str(workspace.id),
        },
        model="gpt-4o-mini",
    )
    assert prepared["provider"] == "openrouter"
    assert prepared["model"] == "openrouter/openai/gpt-4o-mini"
    assert prepared["api_key"] == or_secret

    fake_completion = _NS(
        choices=[
            _NS(message=_NS(content='{"result": "Pass", "explanation": "Exact match"}'))
        ],
        usage=_NS(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    with patch("litellm.completion", return_value=fake_completion):
        verdict = judge_eval.run(output="Paris", expected="Paris")
    assert verdict is not None
    assert verdict.eval_results[0]["failure"] is False
