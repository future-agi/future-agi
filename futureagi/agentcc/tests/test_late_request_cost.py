"""The cost of a request that the gateway learns after it has logged the request.

A background response is logged when it is created, without usage. The first read
of its final answer sends a second entry with the same request ID and
``settles_request``: it is the cost of that request, not one more request.

A stream that its caller stopped is logged with ``cost_pending``. Its cost comes the
same way, with ``settles_pending``. Until then it is neither priced nor unpriced.
"""

import itertools
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import OperationalError, connections
from django.db.models import JSONField, Value

from accounts.models.organization import Organization
from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
    AgentccSavedLogRetention,
    AgentccSpendLedger,
)
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services import (
    analytics,
    cost_pricing,
    export,
    log_ingestion,
    request_metrics,
    retention,
)
from agentcc.services.log_ingestion import ingest_request_logs
from ee.usage.models.usage import PlanEntitlement
from ee.usage.schemas.event_types import BillingEventType

KEY_ID = "key-late-cost"
REQUEST_ID = "01LATECOST"
COST = Decimal("0.007500")

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _entries(org, started=None):
    """The two entries of a background response, as the gateway sends them."""
    identity = {
        "auth_key_name": "payer",
        "billing_mode": "byok",
        "key_org_id": str(org.id),
        "org_id": str(org.id),
    }
    common = {
        "request_id": REQUEST_ID,
        "generation_id": REQUEST_ID,
        "timestamp": (started or datetime.now(UTC)).isoformat(),
        "auth_key_id": KEY_ID,
        "user_id": "end-user",
        "model": "gpt-4o",
        "resolved_model": "gpt-4o",
        "provider": "openai",
        "status_code": 200,
        "is_stream": False,
        "is_error": False,
        "cache_hit": False,
        "content_mode": "full",
    }
    request = {
        **common,
        "latency_ms": 120,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": 0,
        "cost_source": "unpriced",
        "session_id": "session-1",
        "request_body": {"input": "hi", "background": True},
        "metadata": {**identity, "cost_source": "unpriced", "timeout_ms": "60000"},
    }
    late_cost = {
        **common,
        "settles_request": True,
        "latency_ms": 5_000_000,
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "total_tokens": 1500,
        "cost": 0.0075,
        "cost_source": "catalogue",
        "cost_upstream": 0.0075,
        "metadata": {**identity, "cost_source": "catalogue", "cost": "0.007500"},
    }
    return request, late_cost


def _store_no_logs(organization):
    PlanEntitlement.all_objects.update_or_create(
        organization=organization,
        feature="gateway_log_storage_mode",
        plan="custom",
        defaults={"value_int": 0, "value_bool": None, "deleted": False},
    )


def _overview(organization):
    now = datetime.now(UTC)
    overview = analytics.get_overview_kpis(
        AgentccRequestLog.no_workspace_objects.filter(organization=organization),
        now - timedelta(hours=1),
        now + timedelta(minutes=5),
        metric_buckets=AgentccRequestMetricBucket.no_workspace_objects.filter(
            organization=organization
        ),
    )
    return (
        overview["total_requests"]["value"],
        overview["total_cost"]["priced_requests"],
        overview["total_cost"]["unpriced_requests"],
        overview["total_cost"]["value"]
        and Decimal(str(overview["total_cost"]["value"])),
    )


@pytest.fixture(autouse=True)
def gateway_key(organization):
    return AgentccAPIKey.objects.create(
        gateway_key_id=KEY_ID, name="payer", organization=organization
    )


@pytest.fixture
def metered():
    """The number of requests metered so far."""
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        yield lambda: sum(
            call.args[0].amount
            for call in emit.call_args_list
            if call.args[0].event_type == BillingEventType.GATEWAY_REQUEST.value
        )


def _assert_one_request_with_its_cost(organization):
    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert (row.input_tokens, row.output_tokens, row.total_tokens) == (1000, 500, 1500)
    assert (row.cost, row.cost_source) == (COST, "catalogue")
    assert (row.latency_ms, row.session_id) == (120, "session-1")
    assert row.request_body == {"input": "hi", "background": True}
    assert row.metadata["cost_source"] == "catalogue"
    assert row.metadata["timeout_ms"] == "60000"
    assert log_ingestion._COST_CAME_FIRST not in row.metadata
    assert _overview(organization) == (1, 1, 0, COST)


# Every order in which the two entries can come, each batch sent up to twice.
ORDERS = {
    "one batch": [(0, 1)],
    "one batch, cost first": [(1, 0)],
    "one batch, twice": [(0, 1), (0, 1)],
    "two batches": [(0,), (1,)],
    "cost first": [(1,), (0,)],
    "each sent twice": [(0,), (0,), (1,), (1,)],
    "cost first, each sent twice": [(1,), (1,), (0,), (0,)],
    "all sent again, the other way round": [(0,), (1,), (1,), (0,)],
}


@pytest.mark.parametrize("batches", ORDERS.values(), ids=ORDERS.keys())
class TestAnyOrder:
    def test_stored(self, organization, metered, batches):
        AgentccWebhook.objects.create(
            organization=organization,
            name="completed",
            url="https://example.com/webhook",
            events=["request.completed"],
            is_active=True,
        )
        entries = _entries(organization)
        for batch in batches:
            ingest_request_logs([deepcopy(entries[i]) for i in batch])

        _assert_one_request_with_its_cost(organization)
        assert metered() == 1
        assert AgentccWebhookEvent.no_workspace_objects.count() == 1

    def test_not_stored(self, organization, metered, batches):
        _store_no_logs(organization)
        entries = _entries(organization)
        for batch in batches:
            ingest_request_logs([deepcopy(entries[i]) for i in batch])

        assert not AgentccRequestLog.all_objects.filter(
            organization=organization
        ).exists()
        assert _overview(organization) == (1, 1, 0, COST)
        bucket = AgentccRequestMetricBucket.objects.get(organization=organization)
        assert (bucket.total_tokens, bucket.latency_ms_sum) == (1500, 120)
        assert metered() == 1


def test_a_cost_whose_request_never_comes_is_kept_and_not_metered(
    organization, metered
):
    _, late_cost = _entries(organization)
    ingest_request_logs([late_cost])

    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert (row.cost, row.total_tokens, row.latency_ms) == (COST, 1500, 0)
    assert metered() == 0


def test_a_request_saved_at_the_same_moment_gets_its_cost(organization, metered):
    request, late_cost = _entries(organization)
    set_late_cost = log_ingestion._set_late_cost
    calls = itertools.count()

    def request_comes_after_the_first_look(org, late):
        found = set_late_cost(org, late)
        if next(calls) == 0:
            assert not found
            ingest_request_logs([request])
        return found

    with patch.object(
        log_ingestion, "_set_late_cost", request_comes_after_the_first_look
    ):
        ingest_request_logs([late_cost])

    _assert_one_request_with_its_cost(organization)
    assert metered() == 1


STATES = ["request saved", "cost first", "expired", "off"]


def _entries_in(state, organization):
    """The two entries, when the late cost finds its request in ``state``."""
    started = datetime.now(UTC)
    if state == "off":
        _store_no_logs(organization)
    if state == "expired":
        started -= timedelta(days=2)
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            is_active=True,
            privacy={"retention": {"request_log_days": 1}},
        )
        AgentccSavedLogRetention.objects.create(
            organization=organization, request_log_days=1
        )
    request, late_cost = _entries(organization, started)
    if state in ("request saved", "off"):
        ingest_request_logs([request])
    return request, late_cost


def _assert_booked_once(state, organization, metered, request):
    if state == "expired":
        assert not AgentccRequestLog.no_workspace_objects.exists()
        ledger = AgentccSpendLedger.no_workspace_objects.get(organization=organization)
        assert (ledger.cost, ledger.request_count) == (COST, 1)
        return
    if state == "cost first":
        assert metered() == 0
        ingest_request_logs([request])
    if state != "off":
        _assert_one_request_with_its_cost(organization)
    assert _overview(organization) == (1, 1, 0, COST)
    assert metered() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("state", STATES)
def test_two_workers_book_a_late_cost_once(organization, metered, state):
    request, late_cost = _entries_in(state, organization)
    # Neither worker goes on before both have looked for the request's row.
    both = threading.Barrier(2, timeout=20)
    set_late_cost = log_ingestion._set_late_cost
    waited = threading.local()

    def look_together(org, late):
        found = set_late_cost(org, late)
        if not getattr(waited, "done", False):
            waited.done = True
            both.wait()
        return found

    def worker():
        try:
            if state == "off":
                both.wait()
            ingest_request_logs([deepcopy(late_cost)])
        finally:
            connections.close_all()

    with (
        patch.object(log_ingestion, "_set_late_cost", look_together),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        for done in [pool.submit(worker) for _ in range(2)]:
            done.result()

    _assert_booked_once(state, organization, metered, request)


@pytest.mark.parametrize(
    ("state", "failing"),
    [(state, (request_metrics, "_take")) for state in STATES]
    + [("expired", (retention, "add_to_spend_ledger"))],
)
def test_a_late_cost_survives_a_database_that_does_not_answer(
    organization, metered, state, failing
):
    """The gateway gets an error and sends the batch again, here once too often."""
    request, late_cost = _entries_in(state, organization)
    with (
        patch.object(*failing, side_effect=OperationalError("gone")),
        pytest.raises(OperationalError),
    ):
        ingest_request_logs([deepcopy(late_cost)])
    for _ in range(2):
        ingest_request_logs([deepcopy(late_cost)])

    _assert_booked_once(state, organization, metered, request)


def test_no_request_id_reads_like_the_late_cost_of_another(organization):
    request, late_cost = _entries(organization)
    other = {**request, "request_id": f"{REQUEST_ID}:late-cost"}
    quoted = {**request, "request_id": f"{REQUEST_ID!r}:late-cost"}
    entries = [other, quoted, request, late_cost]
    assert len(request_metrics.first_sighting(organization, entries)) == 4
    assert request_metrics.first_sighting(organization, entries) == []


def test_an_unpriced_late_cost_stays_unpriced(organization):
    for stored in (True, False):
        if not stored:
            AgentccRequestLog.no_workspace_objects.all().delete()
            _store_no_logs(organization)
        request, late_cost = _entries(organization)
        for entry in (request, late_cost):
            entry["model"] = entry["resolved_model"] = "a-model-nothing-prices"
        late_cost["cost"], late_cost["cost_source"] = 0, "unpriced"
        late_cost["metadata"]["cost_source"] = "unpriced"
        ingest_request_logs([request, late_cost])

        assert _overview(organization)[:3] == (1, 0, 1)


def test_a_caller_cannot_mark_its_request(organization, metered):
    request, _ = _entries(organization)
    request["metadata"].update(settles_request="true", cost_came_first=True)
    ingest_request_logs([request])

    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert log_ingestion._COST_CAME_FIRST not in row.metadata
    assert metered() == 1


def test_another_organizations_request_is_not_touched(organization):
    other = Organization.objects.create(name="other")
    request, _ = _entries(other)
    request["auth_key_id"] = ""
    ingest_request_logs([request])
    _, late_cost = _entries(organization)
    ingest_request_logs([late_cost])

    row = AgentccRequestLog.no_workspace_objects.get(organization=other)
    assert (row.cost, row.total_tokens) == (0, 0)

    # An entry that names an organization other than its key's is not used.
    late_cost["metadata"]["org_id"] = late_cost["metadata"]["key_org_id"] = str(
        other.id
    )
    ingest_request_logs([late_cost])
    row.refresh_from_db()
    assert row.cost == 0


@pytest.mark.parametrize("purged_before_the_cost", [True, False])
def test_the_spend_ledger_takes_the_cost_once(
    organization, metered, purged_before_the_cost
):
    """The ledger takes the spend of a request log when the log expires."""
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        is_active=True,
        privacy={"retention": {"request_log_days": 1}},
    )
    AgentccSavedLogRetention.objects.create(
        organization=organization, request_log_days=1
    )
    started = datetime.now(UTC) - timedelta(days=2)
    request, late_cost = _entries(organization, started)

    ingest_request_logs([request])
    if purged_before_the_cost:
        retention.purge_expired_request_logs()
        assert not AgentccRequestLog.no_workspace_objects.exists()
        assert not AgentccSpendLedger.no_workspace_objects.exists()
    for _ in range(2):  # the gateway sends the batch again
        ingest_request_logs([deepcopy(late_cost)])
        # A deleted request does not come back.
        assert AgentccRequestLog.no_workspace_objects.exists() is not (
            purged_before_the_cost
        )
    for _ in range(2):
        retention.purge_expired_request_logs()
        ingest_request_logs([deepcopy(late_cost)])

    assert not AgentccRequestLog.no_workspace_objects.exists()
    ledger = AgentccSpendLedger.no_workspace_objects.get(organization=organization)
    assert (ledger.cost, ledger.request_count) == (COST, 1)
    assert ledger.spend_date == started.date()
    assert (ledger.api_key_id, ledger.key_name) == (KEY_ID, "payer")
    assert metered() == 1


UNKNOWN_MODEL = "a-model-nothing-prices"


def _stopped(org):
    """The two entries of a stream that its caller stopped."""
    request, late_cost = _entries(org)
    request.update(cost_pending=True, is_stream=True)
    late_cost.update(settles_pending=True, is_stream=True)
    return request, late_cost


def _groups(organization):
    """How many logs are unpriced and priced, and the cost that each log counts with."""
    logs = AgentccRequestLog.no_workspace_objects.filter(organization=organization)
    costs = logs.annotate(counted=cost_pricing.effective_cost_expression())
    unpriced = logs.filter(cost_pricing.UNPRICED_LOG_Q)
    assert {log.id for log in unpriced} == {
        log.id for log in logs if cost_pricing.is_unpriced_log(log)
    }
    return (
        unpriced.count(),
        logs.filter(cost_pricing.PRICED_LOG_Q).count(),
        list(costs.values_list("counted", flat=True)),
    )


def _bucket(organization):
    bucket = AgentccRequestMetricBucket.objects.get(organization=organization)
    return bucket.request_count, bucket.unpriced_request_count, bucket.cost


@pytest.mark.parametrize("batches", ORDERS.values(), ids=ORDERS.keys())
class TestAStoppedCallInAnyOrder:
    def test_stored(self, organization, metered, batches):
        entries = _stopped(organization)
        for batch in batches:
            ingest_request_logs([deepcopy(entries[i]) for i in batch])

        _assert_one_request_with_its_cost(organization)
        row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
        assert "cost_pending" not in row.metadata
        assert _groups(organization) == (0, 1, [COST])
        assert metered() == 1

    def test_not_stored(self, organization, metered, batches):
        _store_no_logs(organization)
        entries = _stopped(organization)
        for batch in batches:
            ingest_request_logs([deepcopy(entries[i]) for i in batch])

        assert _bucket(organization) == (1, 0, COST)
        assert metered() == 1

    @pytest.mark.parametrize("stored", [True, False])
    def test_its_cost_stays_unknown(self, organization, batches, stored):
        if not stored:
            _store_no_logs(organization)
        entries = _stopped(organization)
        for entry in entries:
            entry["model"] = entry["resolved_model"] = UNKNOWN_MODEL
        entries[1].update(cost=0, cost_source="unpriced")
        entries[1]["metadata"]["cost_source"] = "unpriced"
        for batch in batches:
            ingest_request_logs([deepcopy(entries[i]) for i in batch])

        if stored:
            assert _groups(organization) == (1, 0, [None])
        else:
            assert _bucket(organization) == (1, 1, 0)

    @pytest.mark.parametrize("stored", [True, False])
    def test_a_cost_of_nothing_is_not_replaced(self, organization, batches, stored):
        """The late entry has estimated tokens. They are counted, and not priced."""
        if not stored:
            _store_no_logs(organization)
        entries = _stopped(organization)
        free = {"cost_source": "provider_reported"}
        entries[1].update(cost=0, usage_estimated=True, **free)
        entries[1]["metadata"].update(cost="0.000000", usage_estimated="true", **free)
        for batch in batches:
            ingest_request_logs([deepcopy(entries[i]) for i in batch])

        if stored:
            assert _groups(organization) == (0, 1, [0])
            row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
            assert row.usage_estimated is True
        else:
            assert _bucket(organization) == (1, 0, 0)
            row = AgentccRequestMetricBucket.objects.get(organization=organization)
        tokens = (row.input_tokens, row.output_tokens, row.total_tokens)
        assert tokens == (1000, 500, 1500)


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("status,is_error", [(499, False), (502, True)])
@pytest.mark.parametrize("cost_first", [False, True])
def test_a_late_cost_keeps_the_status_of_its_request(
    organization, metered, stored, status, is_error, cost_first
):
    if not stored:
        _store_no_logs(organization)
    request, late_cost = _stopped(organization)
    request.update(status_code=status, is_error=is_error)
    entries = [late_cost, request] if cost_first else [request, late_cost]
    for entry in entries:
        ingest_request_logs([entry])

    assert _overview(organization) == (1, 1, 0, COST)
    assert metered() == 1
    if stored:
        row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
        assert (row.status_code, row.is_error) == (status, is_error)
        assert row.latency_ms == request["latency_ms"]
    else:
        bucket = AgentccRequestMetricBucket.objects.get(organization=organization)
        assert bucket.error_count == int(is_error)


@pytest.mark.parametrize("sent", [1, 2])
def test_a_stopped_call_waits_for_its_cost(organization, metered, sent):
    request, _ = _stopped(organization)
    for _ in range(sent):
        ingest_request_logs([deepcopy(request)])

    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert row.metadata["cost_pending"] is True
    assert (row.cost, row.cost_source) == (0, "unpriced")
    assert _groups(organization) == (0, 0, [None])
    assert _overview(organization)[:3] == (1, 0, 0)
    assert export._csv_cell(row, "cost") == ""
    assert export._json_field(row, "cost") is None
    assert metered() == 1


def test_the_mark_alone_makes_a_call_wait(organization):
    request, _ = _stopped(organization)
    del request["cost_source"], request["metadata"]["cost_source"]
    ingest_request_logs([request])

    assert _groups(organization) == (0, 0, [None])


@pytest.mark.parametrize("sent", [1, 2])
def test_a_stopped_call_that_is_not_stored_is_not_unpriced(organization, metered, sent):
    _store_no_logs(organization)
    request, _ = _stopped(organization)
    for _ in range(sent):
        ingest_request_logs([deepcopy(request)])

    assert _bucket(organization) == (1, 0, 0)
    assert metered() == 1


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("model", ["gpt-4o", UNKNOWN_MODEL])
def test_a_waiting_call_is_not_priced_from_the_catalogue(organization, stored, model):
    if not stored:
        _store_no_logs(organization)
    request, _ = _stopped(organization)
    request.update(model=model, resolved_model=model, prompt_tokens=1000)
    with patch.object(log_ingestion.logger, "warning") as warning:
        ingest_request_logs([request])

    assert "gateway_unknown_model_pricing" not in [
        c.args[0] for c in warning.mock_calls
    ]
    if stored:
        row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
        assert row.cost == 0
    else:
        assert _bucket(organization) == (1, 0, 0)
    assert log_ingestion._event_cost(request) is None


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("value", ["true", 1, "", None, False])
def test_only_a_true_mark_counts(organization, stored, value):
    if not stored:
        _store_no_logs(organization)
    request, late_cost = _entries(organization)
    request["cost_pending"] = late_cost["settles_pending"] = value
    ingest_request_logs([request])
    if stored:
        assert _groups(organization) == (1, 0, [None])
    else:
        assert _bucket(organization) == (1, 1, 0)

    ingest_request_logs([late_cost])
    assert _overview(organization) == (1, 1, 0, COST)


@pytest.mark.parametrize("name", ["cost_pending", " Cost_Pending "])
def test_a_caller_cannot_make_its_request_wait(organization, name):
    request, _ = _entries(organization)
    request["metadata"][name] = True
    ingest_request_logs([request])

    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert name not in row.metadata
    assert _groups(organization) == (1, 0, [None])


@pytest.mark.parametrize("metadata", [Value(None, JSONField()), {}, {"team": "a"}])
@pytest.mark.parametrize("cost", [Decimal("0"), COST])
def test_a_log_without_a_cost_source_counts_as_priced(organization, metadata, cost):
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id="old",
        started_at=datetime.now(UTC),
        cost=cost,
        metadata=metadata,
    )
    assert _groups(organization) == (0, 1, [cost])


def test_a_late_cost_brings_the_provider_cost_and_our_part(organization):
    request, late_cost = _stopped(organization)
    request["metadata"].update(cost_base="0.001", cost_markup_percent="1")
    ingest_request_logs([request, deepcopy(late_cost)])
    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert row.metadata["cost_base"] == "0.001"
    assert row.metadata["cost_markup_percent"] == "1"

    late_cost["metadata"].update(cost_base="0.007", cost_markup_percent="5")
    ingest_request_logs([late_cost])
    row.refresh_from_db()
    assert row.metadata["cost_base"] == "0.007"
    assert row.metadata["cost_markup_percent"] == "5"
