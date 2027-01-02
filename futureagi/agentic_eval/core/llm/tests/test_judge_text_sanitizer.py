"""Tests for the single choke-point judge text reference sanitizer."""

import asyncio
import json
import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_eval.core.llm.judge_text_sanitizer import (
    WITHHELD_REFERENCE_PLACEHOLDER,
    hide_credentials_in_messages,
    hide_link_credentials,
    is_withheld_judge_media_reference,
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
    assert WITHHELD_REFERENCE_PLACEHOLDER in sent  # our own storage
    assert "gs:// address, hidden from you by the platform]" in sent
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


@pytest.mark.parametrize(
    ("is_judge", "provider", "model", "told"),
    [
        (True, "openai", "gpt-4o", True),
        (True, "protect_flash", "toxicity", False),
        (True, None, "protect-model", False),
        (False, "openai", "gpt-4o", False),
    ],
)
def test_a_judge_is_told_of_a_hidden_address_and_protect_is_not(
    is_judge, provider, model, told
):
    from agentic_eval.core.llm.llm import LLM

    llm = LLM.__new__(LLM)
    llm.is_judge, llm.provider, llm.model_name = is_judge, provider, model
    llm.temperature, llm.max_tokens = 0.0, 256
    llm.api_key, llm.org_id, llm.GATEWAY_MAX_ATTEMPTS = None, "org-1", 1
    llm._requires_managed_transport = MagicMock(return_value=False)
    llm._managed_route_active = MagicMock(return_value=False)
    create = MagicMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Pass"))]
        )
    )
    llm._gateway_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    messages = [{"role": "user", "content": f"See s3://b/r.csv, {OWN_S3_URL}"}]

    llm._try_gateway_completion({"model": model, "messages": messages})

    words = "[s3:// address, hidden from you by the platform]"
    assert create.call_args.kwargs["messages"][0]["content"] == (
        f"See {words if told else WITHHELD_REFERENCE_PLACEHOLDER}, "
        f"{WITHHELD_REFERENCE_PLACEHOLDER}"
    )
    assert messages[0]["content"].startswith("See s3://b/r.csv")


def test_an_address_that_was_hidden_once_is_not_hidden_again():
    once = withhold_judge_text_references("See s3://b/r.csv, then.", say_what=True)

    assert withhold_judge_text_references(once, say_what=True) == once


@pytest.mark.parametrize(
    "unit",
    ["data:a/b;c=d", ";c=d", ";", "data:a/b;", "data:", "s3://", "file:/", "a+", "."],
)
def test_no_judged_text_keeps_a_worker_busy(unit):
    """Every judge cleans its texts here, so each search passes a text once."""
    from time import process_time

    for text in (f"data:a/b{unit * (40_000 // len(unit))} end", unit * 20_000):
        started = process_time()
        withhold_judge_text_references(text, say_what=True)
        assert process_time() - started < 1


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("See data:text/plain;charset=x;base64,c2Vj.", "See [withheld-reference]."),
        (
            "(data:image/png,a,b) data:a/b,c",
            "([withheld-reference]) [withheld-reference]",
        ),
        ("x,data:a/b;c,d!", "x,[withheld-reference]!"),
        ("data:a/b;c=d without data", "data:a/b;c=d without data"),
        ("metadata:a/b,c and data:a/b, c", "metadata:a/b,c and data:a/b, c"),
    ],
)
def test_data_uris_are_found_as_before(text, left):
    assert withhold_judge_text_references(text) == left


def shown(text):
    """``text`` with one word for each value that the platform hid."""
    return re.sub(r"hidden-by-platform-[0-9a-f]{6}", "hidden", text)


SIGNED = (
    "https://files.example.test/a.pdf?versionId=3&X-Amz-Credential=AKIA%2F2027"
    "&X-Amz-Security-Token=tok&X-Amz-Signature=5ec2e7&x=1#top"
)


@pytest.mark.parametrize(
    ("text", "read"),
    [
        (
            f"See {SIGNED}.",
            "See https://files.example.test/a.pdf?versionId=3&X-Amz-Credential=hidden"
            "&X-Amz-Security-Token=hidden&X-Amz-Signature=hidden&x=1#top.",
        ),
        ("https://ann:pa55@h.test/a", "https://hidden@h.test/a"),
        ("(https://h.test/a?w=3&sig=5ec2e7)", "(https://h.test/a?w=3&sig=hidden)"),
        (
            "https://h.test/a?token=5ec2e7&amp;w=3, next",
            "https://h.test/a?token=hidden&amp;w=3, next",
        ),
        (
            r'{"u": "https:\/\/h.test\/a?b=1\u0026access_token=5ec2e7"}',
            r'{"u": "https:\/\/h.test\/a?b=1\u0026access_token=hidden"}',
        ),
        (
            "https://p.test/?u=https%3A%2F%2Fh.test%2Fa%3Fsig%3D5ec2e7%26w%3D1",
            "https://p.test/?u=https%3A%2F%2Fh.test%2Fa%3Fsig%3Dhidden%26w%3D1",
        ),
        (
            "https://h.test/#access_token=5ec2e7&state=1",
            "https://h.test/#access_token=hidden&state=1",
        ),
        (
            "https://a.test/?sig=5ec2e7,https://b.test/?API_KEY=5ec2e7",
            "https://a.test/?sig=hidden,https://b.test/?API_KEY=hidden",
        ),
        (f"https://h.test/?key={'5ec2e7' * 3}", "https://h.test/?key=hidden"),
        (
            "https://h.test/a?private_token=5ec2e7&oauth_token=5ec2e7",
            "https://h.test/a?private_token=hidden&oauth_token=hidden",
        ),
        (
            r"https://h.test/a?b\u003d1\u0026sig\u003d5ec2e7\u0026c\u003d2",
            r"https://h.test/a?b\u003d1\u0026sig\u003dhidden\u0026c\u003d2",
        ),
        (
            "https://p.test/?u=https%3A%2F%2Fann%3Apa55%40h.test%2Fa",
            "https://p.test/?u=https%3A%2F%2Fhidden%40h.test%2Fa",
        ),
        (
            "|https://h.test/a?token=5ec2e7|ann|\n|https://h.test|ann@h.test|",
            "|https://h.test/a?token=hidden|ann|\n|https://h.test|ann@h.test|",
        ),
        ("**https://h.test/?sig=5ec2e7**", "**https://h.test/?sig=hidden**"),
    ],
)
def test_a_link_reaches_a_judge_without_what_opens_it(text, read):
    """The signature of a private file went to the model provider with every eval that
    judged the link as text."""
    once = withhold_judge_text_references(text)
    assert shown(once) == read
    assert withhold_judge_text_references(once) == once

    nested = [{"role": "user", "content": [{"type": "text", "text": text}]}]
    row = [{"role": "user", "content": {"row": [{"note": text}]}}]
    for clean in (sanitize_judge_messages, hide_credentials_in_messages):
        assert shown(clean(nested)[0]["content"][0]["text"]) == read
        assert shown(clean(row)[0]["content"]["row"][0]["note"]) == read


def test_two_links_that_differ_in_a_secret_still_read_as_two():
    """ "Is it exactly the expected link?" was asked of two texts that looked alike."""
    first, other = (
        withhold_judge_text_references(f"https://h.test/?token={value}")
        for value in ("5ec2e7", "0th3r")
    )

    assert first != other and shown(first) == shown(other)
    assert first == withhold_judge_text_references("https://h.test/?token=5ec2e7")


@pytest.mark.parametrize("scheme", ["postgres", "wss", "redis"])
def test_a_turing_judge_reads_no_login_of_another_address(scheme):
    text = hide_link_credentials(f"{scheme}://ann:pa55@db.test/x?token=5ec2e7 there")

    assert shown(text) == f"{scheme}://hidden@db.test/x?token=hidden there"


def test_the_link_by_which_a_document_is_fetched_stays_whole():
    """The PDF of a signed link could not be opened any more."""
    block = {"type": "file", "file": {"file_id": SIGNED, "note": f"{SIGNED} x"}}
    messages = [{"role": "user", "content": [block]}]

    for clean in (sanitize_judge_messages, hide_credentials_in_messages):
        sent = clean(messages)[0]["content"][0]["file"]
        assert sent["file_id"] == SIGNED and "5ec2e7" not in sent["note"]
    own = {"type": "file", "file": {"file_id": f"{OWN_S3_URL}?sig=1"}}
    sent = sanitize_judge_messages([{"role": "user", "content": [own]}])
    assert sent[0]["content"][0]["file"]["file_id"] == WITHHELD_REFERENCE_PLACEHOLDER


@pytest.mark.parametrize("sign", ["：", "？"])
def test_an_address_that_no_host_can_have_ends_no_run(sign):
    assert is_withheld_judge_media_reference(f"https://example.test{sign}") is False


@pytest.mark.parametrize(
    "unit",
    [
        "\\",
        "&sig=",
        "%3Fsig%3D",
        "://u:p@",
        r"\\u0026key",
        "%3a%2f%2f",
        "a+",
        "&a=b",
        "%253Fa%253D",
        "a.",
        "/",
    ],
)
def test_hiding_what_opens_a_link_keeps_no_worker_busy(unit):
    from time import process_time

    text = f"https://h.test/?a={unit * (40_000 // len(unit))}"

    started = process_time()
    hide_link_credentials(text)
    assert process_time() - started < 1


@pytest.mark.parametrize(
    "text",
    [
        "https://h.test/a?page=2&sort=key&page_token=7&monkey=1&sign=libra",
        "https://h.test/@ann/key=1 token=abc, write to ann@h.test?sig=1",
        "https://h.test/signature/5ec2e7?versionId=3#key",
        "key=5ec2e7&sig=5ec2e7",
        "https://h.test/a?utm_source=x&id=7&code=blue",
        "https://shop.test/item?key=red-shoes-42",
    ],
)
def test_every_other_link_stays_as_it_is(text):
    assert withhold_judge_text_references(text) == text


def test_an_attached_picture_keeps_the_link_it_is_fetched_by():
    block = {"type": "image_url", "image_url": {"url": SIGNED}}
    messages = [{"role": "user", "content": [block]}]

    assert sanitize_judge_messages(messages) == messages
    assert hide_credentials_in_messages(messages) == messages


SECRET = "s3cretVALUE0123456789abcdef"


@pytest.mark.parametrize(
    "link",
    [
        f"https://portal.test/a?{name}={SECRET}"
        for name in (
            "auth pass passcode app_secret rlkey resourcekey ocp-apim-subscription-key "
            "code authkey x-signature x-functions-key bearer session_id ticket otp "
            "client-secret download_token X-Amz-Server-Side-Encryption-Customer-Key oh"
        ).split()
    ]
    + [
        "https://files.slack.com/files-pri/T1-F1/a?t=xoxe-s3cretVALUE0123456789abcdef",
        "https://api.test/a?q=ghp_s3cretVALUE0123456789abcdef",
        "https://api.test/a?x=sk-s3cretVALUE0123456789abcdef",
        "https://api.test/a?x=eyJhbGciOiJIUzI1NiJ9.s3cretVALUE0123456789abcdef.x",
        "https://hooks.slack.com/services/T000/B000/s3cretVALUE0123456789abcdef",
        "https://discord.com/api/webhooks/123/s3cretVALUE0123456789abcdef",
        "https://api.telegram.org/bot123:s3cretVALUE0123456789abcdef/getFile",
        "https://app.test/reset-password/s3cretVALUE0123456789abcdef",
        "https://p.test/?u=https%253A%252F%252Fh.test%252Fa%253Fsig%253D" + SECRET,
        # Written without "https://", or the path alone, as in a log.
        f"files.example.test/a.png?X-Amz-Signature={SECRET}",
        f"(b.s3.amazonaws.com/a?w=1&sig={SECRET})",
        f"GET /v1/orders?api_key={SECRET}&page=2",
        f"hooks.slack.com/services/T000/B000/{SECRET}",
    ],
)
def test_no_secret_of_the_usual_services_reaches_a_judge(link):
    text = withhold_judge_text_references(f"Here it is: {link} . Have a nice day.")

    assert SECRET not in text and "hidden-by-platform-" in text
    assert text.startswith("Here it is: ") and text.endswith(" . Have a nice day.")
    assert withhold_judge_text_references(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "https://docs.test/help?key=getting-started-with-refunds",
        "https://docs.test/a?key=Getting-Started-Guide-2027",
        "https://shop.test/?code=SAVE20&session=morning&ticket=7781",
        "https://news.test/a?sign=up-for-the-newsletter-today",
        "https://jira.test/browse?project_key=ABC&account_key=ACME",
        "https://x.test/a?auth=true&pass=1&next_page_token=s3cretVALUE0123456789",
        "https://ci.test/run?pass=12&fail=3&auth=required",
        "https://dex.test/?inputToken=ETH&outputToken=USDC",
        "https://shop.test/?product=sk-ii-facial-treatment-essence",
        "https://blog.test/password-managers/1password-vs-lastpass-2024",
        "https://git.test/o/r/blob/main/src/verify/tokenV2Handler.test.ts",
        # Code that reads its key from a variable.
        "const r = await fetch(`/api/orders?token=${getToken()}&limit=5`);",
        "f'https://api.test/v1?api_key={api_key}&q={q}'",
        "https://api.test/v1?token={{token}}&key=YOUR_API_KEY",
        "1,https://shop.test/?code=SAVE20,42.50,approved",
        "官网：https://acme.test，邮箱是support@acme.test",
        "https://youtu.be/abc?si=AbCdEf123456&t=90",
        "https://app.test/reset-password/how-to-reset-a-password",
        "Did you use token=abc? Write to ann@h.test?sig=1 or a.b?token=c",
        "What is 2+2?code=7 and is it right? yes.sig=1",
    ],
)
def test_what_only_looks_a_little_like_a_secret_stays(text):
    assert withhold_judge_text_references(text) == text


@pytest.mark.parametrize(
    ("text", "read"),
    [
        (
            "1,https://shop.test/?token=ABKk5ec2e7,42.50,approved",
            "1,https://shop.test/?token=hidden,42.50,approved",
        ),
        (
            "GET url=https://a.test/x?token=5ec2e7K,status=500,error=timeout",
            "GET url=https://a.test/x?token=hidden,status=500,error=timeout",
        ),
        (
            "重置密码：https://shop.test/?token=5ec2e7，链接今天有效。",
            "重置密码：https://shop.test/?token=hidden，链接今天有效。",
        ),
        ("[r](/files/a.pdf?token=5ec2e7K)", "[r](/files/a.pdf?token=hidden)"),
    ],
)
def test_what_stands_behind_a_secret_stays(text, read):
    """The amount and the status of a CSV row were gone with the token before them."""
    assert shown(withhold_judge_text_references(text)) == read
