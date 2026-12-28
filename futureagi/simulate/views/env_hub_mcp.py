"""Stateless Streamable HTTP JSON-RPC 2.0 view for the Read-Only Env Hub MCP server."""

from __future__ import annotations

import json
import math
from typing import Any, Final, NoReturn
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.http import HttpResponse
from rest_framework import status
from rest_framework.exceptions import NotAcceptable, Throttled
from rest_framework.parsers import BaseParser
from rest_framework.request import Request

from simulate.serializers.env_hub_mcp import (
    JSONRPC_INTERNAL_ERROR,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_RATE_LIMITED,
    SUPPORTED_PROTOCOL_VERSIONS,
    JsonRpcEnvelope,
    JsonRpcErrorResponseSerializer,
    JsonRpcProtocolError,
    JsonRpcRequestSerializer,
    JsonRpcResponseSerializer,
    build_jsonrpc_error,
    build_jsonrpc_result,
    negotiate_protocol_version,
    parse_jsonrpc_body,
)
from simulate.services.env_hub_mcp.contracts import (
    MCP_MAX_BODY_BYTES,
    MCP_PROTOCOL_SERVER_NAME,
)
from simulate.services.env_hub_mcp.throttles import HubMcpAnonThrottle
from simulate.services.env_hub_mcp.tools import (
    InvalidParamsError,
    execute_tool_call,
    list_mcp_tools,
)
from simulate.views.env_hub import EnvHubPublicAPIView
from tfc.utils.api_contracts import validated_request

__all__ = [
    "MCP_SERVER_INSTRUCTIONS",
    "MCP_SERVER_VERSION",
    "HubMcpView",
]

logger = structlog.get_logger(__name__)

MCP_SERVER_VERSION: Final[str] = "1.0.0"
MCP_SERVER_INSTRUCTIONS: Final[str] = (
    "Read-only Future AGI Environment Hub MCP server. "
    "Use these tools to search public RL environments, inspect train-split "
    "task cards, inspect public files in certified sealed environment archives, "
    "and generate trainer quickstart instructions."
)

_DEFAULT_ALLOWED_ORIGINS: Final[frozenset[str]] = frozenset(
    {
        "https://futureagi.com",
        "https://www.futureagi.com",
        "https://app.futureagi.com",
    }
)
_DEBUG_LOCAL_HOSTNAMES: Final[frozenset[str]] = frozenset(
    {
        "localhost",
        "127.0.0.1",
    }
)
_CACHE_CONTROL_NO_STORE: Final[str] = "no-store"


def _normalize_origin(raw_origin: str) -> str | None:
    cleaned = raw_origin.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or not parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _allowed_origins() -> frozenset[str]:
    allowed = set(_DEFAULT_ALLOWED_ORIGINS)

    configured = getattr(settings, "ENV_HUB_MCP_ALLOWED_ORIGINS", ())
    if isinstance(configured, str):
        candidates = [item.strip() for item in configured.split(",") if item.strip()]
    else:
        candidates = list(configured or ())

    for candidate in candidates:
        if isinstance(candidate, str):
            normalized = _normalize_origin(candidate)
            if normalized is not None:
                allowed.add(normalized)
    return frozenset(allowed)


def _is_debug_local_origin(normalized_origin: str) -> bool:
    if not getattr(settings, "DEBUG", False):
        return False
    try:
        parsed = urlsplit(normalized_origin)
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "http"
        and parsed.hostname in _DEBUG_LOCAL_HOSTNAMES
    )


def _is_origin_allowed(request: Request) -> bool:
    raw_origin = request.headers.get("Origin")
    if raw_origin is None:
        return True
    normalized = _normalize_origin(raw_origin)
    if normalized is None:
        return False
    if normalized in _allowed_origins():
        return True
    return _is_debug_local_origin(normalized)


def _accept_header_allows_json(raw_accept: str | None) -> bool:
    if raw_accept is None or not raw_accept.strip():
        return True
    for raw_part in raw_accept.split(","):
        segments = [seg.strip() for seg in raw_part.split(";") if seg.strip()]
        if not segments:
            continue
        media_type = segments[0].lower()
        q_value = 1.0
        for param in segments[1:]:
            if "=" not in param:
                continue
            key, val = param.split("=", 1)
            if key.strip().lower() == "q":
                try:
                    q_value = float(val.strip())
                except ValueError:
                    q_value = 0.0
        if q_value > 0.0 and media_type in ("application/json", "*/*"):
            return True
    return False


def _json_http_response(
    payload: dict[str, Any],
    *,
    status_code: int = status.HTTP_200_OK,
    extra_headers: dict[str, str] | None = None,
) -> HttpResponse:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    response = HttpResponse(
        body,
        status=status_code,
        content_type="application/json",
    )
    response["Cache-Control"] = _CACHE_CONTROL_NO_STORE
    if extra_headers:
        for header_name, header_value in extra_headers.items():
            response[header_name] = header_value
    return response


def _empty_accepted_response() -> HttpResponse:
    response = HttpResponse(b"", status=status.HTTP_202_ACCEPTED)
    response["Cache-Control"] = _CACHE_CONTROL_NO_STORE
    return response


class _HubMcpThrottled(Throttled):
    """Internal Throttled subclass carrying wait seconds for JSON-RPC 429 formatting."""


class _RawMcpParser(BaseParser):
    """No-op DRF parser so `@validated_request` never triggers 415 before JSON-RPC checks."""

    media_type = "*/*"

    def parse(self, stream: Any, media_type: Any = None, parser_context: Any = None) -> dict[str, Any]:
        return {}


class HubMcpView(EnvHubPublicAPIView):
    """Stateless read-only MCP endpoint at `/simulate/api/hub/public/mcp/`."""

    parser_classes: list[Any] = [_RawMcpParser]
    throttle_classes = [HubMcpAnonThrottle]
    http_method_names = ["post", "options"]

    def throttled(self, request: Request, wait: float | None) -> NoReturn:
        raise _HubMcpThrottled(wait=wait)

    def handle_exception(self, exc: Exception) -> HttpResponse:
        if isinstance(exc, Throttled):
            retry_after = (
                max(1, math.ceil(exc.wait)) if exc.wait is not None else 60
            )
            return _json_http_response(
                build_jsonrpc_error(
                    None,
                    JSONRPC_RATE_LIMITED,
                    "Rate limit exceeded.",
                    data={"retry_after": retry_after},
                ),
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                extra_headers={"Retry-After": str(retry_after)},
            )
        if isinstance(exc, NotAcceptable):
            return _json_http_response(
                build_jsonrpc_error(
                    None,
                    JSONRPC_INVALID_REQUEST,
                    "Not acceptable: Accept header must allow application/json.",
                ),
                status_code=status.HTTP_406_NOT_ACCEPTABLE,
            )
        return super().handle_exception(exc)

    def http_method_not_allowed(
        self, request: Request, *args: Any, **kwargs: Any
    ) -> HttpResponse:
        return _json_http_response(
            build_jsonrpc_error(
                None,
                JSONRPC_INVALID_REQUEST,
                "Method not allowed. Use POST.",
            ),
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            extra_headers={"Allow": "POST"},
        )

    def finalize_response(
        self, request: Request, response: Any, *args: Any, **kwargs: Any
    ) -> Any:
        finalized = super().finalize_response(request, response, *args, **kwargs)
        if getattr(finalized, "status_code", None) == status.HTTP_405_METHOD_NOT_ALLOWED:
            finalized["Allow"] = "POST"
        return finalized

    def get(self, request: Request) -> HttpResponse:
        return _json_http_response(
            build_jsonrpc_error(
                None,
                JSONRPC_INVALID_REQUEST,
                "Method not allowed. Use POST.",
            ),
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            extra_headers={"Allow": "POST"},
        )

    def delete(self, request: Request) -> HttpResponse:
        return _json_http_response(
            build_jsonrpc_error(
                None,
                JSONRPC_INVALID_REQUEST,
                "Method not allowed. Use POST.",
            ),
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            extra_headers={"Allow": "POST"},
        )

    def options(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        response = HttpResponse(b"", status=status.HTTP_204_NO_CONTENT)
        response["Allow"] = "POST, OPTIONS"
        response["Cache-Control"] = _CACHE_CONTROL_NO_STORE
        return response

    @validated_request(
        security=[],
        request_body=JsonRpcRequestSerializer,
        responses={
            200: JsonRpcResponseSerializer,
            202: "JSON-RPC notification accepted",
            400: JsonRpcErrorResponseSerializer,
            403: JsonRpcErrorResponseSerializer,
            405: JsonRpcErrorResponseSerializer,
            406: JsonRpcErrorResponseSerializer,
            413: JsonRpcErrorResponseSerializer,
            429: JsonRpcErrorResponseSerializer,
        },
    )
    def post(self, request: Request) -> HttpResponse:
        # 1. DNS-rebinding protection via strict Origin allowlist.
        if not _is_origin_allowed(request):
            return _json_http_response(
                build_jsonrpc_error(
                    None,
                    JSONRPC_INVALID_REQUEST,
                    "Forbidden origin.",
                ),
                status_code=status.HTTP_403_FORBIDDEN,
            )

        # 2. MCP-Protocol-Version header check when present.
        protocol_header = request.headers.get("MCP-Protocol-Version")
        if (
            protocol_header is not None
            and protocol_header not in SUPPORTED_PROTOCOL_VERSIONS
        ):
            return _json_http_response(
                build_jsonrpc_error(
                    None,
                    JSONRPC_INVALID_REQUEST,
                    f"Unsupported MCP-Protocol-Version: {protocol_header}.",
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        # 3. Accept header check: must permit application/json or */*.
        if not _accept_header_allows_json(request.headers.get("Accept")):
            return _json_http_response(
                build_jsonrpc_error(
                    None,
                    JSONRPC_INVALID_REQUEST,
                    "Not acceptable: Accept header must allow application/json.",
                ),
                status_code=status.HTTP_406_NOT_ACCEPTABLE,
            )

        # 4. Enforce 64 KiB body cap before parsing JSON.
        raw_content_length = request.META.get("CONTENT_LENGTH")
        if raw_content_length:
            try:
                if int(raw_content_length) > MCP_MAX_BODY_BYTES:
                    return _json_http_response(
                        build_jsonrpc_error(
                            None,
                            JSONRPC_INVALID_REQUEST,
                            f"Request body exceeds maximum size of {MCP_MAX_BODY_BYTES} bytes.",
                        ),
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    )
            except ValueError:
                pass

        raw_body = request._request.body
        if len(raw_body) > MCP_MAX_BODY_BYTES:
            return _json_http_response(
                build_jsonrpc_error(
                    None,
                    JSONRPC_INVALID_REQUEST,
                    f"Request body exceeds maximum size of {MCP_MAX_BODY_BYTES} bytes.",
                ),
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        # 5. Parse and validate JSON-RPC 2.0 envelope.
        try:
            envelope = parse_jsonrpc_body(raw_body)
        except JsonRpcProtocolError as exc:
            return _json_http_response(
                build_jsonrpc_error(
                    exc.request_id,
                    exc.code,
                    exc.message,
                    data=exc.data,
                ),
                status_code=exc.http_status,
            )

        # 6. JSON-RPC notifications (no `id` key) -> HTTP 202 empty body.
        if envelope.is_notification:
            return _empty_accepted_response()

        # 7. Dispatch MCP method.
        return self._dispatch_method(envelope)

    def _dispatch_method(self, envelope: JsonRpcEnvelope) -> HttpResponse:
        method = envelope.method
        params = envelope.params
        request_id = envelope.request_id

        if method == "initialize":
            negotiated = negotiate_protocol_version(params.get("protocolVersion"))
            return _json_http_response(
                build_jsonrpc_result(
                    request_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {
                            "tools": {"listChanged": False},
                        },
                        "serverInfo": {
                            "name": MCP_PROTOCOL_SERVER_NAME,
                            "version": MCP_SERVER_VERSION,
                        },
                        "instructions": MCP_SERVER_INSTRUCTIONS,
                    },
                )
            )

        if method == "ping":
            return _json_http_response(build_jsonrpc_result(request_id, {}))

        if method == "tools/list":
            return _json_http_response(
                build_jsonrpc_result(request_id, {"tools": list_mcp_tools()})
            )

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _json_http_response(
                    build_jsonrpc_error(
                        request_id,
                        JSONRPC_INVALID_PARAMS,
                        "Invalid params: 'name' must be a non-empty string.",
                    )
                )
            arguments = params.get("arguments", {})
            try:
                call_result = execute_tool_call(tool_name, arguments)
            except InvalidParamsError as exc:
                return _json_http_response(
                    build_jsonrpc_error(
                        request_id,
                        JSONRPC_INVALID_PARAMS,
                        str(exc),
                    )
                )
            except Exception:  # noqa: BLE001
                logger.exception("env_hub_mcp_tool_failed", tool=tool_name)
                return _json_http_response(
                    build_jsonrpc_error(
                        request_id,
                        JSONRPC_INTERNAL_ERROR,
                        "Internal server error.",
                    )
                )
            return _json_http_response(
                build_jsonrpc_result(
                    request_id,
                    call_result.model_dump(by_alias=True, exclude_none=True),
                )
            )

        if method == "resources/list":
            return _json_http_response(
                build_jsonrpc_result(request_id, {"resources": []})
            )

        if method == "prompts/list":
            return _json_http_response(
                build_jsonrpc_result(request_id, {"prompts": []})
            )

        return _json_http_response(
            build_jsonrpc_error(
                request_id,
                JSONRPC_METHOD_NOT_FOUND,
                f"Method not found: {method}",
            )
        )
