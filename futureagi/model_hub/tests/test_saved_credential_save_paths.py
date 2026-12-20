"""Saved credentials keep their own provider, fields and region.

* A provider key for a plain-key provider stores only the key: a config_json
  sent with it is checked for refused settings and never stored.
* A Bedrock API key needs its region, and the region survives every unwrap
  and payload builder, so the call never uses the environment's credentials.
* A custom model's name may not point to another provider than its saved
  credentials, on create and on every rename. An OpenAI-compatible model id
  is opaque and always sent to OpenAI, so it may read like another vendor's.
* ``audio_api_key`` (single-string helper) refuses saved Vertex AI credentials,
  while ``SpeechAPIHandler`` passes a saved Vertex AI service account via
  ``audio_credential_kwargs`` and refuses non-service-account credentials.
"""

import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts import (
    speech_api_handler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    AWS_CREDENTIALS_REQUIRED,
    BEDROCK_API_KEY_REQUIRED,
    DISALLOWED_CREDENTIAL_FIELDS,
    MODEL_PROVIDER_MISMATCH,
    VERTEX_AUDIO_NOT_SUPPORTED,
    VERTEX_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    audio_api_key,
    custom_model_credential_error,
    normalize_saved_key_config,
    service_account_info,
)

CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
API_KEYS_URL = "/model-hub/api-keys/"
SYNTHETIC_KEY = "synthetic-key"
SECOND_KEY = "synthetic-second-key"
USER_KEY = "synthetic-user-key"
REGION = "us-east-1"
BEDROCK_MODEL = "anthropic.claude-3-haiku-20240307-v1:0"
OTHER_PROVIDER_NAME = "vertex_ai/gemini-x"
SAME_PROVIDER_NAME = "gpt-4o-mini"
OPENAI_VENDOR_PREFIXED_ID = "anthropic/claude-x"
AZURE_CONFIG = {
    "api_base": "https://synthetic.openai.azure.com",
    "api_version": "2024-02-15-preview",
    "api_key": USER_KEY,
}
VERTEX_AUDIO_MODEL = "vertex_ai/chirp"
# A synthetic Vertex AI service account key; the private key is a plain
# placeholder string.
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key_id": "synthetic-private-key-id",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
    "client_id": "000000000000000000000",
    "token_uri": "https://oauth2.googleapis.com/token",
}
PROMPT = [{"role": "user", "content": "Score this."}]


def _matches(message):
    return re.escape(message)


def _completion_response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
        ],
        usage=SimpleNamespace(total_tokens=2, prompt_tokens=1, completion_tokens=1),
    )


@pytest.fixture
def completion(monkeypatch):
    mock = Mock(return_value=_completion_response())
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", mock)
    return mock


@pytest.fixture
def validate(monkeypatch):
    mock = Mock(return_value="ok")
    monkeypatch.setattr("model_hub.views.custom_model.validate_model_working", mock)
    return mock


def _create_body(provider, config_json, model_name="local-llama", key=None):
    body = {
        "model_provider": provider,
        "model_name": model_name,
        "input_token_cost": 0,
        "output_token_cost": 0,
        "config_json": config_json,
    }
    if key is not None:
        body["key"] = key
    return body


def _saved_model(organization, workspace, user, provider, key_config, name):
    return CustomAIModel.objects.create(
        user_model_id=name,
        provider=provider,
        input_token_cost=0,
        output_token_cost=0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=key_config,
    )


def _details_url(model):
    return f"/model-hub/custom-models/{model.id}/"


def _add_api_key(provider, api_key, model="local-model"):
    payload = {"model": model}
    payload_builder.PayloadBuilder._add_api_key(payload, provider, api_key)
    return payload


def _evaluator(monkeypatch, provider, api_key):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", provider_call)
    llm = LLM(provider=provider, model_name="local-model", api_key=api_key)
    return llm, provider_call


# ---------------------------------------------------------------------------
# Provider keys for plain-key providers store only the key
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_plain_key_provider_with_provider_override_in_config_is_refused(
    auth_client, organization
):
    response = auth_client.post(
        API_KEYS_URL,
        {
            "provider": "openai",
            "key": SYNTHETIC_KEY,
            "config_json": {"custom_llm_provider": "vertex_ai"},
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="openai"
    ).exists()


@pytest.mark.django_db
def test_plain_key_provider_saves_the_key_and_drops_config_json(
    auth_client, organization
):
    response = auth_client.post(
        API_KEYS_URL,
        {"provider": "openai", "key": SYNTHETIC_KEY, "config_json": {"note": "x"}},
        format="json",
    )

    assert response.status_code == 200, response.data
    row = ApiKey.no_workspace_objects.get(id=response.data["result"]["id"])
    assert row.organization_id == organization.id
    assert row.config_json is None
    assert row.actual_json == {}
    assert row.actual_key == SYNTHETIC_KEY


@pytest.mark.django_db
def test_plain_key_provider_config_json_without_key_is_refused(
    auth_client, organization
):
    response = auth_client.post(
        API_KEYS_URL,
        {"provider": "openai", "config_json": {"note": "x"}},
        format="json",
    )

    # A new provider key with no key of its own is refused, so no empty row
    # is created.
    assert response.status_code == 400, response.data
    assert API_KEY_REQUIRED in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="openai"
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_two_saves_for_one_provider_and_scope_keep_a_single_key(
    auth_client, organization
):
    for key in (SYNTHETIC_KEY, SECOND_KEY):
        response = auth_client.post(
            API_KEYS_URL, {"provider": "openai", "key": key}, format="json"
        )
        assert response.status_code == 200, response.data

    rows = list(
        ApiKey.no_workspace_objects.filter(organization=organization, provider="openai")
    )
    assert len(rows) == 1
    assert rows[0].actual_key == SECOND_KEY


@pytest.mark.django_db
def test_key_save_locks_the_organization_row_before_looking_up_the_key(
    auth_client, organization
):
    key_table = ApiKey._meta.db_table
    organization_table = Organization._meta.db_table

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.post(
            API_KEYS_URL,
            {"provider": "openai", "key": SYNTHETIC_KEY},
            format="json",
        )

    assert response.status_code == 200, response.data
    statements = [query["sql"] for query in queries.captured_queries]
    locks = [
        index
        for index, sql in enumerate(statements)
        if "FOR NO KEY UPDATE" in sql and organization_table in sql
    ]
    assert locks, "the save did not lock the organization row"
    writes = [
        index
        for index, sql in enumerate(statements)
        if sql.startswith((f'INSERT INTO "{key_table}"', f'UPDATE "{key_table}"'))
    ]
    assert writes
    lookups = [
        index
        for index, sql in enumerate(statements)
        if sql.startswith("SELECT") and f'FROM "{key_table}"' in sql
    ]
    assert any(locks[0] < index < writes[0] for index in lookups)


# ---------------------------------------------------------------------------
# A Bedrock API key needs its region, and keeps it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config,expected",
    [
        ({"key": "k"}, BEDROCK_API_KEY_REQUIRED),
        ({"key": "k", "aws_region_name": REGION}, None),
        ({"api_key": "k", "aws_region_name": REGION}, None),
        ({"key": "k", "aws_region_name": "  "}, BEDROCK_API_KEY_REQUIRED),
    ],
    ids=["key-only", "key-and-region", "api-key-and-region", "blank-region"],
)
def test_bedrock_api_key_needs_its_region(config, expected):
    assert custom_model_credential_error("bedrock", config) == expected


@pytest.mark.parametrize(
    "saved,expected",
    [
        (
            {"key": "k", "aws_region_name": REGION},
            {"api_key": "k", "aws_region_name": REGION},
        ),
        ({"key": "k"}, "k"),
        ({"key": "k", "custom_provider": True}, "k"),
    ],
    ids=["key-and-region", "key-only", "key-and-marker"],
)
def test_saved_key_unwrap_keeps_every_other_field(saved, expected):
    assert normalize_saved_key_config(saved) == expected


def test_payload_builder_bedrock_key_row_keeps_region():
    payload = _add_api_key(
        "bedrock", {"key": "k", "aws_region_name": REGION}, model=BEDROCK_MODEL
    )

    assert payload["api_key"] == "k"
    assert payload["aws_region_name"] == REGION
    assert payload["custom_llm_provider"] == "bedrock"
    assert "key" not in payload


def test_payload_builder_bedrock_key_row_keeps_region_after_unwrap():
    # Run-time callers unwrap the saved row before building the payload.
    api_key = normalize_saved_key_config({"key": "k", "aws_region_name": REGION})

    payload = _add_api_key("bedrock", api_key, model=BEDROCK_MODEL)

    assert payload["api_key"] == "k"
    assert payload["aws_region_name"] == REGION
    assert payload["custom_llm_provider"] == "bedrock"


@pytest.mark.django_db
def test_evaluator_bedrock_api_key_without_region_never_reaches_the_provider(
    monkeypatch,
):
    llm, provider_call = _evaluator(monkeypatch, "bedrock", {"api_key": "k"})

    with pytest.raises(ValueError, match=_matches(AWS_CREDENTIALS_REQUIRED)):
        llm.call_llm(PROMPT, "bedrock")

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_bedrock_api_key_with_region_sends_both(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch, "bedrock", {"api_key": "k", "aws_region_name": REGION}
    )

    assert llm.call_llm(PROMPT, "bedrock") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["api_key"] == "k"
    assert kwargs["aws_region_name"] == REGION
    assert kwargs["custom_llm_provider"] == "bedrock"


# ---------------------------------------------------------------------------
# A custom model's name stays on its credentials' provider
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_create_with_model_name_for_another_provider_is_refused(
    auth_client, organization, completion, validate
):
    response = auth_client.post(
        CREATE_URL,
        _create_body("azure", dict(AZURE_CONFIG), OTHER_PROVIDER_NAME),
        format="json",
    )

    assert response.status_code == 400, response.data
    assert MODEL_PROVIDER_MISMATCH in str(response.data)
    validate.assert_not_called()
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=OTHER_PROVIDER_NAME
    ).exists()


@pytest.mark.django_db
def test_create_openai_with_a_vendor_prefixed_id_is_sent_to_openai(
    auth_client, organization, completion
):
    response = auth_client.post(
        CREATE_URL,
        _create_body("openai", {"key": SYNTHETIC_KEY}, OPENAI_VENDOR_PREFIXED_ID),
        format="json",
    )

    assert response.status_code == 200, response.data
    completion.assert_called_once()
    kwargs = completion.call_args.kwargs
    assert kwargs["model"] == f"openai/{OPENAI_VENDOR_PREFIXED_ID}"
    assert kwargs["api_key"] == SYNTHETIC_KEY
    assert "custom_llm_provider" not in kwargs
    saved = CustomAIModel.no_workspace_objects.get(
        organization=organization, user_model_id=OPENAI_VENDOR_PREFIXED_ID
    )
    assert saved.provider == "openai"


@pytest.mark.django_db
def test_details_rename_to_another_provider_is_refused(
    auth_client, organization, workspace, user, completion, validate
):
    model = _saved_model(
        organization, workspace, user, "azure", dict(AZURE_CONFIG), "gpt-4o"
    )

    response = auth_client.post(
        _details_url(model), {"model_name": OTHER_PROVIDER_NAME}, format="json"
    )

    assert response.status_code == 400, response.data
    assert MODEL_PROVIDER_MISMATCH in str(response.data)
    assert CustomAIModel.objects.get(id=model.id).user_model_id == "gpt-4o"
    validate.assert_not_called()
    completion.assert_not_called()


@pytest.mark.django_db
def test_edit_rename_to_another_provider_is_refused(
    auth_client, organization, workspace, user, completion, validate
):
    model = _saved_model(
        organization, workspace, user, "azure", dict(AZURE_CONFIG), "gpt-4o"
    )

    response = auth_client.patch(
        EDIT_URL,
        {"id": str(model.id), "model_name": OTHER_PROVIDER_NAME},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert MODEL_PROVIDER_MISMATCH in str(response.data)
    assert CustomAIModel.objects.get(id=model.id).user_model_id == "gpt-4o"
    validate.assert_not_called()
    completion.assert_not_called()


@pytest.mark.django_db
def test_details_rename_openai_to_a_vendor_prefixed_id_is_saved(
    auth_client, organization, workspace, user, completion, validate
):
    model = _saved_model(
        organization, workspace, user, "openai", {"key": USER_KEY}, "local-llama"
    )

    response = auth_client.post(
        _details_url(model), {"model_name": OPENAI_VENDOR_PREFIXED_ID}, format="json"
    )

    assert response.status_code == 200, response.data
    saved = CustomAIModel.objects.get(id=model.id)
    assert saved.user_model_id == OPENAI_VENDOR_PREFIXED_ID
    assert saved.actual_json == {"key": USER_KEY}


@pytest.mark.django_db
def test_details_rename_within_provider_is_saved(
    auth_client, organization, workspace, user, completion, validate
):
    model = _saved_model(
        organization, workspace, user, "openai", {"key": USER_KEY}, "local-llama"
    )

    response = auth_client.post(
        _details_url(model), {"model_name": SAME_PROVIDER_NAME}, format="json"
    )

    assert response.status_code == 200, response.data
    saved = CustomAIModel.objects.get(id=model.id)
    assert saved.user_model_id == SAME_PROVIDER_NAME
    assert saved.actual_json == {"key": USER_KEY}


@pytest.mark.django_db
def test_edit_rename_within_provider_is_saved(
    auth_client, organization, workspace, user, completion, validate
):
    model = _saved_model(
        organization, workspace, user, "openai", {"key": USER_KEY}, "local-llama"
    )

    response = auth_client.patch(
        EDIT_URL,
        {"id": str(model.id), "model_name": SAME_PROVIDER_NAME},
        format="json",
    )

    assert response.status_code == 200, response.data
    saved = CustomAIModel.objects.get(id=model.id)
    assert saved.user_model_id == SAME_PROVIDER_NAME
    assert saved.actual_json == {"key": USER_KEY}


# ---------------------------------------------------------------------------
# Vertex AI speech and transcription refuse saved credentials
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "api_key",
    [dict(SERVICE_ACCOUNT), "k"],
    ids=["service-account", "string-key"],
)
def test_audio_key_for_vertex_refuses_saved_credentials(api_key):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_AUDIO_NOT_SUPPORTED)
    ):
        audio_api_key(api_key, "vertex_ai", VERTEX_AUDIO_MODEL)


@pytest.mark.parametrize("api_key", [None, ""], ids=["none", "empty"])
def test_audio_key_for_vertex_without_saved_credential_is_unchanged(api_key):
    assert audio_api_key(api_key, "vertex_ai", VERTEX_AUDIO_MODEL) == api_key


def test_speech_params_for_vertex_carry_saved_service_account():
    context = ModelHandlerContext(
        model=VERTEX_AUDIO_MODEL,
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        output_format="audio",
        api_key=dict(SERVICE_ACCOUNT),
        provider="vertex_ai",
    )
    handler = speech_api_handler.SpeechAPIHandler(context)

    params = handler._build_speech_params("Hello")

    assert params["custom_llm_provider"] == "vertex_ai"
    assert json.loads(params["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert params["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert "api_key" not in params


def test_speech_params_for_vertex_refuse_a_plain_key():
    context = ModelHandlerContext(
        model=VERTEX_AUDIO_MODEL,
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        output_format="audio",
        api_key="k",
        provider="vertex_ai",
    )
    handler = speech_api_handler.SpeechAPIHandler(context)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        handler._build_speech_params("Hello")
