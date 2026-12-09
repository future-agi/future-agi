# ruff: noqa: F401, F811
"""Settled entries: a periodic schedule publishes the backlog, late rows included.

A ledger row whose commit lags more than LATE_WINDOW behind the publication
watermark is missed by live reads. The schedule publishes it within one run
for every provisioned consumer, without waiting for a recovery; a second run
does nothing, and a row the stream cannot carry stays quarantined.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from agentcc.models.settled_entries import (
    AgentccSettledEntriesFeed,
    AgentccSettledEntryQuarantine,
    AgentccSettledEntrySequence,
)
from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
    _drain,
    _spend,
    clock,
    consumer,
    ee,
    ledger,
    provisioning_on,
)
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import ALL_SCHEDULES, agentcc_managed

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SCHEDULE_ID = "agentcc-settled-entries-publish"
ACTIVITY = "publish_settled_entries_backlog_activity"


def _run():
    return getattr(agentcc_managed, ACTIVITY)._original_func()


def _commit_late(organization, row, by):
    """Move the watermark past ``row`` as if ``row`` committed ``by`` late."""
    AgentccSettledEntriesFeed.objects.filter(organization=organization).update(
        published_created_at=row.created_at + by
    )


def _sequenced(row):
    return AgentccSettledEntrySequence.objects.filter(entry_id=row.pk).exists()


def test_the_publication_schedule_is_registered():
    [schedule] = [
        s
        for s in agentcc_managed.AGENTCC_MANAGED_SCHEDULES
        if s.schedule_id == SCHEDULE_ID
    ]
    assert schedule.activity_name == ACTIVITY
    assert schedule.interval_seconds == 300
    assert schedule.queue == "default"
    assert schedule in ALL_SCHEDULES
    assert ACTIVITY in _ACTIVITY_REGISTRY


def test_one_run_publishes_a_row_later_than_the_late_window(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    late = _spend(ledger, organization, 2)
    _commit_late(organization, late, stream.LATE_WINDOW + timedelta(days=3))
    assert not _sequenced(late)

    with capture_logs() as logs:
        counts = _run()

    assert _sequenced(late)
    assert counts["published"] == 1 and counts["errors"] == 0
    assert (
        AgentccSettledEntriesFeed.objects.get(organization=organization).last_sequence
        == 2
    )
    # Counts only: no organization's rows or identifiers in the summary.
    [summary] = [e for e in logs if e["event"] == "settled_entries_backlog_published"]
    assert str(late.pk) not in str(summary) and late.request_id not in str(summary)


def test_a_second_run_is_a_no_op(ledger, organization, ee, consumer, clock):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    late = _spend(ledger, organization, 2)
    _commit_late(organization, late, stream.LATE_WINDOW + timedelta(days=1))
    _run()
    sequences = list(
        AgentccSettledEntrySequence.objects.filter(organization=organization)
        .order_by("sequence")
        .values_list("entry_id", "sequence")
    )

    counts = _run()

    assert counts["published"] == 0 and counts["errors"] == 0
    assert (
        list(
            AgentccSettledEntrySequence.objects.filter(organization=organization)
            .order_by("sequence")
            .values_list("entry_id", "sequence")
        )
        == sequences
    )


def test_a_quarantined_row_stays_quarantined(ledger, organization, ee, consumer, clock):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    # A row the stream cannot carry (a request id with a space). The ledger's
    # amount-sign constraint forbids the positive spend this test used before.
    bad = ledger.ManagedCreditEntry.objects.create(
        organization=organization,
        kind="spend",
        amount_micros=-5,
        idempotency_key=f"spend:bad-{uuid.uuid4().hex[:8]}",
        request_id="has a space",
        occurred_at=timezone.now(),
    )
    _commit_late(organization, bad, stream.LATE_WINDOW + timedelta(days=1))

    _run()
    _run()

    assert not _sequenced(bad)
    assert AgentccSettledEntryQuarantine.objects.filter(entry_id=bad.pk).count() == 1


def test_an_organization_without_a_consumer_is_not_published(
    ledger, organization, clock
):
    _spend(ledger, organization, 1)

    counts = _run()

    assert counts["organizations"] == 0
    assert not AgentccSettledEntriesFeed.objects.filter(
        organization=organization
    ).exists()
