"""Unit tests for default Vertex serving location on saved Vertex credentials."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.payload_builder import (
    PayloadBuilder,
)

pytestmark = pytest.mark.unit


def _vertex_service_account(*, location: str | None = None) -> dict:
    cred = {
        "type": "service_account",
        "project_id": "synthetic-gcp-project",
        "private_key_id": "synthetic-key-id",
        "private_key": "-----BEGIN PRIVATE KEY-----\nsynthetic\n-----END PRIVATE KEY-----\n",
        "client_email": "synthetic@synthetic-gcp-project.iam.gserviceaccount.com",
        "client_id": "1234567890",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    if location is not None:
        cred["location"] = location
    return cred


def test_payload_builder_defaults_vertex_location_for_gemini4_without_saved_location():
    payload = {"model": "vertex_ai/gemini-4-hydrogen", "messages": []}
    PayloadBuilder._add_api_key_to_payload(
        payload,
        api_key=_vertex_service_account(location=None),
        provider="vertex_ai",
    )
    assert payload["vertex_location"] == "global"
    assert json.loads(payload["vertex_credentials"])["project_id"] == (
        "synthetic-gcp-project"
    )


def test_payload_builder_preserves_explicit_vertex_location_on_saved_credential():
    payload = {"model": "vertex_ai/gemini-4-hydrogen", "messages": []}
    PayloadBuilder._add_api_key_to_payload(
        payload,
        api_key=_vertex_service_account(location="us-east4"),
        provider="vertex_ai",
    )
    assert payload["vertex_location"] == "us-east4"


def test_payload_builder_omits_vertex_location_for_regional_model_without_saved_location():
    payload = {"model": "vertex_ai/gemini-3-pro-preview", "messages": []}
    PayloadBuilder._add_api_key_to_payload(
        payload,
        api_key=_vertex_service_account(location=None),
        provider="vertex_ai",
    )
    assert "vertex_location" not in payload


def test_model_configs_get_vertex_location_handles_gemini4_variants():
    assert ModelConfigs.get_vertex_location("gemini-4-hydrogen") == "global"
    assert ModelConfigs.get_vertex_location("vertex_ai/gemini-4-hydrogen") == "global"
    assert ModelConfigs.get_vertex_location("vertex_ai/gemini-3-pro-preview") is None


@pytest.mark.parametrize(
    ("saved_location", "expected_location"),
    [
        (None, "global"),
        ("europe-west4", "europe-west4"),
    ],
)
def test_llm_call_llm_applies_vertex_location_default(
    saved_location, expected_location
):
    handler = LLM.__new__(LLM)
    handler.provider = "vertex_ai"
    handler.model_name = "vertex_ai/gemini-4-hydrogen"
    handler.api_key = _vertex_service_account(location=saved_location)
    handler.temperature = 0.2
    handler.max_tokens = 256
    handler.token_usage = {}
    handler.cost = {}
    handler._requires_managed_transport = MagicMock(return_value=False)
    handler._validate_judge_choice = MagicMock()
    handler._update_token_usage = MagicMock()
    handler._update_cost = MagicMock()

    captured = {}

    def _fake_completion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok"), finish_reason="stop"
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        )

    with (
        patch(
            "agentic_eval.core.llm.llm.litellm.completion", side_effect=_fake_completion
        ),
        patch(
            "agentic_eval.core.llm.llm.check_litellm_payload_credentials",
            MagicMock(),
        ),
    ):
        result = handler.call_llm(
            [{"role": "user", "content": "hi"}], provider="vertex_ai"
        )

    assert result == "ok"
    assert captured["vertex_location"] == expected_location
