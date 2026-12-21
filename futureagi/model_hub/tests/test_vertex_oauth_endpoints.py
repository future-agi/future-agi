"""Vertex AI service accounts use only Google OAuth endpoints."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import litellm
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth.exceptions import RefreshError

from agentcc.serializers.provider_credential import validated_service_account_json
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.run_prompt.error_handler import handle_api_error
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.runprompt_handlers import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import (
    LLMHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.utils import utils as model_hub_utils
from model_hub.utils.custom_model_credentials import (
    VERTEX_CREDENTIALS_REQUIRED,
    VERTEX_TOKEN_EXCHANGE_FAILED,
    CustomModelCredentialError,
    check_litellm_payload_credentials,
    custom_model_credential_error,
    service_account_info,
    vertex_token_exchange_error,
)

GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_UNIVERSE_DOMAIN = "googleapis.com"

BASE_SA = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key_id": "synthetic-private-key-id",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
    "client_id": "000000000000000000000",
    "auth_uri": GOOGLE_AUTH_URI,
    "token_uri": GOOGLE_TOKEN_URI,
    "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
    "client_x509_cert_url": (
        "https://www.googleapis.com/robot/v1/metadata/x509/"
        "synthetic%40synthetic-project.iam.gserviceaccount.com"
    ),
    "universe_domain": GOOGLE_UNIVERSE_DOMAIN,
}

SAVED_WITH_NON_GOOGLE_ENDPOINTS = {
    **BASE_SA,
    "token_uri": "https://other.example/token",
    "auth_uri": "https://other.example/auth",
    "universe_domain": "other.example",
    "auth_provider_x509_cert_url": "https://other.example/certs",
    "client_x509_cert_url": "https://other.example/robot/v1/metadata/x509/a",
}


def _rsa_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _completion_response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
        ],
        usage=SimpleNamespace(total_tokens=2, prompt_tokens=1, completion_tokens=1),
    )


def _assert_pinned_google_endpoints(creds_dict):
    assert creds_dict["token_uri"] == GOOGLE_TOKEN_URI
    assert creds_dict["auth_uri"] == GOOGLE_AUTH_URI
    assert creds_dict["universe_domain"] == GOOGLE_UNIVERSE_DOMAIN
    assert creds_dict.get("auth_provider_x509_cert_url") in (
        None,
        "https://www.googleapis.com/oauth2/v1/certs",
    )
    assert "other.example" not in json.dumps(creds_dict)


def test_service_account_info_pins_google_oauth_endpoints():
    pinned = service_account_info(SAVED_WITH_NON_GOOGLE_ENDPOINTS)
    assert pinned is not None
    _assert_pinned_google_endpoints(pinned)

    wrapped = service_account_info({"config_json": SAVED_WITH_NON_GOOGLE_ENDPOINTS})
    assert wrapped is not None
    _assert_pinned_google_endpoints(wrapped)


def test_payload_builder_pins_vertex_google_endpoints():
    payload = {"model": "gemini-2.0-flash"}
    payload_builder.PayloadBuilder._add_api_key(
        payload,
        "vertex_ai",
        {"config_json": SAVED_WITH_NON_GOOGLE_ENDPOINTS, "location": "us-central1"},
    )
    _assert_pinned_google_endpoints(json.loads(payload["vertex_credentials"]))


def test_litellm_response_pins_vertex_google_endpoints():
    rp = RunPrompt(
        model="gemini-2.0-flash",
        messages=[{"role": "user", "content": "Say hello"}],
        organization_id="synthetic-org",
        output_format="string",
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    payload = rp._create_payload(
        "vertex_ai",
        {"config_json": SAVED_WITH_NON_GOOGLE_ENDPOINTS, "location": "us-central1"},
    )
    _assert_pinned_google_endpoints(json.loads(payload["vertex_credentials"]))


def test_model_hub_utils_pins_vertex_google_endpoints_and_hides_token_exchange_error():
    captured = {}

    def fake_validated_completion(provider, **kwargs):
        captured["provider"] = provider
        captured["kwargs"] = kwargs
        return _completion_response()

    bad_result = model_hub_utils.validate_model_working(
        "gemini-2.0-flash",
        {"config_json": SAVED_WITH_NON_GOOGLE_ENDPOINTS, "location": "us-central1"},
        "vertex_ai",
    )
    assert isinstance(bad_result, Exception)
    assert str(bad_result) == VERTEX_CREDENTIALS_REQUIRED

    minimal_google_sa = {
        "type": "service_account",
        "project_id": "synthetic-project",
        "private_key": "synthetic-private-key",
        "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
    }
    with patch.object(
        model_hub_utils, "_validated_completion", side_effect=fake_validated_completion
    ):
        result = model_hub_utils.validate_model_working(
            "gemini-2.0-flash",
            {"config_json": minimal_google_sa, "location": "us-central1"},
            "vertex_ai",
        )
    assert result == "ok"
    _assert_pinned_google_endpoints(
        json.loads(captured["kwargs"]["vertex_credentials"])
    )

    with patch.object(
        model_hub_utils,
        "_validated_completion",
        side_effect=RefreshError("raw-upstream-oauth-error-body"),
    ):
        err = model_hub_utils.validate_model_working(
            "gemini-2.0-flash",
            {"config_json": BASE_SA, "location": "us-central1"},
            "vertex_ai",
        )
    assert isinstance(err, Exception)
    assert "raw-upstream-oauth-error-body" not in str(err)
    assert "token exchange failed" in str(err).lower()


def test_llm_evaluator_pins_vertex_google_endpoints(monkeypatch):
    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", provider_call)
    llm = LLM(
        provider="vertex_ai",
        model_name="gemini-2.0-flash",
        api_key={
            "config_json": SAVED_WITH_NON_GOOGLE_ENDPOINTS,
            "location": "us-central1",
        },
    )
    assert (
        llm.call_llm([{"role": "user", "content": "Score this."}], "vertex_ai") == "ok"
    )
    kwargs = provider_call.call_args.kwargs
    _assert_pinned_google_endpoints(json.loads(kwargs["vertex_credentials"]))


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("token_uri", "https://other.example/token"),
        ("token_uri", "http://oauth2.googleapis.com/token"),
        ("universe_domain", "other.example"),
        ("auth_uri", "https://other.example/auth"),
        ("auth_provider_x509_cert_url", "https://other.example/certs"),
        ("client_x509_cert_url", "https://other.example/robot/v1/metadata/x509/a"),
    ],
)
def test_save_and_backstop_refuse_non_google_endpoints(field, bad_value):
    sa = {**BASE_SA, field: bad_value}
    assert custom_model_credential_error("vertex_ai", sa) == VERTEX_CREDENTIALS_REQUIRED
    with pytest.raises(CustomModelCredentialError):
        check_litellm_payload_credentials(
            {"custom_llm_provider": "vertex_ai", "vertex_credentials": json.dumps(sa)},
            "vertex_ai",
        )
    sa_rsa = {**sa, "private_key": _rsa_pem()}
    with pytest.raises(ValueError):
        validated_service_account_json(json.dumps(sa_rsa))


RAW_TOKEN_BODY = "raw-body"


def _token_exchange_failure(*_args, **_kwargs):
    """What litellm raises when Google refuses the service account grant."""
    try:
        raise RefreshError(RAW_TOKEN_BODY)
    except RefreshError as cause:
        error = litellm.APIConnectionError(
            message=f"litellm.APIConnectionError: {RAW_TOKEN_BODY}",
            llm_provider="vertex_ai",
            model="gemini-2.0-flash",
        )
        raise error from cause


def _assert_fixed_token_exchange_message(text):
    assert VERTEX_TOKEN_EXCHANGE_FAILED in text
    assert RAW_TOKEN_BODY not in text


def test_shared_helper_finds_google_auth_error_on_the_chain():
    with pytest.raises(litellm.APIConnectionError) as exc_info:
        _token_exchange_failure()
    assert vertex_token_exchange_error(exc_info.value) == VERTEX_TOKEN_EXCHANGE_FAILED
    assert vertex_token_exchange_error(ValueError(RAW_TOKEN_BODY)) is None


def test_run_prompt_shows_fixed_message_on_token_exchange_failure(monkeypatch):
    monkeypatch.setattr(litellm, "completion", _token_exchange_failure)
    rp = RunPrompt(
        model="vertex_ai/gemini-2.0-flash",
        messages=[{"role": "user", "content": "Say hello"}],
        organization_id="synthetic-org",
        output_format="string",
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    payload = rp._create_payload(
        "vertex_ai", {"config_json": BASE_SA, "location": "us-central1"}
    )
    with pytest.raises(Exception) as exc_info:
        rp._regular_response(payload, 0.0)
    _assert_fixed_token_exchange_message(str(exc_info.value))
    # The run boundary formats what reached it with handle_api_error.
    _assert_fixed_token_exchange_message(handle_api_error(exc_info.value, Mock()))


def test_run_prompt_handler_shows_fixed_message_on_token_exchange_failure(
    monkeypatch,
):
    monkeypatch.setattr(litellm, "completion", _token_exchange_failure)
    handler = LLMHandler(
        ModelHandlerContext(
            model="vertex_ai/gemini-2.0-flash",
            messages=[{"role": "user", "content": "Say hello"}],
            organization_id="synthetic-org",
            api_key={"config_json": BASE_SA, "location": "us-central1"},
            provider="vertex_ai",
        )
    )
    with pytest.raises(Exception) as exc_info:
        handler.execute_sync(streaming=False)
    _assert_fixed_token_exchange_message(str(exc_info.value))


def test_llm_evaluator_shows_fixed_message_on_token_exchange_failure(monkeypatch):
    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    monkeypatch.setattr(
        "agentic_eval.core.llm.llm.litellm.completion", _token_exchange_failure
    )
    llm = LLM(
        provider="vertex_ai",
        model_name="gemini-2.0-flash",
        api_key={"config_json": BASE_SA, "location": "us-central1"},
    )
    with pytest.raises(ValueError) as exc_info:
        llm.call_llm([{"role": "user", "content": "Score this."}], "vertex_ai")
    _assert_fixed_token_exchange_message(str(exc_info.value))
