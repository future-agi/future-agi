import json
from typing import Any

from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from rest_framework import renderers
from rest_framework.exceptions import ParseError
from rest_framework.parsers import BaseParser
from rest_framework.settings import api_settings

from tfc.utils.drf_hardening import (
    SafeJSONParser as JSONParser,
)
from tfc.utils.drf_hardening import (
    _max_json_body_bytes,
    parse_safe_json_stream,
)


def deserialize_trace_payload(
    payload_bytes: bytes, payload_format: str = "json"
) -> dict[str, Any]:
    """Deserialize raw trace payload bytes into a request data dict.

    Args:
        payload_bytes: Raw bytes of the trace payload.
        payload_format: Either ``"protobuf"`` or ``"json"``.

    Returns:
        Parsed request data dictionary.
    """
    if payload_format == "protobuf":
        proto_request = ExportTraceServiceRequest()
        proto_request.ParseFromString(payload_bytes)
        return MessageToDict(proto_request, preserving_proto_field_name=True)
    elif payload_format == "json":
        return json.loads(payload_bytes.decode("utf-8"))
    else:
        raise ValueError(f"Invalid payload format: {payload_format}")


class ProtobufParser(BaseParser):
    """
    Parses incoming OTLP Protobuf (binary) requests.
    """

    media_type = "application/x-protobuf"

    def parse(self, stream, media_type=None, parser_context=None):
        try:
            data = stream.read()
            if not data:
                raise ParseError("Empty protobuf data")

            request_proto = ExportTraceServiceRequest()
            request_proto.ParseFromString(data)
            # Convert to dict so it can be JSON serialized
            return MessageToDict(request_proto, preserving_proto_field_name=True)
        except Exception as e:
            raise ParseError(f"Failed to parse Protobuf data: {e}")  # noqa: B904


class NestingSafeJSONParser(JSONParser):
    """DRF's JSON parser, with too-deeply nested bodies reported as a 400.

    The C JSON decoder raises RecursionError, not ValueError, once nesting
    exceeds the interpreter's recursion guard, so DRF's JSONParser lets it
    escape as an unhandled 500. Such a body is client input DRF cannot parse.
    """

    def parse(self, stream, media_type=None, parser_context=None):
        try:
            return super().parse(stream, media_type, parser_context)
        except RecursionError as exc:
            raise ParseError("JSON parse error - nesting is too deep") from exc


# Match DEV_API_PROXY_OTLP_MAX_BODY_SIZE (16m default) and fi-collector
# FI_OTLP_MAX_BODY_MIB (16 MiB default) so 10-16 MiB trace batches are not
# rejected with non-retryable 400s.
INGEST_MAX_JSON_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB


class IngestSafeJSONParser(BaseParser):
    """Nesting- and charset-hardened JSON parser sized for trace ingestion.

    Inherits directly from ``BaseParser`` rather than DRF's ``JSONParser`` so
    DRF 3.18+ streams the raw body directly instead of loading ``request.body``
    (which enforces Django's 10 MiB ``DATA_UPLOAD_MAX_MEMORY_SIZE`` before the
    parser runs). Enforces strict UTF-8/ASCII charsets, strict JSON constants,
    deep-nesting protection, and a hard read cap of at least
    ``INGEST_MAX_JSON_BODY_BYTES`` (16 MiB) or ``DATA_UPLOAD_MAX_MEMORY_SIZE``
    when configured higher.
    """

    media_type = "application/json"
    renderer_class = renderers.JSONRenderer
    strict = api_settings.STRICT_JSON

    def get_max_body_bytes(self) -> int:
        return max(INGEST_MAX_JSON_BODY_BYTES, _max_json_body_bytes())

    def parse(self, stream, media_type=None, parser_context=None):
        try:
            return parse_safe_json_stream(
                stream,
                media_type=media_type,
                max_bytes=self.get_max_body_bytes(),
                strict=bool(self.strict),
            )
        except RecursionError as exc:
            raise ParseError("JSON parse error - nesting is too deep") from exc


# Evaluation inputs may carry audio, images and documents inline as base64. A
# document read from a URL may be 100 MiB (tfc.utils.storage), which is 134 MiB in
# base64; the same document sent inline fits too.
EVAL_MAX_JSON_BODY_BYTES = 150 * 1024 * 1024  # 150 MiB


class EvalSafeJSONParser(IngestSafeJSONParser):
    """``IngestSafeJSONParser`` sized for SDK evaluation requests."""

    def get_max_body_bytes(self) -> int:
        return max(EVAL_MAX_JSON_BODY_BYTES, _max_json_body_bytes())


# A Langfuse importer decides itself how many events it puts in one batch, and
# an event may carry inline media.
LANGFUSE_MAX_JSON_BODY_BYTES = 150 * 1024 * 1024  # 150 MiB


class LangfuseSafeJSONParser(IngestSafeJSONParser):
    """``IngestSafeJSONParser`` sized for Langfuse ingestion batches."""

    def get_max_body_bytes(self) -> int:
        return max(LANGFUSE_MAX_JSON_BODY_BYTES, _max_json_body_bytes())
