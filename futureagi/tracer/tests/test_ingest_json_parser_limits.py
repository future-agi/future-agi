"""Regression tests for OTLP/HTTP JSON and Langfuse ingestion parser limits.

Verifies that:
- The OTLP/HTTP JSON view uses ``IngestSafeJSONParser`` with at least a 16 MiB
  cap (matching ``DEV_API_PROXY_OTLP_MAX_BODY_SIZE`` / ``FI_OTLP_MAX_BODY_MIB``),
  so 10-16 MiB trace batches are accepted instead of failing with non-retryable
  400 errors. The Langfuse ingestion view uses ``LangfuseSafeJSONParser``, whose
  cap is 150 MiB.
- Payloads above the parser's cap, deep-nesting bombs, byte-transform charsets,
  and non-strict JSON constants (``NaN`` / ``Infinity``) are rejected with 400
  ``ParseError``.
- An 11 MiB JSON request passes through view parsing on ``OTLPTraceHTTPView``,
  and an 11 MiB and a 17 MiB one through the Django middleware stack and view
  parsing on ``LangfuseIngestionView``.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import Client, override_settings
from rest_framework.exceptions import ParseError
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from tfc.utils.drf_hardening import DEFAULT_MAX_JSON_DEPTH, SafeJSONParser
from tracer.utils.parsers import (
    INGEST_MAX_JSON_BODY_BYTES,
    IngestSafeJSONParser,
    LangfuseSafeJSONParser,
)
from tracer.views.http_otlp import OTLPTraceHTTPView
from tracer.views.langfuse_ingestion import LangfuseIngestionView

ELEVEN_MIB = 11 * 1024 * 1024
SIXTEEN_MIB = 16 * 1024 * 1024


def _json_payload_of_size(target_bytes: int, key: str = "blob") -> bytes:
    prefix = f'{{"{key}":"'.encode("ascii")
    suffix = b'"}'
    pad_len = max(0, target_bytes - len(prefix) - len(suffix))
    return prefix + (b"a" * pad_len) + suffix


def test_ingest_views_use_ingest_safe_json_parser() -> None:
    assert IngestSafeJSONParser in OTLPTraceHTTPView.parser_classes
    assert LangfuseSafeJSONParser in LangfuseIngestionView.parser_classes
    assert INGEST_MAX_JSON_BODY_BYTES >= SIXTEEN_MIB


@override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1024)
def test_langfuse_parser_refuses_a_batch_over_its_cap(monkeypatch) -> None:
    monkeypatch.setattr("tracer.utils.parsers.LANGFUSE_MAX_JSON_BODY_BYTES", 2048)
    with pytest.raises(ParseError, match="exceeds maximum allowed size"):
        LangfuseSafeJSONParser().parse(
            io.BytesIO(_json_payload_of_size(4096)), media_type="application/json"
        )


@override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=10 * 1024 * 1024)
def test_ingest_parser_accepts_11_mib_batch_over_default_10_mib_cap() -> None:
    payload = _json_payload_of_size(ELEVEN_MIB)
    assert len(payload) == ELEVEN_MIB

    # Default SafeJSONParser stays bounded by DATA_UPLOAD_MAX_MEMORY_SIZE (10 MiB).
    with pytest.raises(ParseError, match="exceeds maximum allowed size"):
        SafeJSONParser().parse(io.BytesIO(payload), media_type="application/json")

    # Ingestion parser accepts 10-16 MiB batches cleanly.
    parsed = IngestSafeJSONParser().parse(
        io.BytesIO(payload), media_type="application/json"
    )
    assert isinstance(parsed, dict)
    assert len(parsed["blob"]) == ELEVEN_MIB - len('{"blob":""}')


@override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=10 * 1024 * 1024)
def test_ingest_parser_rejects_payload_above_16_mib_cap() -> None:
    oversized = _json_payload_of_size(SIXTEEN_MIB + 128)
    with pytest.raises(ParseError, match="exceeds maximum allowed size"):
        IngestSafeJSONParser().parse(
            io.BytesIO(oversized), media_type="application/json"
        )


def test_ingest_parser_rejects_deep_nesting_bomb_as_parse_error() -> None:
    deep = (b"[" * 2500) + (b"]" * 2500)
    with pytest.raises(ParseError, match="nesting is too deep"):
        IngestSafeJSONParser().parse(io.BytesIO(deep), media_type="application/json")


def test_parsers_enforce_explicit_nesting_depth_cap_for_arrays_and_objects() -> None:
    at_limit_array = (b"[" * DEFAULT_MAX_JSON_DEPTH) + (b"]" * DEFAULT_MAX_JSON_DEPTH)
    over_limit_array = (b"[" * (DEFAULT_MAX_JSON_DEPTH + 1)) + (
        b"]" * (DEFAULT_MAX_JSON_DEPTH + 1)
    )
    over_limit_object = (
        (b'{"a":' * (DEFAULT_MAX_JSON_DEPTH + 1))
        + b"1"
        + (b"}" * (DEFAULT_MAX_JSON_DEPTH + 1))
    )
    extreme_bomb = (b"[" * 20_000) + (b"]" * 20_000)

    for parser_cls in (SafeJSONParser, IngestSafeJSONParser):
        parser = parser_cls()
        assert isinstance(
            parser.parse(io.BytesIO(at_limit_array), media_type="application/json"),
            list,
        )
        for bad_payload in (over_limit_array, over_limit_object, extreme_bomb):
            with pytest.raises(ParseError, match="nesting is too deep"):
                parser.parse(io.BytesIO(bad_payload), media_type="application/json")


def test_parsers_reject_unsafe_charsets_and_non_strict_json_constants() -> None:
    for parser_cls in (SafeJSONParser, IngestSafeJSONParser):
        parser = parser_cls()
        with pytest.raises(ParseError, match="Unsupported JSON charset"):
            parser.parse(
                io.BytesIO(b'{"ok": true}'),
                media_type="application/json; charset=unicode_escape",
            )
        for bad_body in (b'{"v": NaN}', b'{"v": Infinity}', b'{"v": -Infinity}'):
            with pytest.raises(ParseError, match="JSON parse error"):
                parser.parse(io.BytesIO(bad_body), media_type="application/json")


class _StubAuth:
    def authenticate(self, request):
        user = SimpleNamespace(
            id="user-1",
            is_authenticated=True,
            organization=SimpleNamespace(id="org-1"),
        )
        request.organization = user.organization
        request.workspace = None
        return (user, None)

    def authenticate_header(self, request):
        return "Api-Key"


@override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=10 * 1024 * 1024)
def test_otlp_http_view_accepts_11_mib_json_batch() -> None:
    # Build an 11 MiB OTLP/HTTP JSON payload (between 10 MiB Django default and
    # 16 MiB proxy cap) and verify OTLPTraceHTTPView parses and accepts it.
    prefix = b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"name":"'
    suffix = b'"}]}]}]}'
    body = prefix + (b"x" * (ELEVEN_MIB - len(prefix) - len(suffix))) + suffix
    assert len(body) == ELEVEN_MIB

    factory = APIRequestFactory()
    request = factory.post(
        "/v1/traces",
        data=body,
        content_type="application/json",
    )

    with (
        mock.patch.object(OTLPTraceHTTPView, "authentication_classes", [_StubAuth]),
        mock.patch(
            "tracer.views.http_otlp.payload_storage.store",
            return_value="payload-key-11m",
        ) as mock_store,
        mock.patch(
            "tracer.views.http_otlp.bulk_create_observation_span_task.apply_async"
        ) as mock_apply_async,
        mock.patch(
            "tracer.utils.gateway_zdr.strip_gateway_spans_from_otlp_payload",
            side_effect=lambda data, org_id: (data, 1, 0),
        ),
    ):
        response = OTLPTraceHTTPView.as_view()(request)

    assert response.status_code == 200, getattr(response, "data", response.content)
    mock_store.assert_called_once()
    mock_apply_async.assert_called_once()


@override_settings(
    DATA_UPLOAD_MAX_MEMORY_SIZE=10 * 1024 * 1024,
    ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"],
)
@pytest.mark.parametrize("size", [ELEVEN_MIB, SIXTEEN_MIB + 1024 * 1024])
def test_langfuse_ingestion_accepts_large_json_through_django_middleware(
    size: int,
) -> None:
    # Send a large Langfuse ingestion batch through Django's full middleware
    # stack to verify neither middleware nor parser rejects it with 400/413.
    prefix = b'{"batch":[{"id":"evt-1","type":"trace-create","timestamp":"2026-01-01T00:00:00Z","body":{"id":"t1","name":"'
    suffix = b'"}}]}'
    body = prefix + (b"y" * (size - len(prefix) - len(suffix))) + suffix
    assert len(body) == size

    client = Client()
    with (
        mock.patch.object(LangfuseIngestionView, "authentication_classes", [_StubAuth]),
        mock.patch.object(
            LangfuseIngestionView,
            "post",
            side_effect=lambda request, *a, **kw: Response(
                {"count": len(request.data["batch"])}, status=207
            ),
        ),
    ):
        response = client.post(
            "/api/public/ingestion",
            data=body,
            content_type="application/json",
        )

    assert response.status_code == 207, response.content[:200]
    assert response.json() == {"count": 1}
