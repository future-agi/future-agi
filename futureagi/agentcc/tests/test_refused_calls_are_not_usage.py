"""A request that the gateway refused because usage had reached a limit is no use.

The refused tries stay in the request log, where people look for them, but they
are not counted, and neither is the size of their log text: both would push the
usage further over the limit that refused them.
"""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.services.log_ingestion import _stored_payload_bytes, ingest_request_logs
from ee.usage.models.usage import PlanEntitlement
from ee.usage.schemas.event_types import BillingEventType

KEY_ID = "key-refused-calls"
STORAGE_MODES = {"off": 0, "raw_050": 1}


def _entry(org, request_id, **fields):
    return {
        "request_id": request_id,
        "auth_key_id": KEY_ID,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "latency_ms": 12,
        "metadata": {"org_id": str(org.id), "key_org_id": str(org.id)},
        **fields,
    }


def _refused(org, request_id, code, **fields):
    """The entry of a refused request, as the gateway sends it."""
    return _entry(
        org,
        request_id,
        **{
            "provider": "",
            "status_code": 429,
            "is_error": True,
            "error_code": code,
            "error_source": "gateway",
            **fields,
        },
    )


@pytest.fixture(params=sorted(STORAGE_MODES))
def storage_mode(request, organization):
    PlanEntitlement.all_objects.update_or_create(
        organization=organization,
        feature="gateway_log_storage_mode",
        plan="custom",
        defaults={
            "value_int": STORAGE_MODES[request.param],
            "value_bool": None,
            "deleted": False,
        },
    )
    AgentccAPIKey.objects.create(
        gateway_key_id=KEY_ID, name="refused-calls", organization=organization
    )
    return request.param


@pytest.fixture
def counted(storage_mode):
    """Take in log entries and return the requests counted for each batch."""
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
        patch("ee.usage.services.metering.publish_quotas_for_org") as publish,
    ):

        def take_in(entries):
            emit.reset_mock()
            publish.reset_mock()
            ingest_request_logs(entries)
            return [
                call.args[0].amount
                for call in emit.call_args_list
                if call.args[0].event_type == BillingEventType.GATEWAY_REQUEST
            ]

        take_in.limits_renewed_for = lambda: [c.args[0] for c in publish.call_args_list]
        take_in.log_storage = lambda: [
            (call.args[0].amount, call.args[0].properties["rows"])
            for call in emit.call_args_list
            if call.args[0].event_type == BillingEventType.GATEWAY_LOG_BYTES
        ]
        yield take_in


@pytest.mark.integration
@pytest.mark.parametrize(
    ("code", "category"), [("usage_paused", "budget"), ("quota_exceeded", "")]
)
def test_a_refused_request_is_not_counted(
    counted, storage_mode, organization, code, category
):
    refused = [
        _refused(organization, f"refused-{n}", code, error_category=category)
        for n in range(3)
    ]

    assert counted([_entry(organization, "answered"), *refused]) == [1]
    if storage_mode != "off":
        assert (
            AgentccRequestLog.no_workspace_objects.filter(
                organization=organization, status_code=429
            ).count()
            == 3
        )


@pytest.mark.integration
def test_a_batch_of_refused_requests_counts_nothing(counted, organization):
    batch = [_refused(organization, f"only-{n}", "usage_paused") for n in range(5)]

    assert counted(batch) == []


@pytest.mark.integration
def test_the_log_text_of_a_refused_request_is_not_paid_storage(
    counted, storage_mode, organization
):
    text = {"messages": [{"role": "user", "content": "What is a quota?"}]}
    refused = [
        _refused(organization, f"text-{code}", code, request_body=text)
        for code in ("usage_paused", "quota_exceeded")
    ]
    rows = AgentccRequestLog.no_workspace_objects.filter(organization=organization)

    counted(refused)
    assert counted.log_storage() == []
    assert rows.count() == (0 if storage_mode == "off" else 2)

    late = _refused(organization, "text-late", "usage_paused", request_body=text)
    counted([_entry(organization, "text-answered", request_body=text), late])
    if storage_mode == "off":
        assert counted.log_storage() == []
        return
    assert rows.get(request_id="text-late").request_body == text
    answered = rows.get(request_id="text-answered")
    assert counted.log_storage() == [(_stored_payload_bytes(answered), 1)]


@pytest.mark.integration
@pytest.mark.parametrize("code", ["usage_paused", "quota_exceeded"])
def test_a_refused_request_renews_the_limits_the_gateway_reads(
    counted, organization, code
):
    """They expire after an hour, and the organization has no counted usage that
    would renew them. The gateway must not go on without the real ones."""
    counted([_refused(organization, f"late-{n}", code) for n in range(3)])
    assert counted.limits_renewed_for() == [str(organization.id)]

    counted([_entry(organization, "answered later")])
    assert counted.limits_renewed_for() == []


@pytest.mark.integration
@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"error_source": "provider"}, id="the provider said it"),
        pytest.param({"error_category": "provider"}, id="the provider failed"),
        pytest.param({"error_source": None}, id="nobody is named"),
        pytest.param({"error_code": "rate_limit_exceeded"}, id="another refusal"),
        pytest.param({"status_code": 502, "error_code": None}, id="another failure"),
    ],
)
def test_every_other_failed_request_is_counted_as_before(
    counted, storage_mode, organization, fields
):
    entry = _refused(organization, "other", "quota_exceeded", **fields)

    assert counted([entry]) == [1]
    assert len(counted.log_storage()) == (0 if storage_mode == "off" else 1)
