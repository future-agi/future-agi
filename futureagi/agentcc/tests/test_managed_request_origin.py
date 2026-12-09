"""The gateway service path is logged but never billed by ingestion."""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.services import log_ingestion

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]


@pytest.fixture
def gateway_key(organization):
    return AgentccAPIKey.objects.create(
        organization=organization,
        gateway_key_id="managed-origin-test-key",
        name="ordinary customer key",
        metadata={"request_origin": "fa_internal_service"},
    )


@pytest.fixture
def emit_mock():
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        yield emit


def _entry(key, request_id, **changes):
    return {
        "request_id": request_id,
        "auth_key_id": key.gateway_key_id,
        "timestamp": "2026-11-01T09:00:00Z",
        "model": "origin-test-model",
        "status_code": 200,
        "billing_mode": "managed",
        **changes,
    }


@pytest.mark.parametrize("cache_hit", [False, True])
def test_service_origin_is_logged_without_either_usage_event(
    organization, gateway_key, emit_mock, cache_hit
):
    entry = _entry(
        gateway_key,
        "service-only",
        cache_hit=cache_hit,
        request_origin="fa_internal_service",
    )

    assert log_ingestion.ingest_request_logs([entry]) == 1

    row = AgentccRequestLog.no_workspace_objects.get(
        organization=organization, request_id="service-only"
    )
    assert row.cache_hit is cache_hit
    emit_mock.assert_not_called()


@pytest.mark.parametrize("cache_hit", [False, True])
def test_mixed_batch_excludes_service_request_from_count_and_event_identity(
    organization, gateway_key, emit_mock, cache_hit
):
    entries = [
        _entry(gateway_key, "customer", cache_hit=cache_hit),
        _entry(
            gateway_key,
            "service",
            cache_hit=cache_hit,
            request_origin="fa_internal_service",
        ),
    ]

    assert log_ingestion.ingest_request_logs(entries) == 2

    emit_mock.assert_called_once()
    event = emit_mock.call_args.args[0]
    prefix = "agentcc:cache_hit:" if cache_hit else "agentcc:req:"
    assert event.event_type == ("gateway_cache_hit" if cache_hit else "gateway_request")
    assert event.amount == 1
    assert event.event_id == log_ingestion._usage_event_id(
        prefix, organization.id, ["customer"]
    )
    assert (
        AgentccRequestLog.no_workspace_objects.filter(organization=organization).count()
        == 2
    )
    # A redelivery still logs and bills neither request twice.
    assert log_ingestion.ingest_request_logs(entries) == 0
    emit_mock.assert_called_once()


@pytest.mark.parametrize("cache_hit", [False, True])
@pytest.mark.parametrize(
    "origin_fields",
    [
        {},
        {"request_origin": None},
        {"request_origin": "customer"},
        {"request_origin": "FA_INTERNAL_SERVICE"},
        {"request_origin": "fa_internal_service "},
        {"metadata": {"request_origin": "fa_internal_service"}},
        {"request_headers": {"request_origin": "fa_internal_service"}},
    ],
    ids=["absent", "null", "other", "case", "whitespace", "metadata", "header"],
)
def test_only_exact_top_level_origin_excludes_usage(
    organization, gateway_key, emit_mock, cache_hit, origin_fields
):
    # Even the key's tenant-editable metadata claims the internal origin.
    # Neither that metadata nor a request header grants this exclusion.
    entry = _entry(
        gateway_key, "customer-control", cache_hit=cache_hit, **origin_fields
    )

    assert log_ingestion.ingest_request_logs([entry]) == 1

    emit_mock.assert_called_once()
    event = emit_mock.call_args.args[0]
    assert event.amount == 1
    assert event.event_type == ("gateway_cache_hit" if cache_hit else "gateway_request")


@pytest.mark.parametrize("cache_hit", [False, True])
def test_past_retention_meter_also_excludes_service_origin(
    organization, gateway_key, emit_mock, cache_hit
):
    entries = [
        _entry(gateway_key, "old-customer", cache_hit=cache_hit),
        _entry(
            gateway_key,
            "old-service",
            cache_hit=cache_hit,
            request_origin="fa_internal_service",
        ),
    ]
    with patch.object(
        log_ingestion,
        "_retention_cutoff",
        return_value=log_ingestion._parse_datetime("2026-11-02T00:00:00Z"),
    ):
        assert log_ingestion.ingest_request_logs(entries) == 0

    assert not AgentccRequestLog.no_workspace_objects.filter(
        organization=organization
    ).exists()
    emit_mock.assert_called_once()
    event = emit_mock.call_args.args[0]
    assert event.amount == 1
    prefix = "agentcc:cache_hit:" if cache_hit else "agentcc:req:"
    assert event.event_id == log_ingestion._usage_event_id(
        prefix, organization.id, ["old-customer"]
    )
