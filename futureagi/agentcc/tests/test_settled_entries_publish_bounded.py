# ruff: noqa: F401, F811
"""Settled entries: the periodic publication does bounded work per run.

The late sweep finds its candidates without holding the feed lock, resumes
from a per-feed cursor instead of scanning the whole history each run, and a
run visits a capped number of organizations, least recently swept first, so
high-pk organizations are reached in later runs.
"""

from datetime import timedelta

import pytest
from django.db import connection
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from agentcc.models.settled_entries import (
    AgentccSettledEntriesFeed,
    AgentccSettledEntrySequence,
)
from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_publish_schedule import (
    _commit_late,
    _run,
    _sequenced,
)
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
    CONSUMER,
    EE_ORG,
    _drain,
    _spend,
    clock,
    consumer,
    ee,
    ledger,
    provisioning_on,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _feed(organization):
    return AgentccSettledEntriesFeed.objects.get(organization=organization)


def _other_org(ledger, n):
    org = Organization.objects.create(name=f"Bounded org {n}")
    stream.provision_consumer(org, subject_org_id=f"ee-org-b{n}", consumer_id=f"c{n}")
    _spend(ledger, org, 1)
    return org


def test_the_late_sweep_scans_outside_the_feed_lock(
    ledger, organization, ee, consumer, clock, monkeypatch
):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    late = _spend(ledger, organization, 2)
    _commit_late(organization, late, stream.LATE_WINDOW + timedelta(days=3))

    outside = connection.in_atomic_block and len(connection.savepoint_ids)
    seen = []
    real = stream._unpublished

    def spy(rows):
        seen.append((len(connection.savepoint_ids), "IN (" in str(rows.query)))
        return real(rows)

    monkeypatch.setattr(stream, "_unpublished", spy)
    _run()

    assert _sequenced(late)
    # A scan outside any batch transaction, and every in-lock re-filter is
    # restricted to the candidate ids found by it.
    assert any(depth == outside for depth, _ in seen), seen
    assert all(restricted for depth, restricted in seen if depth > outside), seen


def test_the_sweep_resumes_from_its_cursor_each_run(
    ledger, organization, ee, consumer, clock, monkeypatch
):
    first = [_spend(ledger, organization, n) for n in (1, 2)]
    _drain(ee, organization)
    late = [_spend(ledger, organization, n) for n in (3, 4, 5, 6)]
    _commit_late(organization, late[-1], stream.LATE_WINDOW + timedelta(days=3))
    monkeypatch.setattr(stream, "LATE_SCAN_CHUNK", 2)
    monkeypatch.setattr(stream, "PUBLISH_MAX_BATCHES", 1)

    _run()
    assert _feed(organization).swept_through_entry_id == first[-1].pk
    assert not any(_sequenced(r) for r in late)

    _run()
    assert _feed(organization).swept_through_entry_id == late[1].pk
    assert [_sequenced(r) for r in late] == [True, True, False, False]

    _run()
    assert all(_sequenced(r) for r in late)


def test_a_finished_pass_starts_over_so_new_late_rows_are_found(
    ledger, organization, ee, consumer, clock, monkeypatch
):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    monkeypatch.setattr(stream, "LATE_SCAN_CHUNK", 2)
    monkeypatch.setattr(stream, "PUBLISH_MAX_BATCHES", 1)
    marker = _spend(ledger, organization, 2)
    _commit_late(organization, marker, stream.LATE_WINDOW + timedelta(days=3))
    for _ in range(3):
        _run()
    later = _spend(ledger, organization, 3)
    _commit_late(organization, later, stream.LATE_WINDOW + timedelta(days=4))

    for _ in range(4):
        _run()

    assert _sequenced(later)


def test_a_run_visits_a_capped_number_of_organizations_and_rotates(
    ledger, organization, ee, consumer, clock, monkeypatch
):
    _spend(ledger, organization, 1)
    others = [_other_org(ledger, n) for n in (1, 2)]
    orgs = [organization, *others]
    monkeypatch.setattr(stream, "MAX_ORGS_PER_RUN", 1)

    reached = []
    for _ in range(3):
        counts = _run()
        assert counts["organizations"] == 1
        reached.append(
            {
                o.pk
                for o in orgs
                if AgentccSettledEntrySequence.objects.filter(organization=o).exists()
            }
        )

    assert [len(r) for r in reached] == [1, 2, 3]
    assert reached[-1] == {o.pk for o in orgs}


def test_a_run_stops_before_its_deadline_and_the_rest_wait_for_the_next(
    ledger, organization, ee, consumer, clock, monkeypatch
):
    _spend(ledger, organization, 1)
    _other_org(ledger, 1)
    _other_org(ledger, 2)
    monkeypatch.setattr(stream, "PUBLISH_RUN_BUDGET_SECONDS", 0)

    counts = _run()

    assert counts["organizations"] == 1
    assert counts["deferred"] == 2
    assert _run()["organizations"] == 1


def test_the_pending_count_covers_more_rows_than_one_run_publishes(
    ledger, organization, ee, consumer, clock, monkeypatch
):
    monkeypatch.setattr(stream, "PUBLISH_BATCH_SIZE", 2)
    monkeypatch.setattr(stream, "PUBLISH_MAX_BATCHES", 2)
    for n in range(1, 6):
        _spend(ledger, organization, n)

    first = _run()
    second = _run()

    assert first["published"] == 4 and first["pending"] == 1
    assert second["published"] == 1 and second["pending"] == 0


def test_one_organization_raising_does_not_stop_the_next(
    ledger, organization, ee, consumer, clock, monkeypatch
):
    _spend(ledger, organization, 1)
    other = _other_org(ledger, 1)
    real = stream.publish_backlog

    def flaky(ledger_, org, **kwargs):
        if org.pk == organization.pk:
            raise RuntimeError("boom")
        return real(ledger_, org, **kwargs)

    monkeypatch.setattr(stream, "publish_backlog", flaky)

    counts = _run()

    assert counts["errors"] == 1 and counts["organizations"] == 1
    assert AgentccSettledEntrySequence.objects.filter(organization=other).exists()
    assert not AgentccSettledEntrySequence.objects.filter(
        organization=organization
    ).exists()


def test_a_missing_ledger_skips_the_run_with_no_counts(
    ledger, organization, consumer, clock, monkeypatch
):
    def unavailable():
        raise stream.LedgerUnavailable()

    monkeypatch.setattr(stream, "_ledger", unavailable)

    assert _run() == {}


def test_no_logged_event_carries_a_row_id(ledger, organization, ee, consumer, clock):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    late = _spend(ledger, organization, 2)
    _commit_late(organization, late, stream.LATE_WINDOW + timedelta(days=3))

    with capture_logs() as logs:
        _run()

    assert logs
    for event in logs:
        assert str(late.pk) not in str(event)
        assert late.request_id not in str(event)
        assert late.idempotency_key not in str(event)
