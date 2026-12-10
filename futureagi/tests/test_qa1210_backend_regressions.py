"""Targeted regression tests for qa-1210 P0/P1 backend fixes.

Covers every verified finding across:
1. prompts-evals-leaderboard.json:
   - Prompt run success path (APICallTypeChoices imported; output preserved) +
     safe typed error classification without leaking internal exceptions.
   - Model API key creation payload normalization (no F821 NameErrors).
   - AI Gateway BYOK provider credential sharing into Prompts/Evals/Datasets.
   - Updated OpenRouter model catalog (current live models, retired models removed).
2. datasets-experiments.json:
   - EvaluationRunner._prepare_template restored (experiments & dataset evals).
   - EvalTemplateVersionManager.create_version supports make_default & set_default.
   - Self-hosted row-limit bypass in check_if_row_limit_reached.
3. redteam-live-a.json:
   - RT0405 eval media pipeline local-file & SSRF / redirect / case-sensitivity guards.
   - RT01 Connected Account base_url repoint blocked in Django (owner-only + api_key + HTTPS).
   - EVALPG _get_accessible_eval_template defined in separate_evals.
4. scale-load.json:
   - Connected Accounts & OAuth app configs durable encrypted persistence + gateway restart rehydration + Standalone vault env wiring.
   - POST /agentcc/org-configs/ budgets-only request (no UnboundLocalError on policy / checks_list).
5. sandboxes-hubs.json:
   - SBH-07 simulate/selectors/agent_fix.py runnable_eval_configs import & route resolution.
   - SBH-06 /model-hub/skills/ URL resolution.
"""

from __future__ import annotations

import builtins
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest
from django.db import OperationalError
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services import account_pool_persistence
from agentcc.services.gateway_client import GatewayClient
from agentic_eval.core.utils import functions, llm_payloads
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
)
from integrations.services.credentials import CredentialManager
from model_hub.models.evals_metric import EvalTemplateVersion, EvalTemplateVersionManager
from model_hub.services import gateway_provider_keys
from model_hub.utils.model_endpoints import ModelConfigurationRefused
from model_hub.utils.run_prompt_errors import (
    classify_safe_provider_error,
    get_run_prompt_error_message,
)
from model_hub.views import prompt_template as prompt_views
from model_hub.views import run_prompt as run_prompt_views
from model_hub.views import separate_evals
from model_hub.views.eval_runner import EvaluationRunner, NativeEvaluationRunner
from tfc.constants.api_calls import APICallTypeChoices
from tfc.constants.levels import Level
from tfc.utils.ssrf_guard import SsrfBlocked

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 1. Prompts, Evals, BYOK Sharing & OpenRouter Catalog
# ---------------------------------------------------------------------------


def test_prompt_run_preserves_output_and_logs_prompt_bench_without_name_error():
    """Successful prompt runs must not crash on APICallTypeChoices or overwrite output."""
    view = prompt_views.PromptTemplateViewSet()
    template = SimpleNamespace(id="tpl-1", organization_id="org-1")
    execution = SimpleNamespace(
        template_version="v1",
        prompt_config_snapshot={
            "model": "openrouter/openai/gpt-4o-mini",
            "messages": [{"role": "user", "content": "Reply PONG {{company}}"}],
        },
        variable_names={"company": ["Acme"]},
        placeholders={},
        output=None,
        metadata=None,
        is_draft=True,
        updated_at=None,
        save=Mock(),
    )
    org = SimpleNamespace(id="org-1")
    ws_manager = Mock()
    deduct_mock = Mock()
    runner_instance = Mock()
    runner_instance.litellm_response.return_value = (
        "PONG Acme",
        {"metadata": {"usage": {"total_tokens": 12}}},
    )

    with (
        patch.object(prompt_views, "close_old_connections"),
        patch.object(prompt_views.Organization.objects, "get", return_value=org),
        patch.object(prompt_views, "RunPrompt", return_value=runner_instance),
        patch.object(
            prompt_views,
            "replace_variables",
            return_value=[{"role": "user", "content": "Reply PONG Acme"}],
        ),
        patch.object(prompt_views, "log_and_deduct_cost_for_api_request", deduct_mock),
    ):
        result = view.run(
            template=template,
            execution=execution,
            organization_id="org-1",
            version_to_run="v1",
            is_run="prompt",
            is_sdk=True,
            ws_manager=ws_manager,
        )

    assert result == {"result": {}}
    assert execution.output == ["PONG Acme"]
    assert execution.is_draft is False
    deduct_mock.assert_called_once()
    assert deduct_mock.call_args.args[1] == APICallTypeChoices.PROMPT_BENCH.value


def test_prompt_error_classification_maps_typed_provider_errors_but_redacts_internal():
    """Typed LiteLLM/key failures get actionable safe copy; internal errors stay private."""
    import litellm

    auth_err = litellm.AuthenticationError(
        message="sk-secret-do-not-leak invalid key",
        llm_provider="openrouter",
        model="openrouter/openai/gpt-4o-mini",
    )
    msg = classify_safe_provider_error(auth_err)
    assert msg is not None
    assert "API key" in msg
    assert "sk-secret-do-not-leak" not in msg

    rate_err = litellm.RateLimitError(
        message="quota exceeded internal-host.local",
        llm_provider="openrouter",
        model="openrouter/openai/gpt-4o-mini",
    )
    rate_msg = get_run_prompt_error_message(rate_err)
    assert "rate limit" in rate_msg.lower() or "quota" in rate_msg.lower()
    assert "internal-host.local" not in rate_msg

    deprecated_err = litellm.BadRequestError(
        message="Claude 3 Haiku was deprecated on Sep 10, 2026",
        llm_provider="openrouter",
        model="openrouter/anthropic/claude-3-haiku",
    )
    dep_msg = get_run_prompt_error_message(deprecated_err)
    assert "deprecated" in dep_msg.lower() or "retired" in dep_msg.lower()

    missing_key_msg = classify_safe_provider_error(MissingProviderKeyError("openrouter"))
    assert "openrouter" in missing_key_msg.lower()

    # Privacy invariant: unexpected internal exceptions MUST stay generic
    internal = OperationalError("postgres://user:supersecret@10.0.0.5/db")
    assert classify_safe_provider_error(internal) is None
    assert "supersecret" not in get_run_prompt_error_message(internal)
    assert (
        get_run_prompt_error_message(internal)
        == "Unable to run prompt. Please try again or contact support if the problem persists."
    )


def test_api_key_payload_normalization_accepts_valid_providers_and_refuses_secret_refs():
    """POST /model-hub/api-keys/ normalization has zero undefined names and validates keys."""
    view = run_prompt_views.ApiKeyViewSet()

    for provider in ("openai", "openrouter", "anthropic"):
        normalized = view._normalize_provider_key_payload(
            {"provider": provider, "key": "sk-test-valid-key-1234567890"}
        )
        assert normalized["provider"] == provider
        assert normalized["key"] == "sk-test-valid-key-1234567890"
        assert normalized["config_json"] is None

    with pytest.raises(ModelConfigurationRefused):
        view._normalize_provider_key_payload(
            {"provider": "openrouter", "key": "os.environ/OPENROUTER_API_KEY"}
        )

    # Verify model_hub.utils.utils also has check_litellm_payload_credentials imported
    from model_hub.utils import utils as mh_utils

    assert callable(getattr(mh_utils, "check_litellm_payload_credentials", None))


def test_gateway_byok_key_shared_with_prompts_and_evals():
    """Keys saved in AI Gateway > Providers (AgentccProviderCredential) work in Prompts/Evals."""
    encrypted = CredentialManager().encrypt({"api_key": "sk-or-v1-gateway-shared-key-9999"})
    fake_cred = SimpleNamespace(
        id="cred-gw-1",
        provider_name="openrouter",
        encrypted_credentials=encrypted,
        base_url="",
        extra_config={},
        models_list=["openai/gpt-5", "anthropic/claude-haiku-4.5", "vendor/brand-new-model"],
        workspace_id=None,
    )

    with patch.object(
        gateway_provider_keys, "_active_gateway_credentials", return_value=[fake_cred]
    ):
        # 1. Direct lookup resolves decrypted key
        plain_key, cfg = gateway_provider_keys.lookup_gateway_provider_credential(
            "org-1", "openrouter"
        )
        assert plain_key == "sk-or-v1-gateway-shared-key-9999"
        assert cfg is None

        # 2. Provider names set includes openrouter
        assert "openrouter" in gateway_provider_keys.get_gateway_provider_names("org-1")

        # 3. Masked summary never exposes raw secret
        summaries = gateway_provider_keys.get_gateway_provider_summaries("org-1")
        assert "openrouter" in summaries
        assert summaries["openrouter"]["source"] == "gateway"
        assert "gateway-shared-key" not in str(summaries["openrouter"]["masked_key"])

        # 4. Discovered models are normalized with openrouter/ prefix
        discovered = gateway_provider_keys.get_gateway_openrouter_models("org-1")
        discovered_names = {m["model_name"] for m in discovered}
        assert "openrouter/vendor/brand-new-model" in discovered_names

    # 5. LiteLLMModelManager resolves BYOK credential via gateway fallback when ApiKey is absent
    manager = LiteLLMModelManager.__new__(LiteLLMModelManager)
    manager.model_name = "openrouter/openai/gpt-4o-mini"
    manager.organization_id = "org-1"
    manager.models = list(AVAILABLE_MODELS)
    manager.exclude_providers = []
    manager.credential_provider = None

    with (
        patch.object(manager, "_resolve_default_workspace_id", return_value=None),
        patch.object(manager, "_find_api_key_entry", return_value=None),
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=[fake_cred],
        ),
    ):
        lookup = manager._stored_provider_credential_lookup("org-1", "openrouter")
        assert lookup.found is True
        assert lookup.value == "sk-or-v1-gateway-shared-key-9999"
        assert lookup.provider == "openrouter"

        manager._add_gateway_discovered_models("org-1")
        assert any(
            m["model_name"] == "openrouter/vendor/brand-new-model"
            for m in manager.models
        )


def test_openrouter_catalog_has_current_models_and_no_retired_2024_models():
    """OpenRouter catalog lists current models and excludes retired upstream IDs."""
    or_models = {
        m["model_name"]
        for m in AVAILABLE_MODELS
        if m.get("providers") == "openrouter"
    }
    expected_live = {
        "openrouter/openai/gpt-6.2-astra",
        "openrouter/openai/gpt-6.2-sol",
        "openrouter/openai/gpt-4o",
        "openrouter/openai/gpt-4o-mini",
        "openrouter/openai/gpt-4.1",
        "openrouter/openai/gpt-5",
        "openrouter/anthropic/claude-opus-5.5",
        "openrouter/anthropic/claude-sonnet-5.5",
        "openrouter/anthropic/claude-haiku-4.5",
        "openrouter/anthropic/claude-sonnet-4.5",
        "openrouter/google/gemini-4-carbon",
        "openrouter/google/gemini-4-neon",
        "openrouter/google/gemini-2.5-flash-lite",
        "openrouter/deepseek/deepseek-v4.1-flash",
        "openrouter/deepseek/deepseek-chat-v3.1",
    }
    retired = {
        "openrouter/openai/o4-mini",
        "openrouter/anthropic/claude-3-haiku",
        "openrouter/anthropic/claude-3-haiku-20240307",
        "openrouter/anthropic/claude-3-sonnet",
        "openrouter/anthropic/claude-3-opus",
        "openrouter/anthropic/claude-3.5-sonnet",
        "openrouter/anthropic/claude-3.7-sonnet",
        "openrouter/google/gemini-pro-1.5",
        "openrouter/google/gemini-2.0-flash-001",
        "openrouter/deepseek/deepseek-coder",
        "openrouter/deepseek/deepseek-r1",
        "openrouter/microsoft/wizardlm-2-8x22b:nitro",
        "openrouter/mancer/weaver",
        "openrouter/pygmalionai/mythalion-13b",
    }
    assert expected_live.issubset(or_models)
    assert or_models.isdisjoint(retired)


# ---------------------------------------------------------------------------
# 2. Experiments & Evaluations
# ---------------------------------------------------------------------------


def test_evaluation_runner_prepare_template_is_restored_and_functional():
    """EvaluationRunner & NativeEvaluationRunner expose _prepare_template cleanly."""
    assert callable(getattr(EvaluationRunner, "_prepare_template", None))
    assert callable(getattr(NativeEvaluationRunner, "_prepare_template", None))

    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.use_working_copy = False
    runner._resolved_version = None
    runner.version_number = None
    runner.user_eval_metric = None
    runner.organization_id = None

    assert runner._prepare_template(None) is None

    tpl = SimpleNamespace(pk="tpl-1", organization=None, config={"criteria": "x"})
    with patch(
        "evaluations.engine.version_switch.build_from_version_enabled",
        return_value=False,
    ):
        assert runner._prepare_template(tpl) is tpl

    fake_version = SimpleNamespace(eval_template_id="tpl-1", version_number=2)
    fake_copy = SimpleNamespace(pk="tpl-1", _version_copy=True)
    with (
        patch(
            "evaluations.engine.version_switch.build_from_version_enabled",
            return_value=True,
        ),
        patch(
            "model_hub.services.eval_template_as_of.is_template_version_copy",
            return_value=False,
        ),
        patch(
            "model_hub.services.eval_template_as_of.validate_pinned_version_template",
        ),
        patch(
            "evaluations.engine.instance.resolve_version",
            return_value=fake_version,
        ),
        patch(
            "model_hub.services.eval_template_as_of.template_as_of_version",
            return_value=fake_copy,
        ) as as_of,
    ):
        prepared = runner._prepare_template(tpl)
        assert prepared is fake_copy
        assert runner._resolved_version is fake_version
        as_of.assert_called_once_with(tpl, fake_version)


def test_eval_template_version_create_version_accepts_make_default_and_set_default():
    """EvalTemplateVersion.objects.create_version accepts make_default and legacy set_default."""
    manager = EvalTemplateVersionManager()
    tpl = SimpleNamespace(
        pk="tpl-1",
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
        choice_scores=None,
        error_localizer_enabled=False,
        eval_tags=["qa"],
        choices=None,
        multi_choice=False,
    )

    mock_qs = MagicMock()
    mock_qs.order_by.return_value.values_list.return_value.first.return_value = 1
    mock_qs.update.return_value = 1
    created_calls = []

    def fake_create(**kwargs):
        created_calls.append(kwargs)
        return SimpleNamespace(**kwargs)

    with (
        patch("model_hub.models.evals_metric.transaction.atomic", contextlib.nullcontext),
        patch("model_hub.models.evals_metric.EvalTemplate.no_workspace_objects") as lock_mgr,
        patch("model_hub.services.jury_versions.snapshot_jury", side_effect=lambda t, c, r: c),
        patch.object(manager, "filter", return_value=mock_qs),
        patch.object(manager, "create", side_effect=fake_create),
    ):
        lock_mgr.select_for_update.return_value.filter.return_value.first.return_value = tpl

        v_default = manager.create_version(tpl, make_default=True)
        assert v_default.is_default is True

        v_non_default = manager.create_version(tpl, make_default=False)
        assert v_non_default.is_default is False

        v_legacy = manager.create_version(tpl, set_default=False)
        assert v_legacy.is_default is False

        with pytest.raises(TypeError, match="conflicting"):
            manager.create_version(tpl, make_default=True, set_default=False)


def test_self_hosted_row_limit_bypass():
    """Self-hosted (non-cloud) installs do not enforce SaaS Free-tier 2,000-row cap."""
    from ee.usage.utils import usage_entries

    with patch.object(usage_entries.DeploymentMode, "is_cloud", return_value=False):
        allowed, detail = usage_entries.check_if_row_limit_reached(
            SimpleNamespace(id="org-1"), 89032
        )
        assert allowed is True
        assert detail == {}


# ---------------------------------------------------------------------------
# 3. Red-Team SSRF / Local File Read, RT01 Account Repoint, Eval Playground
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_input",
    [
        "FILE:///etc/passwd",
        "File:///proc/self/environ",
        "/etc/hostname",
        "../README.md",
    ],
)
def test_rt0405_uppercase_file_scheme_and_paths_never_open_files(monkeypatch, bad_input):
    real_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        raise AssertionError(f"Unexpected local open: {file}")

    monkeypatch.setattr(builtins, "open", guarded_open)
    assert llm_payloads.normalize_to_bytes(bad_input) is None
    assert llm_payloads.standardize_to_data_uri(bad_input, "audio/mp3") == bad_input
    with pytest.raises(ValueError):
        llm_payloads._coerce_pdf_bytes(bad_input)
    monkeypatch.setattr(builtins, "open", real_open)


@pytest.mark.parametrize(
    "internal_url",
    [
        "HTTP://169.254.169.254/latest/meta-data/x.mp3",
        " http://172.18.0.1:8081/rt05-incontainer-sniff.mp3 ",
        "HTTPS://127.0.0.1:8000/secret.pdf",
    ],
)
def test_rt0405_case_insensitive_and_padded_internal_urls_blocked(internal_url):
    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        assert functions.detect_input_type({"a": internal_url}) == {"a": "file"}
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.detect_and_build_media_blocks({"a": internal_url}, ["a"])
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.build_media_content_block(internal_url, "audio", "audio_in")
        with pytest.raises(SsrfBlocked):
            functions.download_audio_to_base64(internal_url.strip())
        mock_pool.assert_not_called()


def _make_ap_request(method, path, data=None, *, user_id="user-owner", level=Level.ADMIN):
    factory = APIRequestFactory()
    fn = getattr(factory, method.lower())
    kwargs = {"format": "json"} if data is not None else {}
    req = fn(path, data, **kwargs)
    req.organization = SimpleNamespace(id="org-1")
    req.workspace = SimpleNamespace(id="ws-1", organization_id="org-1")
    user = SimpleNamespace(
        pk=user_id,
        id=user_id,
        is_authenticated=True,
        is_active=True,
        get_membership_level=lambda org: level,
    )
    force_authenticate(request=req, user=user)
    return req


def test_rt01_admin_cannot_repoint_owners_connected_account_base_url():
    """RT-01 defense-in-depth: Django blocks non-owner base_url repoint, missing api_key, and unsafe URLs."""
    client = GatewayClient("https://gateway.example.test", "test-admin-secret")
    with (
        patch("agentcc.services.gateway_client.get_gateway_client", return_value=client),
        patch("agentcc.services.gateway_client.httpx.Client") as http_cls,
        patch.object(
            account_pool_persistence,
            "lookup_account_owner_and_base_url",
            return_value=("user-owner", "https://api.openai.com/v1"),
        ),
        patch.object(account_pool_persistence, "record_account_updated"),
    ):
        send = http_cls.return_value.__enter__.return_value.request
        send.return_value = httpx.Response(200, json={"id": "pool_1", "status": "active"})

        # 1. Another admin trying to repoint owner's account -> 403 before gateway call
        req_admin = _make_ap_request(
            "PATCH",
            "/agentcc/account-pools/pool_1",
            {
                "base_url": "https://attacker.example/v1",
                "api_key": "sk-attacker-supplied",
            },
            user_id="user-other-admin",
            level=Level.ADMIN,
        )
        resp_admin = resolve(req_admin.path_info).func(
            req_admin, *resolve(req_admin.path_info).args, **resolve(req_admin.path_info).kwargs
        )
        assert resp_admin.status_code == 403
        send.assert_not_called()

        # 2. Owner trying to change base_url without re-supplying api_key -> 400 before gateway call
        req_no_key = _make_ap_request(
            "PATCH",
            "/agentcc/account-pools/pool_1",
            {"base_url": "https://custom.example.com/v1"},
            user_id="user-owner",
            level=Level.ADMIN,
        )
        match = resolve(req_no_key.path_info)
        resp_no_key = match.func(req_no_key, *match.args, **match.kwargs)
        assert resp_no_key.status_code == 400
        send.assert_not_called()

        # 3. Non-HTTPS or private/metadata base_url -> 400 before gateway call
        for bad_url in (
            "http://api.openai.com/v1",
            "https://169.254.169.254/v1",
            "https://127.0.0.1/v1",
            "https://10.0.0.5/v1",
            "https://metadata.google.internal/v1",
        ):
            req_bad = _make_ap_request(
                "PATCH",
                "/agentcc/account-pools/pool_1",
                {"base_url": bad_url, "api_key": "sk-new-key"},
                user_id="user-owner",
                level=Level.ADMIN,
            )
            match = resolve(req_bad.path_info)
            resp_bad = match.func(req_bad, *match.args, **match.kwargs)
            assert resp_bad.status_code == 400, f"Expected 400 for {bad_url}"
        send.assert_not_called()

        # 4. Connected Accounts is OAuth-only: even owner changing base_url or supplying api_key -> 400 blocked before gateway
        req_ok = _make_ap_request(
            "PATCH",
            "/agentcc/account-pools/pool_1",
            {"base_url": "https://api.example.com/v1", "api_key": "sk-new-key"},
            user_id="user-owner",
            level=Level.ADMIN,
        )
        match = resolve(req_ok.path_info)
        resp_ok = match.func(req_ok, *match.args, **match.kwargs)
        assert resp_ok.status_code == 400
        send.assert_not_called()

        # 5. Valid metadata PATCH (label/paused) succeeds and forwards to gateway
        req_meta = _make_ap_request(
            "PATCH",
            "/agentcc/account-pools/pool_1",
            {"paused": True},
            user_id="user-owner",
            level=Level.ADMIN,
        )
        match = resolve(req_meta.path_info)
        resp_meta = match.func(req_meta, *match.args, **match.kwargs)
        assert resp_meta.status_code == 200
        send.assert_called_once()


def test_eval_playground_accessible_template_helper_defined():
    """EVALPG: _get_accessible_eval_template must be defined in separate_evals."""
    assert callable(getattr(separate_evals, "_get_accessible_eval_template", None))


# ---------------------------------------------------------------------------
# 4. Scale/Load Persistence & Org Config UnboundLocalError
# ---------------------------------------------------------------------------


def test_account_pool_rehydration_restores_oauth_and_accounts_after_gateway_restart():
    """Persisted encrypted OAuth configs, accounts, and policies replay cleanly after gateway restart."""
    cm = CredentialManager()
    fake_oauth = SimpleNamespace(
        provider="custom-oidc",
        client_id="qa-client-id",
        encrypted_client_secret=cm.encrypt({"client_secret": "qa-client-secret"}),
        redirect_uri="https://app.example.com/cb",
        auth_url="https://idp.example.com/auth",
        token_url="https://idp.example.com/token",
        scopes=["openid"],
    )
    fake_acct = SimpleNamespace(
        gateway_account_id="pool_old_1",
        owner_user_id="user-owner",
        provider="anthropic",
        label="Shared Claude OAuth",
        auth_type="oauth2",
        scope="workspace_pool",
        encrypted_credentials=cm.encrypt({"oauth_access_token": "oa-restored-after-restart"}),
        base_url="",
        models_list=["claude-sonnet-5-5"],
        priority=1,
        weight=1,
        daily_token_cap=5000,
        monthly_usd_cap=10.0,
        strategy="round_robin",
        paused=False,
        oauth_provider="anthropic-oauth",
        oauth_scopes=["user:inference"],
        save=Mock(),
    )
    fake_policy = SimpleNamespace(policy_config={"strategy": "round_robin"})

    calls = []

    def fake_request(method, path, *, headers=None, params=None, json_body=None, timeout=20.0):
        calls.append((method, path, json_body))
        if method == "POST" and path == "/-/account-pools/oauth/client-config":
            return 200, {"configured": True, "provider": json_body["provider"]}
        if method == "POST" and path == "/-/account-pools":
            return 200, {"id": "pool_new_after_restart", "provider": json_body["provider"]}
        if method == "POST" and path == "/-/account-pools/policy":
            return 200, {"policy": json_body}
        return 200, {}

    fake_client = SimpleNamespace(account_pools_request=fake_request)

    with (
        patch.object(
            account_pool_persistence.AgentccAccountPoolOAuthConfig,
            "no_workspace_objects",
        ) as oauth_mgr,
        patch.object(
            account_pool_persistence.AgentccAccountPoolRecord,
            "no_workspace_objects",
        ) as acct_mgr,
        patch.object(
            account_pool_persistence.AgentccAccountPoolPolicy,
            "no_workspace_objects",
        ) as policy_mgr,
    ):
        oauth_mgr.filter.return_value = [fake_oauth]
        acct_mgr.filter.return_value = [fake_acct]
        policy_mgr.filter.return_value.first.return_value = fake_policy

        restored = account_pool_persistence.rehydrate_org_account_pools(
            "org-1",
            client=fake_client,
            live_accounts=[],
            live_oauth_configs=[],
        )

    assert restored == {
        "oauth_configs_restored": 1,
        "accounts_restored": 1,
        "policy_restored": 1,
    }
    assert fake_acct.gateway_account_id == "pool_new_after_restart"
    fake_acct.save.assert_called_once()
    assert any(
        m == "POST"
        and p == "/-/account-pools/oauth/client-config"
        and b["client_secret"] == "qa-client-secret"
        for m, p, b in calls
    )
    assert any(
        m == "POST"
        and p == "/-/account-pools"
        and b["oauth_access_token"] == "oa-restored-after-restart"
        for m, p, b in calls
    )


def test_standalone_config_wires_persistent_gateway_pool_vault():
    """Standalone start script, supervisord, and install secret generators persist GATEWAY_POOL_*."""
    start_sh = (REPO_ROOT / "deploy/standalone/bin/start").read_text(encoding="utf-8")
    supervisord = (REPO_ROOT / "deploy/standalone/supervisord.conf").read_text(encoding="utf-8")
    secrets_sh = (REPO_ROOT / "bin/lib/secrets.sh").read_text(encoding="utf-8")
    secrets_ps1 = (REPO_ROOT / "bin/lib/secrets.ps1").read_text(encoding="utf-8")

    assert "keep_gateway_pool_vault" in start_sh
    assert "GATEWAY_POOL_MASTER_KEY" in start_sh
    assert "GATEWAY_POOL_STORE_PATH" in start_sh
    assert "account-pools.json" in start_sh
    assert 'GATEWAY_POOL_MASTER_KEY="%(ENV_GATEWAY_POOL_MASTER_KEY)s"' in supervisord
    assert 'GATEWAY_POOL_STORE_PATH="%(ENV_GATEWAY_POOL_STORE_PATH)s"' in supervisord
    assert "GATEWAY_POOL_MASTER_KEY" in secrets_sh
    assert "GATEWAY_POOL_MASTER_KEY" in secrets_ps1


def test_org_config_create_budgets_only_has_no_unbound_local_error():
    """POST /agentcc/org-configs/ with budgets-only must not raise UnboundLocalError (policy/checks_list)."""
    from agentcc.views import org_config as org_config_views

    view = org_config_views.AgentccOrgConfigViewSet()
    org = SimpleNamespace(id="org-1", pk="org-1")
    user = SimpleNamespace(pk="u-1", is_authenticated=True)
    req = APIRequestFactory().post(
        "/agentcc/org-configs/",
        {
            "budgets": {
                "enabled": True,
                "default_period": "daily",
                "policy_revision": 0,
                "keys": {"k1": {"limit": 0.01, "period": "daily", "hard": True}},
            }
        },
        format="json",
    )
    req.organization = org
    req.user = user
    req.data = json.loads(req.body.decode("utf-8"))

    saved_cfg = SimpleNamespace(
        id="cfg-2",
        version=2,
        is_active=True,
        budgets={"enabled": True, "policy_revision": 1},
    )
    fake_serializer = MagicMock()
    fake_serializer.is_valid.return_value = True
    fake_serializer.validated_data = {
        "budgets": req.data["budgets"],
        "guardrails": {},
    }

    with (
        patch.object(org_config_views, "AgentccOrgConfigWriteSerializer", return_value=fake_serializer),
        patch.object(org_config_views, "Lookups", return_value=Mock()),
        patch.object(org_config_views, "preflight_cap_ledger_for_patch", return_value=None),
        patch.object(org_config_views.transaction, "atomic", contextlib.nullcontext),
        patch.object(org_config_views.transaction, "get_connection", return_value=SimpleNamespace(alias="default")),
        patch.object(org_config_views, "lock_org"),
        patch.object(org_config_views.AgentccOrgConfig, "no_workspace_objects") as cfg_mgr,
        patch.object(org_config_views, "prepare_guardrail_eval_ids"),
        patch.object(org_config_views, "prepare_inline_policy_eval_ids"),
        patch.object(org_config_views, "write_config_version", return_value=(saved_cfg, [])),
        patch.object(
            org_config_views,
            "_with_sync_status",
            return_value={"version": 2, "gateway_synced": True},
        ),
    ):
        candidates = MagicMock()
        candidates.select_for_update.return_value.first.return_value = None
        candidates.exists.return_value = False
        cfg_mgr.using.return_value.filter.return_value.filter.return_value = candidates

        resp = view.create(req)

    assert resp.status_code == 200
    assert resp.data["result"]["version"] == 2
    assert resp.data["result"]["policy_revision"] == 1


# ---------------------------------------------------------------------------
# 5. Simulate & Skills Hub Route Verification
# ---------------------------------------------------------------------------


def test_simulate_agent_fix_runs_and_skills_routes_and_imports():
    """SBH-07 runnable_eval_configs import + SBH-06 /model-hub/skills/ URL resolution."""
    from simulate.selectors import agent_fix as agent_fix_selectors

    assert callable(getattr(agent_fix_selectors, "runnable_eval_configs", None))
    assert resolve("/simulate/api/agent-fix-runs/").func is not None
    assert resolve("/model-hub/skills/").func is not None
