"""A platform call that waited for held credit is one use, however often it was sent.

Every try has its own entry in the request log. The entries here have the fields
that a gateway sent for a call it refused and then answered.
"""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey, AgentccEmailAlert, AgentccRequestLog
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services.log_ingestion import ingest_request_logs
from ee.usage.models.usage import PlanEntitlement
from ee.usage.schemas.event_types import BillingEventType

STORAGE_MODES = {"off": 0, "raw_050": 1}
CUSTOMER_KEY = "key-of-a-customer"
REPEAT = {"tags": ["credit-repeat"]}


def _sent(org, request_id, **fields):
    return {
        "request_id": request_id,
        "request_origin": "fa_internal_service",
        "auth_key_id": "internal-service",
        "model": "claude-haiku-5-5",
        "provider": "anthropic-direct",
        "status_code": 200,
        "latency_ms": 12,
        "tags": None,
        "request_body": {"messages": [{"role": "user", "content": "Judge this."}]},
        "metadata": {"org_id": str(org.id), "key_org_id": str(org.id)},
        **fields,
    }


def _refused(org, request_id, **fields):
    refusal = {
        "status_code": 402,
        "is_error": True,
        "error_code": "managed_credits_insufficient",
        "error_source": "gateway",
    }
    return _sent(org, request_id, **{**refusal, **fields})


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
        gateway_key_id=CUSTOMER_KEY, name="customer", organization=organization
    )
    return request.param


@pytest.fixture
def take_in(storage_mode):
    """Take in one batch and return the requests and the stored bytes it counted."""
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
        patch(
            "agentcc.services.log_ingestion.emit_gateway_log_bytes"
        ) as emit_log_bytes,
    ):

        def run(entries):
            emit.reset_mock()
            emit_log_bytes.reset_mock()
            ingest_request_logs(entries)
            events = [call.args[0] for call in emit.call_args_list]
            requests = BillingEventType.GATEWAY_REQUEST
            return (
                sum(e.amount for e in events if e.event_type == requests),
                sum(c.kwargs["stored_bytes"] for c in emit_log_bytes.call_args_list),
            )

        yield run


@pytest.mark.integration
@pytest.mark.parametrize("batches", ["together", "one by one"])
def test_a_call_answered_after_a_wait_is_one_use(
    take_in, storage_mode, organization, batches
):
    tries = [
        _refused(organization, "first"),
        *(_refused(organization, f"repeat-{n}", **REPEAT) for n in range(6)),
        _sent(organization, "answered", **REPEAT),
    ]
    each = [tries] if batches == "together" else [[one] for one in tries]
    assert sum(take_in(batch)[0] for batch in each) == 1
    if storage_mode != "off":
        # People still find every try in the request log.
        rows = AgentccRequestLog.no_workspace_objects.filter(organization=organization)
        assert rows.count() == len(tries)


@pytest.mark.integration
def test_a_call_refused_to_the_end_is_one_use(take_in, organization):
    tries = [_refused(organization, "first")]
    tries += [_refused(organization, f"repeat-{n}", **REPEAT) for n in range(7)]
    assert take_in(tries)[0] == 1


@pytest.mark.integration
def test_only_a_refused_repeat_adds_no_stored_bytes(
    take_in, storage_mode, organization
):
    first = take_in([_refused(organization, "first")])[1]
    refused = take_in([_refused(organization, "repeat", **REPEAT)])[1]
    answered = take_in([_sent(organization, "answered", **REPEAT)])[1]
    assert refused == 0
    if storage_mode == "off":
        assert (first, answered) == (0, 0)
    else:
        assert first > 0
        assert answered > 0


@pytest.fixture
def notified(storage_mode, organization):
    """What a batch tells people: (event, request) pairs, and the requests for a mail."""
    AgentccWebhook.no_workspace_objects.create(
        organization=organization,
        name="on-call",
        url="https://hooks.example.invalid/on-call",
        events=["request.completed", "error.occurred"],
        is_active=True,
    )
    AgentccEmailAlert.objects.create(
        organization=organization,
        name="on-call",
        recipients=["on-call@example.com"],
        events=["error.occurred"],
        provider="sendgrid",
        cooldown_minutes=0,
    )
    record = "agentcc.services.alert_dispatcher.record_request_events"

    def run(entries):
        AgentccWebhookEvent.no_workspace_objects.filter(
            organization=organization
        ).delete()
        with patch(record) as recorded:
            ingest_request_logs(entries)
        events = AgentccWebhookEvent.no_workspace_objects.filter(
            organization=organization, deleted=False
        )
        return (
            sorted((e.event_type, e.payload["request_id"]) for e in events),
            [
                event["context"]["request_id"]
                for call in recorded.call_args_list
                for told in call.args[1].values()
                for event in told
            ],
        )

    return run


@pytest.mark.integration
def test_a_refused_repeat_tells_nobody(take_in, notified, storage_mode, organization):
    first = notified([_refused(organization, "first")])
    repeats = notified([_refused(organization, f"r-{n}", **REPEAT) for n in range(3)])
    answered = notified(
        [_refused(organization, "r-3", **REPEAT), _sent(organization, "ok", **REPEAT)]
    )
    assert repeats == ([], [])
    if storage_mode == "off":
        assert first == answered == ([], [])
        return
    both = [("error.occurred", "first"), ("request.completed", "first")]
    assert first == (both, ["first"])
    assert answered == ([("request.completed", "ok")], [])


@pytest.mark.integration
def test_any_other_failed_try_is_told(take_in, notified, storage_mode, organization):
    """A repeat that fails for another reason, and a customer's own tag."""
    customer = {"auth_key_id": CUSTOMER_KEY, "request_origin": "", **REPEAT}
    for entry in (
        _refused(organization, "other", error_code="provider_error", **REPEAT),
        _refused(organization, "customer", **customer),
    ):
        events, mails = notified([entry])
        told = [] if storage_mode == "off" else [entry["request_id"]]
        assert [r for name, r in events if name == "error.occurred"] == told
        assert mails == told


@pytest.mark.integration
@pytest.mark.parametrize("origin", [None, "", "customer"])
def test_the_same_tag_on_a_customer_request_changes_nothing(
    take_in, storage_mode, organization, origin
):
    """Its own metadata cannot name the platform as the sender either."""
    customer = {"auth_key_id": CUSTOMER_KEY, "request_origin": origin, **REPEAT}
    refused = _refused(organization, "customer-refused", **customer)
    refused["metadata"]["request_origin"] = "fa_internal_service"
    answered = _sent(organization, "customer-answered", **customer)
    requests, stored = take_in([refused, answered])
    assert requests == 2
    assert (stored > 0) is (storage_mode != "off")
    _, refused_alone = take_in([_refused(organization, "customer-2", **customer)])
    assert (refused_alone > 0) is (storage_mode != "off")


@pytest.mark.integration
def test_other_platform_calls_are_counted_as_before(take_in, organization):
    others = [
        _sent(organization, "plain"),
        _sent(organization, "tagged", tags=["team:a"]),
        _refused(organization, "not enough"),
    ]
    assert take_in(others)[0] == 3
