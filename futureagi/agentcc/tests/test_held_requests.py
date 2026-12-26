"""The gateway keeps a place for each request of an organization with a request limit
until the request is counted. The log of the request says which way the place ends."""

from unittest.mock import patch

import pytest
import redis

from agentcc.models import AgentccAPIKey
from agentcc.services.log_ingestion import ingest_request_logs
from ee.usage.models.usage import PlanEntitlement
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.services import emitter, held_requests

KEY_ID = "key-held-requests"
PLATFORM_KEY_ID = "key-held-requests-platform"
IN_TWO_MINUTES = 4_000_000_000_000  # Unix ms; the end does not matter here


def _entry(org, request_id, **fields):
    metadata = {"org_id": str(org.id), "key_org_id": str(org.id)}
    return {
        "request_id": request_id,
        "auth_key_id": KEY_ID,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "latency_ms": 12,
        **fields,
        "metadata": {**metadata, **fields.get("metadata", {})},
    }


def _refused(org, request_id):
    return _entry(
        org,
        request_id,
        provider="",
        status_code=429,
        is_error=True,
        error_code="usage_paused",
        error_source="gateway",
    )


@pytest.fixture(params=[0, 1], ids=["nothing stored", "logs stored"])
def org(request, organization):
    PlanEntitlement.all_objects.update_or_create(
        organization=organization,
        feature="gateway_log_storage_mode",
        plan="custom",
        defaults={"value_int": request.param, "value_bool": None, "deleted": False},
    )
    AgentccAPIKey.objects.create(
        gateway_key_id=KEY_ID, name="held", organization=organization
    )
    AgentccAPIKey.objects.create(
        gateway_key_id=PLATFORM_KEY_ID,
        name="held-platform",
        organization=organization,
        is_platform_key=True,
    )
    yield organization
    emitter.get_redis().delete(held_requests.places_key(str(organization.id)))


@pytest.fixture
def take_in(org):
    """Take in log entries. Returns the usage events of the requests."""
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
        patch("ee.usage.services.metering.publish_quotas_for_org"),
    ):

        def run(*entries):
            emit.reset_mock()
            ingest_request_logs(list(entries))
            events = [call.args[0] for call in emit.call_args_list]
            return [
                e for e in events if e.event_type == BillingEventType.GATEWAY_REQUEST
            ]

        yield run


def _hold(org, *request_ids):
    emitter.get_redis().zadd(
        held_requests.places_key(str(org.id)),
        dict.fromkeys(request_ids, IN_TWO_MINUTES),
    )


def _held(org):
    return set(emitter.get_redis().zrange(held_requests.places_key(str(org.id)), 0, -1))


@pytest.mark.django_db
def test_counted_requests_keep_their_places_until_the_event_is_counted(org, take_in):
    _hold(org, "first", "second", "still-running")

    [event] = take_in(_entry(org, "first"), _entry(org, "second"))

    assert event.amount == 2
    assert event.properties["held_requests"] == ["first", "second"]
    assert _held(org) == {"first", "second", "still-running"}


@pytest.mark.django_db
def test_requests_that_do_not_count_give_their_places_back(org, take_in):
    _hold(org, "counted", "cached", "platform", "paid-by-platform", "refused")

    [event] = take_in(
        _entry(org, "counted"),
        _entry(
            org, "cached", cache_hit=True, metadata={"cache_status": "hit_semantic"}
        ),
        _entry(org, "platform", auth_key_id=PLATFORM_KEY_ID),
        _entry(org, "paid-by-platform", metadata={"key_billing": "platform_funded"}),
        _refused(org, "refused"),
    )

    assert event.amount == 1
    assert event.properties["held_requests"] == ["counted"]
    assert _held(org) == {"counted"}


@pytest.mark.django_db
def test_a_batch_without_any_use_gives_its_places_back_too(org, take_in):
    _hold(org, "platform", "still-running")

    assert take_in(_entry(org, "platform", auth_key_id=PLATFORM_KEY_ID)) == []

    assert _held(org) == {"still-running"}


@pytest.mark.django_db
def test_only_requests_that_hold_a_place_are_named(org, take_in):
    [event] = take_in(_entry(org, "without-a-limit"))
    assert "held_requests" not in event.properties

    _hold(org, "with-a-place")
    [event] = take_in(_entry(org, "with-a-place"), _entry(org, "came-before-the-limit"))
    assert event.amount == 2
    assert event.properties["held_requests"] == ["with-a-place"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "client",
    [redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=1), object()],
    ids=["Redis is away", "an error that nobody thought of"],
)
def test_requests_are_counted_whatever_becomes_of_their_places(org, take_in, client):
    _hold(org, "first")

    with patch.object(held_requests, "_redis", return_value=client):
        [event] = take_in(_entry(org, "first"), _entry(org, "second"))

    assert event.amount == 2
    assert "held_requests" not in event.properties


@pytest.mark.django_db
@pytest.mark.parametrize("org", [0], indirect=True, ids=["nothing stored"])
def test_a_request_id_that_is_no_text_costs_no_count(org, take_in):
    """The database does not store such an id, so not with stored logs."""
    _hold(org, "first")

    [event] = take_in(_entry(org, "first"), _entry(org, "\ud800"), _entry(org, "third"))

    assert event.amount == 3
