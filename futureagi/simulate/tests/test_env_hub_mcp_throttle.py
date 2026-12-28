"""Rate-limiting tests for `HubMcpAnonThrottle` and HTTP 429 JSON-RPC `-32000`."""

from __future__ import annotations

import inspect
import json
import uuid
from collections.abc import Iterator

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from omega_hub.throttles import HubAnonReadThrottle
from simulate.models import EnvHubEntry, EnvHubVersion
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.serializers.env_hub_mcp import JSONRPC_RATE_LIMITED
from simulate.services.env_hub_mcp import throttles as mcp_throttles
from simulate.services.env_hub_mcp.throttles import HubMcpAnonThrottle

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
        name=f"McpThrottleOrg-{uuid.uuid4().hex[:8]}",
        display_name="MCP Throttle Org",
    )


def test_throttle_contract_and_oss_only() -> None:
    assert issubclass(HubMcpAnonThrottle, HubAnonReadThrottle)
    assert HubMcpAnonThrottle.scope == "omega_hub_mcp_anon"
    assert HubMcpAnonThrottle.rate == "120/min"

    mcp_num, mcp_duration = HubMcpAnonThrottle().parse_rate(HubMcpAnonThrottle.rate)
    rest_num, rest_duration = HubAnonReadThrottle().parse_rate(HubAnonReadThrottle.rate)
    assert mcp_num is not None and mcp_duration is not None
    assert rest_num is not None and rest_duration is not None
    # MCP anonymous rate must never exceed 120/min or the public REST read rate.
    assert (mcp_num / mcp_duration) <= (120 / 60)
    assert (mcp_num / mcp_duration) <= (rest_num / rest_duration)

    source = inspect.getsource(mcp_throttles)
    assert "from ee" not in source
    assert "import ee" not in source


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_throttle_returns_429_jsonrpc_32000_with_retry_after(
    anon_client: APIClient,
    monkeypatch,
) -> None:
    monkeypatch.setattr(HubMcpAnonThrottle, "rate", "2/min")
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})

    first = anon_client.post(MCP_URL, data=payload, content_type="application/json")
    second = anon_client.post(MCP_URL, data=payload, content_type="application/json")
    third = anon_client.post(MCP_URL, data=payload, content_type="application/json")

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    assert third["Content-Type"].startswith("application/json")
    assert third["Cache-Control"] == "no-store"
    assert int(third["Retry-After"]) >= 1

    body = json.loads(third.content)
    assert body["jsonrpc"] == "2.0"
    assert body["id"] is None
    assert body["error"]["code"] == JSONRPC_RATE_LIMITED
    assert body["error"]["data"]["retry_after"] == int(third["Retry-After"])


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_in_process_dispatch_does_not_double_throttle_against_public_api(
    anon_client: APIClient,
    org: Organization,
    monkeypatch,
) -> None:
    pub = Publisher.objects.create(
        handle="futureagi",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=org,
        display_name="Future AGI",
        website="https://futureagi.com",
        tier=Publisher.Tier.OFFICIAL,
    )
    entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="throttle-env",
        visibility=EnvHubVisibility.PUBLIC,
        title="Throttle Env",
        summary="Tests single throttle bucket.",
        status=EnvHubEntryStatus.LISTED,
    )
    now = timezone.now()
    ver = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now,
        environment_digest="sha256:" + ("1" * 64),
        suite_digest="sha256:" + ("2" * 64),
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        published_at=now,
    )
    entry.latest_version = ver
    entry.save(update_fields=["latest_version"])

    # Set HubAnonReadThrottle very low (1/min) while HubMcpAnonThrottle is 3/min.
    # Because dispatch_public_read runs with throttle_classes=[], all 3 MCP calls pass.
    monkeypatch.setattr(HubAnonReadThrottle, "rate", "1/min")
    monkeypatch.setattr(HubMcpAnonThrottle, "rate", "3/min")

    call_payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_environments", "arguments": {}},
        }
    )
    for _ in range(3):
        resp = anon_client.post(
            MCP_URL, data=call_payload, content_type="application/json"
        )
        assert resp.status_code == 200
        assert json.loads(resp.content)["result"]["isError"] is False

    fourth = anon_client.post(
        MCP_URL, data=call_payload, content_type="application/json"
    )
    assert fourth.status_code == 429
    assert json.loads(fourth.content)["error"]["code"] == JSONRPC_RATE_LIMITED
