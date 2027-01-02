"""Tests for the single choke-point judge text reference sanitizer."""

import asyncio
import json
import time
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


def test_withhold_judge_text_references_matches_dot_and_escape_glued_own_buckets():
    dot_glued = "Listen.futureagi.s3.us-east-2.amazonaws.com/recordings/call-1.wav now."
    cleaned_dot = withhold_judge_text_references(dot_glued)
    assert "futureagi.s3.us-east-2.amazonaws.com" not in cleaned_dot
    assert cleaned_dot == f"Listen.{WITHHELD_REFERENCE_PLACEHOLDER} now."

    esc_glued = r"\xfutureagi.s3.amazonaws.com/recordings/call-2.wav"
    cleaned_esc = withhold_judge_text_references(esc_glued)
    assert "futureagi.s3.amazonaws.com" not in cleaned_esc
    assert WITHHELD_REFERENCE_PLACEHOLDER in cleaned_esc

    gcs_glued = "See.storage.googleapis.com/futureagi/recordings/call-3.wav."
    cleaned_gcs = withhold_judge_text_references(gcs_glued)
    assert "storage.googleapis.com/futureagi" not in cleaned_gcs
    assert cleaned_gcs == f"See.{WITHHELD_REFERENCE_PLACEHOLDER}."


def test_withhold_judge_text_references_keeps_distinct_hyphen_or_alnum_prefixed_buckets():
    other_hyphen = "my-futureagi.s3.amazonaws.com/public/doc.pdf"
    other_alnum = "otherfutureagi.s3.amazonaws.com/public/doc.pdf"
    assert withhold_judge_text_references(other_hyphen) == other_hyphen
    assert withhold_judge_text_references(other_alnum) == other_alnum


def test_eval_orchestrator_build_multimodal_content_withholds_own_storage_media():
    from ee.agenthub.eval_orchestrator.orchestrator import EvalOrchestrator

    media = [
        {"type": "image", "url": OWN_S3_URL},
        {"type": "audio", "url": OWN_GCS_URL},
        {"type": "pdf", "url": OWN_MINIO_URL},
        {"type": "image", "url": "s3://futureagi/tempcust/org-1/img.png"},
        {"type": "image", "url": EXTERNAL_HTTP_URL},
    ]
    blocks = EvalOrchestrator._build_multimodal_content(
        f"Check {OWN_S3_URL} and {EXTERNAL_HTTP_URL}",
        media,
    )

    serialized = json.dumps(blocks)
    assert OWN_S3_URL not in serialized
    assert OWN_GCS_URL not in serialized
    assert OWN_MINIO_URL not in serialized
    assert "s3://futureagi/tempcust/org-1/img.png" not in serialized
    assert EXTERNAL_HTTP_URL in serialized
    # External image remains an image_url block; own-storage/non-HTTP entries are withheld text.
    image_blocks = [b for b in blocks if b.get("type") == "image_url"]
    assert image_blocks == [
        {"type": "image_url", "image_url": {"url": EXTERNAL_HTTP_URL}}
    ]
    file_blocks = [b for b in blocks if b.get("type") == "file"]
    assert file_blocks == []
    withheld_blocks = [
        b
        for b in blocks
        if b.get("type") == "text" and b.get("text") == WITHHELD_REFERENCE_PLACEHOLDER
    ]
    assert len(withheld_blocks) == 4


PDF = "JVBERi0xLjQKZGF0YTphcHBsaWNhdGlvbi9wZGY="


def _judge_media_blocks():
    """What the evaluators build for a row's own media, per kind."""
    from agentic_eval.core.utils.llm_payloads import build_pdf_content
    from ee.evals.llm.agent_evaluator.evaluator import _openai_media_block

    return {
        "agent judge, image": _openai_media_block("image", "image/png", PDF),
        "agent judge, audio": _openai_media_block("audio", "audio/mpeg", PDF),
        "agent judge, PDF": _openai_media_block("pdf", "application/pdf", PDF),
        **{
            f"PDF for {provider}": build_pdf_content(
                provider=provider, pdf_input=b"%PDF-1.4"
            )
            for provider in ("openai", "anthropic", "aws_bedrock_anthropic")
        },
    }


@pytest.mark.parametrize(
    "kind",
    [
        "agent judge, image",
        "agent judge, audio",
        "agent judge, PDF",
        "PDF for openai",
        "PDF for anthropic",
        "PDF for aws_bedrock_anthropic",
    ],
)
def test_the_media_of_a_row_reaches_the_judge_as_it_is(kind):
    block = _judge_media_blocks()[kind]
    messages = [{"role": "user", "content": [{"type": "text", "text": "Read"}, block]}]
    assert sanitize_judge_messages(messages)[0]["content"][1] == block


@pytest.mark.parametrize("ref", _all_disallowed_refs())
def test_a_file_that_is_only_a_reference_stays_withheld(ref):
    # A data URI is a reference only outside of `file_data`.
    block = {"type": "file", "file": {"file_id": ref, "filename": f"from {ref}"}}
    if not ref.startswith("data:"):
        block["file"]["file_data"] = ref
    (sent,) = sanitize_judge_messages([{"role": "user", "content": [block]}])[0][
        "content"
    ]
    assert ref not in json.dumps(sent)
    assert sent["file"]["file_id"] == WITHHELD_REFERENCE_PLACEHOLDER
    assert block["file"]["file_id"] == ref


@pytest.mark.parametrize(
    "form",
    [
        "data:text/plain,{}",
        "data:application/pdf,{}",
        "data:application/pdf;base64,JVBERi0= {}",
        "data:application/pdf;base64;{},JVBERi0=",
        "{} data:application/pdf;base64,JVBERi0=",
    ],
)
@pytest.mark.parametrize("ref", [OWN_S3_URL, OWN_GCS_URL, "s3://futureagi/a.pdf"])
def test_an_address_inside_of_the_file_data_stays_withheld(form, ref):
    block = {"type": "file", "file": {"file_data": form.format(ref)}}
    sent = sanitize_judge_messages([{"role": "user", "content": [block]}])
    assert ref not in json.dumps(sent)


def test_a_large_pdf_is_let_through_quickly():
    data = "data:application/pdf;name=a.pdf;base64," + "QUJD" * 5_000_000
    block = {"type": "file", "file": {"filename": "a.pdf", "file_data": data}}
    start = time.perf_counter()
    (message,) = sanitize_judge_messages([{"role": "user", "content": [block]}])
    assert time.perf_counter() - start < 5
    assert message["content"] == [block]


def test_a_pdf_link_of_somebody_else_stays():
    block = {"type": "file", "file": {"file_id": f"{EXTERNAL_HTTP_URL}.pdf"}}
    messages = [{"role": "user", "content": [block]}]
    assert sanitize_judge_messages(messages) == messages


def test_a_long_unterminated_data_uri_is_rejected_quickly():
    # A parameter list with no comma used to backtrack at every semicolon.
    text = "before data:image/png" + ";a" * 28 + " after"
    start = time.perf_counter()
    cleaned = withhold_judge_text_references(
        text, own_storage_predicate=lambda _url: False
    )
    assert time.perf_counter() - start < 0.5
    assert cleaned == text
