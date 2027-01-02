"""Bounded, SSRF-checked Streamable HTTP MCP discovery & single-call views.

Serves:
- ``POST /model-hub/r4/mcp/list-tools/`` — JSON-RPC ``tools/list`` over Streamable HTTP
- ``POST /model-hub/r4/mcp/call/``       — single JSON-RPC ``tools/call`` over Streamable HTTP

Security invariants:
- Streamable HTTP (``transport="http"``) ONLY: ``stdio`` or shell commands are
  unconditionally refused (never spawns local subprocesses).
- Every outbound HTTP request goes through ``tfc.utils.outbound_destination.request``
  (DNS-pinned public IP enforcement, IMDS/loopback/RFC1918/ULA rejection,
  TLS verification, no redirects, bounded wall-clock timeout & response cap).
- Secret references (``env_secret`` / ``headers[].secret_ref``) are resolved
  strictly within the caller's workspace via ``scope_to_caller`` and redacted
  from all response payloads.
"""

from __future__ import annotations

import json
from time import perf_counter
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.db import DatabaseError
from requests.structures import CaseInsensitiveDict
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.api_key import SecretModel
from model_hub.services.http_experiment_source import (
    MCP_CALLS_ARE_REAL,
    _parse_mcp_response,
    build_mcp_tool_request,
    mcp_exchange,
    mcp_tool_reply_text,
    redact_secrets,
)
from model_hub.views.http_endpoint_test import (
    MAX_RESPONSE_BYTES,
    TIMEOUT_SECONDS,
    EndpointConfigurationError,
    HttpEndpointHeader,
    _header_value,
)
from tfc.utils import outbound_destination
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.serializer_fields import JsonValueField
from tfc.utils.tenant_scope import scope_to_caller

_MCP_ACCEPT_HEADER = "application/json, text/event-stream"
_MAX_TOOLS_RETURNED = 200


def _validate_public_mcp_url(value: str) -> str:
    cleaned = (value or "").strip()
    try:
        parsed = urlsplit(cleaned)
        valid = (
            parsed.scheme in ("https", "http")
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
            and not parsed.fragment
        )
        parsed.port  # Reject malformed ports before connecting.  # noqa: B018
    except ValueError:
        valid = False
    if not valid:
        raise serializers.ValidationError(
            "Use a public HTTP(S) URL without credentials or fragments."
        )
    return cleaned


def _destination_error_message(exc: outbound_destination.DestinationError) -> str:
    reason = str(exc)
    if reason in {"deadline", "TimeoutError", "ReadTimeout"}:
        return "No answer from the MCP server in 15 s. Check whether it processed the request before retrying."
    if reason == "redirect":
        return "MCP server returned a redirect. Use its final HTTPS URL and retry."
    if reason == "body_limit":
        return "MCP server response is too large. Return a smaller JSON response and retry."
    if reason in {"dns_empty", "gaierror"}:
        return "Couldn't resolve the MCP server host. Check the URL and retry."
    if reason == "address_class" or reason.startswith("url_"):
        return "Use a public HTTP(S) MCP server. Private and local hosts cannot be called from Future AGI."
    return "Couldn't reach the MCP server. Check the URL, TLS certificate and server availability, then retry."


class McpServerSpecSerializer(serializers.Serializer):
    transport = serializers.CharField(required=False, default="http", max_length=32)
    url = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=8192
    )
    command = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=1024
    )
    name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default="", max_length=256
    )
    known = serializers.BooleanField(required=False, allow_null=True)
    env_secret = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default="", max_length=255
    )
    headers = HttpEndpointHeader(many=True, required=False, max_length=64)  # type: ignore[call-arg]

    def validate(self, data):
        transport = (data.get("transport") or "http").strip().lower()
        if transport != "http":
            raise serializers.ValidationError(
                {
                    "transport": (
                        "Only Streamable HTTP MCP servers are supported for "
                        "server-side experiments."
                    )
                }
            )
        data["transport"] = "http"
        url = (data.get("url") or "").strip()
        if not url:
            raise serializers.ValidationError(
                {"url": "Enter the MCP server URL, e.g. https://mcp.example.com/mcp"}
            )
        data["url"] = _validate_public_mcp_url(url)
        return data


class McpDiscoveredServerSerializer(serializers.Serializer):
    name = serializers.CharField()
    known = serializers.BooleanField()
    url = serializers.CharField()
    transport = serializers.CharField()


class McpDiscoveredToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    inputSchema = serializers.DictField()
    annotations = serializers.DictField(required=False)


class McpToolListResultSerializer(serializers.Serializer):
    simulated = serializers.BooleanField()
    provenance = serializers.CharField()
    server = McpDiscoveredServerSerializer()
    tools = McpDiscoveredToolSerializer(many=True)
    latency_ms = serializers.FloatField()


class McpToolListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = McpToolListResultSerializer()


class McpToolCallRequestSerializer(serializers.Serializer):
    server = McpServerSpecSerializer()
    tool = serializers.CharField(max_length=256)
    arguments = serializers.DictField(
        child=JsonValueField(), required=False, default=dict
    )
    side_effects = serializers.ChoiceField(
        choices=["real", "stubs", "dry_run"],
        required=False,
        default="real",
        help_text="Only real is accepted: the tool is called on your server.",
    )
    dataset_id = serializers.UUIDField(required=False, allow_null=True)
    row_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=128
    )

    def validate_side_effects(self, value: str) -> str:
        if value != "real":
            raise serializers.ValidationError(MCP_CALLS_ARE_REAL)
        return value

    def validate_tool(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("MCP tool name is required.")
        return cleaned


class McpToolCallResultSerializer(serializers.Serializer):
    simulated = serializers.BooleanField()
    provenance = serializers.CharField()
    host = serializers.CharField(allow_null=True)
    tool = serializers.CharField()
    status = serializers.IntegerField(allow_null=True)
    output = serializers.CharField(allow_null=True)
    raw = serializers.JSONField(allow_null=True)
    error = serializers.CharField(allow_null=True)
    latency_ms = serializers.FloatField()


class McpToolCallResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = McpToolCallResultSerializer()


def _make_workspace_secret_resolver(request):
    available = scope_to_caller(
        SecretModel.no_workspace_objects.filter(deleted=False),
        request,
    )

    def resolve_secret(name: str) -> str:
        matches = list(available.filter(name=name)[:2])
        if not matches:
            raise EndpointConfigurationError(
                f"No workspace secret named {name}. Pick one from the list."
            )
        if len(matches) != 1:
            raise EndpointConfigurationError(
                f"More than one workspace secret named {name}. Give it a unique name and retry."
            )
        try:
            value = matches[0].actual_key
        except ValueError as exc:
            raise EndpointConfigurationError(
                f"Workspace secret {name} is unavailable. Update it and retry."
            ) from exc
        if not value:
            raise EndpointConfigurationError(
                f"Workspace secret {name} is empty. Update it and retry."
            )
        return value  # type: ignore[no-any-return]

    return resolve_secret


def _build_mcp_headers(
    server_spec: dict, *, resolve_secret
) -> tuple[dict[str, str], list[str]]:
    headers = CaseInsensitiveDict(
        {
            "Content-Type": "application/json",
            "Accept": _MCP_ACCEPT_HEADER,
        }
    )
    secrets: list[str] = []

    env_secret = (server_spec.get("env_secret") or "").strip()
    if env_secret:
        token = resolve_secret(env_secret)
        headers["Authorization"] = _header_value(f"Bearer {token}")
        secrets.append(token)

    for header in server_spec.get("headers") or []:
        name = header["name"]
        ref = header.get("secret_ref")
        value = resolve_secret(ref) if ref else header.get("value", "")
        bearer = "Bearer " if ref and header.get("scheme") == "bearer" else ""
        headers[name] = _header_value(bearer + value)
        if ref and value:
            secrets.append(value)

    return dict(headers), secrets


def _normalize_mcp_arg_specs(raw_args: dict) -> dict:
    specs: dict[str, dict] = {}
    for key, val in (raw_args or {}).items():
        if isinstance(val, dict) and val.get("kind") in ("column", "constant", "empty"):
            specs[key] = val
        else:
            specs[key] = {"kind": "constant", "value": val}
    return specs


def _resolve_sample_row_values(
    request, dataset_id, row_id
) -> tuple[dict[str, object], tuple[dict[str, str], ...]]:
    if not dataset_id or not row_id:
        return {}, ()
    from model_hub.models.develop_dataset import Cell, Dataset, Row

    try:
        dataset = scope_to_caller(
            Dataset.objects.filter(id=dataset_id, deleted=False), request
        ).first()
        if dataset is None:
            return {}, ()
        row = Row.objects.filter(dataset=dataset, id=row_id).first()
        if row is None:
            return {}, ()
        values: dict[str, object] = {}
        columns: list[dict[str, str]] = []
        seen_cols: set[str] = set()
        for cell in Cell.no_workspace_objects.filter(
            row=row, dataset=dataset, deleted=False
        ).select_related("column"):
            col = getattr(cell, "column", None)
            col_name = getattr(col, "name", None)
            col_id = getattr(col, "id", None)
            if col_name and col_id is not None:
                col_id_str = str(col_id)
                values[col_id_str] = cell.value
                if col_id_str not in seen_cols:
                    seen_cols.add(col_id_str)
                    columns.append(
                        {
                            "id": col_id_str,
                            "name": col_name,
                            # Every column has a data type.
                            "data_type": getattr(col, "data_type", None),  # type: ignore[dict-item]
                        }
                    )
        return values, tuple(columns)
    except (DatabaseError, ValidationError, ValueError, TypeError):
        return {}, ()


def _mcp_sender(url: str, started: float):
    """One bounded POST to the server; the time limit covers a session too."""

    def send(*, headers, body):
        return outbound_destination.request(
            method="POST",
            url=url,
            headers=headers,
            data=body,
            timeout=max(1, TIMEOUT_SECONDS - (perf_counter() - started)),
            max_bytes=MAX_RESPONSE_BYTES,
        )

    return send


def execute_mcp_list_tools(server_spec: dict, *, resolve_secret) -> dict:
    """Send one bounded, SSRF-checked JSON-RPC ``tools/list`` call."""
    url = server_spec["url"]
    headers, secrets = _build_mcp_headers(server_spec, resolve_secret=resolve_secret)
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "list-tools-1",
            "method": "tools/list",
            "params": {},
        }
    )
    server_name = (server_spec.get("name") or "").strip() or (
        urlsplit(url).hostname or "mcp-server"
    )
    started = perf_counter()
    try:
        response = mcp_exchange(_mcp_sender(url, started), headers=headers, body=body)
    except outbound_destination.DestinationError as exc:
        raise EndpointConfigurationError(_destination_error_message(exc)) from exc
    latency_ms = max(0.0, (perf_counter() - started) * 1000)

    if not 200 <= response.status_code < 300:
        raise EndpointConfigurationError(
            f"MCP server returned HTTP {response.status_code}. Check the URL and credentials, then retry."
        )
    try:
        payload = _parse_mcp_response(response)
    except (ValueError, UnicodeError) as exc:
        raise EndpointConfigurationError(
            "The MCP server's reply is not valid JSON-RPC. Check the server URL and retry."
        ) from exc

    if not isinstance(payload, dict):
        raise EndpointConfigurationError(
            "The MCP server's reply is not a JSON-RPC object."
        )
    if payload.get("error") is not None:
        err = payload["error"]
        code = err.get("code") if isinstance(err, dict) else None
        suffix = (
            f" {code}" if isinstance(code, int) and not isinstance(code, bool) else ""
        )
        raise EndpointConfigurationError(
            f"The MCP server answered with JSON-RPC error{suffix}. Check credentials and retry."
        )
    rpc_result = payload.get("result")
    raw_tools = rpc_result.get("tools") if isinstance(rpc_result, dict) else None
    if not isinstance(raw_tools, list):
        raise EndpointConfigurationError(
            "The MCP server's tools/list response did not include a tools list."
        )

    tools = []
    for item in raw_tools[:_MAX_TOOLS_RETURNED]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not item["name"].strip()
        ):
            continue
        tools.append(
            {
                "name": item["name"].strip(),
                "description": item.get("description")
                if isinstance(item.get("description"), str)
                else "",
                "inputSchema": item.get("inputSchema")
                if isinstance(item.get("inputSchema"), dict)
                else {"type": "object", "properties": {}},
                **(
                    {"annotations": item["annotations"]}
                    if isinstance(item.get("annotations"), dict)
                    else {}
                ),
            }
        )

    result = {
        "simulated": False,
        "provenance": "upstream",
        "server": {
            "name": server_name,
            "known": True,
            "url": url,
            "transport": "http",
        },
        "tools": tools,
        "latency_ms": latency_ms,
    }
    return redact_secrets(result, secrets)  # type: ignore[no-any-return]


def execute_mcp_tool_call(
    server_spec: dict,
    *,
    tool: str,
    arguments: dict,
    row_values: dict | None = None,
    columns: tuple[dict[str, str], ...] = (),
    row_id=None,
    resolve_secret,
) -> dict:
    """Send one bounded, SSRF-checked JSON-RPC ``tools/call`` request."""
    specs = _normalize_mcp_arg_specs(arguments)
    # A run maps columns by id; a test may also name one by its name.
    ids = {column["name"]: column["id"] for column in columns}
    ids.update((column["id"], column["id"]) for column in columns)
    source = {
        "http": {
            "protocol": "mcp_tool",
            "url": server_spec["url"],
            "headers": server_spec.get("headers") or [],
            "mcp_tool": {"tool": tool, "arguments": specs},
        },
        # As a run stores it (serializers/experiments.py, _normalize_mcp_arguments).
        "variable_mapping": {
            name: "::".join(
                filter(
                    None, (ids.get(spec["column"], spec["column"]), spec.get("path"))
                )
            )
            for name, spec in specs.items()
            if spec["kind"] == "column" and spec.get("column")
        },
    }
    prepared = build_mcp_tool_request(
        source,
        values=row_values or {},
        columns=columns,
        row_id=row_id or "test-1",
    )
    headers, secrets = _build_mcp_headers(server_spec, resolve_secret=resolve_secret)

    result = {
        "simulated": False,
        "provenance": "upstream",
        "host": urlsplit(prepared["url"]).hostname,
        "tool": tool,
        "status": None,
        "output": None,
        "raw": None,
        "error": None,
        "latency_ms": 0.0,
    }
    started = perf_counter()
    try:
        response = mcp_exchange(
            _mcp_sender(prepared["url"], started),
            headers=headers,
            body=prepared["body"],
        )
        result["status"] = response.status_code
        if not 200 <= response.status_code < 300:
            result["error"] = (
                f"MCP server returned HTTP {response.status_code}. Check the server and tool settings, then retry."
            )
        else:
            try:
                payload = _parse_mcp_response(response)
            except (ValueError, UnicodeError):
                result["error"] = (
                    "The MCP server's reply is not valid JSON-RPC. Check the server URL, then retry."
                )
            else:
                result["raw"] = payload
                text, err = mcp_tool_reply_text(payload)
                if err is not None:
                    result["error"] = err["message"]
                else:
                    result["output"] = text
    except outbound_destination.DestinationError as exc:
        result["error"] = _destination_error_message(exc)
    finally:
        result["latency_ms"] = max(0.0, (perf_counter() - started) * 1000)

    if result["raw"] is not None:
        result["raw"] = redact_secrets(result["raw"], secrets, redact_json_scalars=True)
    return redact_secrets(result, secrets)  # type: ignore[no-any-return]


class McpToolListView(APIView):
    """POST ``/model-hub/r4/mcp/list-tools/`` — discover tools from a Streamable HTTP MCP server."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=McpServerSpecSerializer,
        responses={200: McpToolListResponseSerializer},
        reject_unknown_fields=False,
    )
    def post(self, request):
        workspace = getattr(request, "workspace", None)
        if getattr(request, "organization", None) is None or workspace is None:
            return Response(
                {"status": False, "result": "Select a workspace and test again."},
                status=400,
            )
        if not request.user.can_write_to_workspace(workspace):
            return Response(
                build_error_envelope(
                    "Workspace write access required", status_code=403
                ),
                status=403,
            )
        resolve_secret = _make_workspace_secret_resolver(request)
        try:
            result = execute_mcp_list_tools(
                request.validated_data, resolve_secret=resolve_secret
            )
        except EndpointConfigurationError as exc:
            return Response({"status": False, "result": str(exc)}, status=400)
        return Response({"status": True, "result": result}, status=200)


class McpToolCallView(APIView):
    """POST ``/model-hub/r4/mcp/call/`` — execute one test ``tools/call`` against a Streamable HTTP MCP server."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=McpToolCallRequestSerializer,
        responses={200: McpToolCallResponseSerializer},
        reject_unknown_fields=False,
    )
    def post(self, request):
        workspace = getattr(request, "workspace", None)
        if getattr(request, "organization", None) is None or workspace is None:
            return Response(
                {"status": False, "result": "Select a workspace and test again."},
                status=400,
            )
        if not request.user.can_write_to_workspace(workspace):
            return Response(
                build_error_envelope(
                    "Workspace write access required", status_code=403
                ),
                status=403,
            )
        data = request.validated_data
        resolve_secret = _make_workspace_secret_resolver(request)
        row_values, columns = _resolve_sample_row_values(
            request, data.get("dataset_id"), data.get("row_id")
        )
        try:
            result = execute_mcp_tool_call(
                data["server"],
                tool=data["tool"],
                arguments=data.get("arguments") or {},
                row_values=row_values,
                columns=columns,
                row_id=data.get("row_id"),
                resolve_secret=resolve_secret,
            )
        except (EndpointConfigurationError, ValueError) as exc:
            return Response({"status": False, "result": str(exc)}, status=400)
        return Response({"status": True, "result": result}, status=200)
