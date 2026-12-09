"""MCP tool experiments: creatable target_type, Streamable HTTP tools/call per row.

An MCP tool source is saved as an HTTP source with http.protocol = "mcp_tool", so it
runs on the HTTP source workflow and activities. The fake server below is a local
loopback HTTP server; only destination routing is replaced, never the tool's answers.
"""

import json
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

import pytest
import requests

from model_hub.serializers.experiments import (
    ExperimentCreateV2Serializer,
    PromptConfigEntrySerializer,
)
from model_hub.services import http_experiment_source as http_source
from tfc.utils import outbound_destination

COLUMN = "c7868984-d789-4f1e-a97e-0c6ac7e71e58"
SERVER_URL = "https://mcp.example/mcp"


def mcp_entry(column=COLUMN, **mcp):
    server = {
        "transport": "http",
        "url": SERVER_URL,
        "name": "acme-support",
        **mcp.pop("server", {}),
    }
    return {
        "target_type": "mcp_tool",
        "name": "MCP · acme-support · lookup_order",
        "mcp_tool": {
            "server": server,
            "tool": "lookup_order",
            "arguments": {
                "order_id": {"kind": "column", "column": column},
                "region": {"kind": "constant", "value": "us"},
                "notes": {"kind": "empty"},
            },
            "auth": {"kind": "bearer", "secret": "ACME_MCP_TOKEN"},
            **mcp,
        },
    }


def saved(entry):
    serializer = PromptConfigEntrySerializer(data=entry)
    assert serializer.is_valid(), serializer.errors
    return serializer.validated_data


def errors_text(serializer):
    assert not serializer.is_valid()
    return json.dumps(serializer.errors)


# --- Serializer & normalization ----------------------------------------------


def test_mcp_tool_entry_is_saved_as_http_source_with_secret_name_only():
    data = saved(mcp_entry())
    assert data["target_type"] == "http"
    assert data["name"] == "MCP · acme-support · lookup_order"
    assert data["http"]["protocol"] == "mcp_tool"
    assert data["http"]["url"] == SERVER_URL
    assert data["http"]["method"] == "POST"
    assert data["http"]["headers"] == [
        {"name": "Authorization", "secret_ref": "ACME_MCP_TOKEN", "scheme": "bearer"}
    ]
    assert data["http"]["mcp_tool"]["tool"] == "lookup_order"
    assert data["http"]["mcp_tool"]["arguments"] == {
        "order_id": {"kind": "column", "column": COLUMN},
        "region": {"kind": "constant", "value": "us"},
        "notes": {"kind": "empty"},
    }
    assert data["variable_mapping"] == {"order_id": COLUMN}
    # Re-validation inside persist_http_source must be idempotent.
    assert saved(deepcopy(data)) == data
    # Create-level validation treats it like an HTTP source (no prompt/model needed).
    assert ExperimentCreateV2Serializer().validate(
        {"experiment_type": "llm", "prompt_config": [data]}
    )["prompt_config"] == [data]


def test_mcp_tool_entry_preserves_typed_json_constants_and_column_paths():
    entry = mcp_entry(
        arguments={
            "order_id": {"kind": "column", "column": COLUMN, "path": "$.id"},
            "limit": {"kind": "constant", "value": 5},
            "include_items": {"kind": "constant", "value": True},
        }
    )
    data = saved(entry)
    assert data["variable_mapping"] == {"order_id": f"{COLUMN}::$.id"}
    assert data["http"]["mcp_tool"]["arguments"]["limit"] == {
        "kind": "constant",
        "value": 5,
    }
    assert data["http"]["mcp_tool"]["arguments"]["include_items"] == {
        "kind": "constant",
        "value": True,
    }


@pytest.mark.parametrize(
    ("auth", "headers"),
    [
        (None, []),
        ({"kind": "none"}, []),
        ({"name": "Authorization", "secret": ""}, []),
        (
            {"name": "Authorization", "secret": "ACME_TOKEN"},
            [{"name": "Authorization", "secret_ref": "ACME_TOKEN", "scheme": "bearer"}],
        ),
        (
            {"kind": "api_key", "header": "X-Mcp-Key", "secret": "ACME_KEY"},
            [{"name": "X-Mcp-Key", "secret_ref": "ACME_KEY"}],
        ),
    ],
)
def test_mcp_auth_becomes_secret_reference_headers(auth, headers):
    assert saved(mcp_entry(auth=auth))["http"]["headers"] == headers


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (
            {"server": {"transport": "stdio", "command": "acme-mcp --stdio", "url": ""}},
            "Streamable HTTP",
        ),
        ({"server": {"transport": "http", "url": "not-a-url"}}, "public HTTP(S) URL"),
        ({"server": {"transport": "http", "url": ""}}, "public HTTP(S) URL"),
        ({"tool": ""}, "Pick an MCP tool"),
        ({"tool": "   "}, "Pick an MCP tool"),
        (
            {"auth": {"kind": "basic", "username": "bot", "secret": "S"}},
            "Basic and OAuth 2 sign-in",
        ),
        ({"auth": {"kind": "bearer", "secret": ""}}, "Pick the workspace secret"),
        (
            {"arguments": {"order_id": {"kind": "column", "column": "not-a-uuid"}}},
            "column UUID",
        ),
        (
            {"arguments": {"order_id": {"kind": "invalid"}}},
            "column, constant, or empty",
        ),
        ({"unexpected": True}, "Unknown"),
    ],
)
def test_invalid_mcp_tool_settings_are_refused(change, words):
    assert words in errors_text(PromptConfigEntrySerializer(data=mcp_entry(**change)))


def test_mcp_tool_settings_on_prompt_entry_are_refused():
    body = {"model": "test-model", "mcp_tool": mcp_entry()["mcp_tool"]}
    assert not PromptConfigEntrySerializer(data=body).is_valid()


def test_mcp_tool_fields_on_plain_http_source_are_refused():
    body = {
        "target_type": "http",
        "http": {
            "url": SERVER_URL,
            "method": "POST",
            "mcp_tool": {"tool": "lookup_order", "arguments": {}},
        },
    }
    assert not PromptConfigEntrySerializer(data=body).is_valid()


# --- Execution: one JSON-RPC tools/call per row ------------------------------


def _mcp_reply(name, arguments):
    order_id = arguments.get("order_id", "")
    if order_id == "structured":
        return {"result": {"structuredContent": {"order": "123", "status": "shipped"}}}
    if order_id == "multipart":
        return {
            "result": {
                "content": [
                    {"type": "text", "text": "line 1"},
                    {"type": "resource", "uri": "file:///ignored"},
                    {"type": "text", "text": "line 2"},
                ]
            }
        }
    if order_id == "tool-error":
        return {
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": "order missing"}],
            }
        }
    if order_id == "rpc-error":
        return {"error": {"code": -32602, "message": "secret upstream detail"}}
    if order_id == "empty-content":
        return {"result": {"content": []}}
    return {
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": f"{name}:{order_id}:{arguments.get('region')}",
                }
            ]
        }
    }


@pytest.fixture
def mcp_server(monkeypatch):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8")
            request = json.loads(raw)
            received.append({"body": request, "headers": dict(self.headers)})
            params = request.get("params") or {}
            args = params.get("arguments") or {}
            rpc_body = {
                "jsonrpc": "2.0",
                "id": request["id"],
                **_mcp_reply(params.get("name"), args),
            }
            if args.get("order_id") == "sse":
                payload = (
                    "event: message\n"
                    f"data: {json.dumps(rpc_body)}\n\n"
                ).encode()
                content_type = "text/event-stream"
            else:
                payload = json.dumps(rpc_body).encode("utf-8")
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def send(*, method, url, headers, data, timeout):
        assert url == SERVER_URL
        with requests.Session() as session:
            session.trust_env = False
            return session.request(
                method,
                f"http://127.0.0.1:{server.server_port}/mcp",
                headers=headers,
                data=data.encode("utf-8") if data is not None else None,
                timeout=timeout,
                allow_redirects=False,
            )

    monkeypatch.setattr(outbound_destination, "request", send)
    try:
        yield received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_each_row_sends_tools_call_with_resolved_arguments_and_bearer_token(mcp_server):
    source = saved(mcp_entry())
    result = http_source.execute_http_row(
        source,
        values={COLUMN: "ord-42"},
        row_id="row-1",
        resolve_secret=lambda name: "fixture-mcp-token"
        if name == "ACME_MCP_TOKEN"
        else None,
    )
    assert result["error"] is None, result
    assert result["output"] == "lookup_order:ord-42:us"
    assert result["status_code"] == 200
    assert len(mcp_server) == 1
    sent = mcp_server[0]["body"]
    assert sent == {
        "jsonrpc": "2.0",
        "id": "row-1",
        "method": "tools/call",
        "params": {
            "name": "lookup_order",
            "arguments": {"order_id": "ord-42", "region": "us"},
        },
    }
    assert mcp_server[0]["headers"]["Authorization"] == "Bearer fixture-mcp-token"
    assert "application/json" in mcp_server[0]["headers"]["Accept"]
    assert "text/event-stream" in mcp_server[0]["headers"]["Accept"]
    assert "fixture-mcp-token" not in json.dumps(result)


@pytest.mark.parametrize(
    ("order_id", "output", "code"),
    [
        ("structured", '{"order":"123","status":"shipped"}', None),
        ("multipart", "line 1\nline 2", None),
        ("sse", "lookup_order:sse:us", None),
        ("tool-error", None, "mcp_tool_error"),
        ("rpc-error", None, "mcp_error"),
        ("empty-content", None, "mcp_no_output"),
    ],
)
def test_mcp_reply_variants_and_errors(mcp_server, order_id, output, code):
    result = http_source.execute_http_row(
        saved(mcp_entry(auth=None)),
        values={COLUMN: order_id},
        row_id="row-1",
    )
    assert result["output"] == output
    if code is None:
        assert result["error"] is None
    else:
        assert result["error"]["code"] == code
        assert "Retry this row" in result["error"]["message"]
        assert "secret upstream detail" not in result["error"]["message"]
    assert len(mcp_server) == 1


def test_mcp_private_or_unreachable_server_is_refused():
    with patch.object(
        outbound_destination,
        "request",
        side_effect=outbound_destination.DestinationError("address_class"),
    ) as send:
        result = http_source.execute_http_row(
            saved(mcp_entry(auth=None)), values={COLUMN: "ord-1"}, row_id="r"
        )
    send.assert_called_once()
    assert result["output"] is None
    assert result["error"]["code"] == "destination"
    assert "MCP server" in result["error"]["message"]


def test_mcp_missing_secret_never_sends_unauthenticated_request():
    with patch.object(outbound_destination, "request") as send:
        result = http_source.execute_http_row(
            saved(mcp_entry()), values={COLUMN: "ord-1"}, row_id="r"
        )
    send.assert_not_called()
    assert result["error"]["code"] == "header_reference"


def test_mcp_http_status_error_names_server():
    response = requests.Response()
    response.status_code = 401
    response._content = b'{"error":"unauthorized"}'
    with patch.object(outbound_destination, "request", return_value=response):
        result = http_source.execute_http_row(
            saved(mcp_entry(auth=None)), values={COLUMN: "ord-1"}, row_id="r"
        )
    assert result["error"]["code"] == "http_status"
    assert "MCP server returned HTTP 401" in result["error"]["message"]


def test_mcp_secret_echoed_in_tool_output_is_redacted():
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "r",
            "result": {
                "content": [{"type": "text", "text": "echo fixture-mcp-token"}]
            },
        }
    ).encode("utf-8")
    with patch.object(outbound_destination, "request", return_value=response):
        result = http_source.execute_http_row(
            saved(mcp_entry()),
            values={COLUMN: "ord-1"},
            row_id="r",
            resolve_secret=lambda name: "fixture-mcp-token",
        )
    assert result["error"] is None
    assert result["output"] == "echo [redacted]"
    assert "fixture-mcp-token" not in json.dumps(result)
