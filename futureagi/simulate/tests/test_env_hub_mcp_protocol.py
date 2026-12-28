"""Protocol lifecycle and HTTP security tests for the Read-Only Env Hub MCP endpoint."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from simulate import urls_env_hub_mcp
from simulate.models import EnvHubEntry, EnvHubVersion
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.serializers.env_hub_mcp import (
    DEFAULT_PROTOCOL_VERSION,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    SUPPORTED_PROTOCOL_VERSIONS,
)
from simulate.services.env_hub.preview import PreviewSplit
from simulate.services.env_hub_mcp.contracts import (
    MCP_MAX_BODY_BYTES,
    MCP_PROTOCOL_SERVER_NAME,
)
from simulate.views.env_hub_mcp import HubMcpView

pytestmark = pytest.mark.django_db

MCP_URL = "/simulate/api/hub/public/mcp/"

urlpatterns = [
    path("simulate/", include("simulate.urls")),
    path("simulate/", include("simulate.urls_env_hub_mcp")),
]


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def anon_client() -> APIClient:
    return APIClient()


@pytest.fixture
def org() -> Organization:
    return Organization.objects.create(
        name=f"McpProtoOrg-{uuid.uuid4().hex[:8]}",
        display_name="MCP Proto Org",
    )


def _seed_public_env(org: Organization) -> EnvHubVersion:
    publisher = Publisher.objects.create(
        handle="futureagi",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=org,
        display_name="Future AGI",
        website="https://futureagi.com",
        tier=Publisher.Tier.OFFICIAL,
    )
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="retail-support",
        visibility=EnvHubVisibility.PUBLIC,
        title="Retail Support",
        summary="Public retail support environment.",
        status=EnvHubEntryStatus.LISTED,
    )
    now = timezone.now()
    version = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        license_notice="Licensed under Apache-2.0.",
        data_licenses=[],
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text", "tools"],
        task_count=10,
        split_counts={"train": 8, "test": 2},
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now - timedelta(hours=1),
        environment_digest="sha256:" + ("1" * 64),
        suite_digest="sha256:" + ("2" * 64),
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        withheld_globs=["tests/*"],
        preview={
            "tasks": [
                {
                    "id": "train-001",
                    "title": "Issue refund",
                    "split": PreviewSplit.TRAIN.value,
                    "instruction": "Refund duplicate charge.",
                    "category": "billing",
                    "modalities": ["text"],
                    "tools": ["refund"],
                }
            ]
        },
        published_at=now,
    )
    entry.latest_version = version
    entry.save(update_fields=["latest_version"])
    return version


def _post_rpc(
    client: APIClient,
    payload: Any,
    **headers: str,
):
    body = (
        payload
        if isinstance(payload, (bytes, str))
        else json.dumps(payload, separators=(",", ":"))
    )
    return client.post(
        MCP_URL,
        data=body,
        content_type="application/json",
        **headers,
    )


def test_urlconf_mounts_hub_mcp_view() -> None:
    assert len(urls_env_hub_mcp.urlpatterns) == 1
    route = urls_env_hub_mcp.urlpatterns[0]
    assert str(route.pattern) == "api/hub/public/mcp/"
    assert route.callback.view_class is HubMcpView


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=False)
def test_feature_flag_off_returns_404_with_zero_queries(
    anon_client: APIClient,
) -> None:
    with CaptureQueriesContext(connection) as captured:
        post_resp = _post_rpc(
            anon_client,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        get_resp = anon_client.get(MCP_URL)
        del_resp = anon_client.delete(MCP_URL)
        opt_resp = anon_client.options(MCP_URL)

    assert post_resp.status_code == 404
    assert get_resp.status_code == 404
    assert del_resp.status_code == 404
    assert opt_resp.status_code == 404
    assert len(captured.captured_queries) == 0


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_full_mcp_protocol_lifecycle(
    anon_client: APIClient,
    org: Organization,
) -> None:
    _seed_public_env(org)

    # 1. initialize (with protocolVersion negotiation)
    init_resp = _post_rpc(
        anon_client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        },
    )
    assert init_resp.status_code == 200
    assert init_resp["Content-Type"].startswith("application/json")
    assert init_resp["Cache-Control"] == "no-store"
    assert "Mcp-Session-Id" not in init_resp
    init_body = json.loads(init_resp.content)
    assert init_body["jsonrpc"] == "2.0"
    assert init_body["id"] == 1
    assert init_body["result"]["protocolVersion"] == "2025-03-26"
    assert init_body["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert init_body["result"]["serverInfo"]["name"] == MCP_PROTOCOL_SERVER_NAME
    assert init_body["result"]["instructions"]

    # Unknown requested protocolVersion falls back to DEFAULT_PROTOCOL_VERSION
    fallback_resp = _post_rpc(
        anon_client,
        {
            "jsonrpc": "2.0",
            "id": "init-2",
            "method": "initialize",
            "params": {"protocolVersion": "2099-01-01"},
        },
    )
    assert fallback_resp.status_code == 200
    assert (
        json.loads(fallback_resp.content)["result"]["protocolVersion"]
        == DEFAULT_PROTOCOL_VERSION
    )

    # 2. notifications/initialized -> 202 empty body
    notif_resp = _post_rpc(
        anon_client,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notif_resp.status_code == 202
    assert notif_resp.content == b""
    assert notif_resp["Cache-Control"] == "no-store"
    assert "Mcp-Session-Id" not in notif_resp

    # 3. ping -> {}
    ping_resp = _post_rpc(
        anon_client,
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    )
    assert ping_resp.status_code == 200
    assert json.loads(ping_resp.content) == {"jsonrpc": "2.0", "id": 2, "result": {}}

    # 4. resources/list & prompts/list -> empty lists
    res_resp = _post_rpc(
        anon_client,
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
    )
    assert res_resp.status_code == 200
    assert json.loads(res_resp.content)["result"] == {"resources": []}

    prompts_resp = _post_rpc(
        anon_client,
        {"jsonrpc": "2.0", "id": 4, "method": "prompts/list"},
    )
    assert prompts_resp.status_code == 200
    assert json.loads(prompts_resp.content)["result"] == {"prompts": []}

    # 5. tools/list -> all 7 read-only tools with strict schemas & annotations
    list_resp = _post_rpc(
        anon_client,
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
    )
    assert list_resp.status_code == 200
    tools = json.loads(list_resp.content)["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == [
        "search_environments",
        "get_environment",
        "list_environment_tasks",
        "get_environment_task",
        "list_environment_files",
        "read_environment_file",
        "get_environment_quickstart",
    ]
    for tool in tools:
        assert tool["inputSchema"]["additionalProperties"] is False
        assert tool["annotations"] == {
            "readOnlyHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        }

    # 6. tools/call -> search_environments
    call_resp = _post_rpc(
        anon_client,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "search_environments",
                "arguments": {"q": "retail"},
            },
        },
    )
    assert call_resp.status_code == 200
    call_body = json.loads(call_resp.content)
    assert call_body["result"]["isError"] is False
    assert call_body["result"]["structuredContent"]["total"] == 1
    assert (
        json.loads(call_body["result"]["content"][0]["text"])
        == call_body["result"]["structuredContent"]
    )


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_http_methods_405_allow_post(anon_client: APIClient) -> None:
    for method_name in ("get", "delete"):
        response = getattr(anon_client, method_name)(MCP_URL)
        assert response.status_code == 405
        assert response["Allow"] == "POST"
        assert response["Cache-Control"] == "no-store"

    put_resp = anon_client.put(MCP_URL, data="{}", content_type="application/json")
    assert put_resp.status_code == 405
    assert put_resp["Allow"] == "POST"


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_jsonrpc_malformed_batch_unknown_method_and_invalid_params(
    anon_client: APIClient,
) -> None:
    # Invalid JSON -> -32700
    bad_json = _post_rpc(anon_client, "{not-json")
    assert bad_json.status_code == 400
    assert json.loads(bad_json.content)["error"]["code"] == JSONRPC_PARSE_ERROR

    # Batch array -> -32600
    batch_resp = _post_rpc(
        anon_client,
        [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
    )
    assert batch_resp.status_code == 400
    assert json.loads(batch_resp.content)["error"]["code"] == JSONRPC_INVALID_REQUEST

    # Wrong jsonrpc version -> -32600
    bad_ver = _post_rpc(
        anon_client,
        {"jsonrpc": "1.0", "id": 1, "method": "ping"},
    )
    assert bad_ver.status_code == 400
    assert json.loads(bad_ver.content)["error"]["code"] == JSONRPC_INVALID_REQUEST

    # Unknown method -> -32601
    unknown_method = _post_rpc(
        anon_client,
        {"jsonrpc": "2.0", "id": 7, "method": "sampling/createMessage"},
    )
    assert unknown_method.status_code == 200
    body = json.loads(unknown_method.content)
    assert body["id"] == 7
    assert body["error"]["code"] == JSONRPC_METHOD_NOT_FOUND

    # Unknown tool -> -32602
    unknown_tool = _post_rpc(
        anon_client,
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "delete_everything", "arguments": {}},
        },
    )
    assert unknown_tool.status_code == 200
    assert json.loads(unknown_tool.content)["error"]["code"] == JSONRPC_INVALID_PARAMS

    # Unknown argument key (additionalProperties=false) -> -32602
    extra_key = _post_rpc(
        anon_client,
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "search_environments",
                "arguments": {"q": "retail", "injected": "boom"},
            },
        },
    )
    assert extra_key.status_code == 200
    assert json.loads(extra_key.content)["error"]["code"] == JSONRPC_INVALID_PARAMS

    # Invalid argument type (bool for int) -> -32602
    bad_type = _post_rpc(
        anon_client,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "search_environments",
                "arguments": {"page": True},
            },
        },
    )
    assert bad_type.status_code == 200
    assert json.loads(bad_type.content)["error"]["code"] == JSONRPC_INVALID_PARAMS


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    DEBUG=False,
    ALLOWED_HOSTS=["*"],
)
def test_origin_header_dns_rebinding_defense(anon_client: APIClient) -> None:
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    # Requests with NO Origin header (non-browser MCP CLI/agent clients) remain allowed
    ok_no_origin = _post_rpc(anon_client, ping)
    assert ok_no_origin.status_code == 200

    # DNS-rebinding attack: Origin matching attacker HTTP_HOST MUST be rejected with 403 -32600
    dns_rebind = _post_rpc(
        anon_client,
        ping,
        HTTP_HOST="evil.attacker",
        HTTP_ORIGIN="http://evil.attacker",
    )
    assert dns_rebind.status_code == 403
    assert json.loads(dns_rebind.content)["error"]["code"] == JSONRPC_INVALID_REQUEST
    assert dns_rebind["Cache-Control"] == "no-store"

    # Same-host origin (testserver) is NOT auto-allowed
    same_host_resp = _post_rpc(anon_client, ping, HTTP_ORIGIN="http://testserver")
    assert same_host_resp.status_code == 403
    assert json.loads(same_host_resp.content)["error"]["code"] == JSONRPC_INVALID_REQUEST

    # Foreign origins and localhost when DEBUG=False rejected with 403 JSON-RPC -32600
    for evil_origin in (
        "https://evil.example",
        "https://futureagi.com.evil.example",
        "null",
        "http://attacker.local:8080",
        "http://localhost:3000",
        "http://127.0.0.1:8080",
        "http://localhost:99999",
    ):
        resp = _post_rpc(anon_client, ping, HTTP_ORIGIN=evil_origin)
        assert resp.status_code == 403, f"Expected 403 for {evil_origin}"
        body = json.loads(resp.content)
        assert body["error"]["code"] == JSONRPC_INVALID_REQUEST
        assert resp["Cache-Control"] == "no-store"

    # Default allowlisted Future AGI origins allowed
    for allowed_origin in (
        "https://futureagi.com",
        "https://www.futureagi.com",
        "https://app.futureagi.com",
    ):
        ok_resp = _post_rpc(anon_client, ping, HTTP_ORIGIN=allowed_origin)
        assert ok_resp.status_code == 200, f"Expected 200 for {allowed_origin}"

    # Localhost / 127.0.0.1 allowed ONLY when DEBUG=True (attacker host still rejected)
    with override_settings(DEBUG=True):
        for local_origin in (
            "http://localhost",
            "http://localhost:3000",
            "http://127.0.0.1",
            "http://127.0.0.1:8080",
        ):
            ok_local = _post_rpc(anon_client, ping, HTTP_ORIGIN=local_origin)
            assert ok_local.status_code == 200, f"Expected 200 for {local_origin}"

        still_blocked = _post_rpc(
            anon_client,
            ping,
            HTTP_HOST="evil.attacker",
            HTTP_ORIGIN="http://evil.attacker",
        )
        assert still_blocked.status_code == 403
        assert (
            json.loads(still_blocked.content)["error"]["code"]
            == JSONRPC_INVALID_REQUEST
        )

    # Custom ENV_HUB_MCP_ALLOWED_ORIGINS setting allowed even with DEBUG=False
    with override_settings(
        ENV_HUB_MCP_ALLOWED_ORIGINS=["https://docs.futureagi.com", "http://localhost:5173"]
    ):
        ok_custom = _post_rpc(
            anon_client, ping, HTTP_ORIGIN="https://docs.futureagi.com"
        )
        assert ok_custom.status_code == 200
        ok_custom_local = _post_rpc(
            anon_client, ping, HTTP_ORIGIN="http://localhost:5173"
        )
        assert ok_custom_local.status_code == 200


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_body_size_limit_413(anon_client: APIClient) -> None:
    oversized = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "ping",
            "params": {"pad": "x" * (MCP_MAX_BODY_BYTES + 100)},
        }
    ).encode("utf-8")
    assert len(oversized) > MCP_MAX_BODY_BYTES

    resp = _post_rpc(anon_client, oversized)
    assert resp.status_code == 413
    assert json.loads(resp.content)["error"]["code"] == JSONRPC_INVALID_REQUEST
    assert resp["Cache-Control"] == "no-store"


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_protocol_version_and_accept_headers(anon_client: APIClient) -> None:
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    # Unsupported MCP-Protocol-Version -> 400
    bad_proto = _post_rpc(
        anon_client,
        ping,
        HTTP_MCP_PROTOCOL_VERSION="1999-01-01",
    )
    assert bad_proto.status_code == 400
    assert json.loads(bad_proto.content)["error"]["code"] == JSONRPC_INVALID_REQUEST

    # Supported versions pass
    for version in SUPPORTED_PROTOCOL_VERSIONS:
        ok_proto = _post_rpc(
            anon_client,
            ping,
            HTTP_MCP_PROTOCOL_VERSION=version,
        )
        assert ok_proto.status_code == 200

    # Accept excluding application/json and */* -> 406
    for bad_accept in (
        "text/event-stream",
        "text/html",
        "application/xml",
        "application/json;q=0",
    ):
        resp = _post_rpc(anon_client, ping, HTTP_ACCEPT=bad_accept)
        assert resp.status_code == 406, f"Expected 406 for Accept={bad_accept}"
        assert resp["Cache-Control"] == "no-store"

    # Accept including application/json or */* -> 200
    for good_accept in (
        "application/json",
        "application/json, text/event-stream",
        "*/*",
    ):
        resp = _post_rpc(anon_client, ping, HTTP_ACCEPT=good_accept)
        assert resp.status_code == 200, f"Expected 200 for Accept={good_accept}"
