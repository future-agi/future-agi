"""Unit tests for internal websocket relay OpenTelemetry outcome counters."""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from django.test import override_settings
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from model_hub.utils import call_websocket
from tfc.utils.websocket_relay_metrics import (
    RELAY_OUTCOMES_METRIC,
    reset_relay_metrics_cache,
)
from tfc.views.socket import CallWebsocketView

ORG_ID = "00000000-0000-0000-0000-000000000042"


@pytest.fixture
def relay_metric_reader():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    reset_relay_metrics_cache()
    with (
        patch(
            "opentelemetry.metrics.get_meter_provider",
            return_value=provider,
        ),
        patch(
            "opentelemetry.metrics.get_meter",
            side_effect=provider.get_meter,
        ),
    ):
        yield reader
    reset_relay_metrics_cache()
    provider.shutdown()


def _collect_counts(reader: InMemoryMetricReader) -> dict[tuple[str, str, str], int]:
    data = reader.get_metrics_data()
    counts: dict[tuple[str, str, str], int] = {}
    if data is None:
        return counts
    for resource_metric in data.resource_metrics:
        for scope_metric in resource_metric.scope_metrics:
            for metric in scope_metric.metrics:
                if metric.name != RELAY_OUTCOMES_METRIC:
                    continue
                for point in metric.data.data_points:
                    attrs = dict(point.attributes or {})
                    assert set(attrs) == {"side", "outcome", "status_class"}
                    key = (
                        str(attrs["side"]),
                        str(attrs["outcome"]),
                        str(attrs["status_class"]),
                    )
                    counts[key] = counts.get(key, 0) + int(point.value)
    return counts


def _fake_org_key(api_key: str = "sys-key", secret_key: str = "sys-secret"):
    return SimpleNamespace(
        organization_id=ORG_ID,
        api_key=api_key,
        secret_key=secret_key,
    )


@override_settings(
    CLOUD_DEPLOYMENT="",
    WEBSOCKET_ENDPOINT="http://backend/call-websocket/",
)
def test_client_records_ok_and_error_outcomes(relay_metric_reader):
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.raise_for_status.return_value = None
    ok_resp.json.return_value = {"status": True}

    bad_resp = MagicMock()
    bad_resp.status_code = 400
    bad_resp.raise_for_status.side_effect = requests.exceptions.HTTPError("400")
    bad_resp.json.return_value = {"details": {"message": ["invalid"]}}

    invalid_json_resp = MagicMock()
    invalid_json_resp.status_code = 200
    invalid_json_resp.raise_for_status.return_value = None
    invalid_json_resp.json.side_effect = requests.exceptions.JSONDecodeError(
        "bad",
        "",
        0,
    )

    with (
        patch("model_hub.utils.OrgApiKey.no_workspace_objects.get") as get_key,
        patch("model_hub.utils.requests.post") as post,
    ):
        get_key.return_value = _fake_org_key()

        post.return_value = ok_resp
        assert call_websocket(ORG_ID, {"event": "ready"}) == {"status": True}

        post.return_value = bad_resp
        assert call_websocket(ORG_ID, {"event": "bad"})["status"] == "error"

        post.return_value = invalid_json_resp
        assert call_websocket(ORG_ID, {"event": "non_json"})["status"] == "error"

        post.side_effect = requests.exceptions.ConnectionError("unreachable")
        assert call_websocket(ORG_ID, {"event": "down"})["status"] == "error"

    counts = _collect_counts(relay_metric_reader)
    assert counts[("client", "ok", "2xx")] == 1
    assert counts[("client", "http_error", "4xx")] == 1
    assert counts[("client", "invalid_response", "2xx")] == 1
    assert counts[("client", "transport_error", "none")] == 1


@override_settings(
    CLOUD_DEPLOYMENT="",
    WEBSOCKET_ENDPOINT="https://api.futureagi.com/call-websocket/",
)
def test_client_records_refused_vendor_endpoint(relay_metric_reader):
    with patch("model_hub.utils.requests.post") as post:
        result = call_websocket(ORG_ID, {"event": "blocked"})
    assert result["status"] == "error"
    post.assert_not_called()
    counts = _collect_counts(relay_metric_reader)
    assert counts == {("client", "vendor_endpoint_refused", "none"): 1}


@override_settings(
    CLOUD_DEPLOYMENT="",
    WEBSOCKET_ENDPOINT="http://backend/call-websocket/",
)
def test_client_records_missing_credentials(relay_metric_reader):
    with (
        patch("model_hub.utils.OrgApiKey.no_workspace_objects.get") as get_key,
        patch("model_hub.utils.requests.post") as post,
    ):
        get_key.return_value = _fake_org_key(api_key="", secret_key="")
        result = call_websocket(ORG_ID, {"event": "no_creds"})
    assert result["status"] == "error"
    post.assert_not_called()
    counts = _collect_counts(relay_metric_reader)
    assert counts == {("client", "missing_credentials", "none"): 1}


@override_settings(
    CLOUD_DEPLOYMENT="",
    WEBSOCKET_ENDPOINT="http://backend/call-websocket/",
)
def test_client_relay_remains_fail_open_when_metrics_raise():
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.raise_for_status.return_value = None
    ok_resp.json.return_value = {"status": True}

    with (
        patch("model_hub.utils.OrgApiKey.no_workspace_objects.get") as get_key,
        patch("model_hub.utils.requests.post", return_value=ok_resp),
        patch(
            "tfc.utils.websocket_relay_metrics._get_counter",
            side_effect=RuntimeError("meter unavailable"),
        ),
    ):
        get_key.return_value = _fake_org_key()
        assert call_websocket(ORG_ID, {"event": "ok"}) == {"status": True}


def test_server_records_ok_delivery_failed_and_missing_org(relay_metric_reader):
    view = CallWebsocketView()
    post_handler = inspect.unwrap(CallWebsocketView.post)
    org = SimpleNamespace(id=uuid.UUID(ORG_ID))

    req_missing_org = SimpleNamespace(
        organization=None,
        validated_data={"message": {"a": 1}, "send_to_uuid": False},
    )
    resp_missing = post_handler(view, req_missing_org)
    assert resp_missing.status_code == 403

    req_ok = SimpleNamespace(
        organization=org,
        validated_data={"message": {"a": 1}, "send_to_uuid": False},
    )
    ok_layer = SimpleNamespace(group_send=AsyncMock(return_value=None))
    with patch("tfc.views.socket.get_channel_layer", return_value=ok_layer):
        resp_ok = post_handler(view, req_ok)
    assert resp_ok.status_code == 200

    broken_layer = SimpleNamespace(
        group_send=AsyncMock(side_effect=RuntimeError("broker down"))
    )
    with patch("tfc.views.socket.get_channel_layer", return_value=broken_layer):
        resp_err = post_handler(view, req_ok)
    assert resp_err.status_code == 400

    counts = _collect_counts(relay_metric_reader)
    assert counts == {
        ("server", "missing_organization", "4xx"): 1,
        ("server", "ok", "2xx"): 1,
        ("server", "delivery_failed", "4xx"): 1,
    }
