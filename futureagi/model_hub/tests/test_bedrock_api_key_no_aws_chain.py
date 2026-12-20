"""Regression tests ensuring Bedrock bearer-key calls skip AWS default chain."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import botocore.credentials
import botocore.session
import httpx
import litellm
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import NoCredentialsError
from litellm.llms.bedrock.base_aws_llm import BaseAWSLLM
from litellm.llms.bedrock.chat import converse_handler
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

from model_hub.utils.bedrock_auth_guard import (
    bedrock_bearer_auth_context,
    install_bedrock_bearer_auth_guard,
)
from model_hub.utils.custom_model_credentials import aws_credential_kwargs
from model_hub.utils.utils import validate_model_working

BEDROCK_MODEL = "bedrock/amazon.nova-pro-v1:0"
BEDROCK_REGION = "us-east-1"

_AWS_ENV_VARS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_PROFILE_NAME",
    "AWS_ROLE_NAME",
    "AWS_WEB_IDENTITY_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
)


def _converse_ok_response(url: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "output": {
                "message": {
                    "role": "assistant",
                    "content": [{"text": "ok"}],
                }
            },
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": 1,
                "outputTokens": 1,
                "totalTokens": 2,
            },
        },
        request=httpx.Request("POST", url),
    )


def _forbid_default_aws_chain(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("default AWS credential chain must not be consulted")


def _clear_aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _AWS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _block_default_chain_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        botocore.session.Session,
        "get_credentials",
        _forbid_default_aws_chain,
    )
    monkeypatch.setattr(
        botocore.credentials.CredentialResolver,
        "load_credentials",
        _forbid_default_aws_chain,
    )
    monkeypatch.setattr(
        BaseAWSLLM,
        "_auth_with_env_vars",
        _forbid_default_aws_chain,
    )
    monkeypatch.setattr(
        converse_handler,
        "rust_chat_completions_accepts",
        lambda *_args, **_kwargs: False,
    )


def _header_ci(headers: dict[str, Any], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return str(value)
    return None


def test_bedrock_converse_with_saved_api_key_skips_default_aws_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saved Bedrock bearer key must never consult botocore's default chain."""
    install_bedrock_bearer_auth_guard()
    _clear_aws_env(monkeypatch)
    _block_default_chain_lookups(monkeypatch)

    captured_headers: list[dict[str, Any]] = []

    def _fake_post(
        _self: Any,
        url: str,
        *args: Any,
        headers: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        del args, kwargs
        captured_headers.append(dict(headers or {}))
        return _converse_ok_response(url)

    monkeypatch.setattr(HTTPHandler, "post", _fake_post)

    saved = {
        "api_key": "bedrock-bearer-saved-key",
        "aws_region_name": BEDROCK_REGION,
    }
    cred_kwargs = aws_credential_kwargs(saved, "bedrock")
    assert cred_kwargs == {
        "api_key": "bedrock-bearer-saved-key",
        "aws_region_name": BEDROCK_REGION,
    }

    response = litellm.completion(
        model=BEDROCK_MODEL,
        messages=[{"role": "user", "content": "ping"}],
        custom_llm_provider="bedrock",
        **cred_kwargs,
    )

    assert response is not None
    assert len(captured_headers) == 1
    auth_header = _header_ci(captured_headers[0], "Authorization")
    assert auth_header == "Bearer bedrock-bearer-saved-key"
    assert _header_ci(captured_headers[0], "X-Amz-Security-Token") is None


def test_bedrock_converse_with_saved_api_key_ignores_ambient_aws_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient AWS_* env vars are never resolved for a Bedrock bearer-key call."""
    install_bedrock_bearer_auth_guard()
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAAMBIENTDONOTUSE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret-do-not-use")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "ambient-token-do-not-use")
    _block_default_chain_lookups(monkeypatch)
    monkeypatch.setattr(
        BaseAWSLLM,
        "_auth_with_aws_session_token",
        _forbid_default_aws_chain,
    )
    monkeypatch.setattr(
        BaseAWSLLM,
        "_auth_with_access_key_and_secret_key",
        _forbid_default_aws_chain,
    )

    captured_headers: list[dict[str, Any]] = []

    def _fake_post(
        _self: Any,
        url: str,
        *args: Any,
        headers: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        del args, kwargs
        captured_headers.append(dict(headers or {}))
        return _converse_ok_response(url)

    monkeypatch.setattr(HTTPHandler, "post", _fake_post)

    saved = {
        "api_key": "bedrock-env-isolated-key",
        "aws_region_name": BEDROCK_REGION,
    }
    cred_kwargs = aws_credential_kwargs(saved, "bedrock")

    response = litellm.completion(
        model=BEDROCK_MODEL,
        messages=[{"role": "user", "content": "ping"}],
        custom_llm_provider="bedrock",
        **cred_kwargs,
    )

    assert response is not None
    assert len(captured_headers) == 1
    assert _header_ci(captured_headers[0], "Authorization") == (
        "Bearer bedrock-env-isolated-key"
    )
    assert _header_ci(captured_headers[0], "X-Amz-Security-Token") is None


def test_bedrock_converse_async_with_saved_api_key_skips_default_aws_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async Bedrock bearer-key calls also skip botocore's default chain."""
    install_bedrock_bearer_auth_guard()
    _clear_aws_env(monkeypatch)
    _block_default_chain_lookups(monkeypatch)

    captured_headers: list[dict[str, Any]] = []

    async def _fake_async_post(
        _self: Any,
        url: str,
        *args: Any,
        headers: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        del args, kwargs
        captured_headers.append(dict(headers or {}))
        return _converse_ok_response(url)

    monkeypatch.setattr(AsyncHTTPHandler, "post", _fake_async_post)

    saved = {"key": "bedrock-async-bearer-key", "aws_region_name": BEDROCK_REGION}
    cred_kwargs = aws_credential_kwargs(saved, "bedrock")

    response = asyncio.run(
        litellm.acompletion(
            model=BEDROCK_MODEL,
            messages=[{"role": "user", "content": "ping"}],
            custom_llm_provider="bedrock",
            **cred_kwargs,
        )
    )

    assert response is not None
    assert len(captured_headers) == 1
    assert _header_ci(captured_headers[0], "Authorization") == (
        "Bearer bedrock-async-bearer-key"
    )


def test_bedrock_converse_with_explicit_aws_keys_signs_sigv4(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit AWS access-key Bedrock calls still sign with SigV4 normally."""
    install_bedrock_bearer_auth_guard()
    _clear_aws_env(monkeypatch)
    monkeypatch.setattr(
        converse_handler,
        "rust_chat_completions_accepts",
        lambda *_args, **_kwargs: False,
    )

    captured_headers: list[dict[str, Any]] = []

    def _fake_post(
        _self: Any,
        url: str,
        *args: Any,
        headers: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        del args, kwargs
        captured_headers.append(dict(headers or {}))
        return _converse_ok_response(url)

    monkeypatch.setattr(HTTPHandler, "post", _fake_post)

    response = litellm.completion(
        model=BEDROCK_MODEL,
        messages=[{"role": "user", "content": "ping"}],
        custom_llm_provider="bedrock",
        aws_access_key_id="AKIAEXPLICITKEY",
        aws_secret_access_key="explicit-secret-key",
        aws_region_name=BEDROCK_REGION,
    )

    assert response is not None
    assert len(captured_headers) == 1
    auth_header = _header_ci(captured_headers[0], "Authorization") or ""
    assert auth_header.startswith("AWS4-HMAC-SHA256 ")
    assert "AKIAEXPLICITKEY" in auth_header


def test_bedrock_bearer_sentinel_credentials_fail_closed_in_sigv4() -> None:
    """The bearer-only credential sentinel cannot be used to SigV4-sign."""
    install_bedrock_bearer_auth_guard()
    with (
        patch.object(
            botocore.session.Session,
            "get_credentials",
            _forbid_default_aws_chain,
        ),
        bedrock_bearer_auth_context(True),
    ):
        creds = BaseAWSLLM().get_credentials(aws_region_name=BEDROCK_REGION)

    assert creds.access_key is None
    assert creds.secret_key is None
    assert creds.token is None

    request = AWSRequest(
        method="POST",
        url="https://bedrock-runtime.us-east-1.amazonaws.com/model/test/converse",
        data="{}",
        headers={"Content-Type": "application/json"},
    )
    with pytest.raises((NoCredentialsError, TypeError)):
        SigV4Auth(creds, "bedrock", BEDROCK_REGION).add_auth(request)
    assert "Authorization" not in request.headers


def test_validate_model_working_bedrock_api_key_skips_default_aws_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """validate_model_working with a Bedrock API key skips default AWS chain."""
    install_bedrock_bearer_auth_guard()
    _clear_aws_env(monkeypatch)
    _block_default_chain_lookups(monkeypatch)

    captured_headers: list[dict[str, Any]] = []

    def _fake_post(
        _self: Any,
        url: str,
        *args: Any,
        headers: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        del args, kwargs
        captured_headers.append(dict(headers or {}))
        return _converse_ok_response(url)

    monkeypatch.setattr(HTTPHandler, "post", _fake_post)

    result = validate_model_working(
        model_name=BEDROCK_MODEL,
        provider="bedrock",
        api_key={
            "key": "bedrock-validate-bearer-key",
            "aws_region_name": BEDROCK_REGION,
        },
    )

    assert not isinstance(result, Exception), f"unexpected error: {result!r}"
    assert len(captured_headers) == 1
    assert _header_ci(captured_headers[0], "Authorization") == (
        "Bearer bedrock-validate-bearer-key"
    )
