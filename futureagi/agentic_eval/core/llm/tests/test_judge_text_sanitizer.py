"""Tests for the single choke-point judge text reference sanitizer."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_eval.core.llm.judge_text_sanitizer import (
    WITHHELD_REFERENCE_PLACEHOLDER,
    sanitize_judge_messages,
    withhold_judge_text_references,
)

OWN_S3_URL = "https://futureagi.s3.us-east-2.amazonaws.com/tempcust/org-1/clip.wav"
OWN_GCS_URL = "https://storage.googleapis.com/futureagi/call-recordings/org-1/a.wav"
OWN_MINIO_URL = "http://localhost:9005/futureagi/falcon-ai/org-1/budget.pdf"
NON_HTTP_REFS = (
    "s3://futureagi/tempcust/org-1/clip.wav",
    "gs://futureagi/call-recordings/org-1/a.wav",
    "file:///etc/passwd",
    "file:/var/secrets/token",
    "ftp://internal.host/archive.tar",
    "data:text/plain;base64,c2VjcmV0",
)
EXTERNAL_HTTP_URL = "https://example.com/public/reference"


@pytest.fixture(autouse=True)
def _storage_env(monkeypatch):
    monkeypatch.setenv("UPLOAD_BUCKET_NAME", "futureagi")
    monkeypatch.setenv("MINIO_URL", "http://localhost:9005")
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")


def _all_disallowed_refs() -> tuple[str, ...]:
    return (OWN_S3_URL, OWN_GCS_URL, OWN_MINIO_URL, *NON_HTTP_REFS)


def test_withhold_judge_text_references_strips_own_storage_and_non_http():
    for ref in _all_disallowed_refs():
        text = f"Inspect {ref}. Keep {EXTERNAL_HTTP_URL}."
        cleaned = withhold_judge_text_references(text)
        assert ref not in cleaned
        assert WITHHELD_REFERENCE_PLACEHOLDER in cleaned
        assert EXTERNAL_HTTP_URL in cleaned


def test_sanitize_judge_messages_covers_few_shots_ground_truth_and_lists_without_mutation():
    few_shots_payload = json.dumps(
        [
            {
                "input": f"Read {OWN_S3_URL}",
                "output": f"Checked {NON_HTTP_REFS[0]}",
                "external": EXTERNAL_HTTP_URL,
            }
        ]
    )
    original = [
        {
            "role": "system",
            "content": f"Examples: {few_shots_payload}",
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": f"Ground truth: {OWN_GCS_URL} and {NON_HTTP_REFS[2]}",
                },
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
                },
                {
                    "type": "text",
                    "text": f"List items: [{OWN_MINIO_URL}, {NON_HTTP_REFS[4]}]",
                },
            ],
        },
    ]

    sanitized = sanitize_judge_messages(original)

    # Caller payload is not mutated in place.
    assert OWN_S3_URL in original[0]["content"]
    assert OWN_GCS_URL in original[1]["content"][0]["text"]

    # Own-storage and non-HTTP references are withheld across few_shots, GT, and lists.
    assert OWN_S3_URL not in sanitized[0]["content"]
    assert NON_HTTP_REFS[0] not in sanitized[0]["content"]
    assert EXTERNAL_HTTP_URL in sanitized[0]["content"]

    assert OWN_GCS_URL not in sanitized[1]["content"][0]["text"]
    assert NON_HTTP_REFS[2] not in sanitized[1]["content"][0]["text"]

    # Structured multimodal image block data URI is preserved intact.
    assert (
        sanitized[1]["content"][1]["image_url"]["url"]
        == "data:image/png;base64,iVBORw0KGgo="
    )

    assert OWN_MINIO_URL not in sanitized[1]["content"][2]["text"]
    assert NON_HTTP_REFS[4] not in sanitized[1]["content"][2]["text"]


def test_openai_service_retrieval_path_sanitizes_messages():
    from agentic_eval.core_evals.llm_services.openai_api import OpenAiService

    service = OpenAiService.__new__(OpenAiService)
    captured = {}

    def _fake_create(*, model, messages, **kwargs):
        captured["messages"] = messages
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(
                        content='{"result":"Pass","explanation":"ok"}', tool_calls=None
                    ),
                )
            ],
            usage=SimpleNamespace(completion_tokens=1, prompt_tokens=1, total_tokens=2),
        )

    service.openai = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
    )

    messages = [
        {
            "role": "user",
            "content": f"Context: {OWN_S3_URL} | {NON_HTTP_REFS[1]} | {EXTERNAL_HTTP_URL}",
        }
    ]
    service.chat_completion_json(messages=messages, model="gpt-4o-mini")

    sent = captured["messages"][0]["content"]
    assert OWN_S3_URL not in sent
    assert NON_HTTP_REFS[1] not in sent
    assert WITHHELD_REFERENCE_PLACEHOLDER in sent
    assert EXTERNAL_HTTP_URL in sent


def test_litellm_service_sanitizes_messages(monkeypatch):
    from agentic_eval.core_evals.llm_services import litellm_api

    captured = {}

    def _fake_completion(*, api_key, model, messages, **kwargs):
        captured["messages"] = messages
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Pass"))]
        )

    monkeypatch.setattr(litellm_api.litellm, "completion", _fake_completion)

    service = litellm_api.LitellmService.__new__(litellm_api.LitellmService)
    service._api_key = "synthetic-key"
    service.chat_completion(
        messages=[
            {"role": "user", "content": f"Doc: {OWN_MINIO_URL} {NON_HTTP_REFS[5]}"}
        ],
        model="gpt-4o-mini",
    )

    sent = captured["messages"][0]["content"]
    assert OWN_MINIO_URL not in sent
    assert NON_HTTP_REFS[5] not in sent
    assert WITHHELD_REFERENCE_PLACEHOLDER in sent


def test_llm_gateway_protect_path_sanitizes_payload_messages():
    from agentic_eval.core.llm.llm import LLM

    llm = LLM.__new__(LLM)
    llm.model_name = "protect-model"
    llm.temperature = 0.0
    llm.max_tokens = 256
    llm.api_key = None
    llm.org_id = "org-1"
    llm.GATEWAY_MAX_ATTEMPTS = 1
    llm._try_managed_ai_completion = MagicMock(return_value=None)
    llm._requires_managed_transport = MagicMock(return_value=False)

    captured = {}

    def _fake_create(**kwargs):
        captured["messages"] = kwargs["messages"]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="safe"))]
        )

    llm._gateway_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
    )

    payload = {
        "model": "protect-model",
        "messages": [
            {
                "role": "user",
                "content": f"Protect input: {OWN_S3_URL} {NON_HTTP_REFS[3]} {EXTERNAL_HTTP_URL}",
            }
        ],
    }
    llm._try_gateway_completion(payload)

    sent = captured["messages"][0]["content"]
    assert OWN_S3_URL not in sent
    assert NON_HTTP_REFS[3] not in sent
    assert WITHHELD_REFERENCE_PLACEHOLDER in sent
    assert EXTERNAL_HTTP_URL in sent


def test_agent_evaluator_client_stream_completion_sanitizes_messages(monkeypatch):
    from ee.evals.llm.agent_evaluator.context.client import EvalLLMClient
    from ee.falcon_ai.llm_client import FalconLLMClient

    captured = {}

    async def _fake_stream(self, messages, tools=None):
        captured["messages"] = messages
        yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(FalconLLMClient, "stream_completion", _fake_stream)

    client = EvalLLMClient.__new__(EvalLLMClient)
    client._compacting = True
    client.max_iterations = 1

    async def _run():
        chunks = []
        async for chunk in client.stream_completion(
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"Agent row: {OWN_GCS_URL} {NON_HTTP_REFS[0]} {EXTERNAL_HTTP_URL}",
                        }
                    ],
                }
            ]
        ):
            chunks.append(chunk)
        return chunks

    asyncio.run(_run())

    sent = captured["messages"][0]["content"][0]["text"]
    assert OWN_GCS_URL not in sent
    assert NON_HTTP_REFS[0] not in sent
    assert WITHHELD_REFERENCE_PLACEHOLDER in sent
    assert EXTERNAL_HTTP_URL in sent
