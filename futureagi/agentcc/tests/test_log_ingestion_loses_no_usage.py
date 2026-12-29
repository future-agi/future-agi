"""Every request the gateway reports is metered once.

A request is marked as seen by its saved log row, or by its counted id when logs
are not stored. The gateway sends a batch again when it gets an error, and what is
marked as seen is not metered again.
"""

from unittest.mock import patch

import pytest
from django.db import OperationalError

from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.services import log_ingestion
from agentcc.services.log_ingestion import _stored_payload_bytes, ingest_request_logs
from agentcc.tests.test_gateway_log_storage_mode import KEY_ID, _entry, _set_mode
from ee.usage.schemas.event_types import BillingEventType

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

REQUESTS = BillingEventType.GATEWAY_REQUEST.value
SEMANTIC_HITS = BillingEventType.GATEWAY_CACHE_HIT.value
LOG_BYTES = BillingEventType.GATEWAY_LOG_BYTES.value
SEMANTIC_HIT = {"cache_hit": True, "metadata": {"cache_status": "hit_semantic"}}


@pytest.fixture(autouse=True)
def gateway_key(organization):
    return AgentccAPIKey.objects.create(
        gateway_key_id=KEY_ID, name="payer", organization=organization
    )


@pytest.fixture
def metered():
    """The billed quantity of each event type so far."""
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):

        def amounts():
            totals = {}
            for call in emit.call_args_list:
                event = call.args[0]
                totals[event.event_type] = (
                    totals.get(event.event_type, 0) + event.amount
                )
            return totals

        yield amounts


def _batch(org):
    return [
        _entry(org, "call-1"),
        _entry(org, "call-2"),
        _entry(org, "hit-1", **SEMANTIC_HIT),
    ]


def _stored_bytes(org):
    rows = AgentccRequestLog.no_workspace_objects.filter(organization=org)
    return sum(_stored_payload_bytes(row) for row in rows)


def _assert_metered_once(org, mode, metered):
    amounts = metered()
    assert (amounts.get(REQUESTS), amounts.get(SEMANTIC_HITS)) == (2, 1)
    assert amounts.get(LOG_BYTES, 0) == _stored_bytes(org)
    assert (_stored_bytes(org) > 0) == (mode != "off")


@pytest.mark.parametrize("mode", ["raw_050", "off"])
def test_a_failed_read_of_the_keys_loses_no_usage(organization, metered, mode):
    _set_mode(organization, mode)
    with (
        patch.object(
            log_ingestion, "_rl_metering_key_ids", side_effect=OperationalError("gone")
        ),
        pytest.raises(OperationalError),
    ):
        ingest_request_logs(_batch(organization))
    assert metered() == {}

    for _ in range(2):  # the gateway sends it again, here once too often
        ingest_request_logs(_batch(organization))

    _assert_metered_once(organization, mode, metered)


def test_saved_rows_are_read_back_from_the_primary(organization, metered):
    """A replica that is behind would name no saved row, and nothing be metered."""
    _set_mode(organization, "raw_050")
    save, saved = log_ingestion._save_request_logs, []

    def save_rows(*args):
        saved.append(save(*args))
        return saved[-1]

    def read_from(_router, model, **_hints):
        return "late-replica" if saved and model is AgentccRequestLog else "default"

    with (
        patch.object(log_ingestion, "_save_request_logs", save_rows),
        patch("tfc.routers.ReadReplicaRouter.db_for_read", read_from),
    ):
        ingest_request_logs(_batch(organization))

    _assert_metered_once(organization, "raw_050", metered)


def test_an_error_after_the_rows_are_written_loses_no_usage(organization, metered):
    """The late cost of a request came first, and its row cannot be completed."""
    _set_mode(organization, "raw_050")
    ingest_request_logs([_entry(organization, "call-1", settles_request=True)])
    with (
        patch.object(
            AgentccRequestLog, "save", side_effect=OperationalError("gone")
        ) as save,
        pytest.raises(OperationalError),
    ):
        ingest_request_logs(_batch(organization))
    save.assert_called_once()
    assert metered() == {}

    for _ in range(2):
        ingest_request_logs(_batch(organization))

    _assert_metered_once(organization, "raw_050", metered)


@pytest.mark.parametrize(
    ("mode", "later_step"),
    [
        ("raw_050", "_save_request_attempts"),
        ("raw_050", "_dispatch_webhook_events"),
        ("raw_050", "_send_email_alerts"),
        ("off", "_compute_cost"),
    ],
)
def test_a_process_that_ends_after_the_metering_loses_no_usage(
    organization, metered, mode, later_step
):
    _set_mode(organization, mode)
    with (
        patch.object(log_ingestion, later_step, side_effect=SystemExit),
        pytest.raises(SystemExit),
    ):
        ingest_request_logs(_batch(organization))

    ingest_request_logs(_batch(organization))

    _assert_metered_once(organization, mode, metered)


LONG = "u" * 300


@pytest.mark.parametrize(
    ("kind", "event_type"),
    [({}, REQUESTS), (SEMANTIC_HIT, SEMANTIC_HITS)],
    ids=["request", "semantic-hit"],
)
@pytest.mark.parametrize(
    ("field", "length"),
    [
        ("user_id", 255),
        ("model", 255),
        ("resolved_model", 255),
        ("provider", 255),
        ("routing_strategy", 100),
    ],
)
def test_a_value_longer_than_its_column_is_shortened(
    organization, metered, field, length, kind, event_type
):
    _set_mode(organization, "raw_050")
    for _ in range(2):
        ingest_request_logs([_entry(organization, "long", **{field: LONG}, **kind)])

    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert getattr(row, field) == LONG[:length]
    assert metered() == {event_type: 1, LOG_BYTES: _stored_payload_bytes(row)}


# The gateway's spool never keeps these: a batch it delivers later has none.
CONTENT = ("request_body", "response_body", "request_headers")


def _from_the_spool(batch):
    return [{k: v for k, v in e.items() if k not in CONTENT} for e in batch]


@pytest.mark.parametrize("spooled_first", [False, True])
@pytest.mark.parametrize(
    "text", ["before\x00after", "\ud800"], ids=["nul", "surrogate"]
)
@pytest.mark.parametrize("field", CONTENT)
def test_content_the_database_refuses_is_left_out_of_the_row(
    organization, metered, field, text, spooled_first
):
    """The row is stored, so the same request from the spool is not a new one."""
    _set_mode(organization, "raw_050")
    bad = {field: {"text": text}}
    batch = [
        _entry(organization, "call", **bad),
        _entry(organization, "hit", **SEMANTIC_HIT, **bad),
        _entry(organization, "fine"),
    ]
    deliveries = [batch, batch, _from_the_spool(batch)]
    for delivery in reversed(deliveries) if spooled_first else deliveries:
        ingest_request_logs(delivery)

    rows = AgentccRequestLog.no_workspace_objects.filter(organization=organization)
    assert {r.request_id: r.response_body is None for r in rows} == {
        "call": True,
        "hit": True,
        "fine": spooled_first,
    }
    assert metered() == {
        REQUESTS: 2,
        SEMANTIC_HITS: 1,
        LOG_BYTES: _stored_bytes(organization),
    }


@pytest.mark.parametrize(
    "modes", [("raw_050", "off"), ("off", "raw_050")], ids="-".join
)
def test_refused_content_is_metered_once_when_storage_is_switched(
    organization, metered, modes
):
    """Between two deliveries of the same batch."""
    bad = {"response_body": {"text": "before\x00after"}}
    batch = [
        _entry(organization, "call", **bad),
        _entry(organization, "hit", **SEMANTIC_HIT, **bad),
    ]
    for mode in modes:
        _set_mode(organization, mode)
        ingest_request_logs(batch)

    amounts = metered()
    assert (amounts.get(REQUESTS), amounts.get(SEMANTIC_HITS)) == (1, 1)


def test_refused_content_after_the_late_cost_is_metered_once(organization, metered):
    _set_mode(organization, "raw_050")
    ingest_request_logs([_entry(organization, "call", settles_request=True, cost=0.5)])
    batch = [_entry(organization, "call", response_body={"text": "a\x00b"})]
    for delivery in (batch, batch, _from_the_spool(batch)):
        ingest_request_logs(delivery)

    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert (float(row.cost), row.response_body) == (0.5, None)
    assert metered() == {REQUESTS: 1, LOG_BYTES: _stored_payload_bytes(row)}


OUT_OF_RANGE = {"total_tokens": 2**40}


def test_a_request_whose_row_is_refused_is_metered_once_without_bytes(
    organization, metered
):
    """Sent four times: twice whole, then in smaller batches, then from the spool."""
    _set_mode(organization, "raw_050")
    call = _entry(organization, "refused-call", **OUT_OF_RANGE)
    hit = _entry(organization, "refused-hit", **SEMANTIC_HIT, **OUT_OF_RANGE)
    stored = _entry(organization, "stored")
    whole = [stored, call, hit]
    for batch in (whole, whole, [hit], [call, stored], _from_the_spool(whole)):
        ingest_request_logs(batch)

    row = AgentccRequestLog.no_workspace_objects.get(organization=organization)
    assert row.request_id == "stored"
    assert metered() == {
        REQUESTS: 2,
        SEMANTIC_HITS: 1,
        LOG_BYTES: _stored_payload_bytes(row),
    }


def test_a_refused_row_of_the_platform_stays_free(organization, metered):
    _set_mode(organization, "raw_050")
    AgentccAPIKey.no_workspace_objects.filter(gateway_key_id=KEY_ID).update(
        is_platform_key=True
    )
    ingest_request_logs([_entry(organization, "refused", **OUT_OF_RANGE)])
    assert metered() == {}


def test_an_error_after_a_refused_row_loses_no_usage(organization, metered):
    _set_mode(organization, "raw_050")
    batch = [
        *_batch(organization),
        _entry(organization, "refused", **OUT_OF_RANGE),
    ]
    with (
        patch.object(
            log_ingestion,
            "_complete_rows_whose_cost_came_first",
            side_effect=OperationalError("gone"),
        ),
        pytest.raises(OperationalError),
    ):
        ingest_request_logs(batch)
    assert metered() == {}

    for _ in range(2):
        ingest_request_logs(batch)

    amounts = metered()
    assert (amounts.get(REQUESTS), amounts.get(SEMANTIC_HITS)) == (3, 1)
    assert amounts.get(LOG_BYTES) == _stored_bytes(organization)
