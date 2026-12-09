# ruff: noqa: F401, F811
"""Settled-entries stream, third review: outages, real transactions, indexes.

Pins the third review of the r2.1b producer: a store outage during the
credential lookup is ``settled_entries_unavailable``, never a 500; each
publication batch is a real transaction even under ATOMIC_REQUESTS; the
batch and sweep queries have an index; a feed published before watermarks
resumes without re-sequencing a row; concurrent publishers and concurrent
first reads stay consistent; and a row that commits later than LATE_WINDOW
is still published by an explicit recovery.
"""

import json
import threading
from datetime import timedelta
from unittest import mock

import pytest
from django.db import DatabaseError, OperationalError, connection, connections
from django.urls import resolve

from agentcc.models.settled_entries import (
    AgentccSettledEntriesConsumer,
    AgentccSettledEntriesFeed,
    AgentccSettledEntrySequence,
)
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
    ACK,
    CONSUMER,
    EE_ORG,
    LIST,
    RECOVER,
    T0,
    _ack,
    _client_for,
    _client_for_same,
    _drain,
    _list,
    _ok,
    _post,
    _recover,
    _refused,
    _spend,
    _subject,
    clock,
    consumer,
    ee,
    ledger,
    provisioning_on,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

ROUTES = {
    "list": lambda client, org: _list(client, org, None),
    "ack": lambda client, org: _ack(client, org, "sec1." + "a" * 43, "sep_" + "0" * 32),
    "recover": lambda client, org: _recover(
        client, org, "rec-1", {"kind": "checkpoint_lost"}
    ),
}


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(stream, "PUBLISH_BATCH_SIZE", 3)
    monkeypatch.setattr(stream, "PUBLISH_MAX_BATCHES", 2)


# --- P2: an outage during the credential lookup -------------------------------------


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize(
    "outage",
    [
        OperationalError("server closed the connection unexpectedly"),
        DatabaseError("connection reset"),
        stream.LedgerUnavailable(),
    ],
    ids=["operational", "database", "ledger"],
)
def test_an_outage_during_the_credential_lookup_is_unavailable(
    ledger, organization, ee, consumer, clock, route, outage
):
    _spend(ledger, organization, 1)
    with mock.patch.object(provisioning, "authenticate", side_effect=outage):
        response = ROUTES[route](ee, organization)
    _refused(response, "settled_entries_unavailable", 503, applied="no")
    consumer.refresh_from_db()
    assert consumer.checkpoint_sequence == 0 and not consumer.has_progress


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_an_outage_with_a_malformed_body_is_still_unavailable(
    organization, ee, consumer, route
):
    path = {"list": LIST, "ack": ACK, "recover": RECOVER}[route]
    with mock.patch.object(
        provisioning, "authenticate", side_effect=OperationalError("down")
    ):
        response = _post(ee, path, {"unexpected": True})
    _refused(response, "settled_entries_unavailable", 503, applied="no")


def test_the_credential_is_looked_up_once_per_request(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    with mock.patch.object(
        provisioning, "authenticate", wraps=provisioning.authenticate
    ) as lookup:
        _ok(_list(ee, organization, None))
    assert lookup.call_count == 1


# --- P3: each publication batch is a real transaction -------------------------------


@pytest.mark.parametrize("name", ["", "ack/", "recover/"])
def test_the_routes_opt_out_of_atomic_requests_on_every_database(name):
    view = resolve(LIST + name).func
    assert set(connections) <= set(getattr(view, "_non_atomic_requests", set()))


@pytest.mark.django_db(transaction=True)
def test_each_batch_commits_independently_even_under_atomic_requests(
    ledger, organization, ee, consumer, clock, small_batches, monkeypatch
):
    for alias in connections:
        monkeypatch.setitem(connections.settings[alias], "ATOMIC_REQUESTS", True)
    for n in range(1, 8):
        _spend(ledger, organization, n)
    seen_by_another_connection = []
    original = stream._publish_batch

    def count_elsewhere():
        try:
            seen_by_another_connection.append(
                AgentccSettledEntrySequence.objects.filter(
                    organization=organization
                ).count()
            )
        finally:
            connection.close()

    def watching(*args, **kwargs):
        # Before each batch, another connection sees every earlier batch.
        reader = threading.Thread(target=count_elsewhere)
        reader.start()
        reader.join(timeout=30)
        return original(*args, **kwargs)

    with mock.patch.object(stream, "_publish_batch", watching):
        _ok(_list(ee, organization, None))
    assert seen_by_another_connection == [0, 3]


# --- P3: the batch and sweep queries have an index ------------------------------------


def test_settled_rows_are_indexed_by_organization_kind_time_and_id(ledger):
    model = ledger.ManagedCreditEntry
    wanted = ["organization", "kind", "created_at", "id"]
    assert any(index.fields == wanted for index in model._meta.indexes)
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(
            cursor, model._meta.db_table
        )
    assert any(
        c["index"] and c["columns"] == ["organization_id", "kind", "created_at", "id"]
        for c in constraints.values()
    )


# --- P3: a feed published before watermarks existed -------------------------------------


def test_a_legacy_feed_resumes_without_resequencing_a_row(
    ledger, organization, ee, consumer, clock
):
    one, two, three = (_spend(ledger, organization, n) for n in (1, 2, 3))
    # The old publication sequenced by "not yet published": ``two`` committed
    # late and took the last sequence although ``three`` is newer.
    for sequence, row in enumerate((one, three, two), start=1):
        AgentccSettledEntrySequence.objects.create(
            organization=organization, entry_id=row.pk, sequence=sequence
        )
    AgentccSettledEntriesFeed.objects.create(organization=organization, last_sequence=3)
    four = _spend(ledger, organization, 4)

    entries, _ = _drain(ee, organization)

    assert [(e["entryId"], e["sequence"]) for e in entries] == [
        (str(one.pk), "1"),
        (str(three.pk), "2"),
        (str(two.pk), "3"),
        (str(four.pk), "4"),
    ]
    feed = AgentccSettledEntriesFeed.objects.get(organization=organization)
    assert feed.last_sequence == 4 and feed.published_entry_id == four.pk


# --- P3: concurrency ----------------------------------------------------------------------


def _run_together(count, target):
    barrier = threading.Barrier(count)
    errors = []

    def run(index):
        try:
            barrier.wait(timeout=10)
            target(index)
        except Exception as error:  # surfaced below, not swallowed
            errors.append(error)
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_concurrent_publishers_assign_each_row_one_contiguous_sequence(
    ledger, organization, consumer, small_batches
):
    rows = [_spend(ledger, organization, n) for n in range(1, 21)]
    done = []

    def publish(_):
        done.append(stream.publish_backlog(ledger, organization, bounded=False))

    _run_together(4, publish)

    assert done == [True] * 4
    sequenced = list(
        AgentccSettledEntrySequence.objects.filter(organization=organization)
        .order_by("sequence")
        .values_list("entry_id", "sequence")
    )
    assert [sequence for _, sequence in sequenced] == list(range(1, 21))
    # Publication order is the (created_at, id) order, whichever thread won.
    expected = sorted(rows, key=lambda row: (row.created_at, row.id))
    assert [entry_id for entry_id, _ in sequenced] == [row.pk for row in expected]
    feed = AgentccSettledEntriesFeed.objects.get(organization=organization)
    assert feed.last_sequence == 20


@pytest.mark.django_db(transaction=True)
def test_concurrent_publishers_while_rows_keep_arriving(
    ledger, organization, consumer, small_batches
):
    for n in range(1, 10):
        _spend(ledger, organization, n)

    def work(index):
        if index == 0:
            for n in range(10, 19):
                _spend(ledger, organization, n)
        else:
            stream.publish_backlog(ledger, organization, bounded=False)

    _run_together(3, work)
    stream.publish_backlog(ledger, organization, bounded=False)

    sequences = list(
        AgentccSettledEntrySequence.objects.filter(organization=organization)
        .order_by("sequence")
        .values_list("sequence", flat=True)
    )
    assert sequences == list(range(1, 19))


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_reads_share_one_pending_page(
    ledger, organization, ee, consumer, clock, small_batches
):
    for n in range(1, 6):
        _spend(ledger, organization, n)
    answers = []

    def read(_):
        response = _list(_client_for_same(organization, ee), organization, None)
        answers.append((response.status_code, json.loads(response.content)))

    _run_together(4, read)

    assert [status for status, _ in answers] == [200] * 4
    values = [body["value"] for _, body in answers]
    assert all(value == values[0] for value in values)
    assert [e["sequence"] for e in values[0]["entries"]] == ["1", "2", "3", "4", "5"]
    consumer.refresh_from_db()
    assert consumer.pending_page_id == values[0]["pageId"]
    assert (
        AgentccSettledEntrySequence.objects.filter(organization=organization).count()
        == 5
    )


# --- P3: a row that commits later than LATE_WINDOW ------------------------------------------


def _commit_late(organization, row, by):
    """Move the watermark past ``row`` as if ``row`` committed ``by`` late."""
    AgentccSettledEntriesFeed.objects.filter(organization=organization).update(
        published_created_at=row.created_at + by
    )


def test_a_row_later_than_the_late_window_is_not_on_live_pages(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _, cursor = _drain(ee, organization)
    late = _spend(ledger, organization, 2)
    _commit_late(organization, late, stream.LATE_WINDOW + timedelta(minutes=1))

    entries, _ = _drain(ee, organization, cursor)

    # Live reads only sweep LATE_WINDOW behind the watermark: bounded work.
    assert entries == []
    assert not AgentccSettledEntrySequence.objects.filter(entry_id=late.pk).exists()


def test_a_recovery_publishes_a_row_later_than_the_late_window(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _drain(ee, organization)
    late = _spend(ledger, organization, 2)
    _commit_late(organization, late, stream.LATE_WINDOW + timedelta(days=3))

    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))

    assert recovery["coversThroughSequence"] == "2"
    entries, _ = _drain(ee, organization, recovery["cursor"])
    assert [e["entryId"] for e in entries] == [str(_first(organization)), str(late.pk)]


def test_a_recovery_sweeps_more_late_rows_than_one_batch(
    ledger, organization, ee, consumer, clock, small_batches
):
    _spend(ledger, organization, 0)
    _drain(ee, organization)
    late = [_spend(ledger, organization, n) for n in range(1, 8)]
    _commit_late(organization, late[-1], stream.LATE_WINDOW + timedelta(days=1))

    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))

    assert recovery["coversThroughSequence"] == "8"
    assert (
        AgentccSettledEntrySequence.objects.filter(
            entry_id__in=[row.pk for row in late]
        ).count()
        == 7
    )


def _first(organization):
    return AgentccSettledEntrySequence.objects.get(
        organization=organization, sequence=1
    ).entry_id
