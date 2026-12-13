from unittest.mock import patch

import pytest

from agentic_eval.core.llm.llm import LLM
from model_hub.utils.custom_model_credentials import CustomModelCredentialError


def test_llm_extracts_api_key_from_dict_for_openai(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with (
        patch("agentic_eval.core.llm.llm.OpenAI") as openai_cls,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI") as async_openai_cls,
    ):
        LLM(
            provider="openai",
            model_name="gpt-4o-mini",
            api_key={"api_key": "openai-test-key"},
        )

    openai_cls.assert_called_once_with(api_key="openai-test-key")
    async_openai_cls.assert_called_once_with(api_key="openai-test-key")


@pytest.mark.parametrize(
    "cred_dict",
    [
        {"key": "sk-customer-key", "api_base": "https://customer.example/v1"},
        {"api_key": "sk-customer-key", "api_base": "https://customer.example/v1"},
        {"key": "sk-customer-key", "base_url": "https://customer.example/v1"},
        {"api_key": "sk-customer-key", "base_url": "https://customer.example/v1"},
        {
            "api_key": "  ",
            "key": " sk-customer-key ",
            "api_base": " https://customer.example/v1 ",
        },
    ],
)
def test_llm_normalizes_custom_openai_dict_and_never_leaks_platform_key(
    monkeypatch, cred_dict
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-secret-do-not-send")
    with (
        patch("agentic_eval.core.llm.llm.OpenAI") as openai_cls,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI") as async_openai_cls,
    ):
        instance = LLM(
            provider="openai",
            model_name="custom-judge-model",
            api_key=cred_dict,
        )

    assert instance.provider_api_keys["openai"] == "sk-customer-key"
    openai_cls.assert_called_once_with(
        api_key="sk-customer-key",
        base_url="https://customer.example/v1",
    )
    async_openai_cls.assert_called_once_with(
        api_key="sk-customer-key",
        base_url="https://customer.example/v1",
    )


@pytest.mark.parametrize(
    "bad_cred",
    [
        {"api_base": "https://customer.example/v1"},
        {"key": "", "api_base": "https://customer.example/v1"},
        {"api_key": "   ", "base_url": "https://customer.example/v1"},
        {"key": "os.environ/OPENAI_API_KEY", "api_base": "https://customer.example/v1"},
        {},
    ],
)
def test_llm_refuses_blank_or_env_ref_custom_openai_dict_without_client(
    monkeypatch, bad_cred
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-secret-do-not-send")
    with (
        patch("agentic_eval.core.llm.llm.OpenAI") as openai_cls,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI") as async_openai_cls,
        pytest.raises(CustomModelCredentialError),
    ):
        LLM(
            provider="openai",
            model_name="custom-judge-model",
            api_key=bad_cred,
        )

    openai_cls.assert_not_called()
    async_openai_cls.assert_not_called()


def test_llm_extracts_api_key_from_dict_for_anthropic(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-platform-secret")
    with (
        patch("agentic_eval.core.llm.llm.anthropic.Client") as anthropic_cls,
        patch("agentic_eval.core.llm.llm.AsyncAnthropic") as async_anthropic_cls,
    ):
        LLM(
            provider="anthropic",
            model_name="claude-3-5-sonnet-latest",
            api_key={"api_key": "anthropic-test-key"},
        )

    anthropic_cls.assert_called_once_with(api_key="anthropic-test-key")
    async_anthropic_cls.assert_called_once_with(api_key="anthropic-test-key")


def test_llm_extracts_key_alias_from_dict_for_anthropic(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-platform-secret")
    with (
        patch("agentic_eval.core.llm.llm.anthropic.Client") as anthropic_cls,
        patch("agentic_eval.core.llm.llm.AsyncAnthropic") as async_anthropic_cls,
    ):
        LLM(
            provider="anthropic",
            model_name="claude-3-5-sonnet-latest",
            api_key={"key": "anthropic-alias-key"},
        )

    anthropic_cls.assert_called_once_with(api_key="anthropic-alias-key")
    async_anthropic_cls.assert_called_once_with(api_key="anthropic-alias-key")


@pytest.mark.parametrize(
    "disallowed_base",
    [
        "http://127.0.0.1:8080/v1",
        "http://localhost:8080/v1",
        "http://[::1]:8080/v1",
        "http://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1",
        "http://10.0.0.10/v1",
        "http://172.16.0.5/v1",
        "http://192.168.1.5/v1",
        "http://[fd00::1]/v1",
        "file:///etc/passwd",
        "ftp://customer.example/v1",
    ],
)
def test_llm_rejects_disallowed_custom_api_base_before_creating_client(
    monkeypatch, disallowed_base
):
    from tfc.utils.ssrf_guard import SsrfBlocked

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with (
        patch("agentic_eval.core.llm.llm.OpenAI") as openai_cls,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI") as async_openai_cls,
        pytest.raises(SsrfBlocked),
    ):
        LLM(
            provider="openai",
            model_name="custom-judge-model",
            api_key={"api_key": "sk-customer-key", "api_base": disallowed_base},
        )

    openai_cls.assert_not_called()
    async_openai_cls.assert_not_called()


@pytest.mark.parametrize(
    "disallowed_base",
    [
        "http://127.0.0.1:8080/v1",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/v1",
        "file:///etc/passwd",
    ],
)
def test_api_key_kwargs_and_payload_check_reject_disallowed_api_base(disallowed_base):
    from model_hub.utils.custom_model_credentials import (
        api_key_kwargs,
        check_litellm_payload_credentials,
    )
    from tfc.utils.ssrf_guard import SsrfBlocked

    with pytest.raises(SsrfBlocked):
        api_key_kwargs({"api_key": "sk-customer-key", "api_base": disallowed_base})

    with pytest.raises(SsrfBlocked):
        check_litellm_payload_credentials(
            {
                "model": "openai/gpt-4o",
                "api_key": "sk-customer-key",
                "api_base": disallowed_base,
            },
            "openai",
            org_credential=True,
        )
