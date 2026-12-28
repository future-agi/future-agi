"""JSON-RPC 2.0 serializers and envelope helpers for the Read-Only Env Hub MCP API."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField

__all__ = [
    "DEFAULT_PROTOCOL_VERSION",
    "JSONRPC_INTERNAL_ERROR",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_PARSE_ERROR",
    "JSONRPC_RATE_LIMITED",
    "JSONRPC_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "JsonRpcEnvelope",
    "JsonRpcErrorResponseSerializer",
    "JsonRpcErrorSerializer",
    "JsonRpcProtocolError",
    "JsonRpcRequestSerializer",
    "JsonRpcResponseSerializer",
    "JsonRpcResultSerializer",
    "build_jsonrpc_error",
    "build_jsonrpc_result",
    "negotiate_protocol_version",
    "parse_jsonrpc_body",
]

JSONRPC_VERSION: Final[str] = "2.0"

JSONRPC_PARSE_ERROR: Final[int] = -32700
JSONRPC_INVALID_REQUEST: Final[int] = -32600
JSONRPC_METHOD_NOT_FOUND: Final[int] = -32601
JSONRPC_INVALID_PARAMS: Final[int] = -32602
JSONRPC_INTERNAL_ERROR: Final[int] = -32603
JSONRPC_RATE_LIMITED: Final[int] = -32000

SUPPORTED_PROTOCOL_VERSIONS: Final[tuple[str, ...]] = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION: Final[str] = "2025-06-18"


class JsonRpcProtocolError(Exception):
    """Protocol-level JSON-RPC 2.0 error returned as a JSON-RPC error object."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        http_status: int = 400,
        request_id: Any = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.request_id = request_id
        self.data = dict(data) if data is not None else None


@dataclass(frozen=True)
class JsonRpcEnvelope:
    method: str
    params: dict[str, Any]
    request_id: Any
    is_notification: bool


def _is_valid_jsonrpc_id(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int))


def parse_jsonrpc_body(raw_body: bytes) -> JsonRpcEnvelope:
    """Decode and strictly validate a single JSON-RPC 2.0 request/notification."""
    try:
        decoded = raw_body.decode("utf-8")
        payload = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JsonRpcProtocolError(
            JSONRPC_PARSE_ERROR,
            "Parse error: request body must be valid UTF-8 JSON.",
            http_status=400,
        ) from exc

    if isinstance(payload, list):
        raise JsonRpcProtocolError(
            JSONRPC_INVALID_REQUEST,
            "Invalid request: JSON-RPC batch requests are not supported.",
            http_status=400,
        )

    if not isinstance(payload, Mapping):
        raise JsonRpcProtocolError(
            JSONRPC_INVALID_REQUEST,
            "Invalid request: JSON-RPC payload must be an object.",
            http_status=400,
        )

    if payload.get("jsonrpc") != JSONRPC_VERSION:
        raise JsonRpcProtocolError(
            JSONRPC_INVALID_REQUEST,
            "Invalid request: 'jsonrpc' must be '2.0'.",
            http_status=400,
        )

    has_id = "id" in payload
    request_id = payload.get("id") if has_id else None
    if has_id and not _is_valid_jsonrpc_id(request_id):
        raise JsonRpcProtocolError(
            JSONRPC_INVALID_REQUEST,
            "Invalid request: 'id' must be a string, integer, or null.",
            http_status=400,
        )

    method = payload.get("method")
    if not isinstance(method, str) or not method:
        raise JsonRpcProtocolError(
            JSONRPC_INVALID_REQUEST,
            "Invalid request: 'method' must be a non-empty string.",
            http_status=400,
            request_id=request_id if has_id else None,
        )

    raw_params = payload.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, Mapping):
        params = dict(raw_params)
    else:
        raise JsonRpcProtocolError(
            JSONRPC_INVALID_PARAMS,
            "Invalid params: 'params' must be a JSON object.",
            http_status=200,
            request_id=request_id if has_id else None,
        )

    return JsonRpcEnvelope(
        method=method,
        params=params,
        request_id=request_id,
        is_notification=not has_id,
    )


def negotiate_protocol_version(requested: Any) -> str:
    """Negotiate the MCP protocol version for `initialize`."""
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def build_jsonrpc_result(
    request_id: Any,
    result: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response object."""
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "result": dict(result),
    }


def build_jsonrpc_error(
    request_id: Any,
    code: int,
    message: str,
    *,
    data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response object."""
    error: dict[str, Any] = {
        "code": code,
        "message": message,
    }
    if data is not None:
        error["data"] = dict(data)
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": error,
    }


class JsonRpcErrorSerializer(serializers.Serializer):
    code = serializers.IntegerField()
    message = serializers.CharField()
    data = JsonValueField(required=False)


class JsonRpcRequestSerializer(serializers.Serializer):
    jsonrpc = serializers.ChoiceField(choices=[JSONRPC_VERSION])
    id = JsonValueField(required=False, allow_null=True)
    method = serializers.CharField()
    params = serializers.DictField(child=JsonValueField(), required=False)


class JsonRpcResultSerializer(serializers.Serializer):
    """Typed MCP JSON-RPC 2.0 result payload (initialize, ping, tools/list, tools/call)."""

    protocolVersion = serializers.CharField(required=False)
    capabilities = serializers.DictField(child=JsonValueField(), required=False)
    serverInfo = serializers.DictField(child=JsonValueField(), required=False)
    instructions = serializers.CharField(required=False, allow_blank=True)
    tools = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()), required=False
    )
    content = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()), required=False
    )
    structuredContent = serializers.DictField(child=JsonValueField(), required=False)
    isError = serializers.BooleanField(required=False)


class JsonRpcResponseSerializer(serializers.Serializer):
    jsonrpc = serializers.ChoiceField(choices=[JSONRPC_VERSION])
    id = JsonValueField(allow_null=True)
    result = JsonRpcResultSerializer(required=False)
    error = JsonRpcErrorSerializer(required=False)


class JsonRpcErrorResponseSerializer(serializers.Serializer):
    jsonrpc = serializers.ChoiceField(choices=[JSONRPC_VERSION])
    id = JsonValueField(allow_null=True)
    error = JsonRpcErrorSerializer()
