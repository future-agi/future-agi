# ruff: noqa: F401, F811
"""Settled-entries stream: only served revisions, bounded publication, quarantine.

Pins the second review of the r2.1b producer: a consumer is never answered
with a revision this build does not serve; a long ledger history is published
in bounded short transactions; a ledger row the stream cannot carry is
quarantined instead of blocking every page; and the smaller hardening items
(authentication order, foreign recovery ids, re-provisioning, the safe-integer
bound, the page id index, simultaneous ACKs, a broken enterprise ledger).
"""

import importlib
import json
import threading
import uuid
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from agentcc.models.settled_entries import (
    AgentccSettledEntriesConsumer,
    AgentccSettledEntriesCursor,
    AgentccSettledEntriesFeed,
    AgentccSettledEntrySequence,
)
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


# --- only served contract revisions -----------------------------------------------


def test_moving_a_consumer_to_r21c_is_the_explicit_reprovision(organization, consumer):
    # FA-8 serves r2.1c: the explicit call moves the consumer (new epoch).
    moved = stream.set_contract_revision(consumer, "r2.1c")
    assert moved.contract_revision == "r2.1c"
    # Moving back to r2.1b stays possible, again explicitly.
    assert stream.set_contract_revision(consumer, "r2.1b").contract_revision == "r2.1b"


def test_operator_command_refuses_an_unknown_revision(organization, consumer):
    with pytest.raises(CommandError, match="r9"):
        call_command(
            "agentcc_settled_entries_consumer",
            "set-revision",
            "--consumer-id",
            CONSUMER,
            "--revision",
            "r9",
            stdout=StringIO(),
        )
    consumer.refresh_from_db()
    assert consumer.contract_revision == "r2.1b"


@pytest.mark.parametrize("route", ["list", "ack"])
def test_a_consumer_recorded_at_r21c_never_gets_v21b_entries(
    ledger, organization, ee, consumer, clock, route
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    AgentccSettledEntriesConsumer.objects.filter(pk=consumer.pk).update(
        contract_revision="r2.1c"
    )
    calls = {
        "list": lambda: _list(ee, organization, page["cursor"]),
        "ack": lambda: _ack(ee, organization, page["cursor"], page["pageId"]),
    }
    response = calls[route]()
    # The v2.1b page pinned before the revision changed is never answered.
    _refused(response, "subject_mismatch", 403)
    assert b"settled-entry/v2.1b" not in response.content
    consumer.refresh_from_db()
    assert consumer.checkpoint_sequence == 0 and not consumer.has_progress


def test_the_binding_hash_names_the_contract_revision(consumer):
    before = stream._binding(consumer)
    consumer.contract_revision = "r2.1c"
    assert stream._binding(consumer) != before


# --- bounded publication --------------------------------------------------------------


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(stream, "PUBLISH_BATCH_SIZE", 3)
    monkeypatch.setattr(stream, "PUBLISH_MAX_BATCHES", 2)


def test_a_large_backlog_is_published_a_few_batches_per_request(
    ledger, organization, ee, consumer, clock, small_batches
):
    for n in range(1, 11):
        _spend(ledger, organization, n)

    first = _ok(_list(ee, organization, None))

    # Two batches of three, not all ten; the page says it is not caught up.
    assert len(first["entries"]) == 6
    assert first["caughtUp"] is False
    assert (
        AgentccSettledEntrySequence.objects.filter(organization=organization).count()
        == 6
    )
    assert (
        AgentccSettledEntriesFeed.objects.get(organization=organization).last_sequence
        == 6
    )

    ack = _ok(_ack(ee, organization, first["cursor"], first["pageId"]))
    second = _ok(_list(ee, organization, ack["nextCursor"]))
    assert len(second["entries"]) == 4
    assert second["caughtUp"] is True
    sequences = [int(e["sequence"]) for e in first["entries"] + second["entries"]]
    assert sequences == list(range(1, 11))
    assert len({e["entryId"] for e in first["entries"] + second["entries"]}) == 10


def test_each_batch_is_its_own_short_transaction(
    ledger, organization, ee, consumer, clock, small_batches
):
    for n in range(1, 8):
        _spend(ledger, organization, n)
    sizes = []
    original = stream._publish_batch

    def watching(*args, **kwargs):
        done = original(*args, **kwargs)
        sizes.append(
            AgentccSettledEntrySequence.objects.filter(
                organization=organization
            ).count()
        )
        return done

    with mock.patch.object(stream, "_publish_batch", watching):
        _ok(_list(ee, organization, None))
    assert sizes == [3, 6]


def test_a_row_that_commits_late_with_an_older_time_is_still_published(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _spend(ledger, organization, 2)
    entries, cursor = _drain(ee, organization)
    assert len(entries) == 2

    late = _spend(ledger, organization, 3)
    # A row whose transaction committed after the watermark moved past its
    # time: the watermark already stands after it, yet it has no sequence.
    AgentccSettledEntriesFeed.objects.filter(organization=organization).update(
        published_created_at=late.created_at + timedelta(seconds=1)
    )
    entries, _ = _drain(ee, organization, cursor)

    assert [e["entryId"] for e in entries] == [str(late.pk)]
    assert entries[0]["sequence"] == "3"


def test_a_recovery_fences_after_the_whole_backlog(
    ledger, organization, ee, consumer, clock, small_batches
):
    for n in range(1, 11):
        _spend(ledger, organization, n)

    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))

    assert recovery["coversThroughSequence"] == "10"


# --- source-row quarantine ----------------------------------------------------------------


def _bad_rows(ledger, organization):
    rows = {}
    for label, request_id, micros in (
        ("too-long", "r" * 201, 100),
        ("space", "has a space", 100),
        ("at-sign", "user@host", 100),
        ("too-large", "req-huge", 2**53),
    ):
        entry = ledger.ManagedCreditEntry.objects.create(
            organization=organization,
            kind="spend",
            amount_micros=-micros,
            idempotency_key=f"spend:{label}-{uuid.uuid4().hex[:8]}",
            request_id=request_id,
            occurred_at=T0 - timedelta(minutes=5),
        )
        rows[label] = entry
    return rows


def test_a_row_the_stream_cannot_carry_is_quarantined_not_streamed(
    ledger, organization, ee, consumer, clock
):
    from agentcc.models.settled_entries import AgentccSettledEntryQuarantine

    _spend(ledger, organization, 1)
    bad = _bad_rows(ledger, organization)
    _spend(ledger, organization, 2)

    entries, cursor = _drain(ee, organization)

    # The stream continues past the bad rows: two good entries, contiguous.
    assert [e["sequence"] for e in entries] == ["1", "2"]
    assert not {str(row.pk) for row in bad.values()} & {e["entryId"] for e in entries}
    quarantined = AgentccSettledEntryQuarantine.objects.filter(
        organization=organization
    )
    assert {q.entry_id for q in quarantined} == {row.pk for row in bad.values()}
    assert not AgentccSettledEntrySequence.objects.filter(
        entry_id__in=[row.pk for row in bad.values()]
    ).exists()
    # Later pages stay healthy and do not republish or requarantine them.
    _spend(ledger, organization, 3)
    entries, _ = _drain(ee, organization, cursor)
    assert [e["sequence"] for e in entries] == ["3"]
    assert quarantined.count() == 4


def test_quarantine_is_logged_and_visible_to_operators(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    bad = _bad_rows(ledger, organization)
    with mock.patch.object(stream.logger, "warning") as warning:
        _drain(ee, organization)
    events = [call.args[0] for call in warning.call_args_list]
    assert "settled_entries_quarantined" in events
    logged = json.dumps([call.kwargs for call in warning.call_args_list], default=str)
    # Counts and reasons, never the offending identifier text.
    assert "user@host" not in logged and "has a space" not in logged

    out = StringIO()
    call_command(
        "agentcc_settled_entries_consumer",
        "quarantine",
        "--org",
        str(organization.pk),
        stdout=out,
    )
    described = json.loads(out.getvalue())
    assert described["count"] == 4
    assert {item["entry_id"] for item in described["entries"]} == {
        str(row.pk) for row in bad.values()
    }
    assert sum(described["by_reason"].values()) == 4


def test_a_quarantined_row_does_not_block_recovery(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    _bad_rows(ledger, organization)
    recovery = _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))
    assert recovery["coversThroughSequence"] == "1"


# --- smaller hardening ----------------------------------------------------------------


@pytest.mark.parametrize(
    "send",
    [
        lambda c: c.post(LIST, data="{not json", content_type="application/json"),
        lambda c: _post(c, LIST, {"unexpected": True}),
        lambda c: _post(c, ACK, {"subject": 3}),
        lambda c: _post(c, RECOVER, []),
    ],
)
def test_an_unauthenticated_malformed_body_is_subject_mismatch(
    organization, consumer, send
):
    anonymous = APIClient()
    _refused(send(anonymous), "subject_mismatch", 403)


def test_an_authenticated_malformed_body_is_still_request_invalid(
    organization, ee, consumer
):
    _refused(
        _post(ee, LIST, {"unexpected": True}), "settled_entries_request_invalid", 400
    )


def test_another_consumers_recovery_id_is_subject_mismatch(
    ledger, organization, ee, consumer, clock
):
    stream.provision_consumer(
        organization, subject_org_id="ee-org-2", consumer_id="projector-2"
    )
    _ok(
        _recover(
            ee,
            organization,
            "rec-shared",
            {"kind": "checkpoint_lost"},
            alias="ee-org-2",
        )
    )

    _refused(
        _recover(ee, organization, "rec-shared", {"kind": "checkpoint_lost"}),
        "subject_mismatch",
        403,
    )
    assert not AgentccSettledEntriesCursor.objects.filter(
        consumer=consumer, recovery__isnull=False
    ).exists()


def test_the_same_recovery_id_in_another_organization_is_independent(
    ledger, organization, ee, consumer, clock
):
    other = Organization.objects.create(name="Other org")
    other_ee = _client_for(other)
    stream.provision_consumer(other, subject_org_id=EE_ORG, consumer_id="projector-x")
    _ok(_recover(other_ee, other, "rec-1", {"kind": "checkpoint_lost"}))
    _ok(_recover(ee, organization, "rec-1", {"kind": "checkpoint_lost"}))


def test_reprovisioning_with_another_binding_raises(organization, workspace, consumer):
    same = stream.provision_consumer(
        organization, subject_org_id=EE_ORG, consumer_id=CONSUMER
    )
    assert same.pk == consumer.pk
    with pytest.raises(ValueError, match="binding"):
        stream.provision_consumer(
            organization,
            subject_org_id=EE_ORG,
            consumer_id=CONSUMER,
            workspace=workspace,
            subject_workspace_id="ee-ws-1",
        )
    with pytest.raises(CommandError, match="binding"):
        call_command(
            "agentcc_settled_entries_consumer",
            "provision",
            "--org",
            str(organization.pk),
            "--subject-org-id",
            EE_ORG,
            "--consumer-id",
            CONSUMER,
            "--workspace",
            str(workspace.pk),
            "--subject-workspace-id",
            "ee-ws-1",
            stdout=StringIO(),
        )


def _fake_row(micros):
    return SimpleNamespace(
        id=uuid.uuid4(),
        amount_micros=-micros,
        idempotency_key="spend:x",
        request_id="req-1",
        occurred_at=T0,
        workspace_id=None,
        price_catalog_version="",
        policy_version="",
    )


def test_an_amount_beyond_the_safe_integer_range_is_refused(organization):
    fake_consumer = SimpleNamespace(
        organization_id=organization.pk,
        workspace_id=None,
        subject_workspace_id="",
        contract_revision="r2.1b",
    )
    entry = stream._entry(_fake_row(2**53 - 1), 1, fake_consumer, None)
    assert entry["actual"]["micros"] == 2**53 - 1
    with pytest.raises(stream.Refusal) as refusal:
        stream._entry(_fake_row(2**53), 1, fake_consumer, None)
    assert refusal.value.code == "settled_entries_invalid"


def test_the_reservation_fallback_is_documented():
    assert "settlementId" in (stream._entry.__doc__ or "")
    assert "fallback" in (stream._entry.__doc__ or "").lower()


def test_the_page_id_lookup_has_an_index():
    assert AgentccSettledEntriesCursor._meta.get_field("page_id").db_index is True


@pytest.mark.django_db(transaction=True)
def test_simultaneous_acks_advance_once_and_both_answer(
    ledger, organization, ee, consumer, clock
):
    _spend(ledger, organization, 1)
    page = _ok(_list(ee, organization, None))
    barrier = threading.Barrier(2)
    answers = []

    def acker():
        client = _client_for_same(organization, ee)
        try:
            barrier.wait(timeout=10)
            response = _ack(client, organization, page["cursor"], page["pageId"])
            answers.append((response.status_code, json.loads(response.content)))
        finally:
            connection.close()

    threads = [threading.Thread(target=acker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(answers) == 2
    assert [status for status, _ in answers] == [200, 200]
    values = [body["value"] for _, body in answers]
    assert sorted(value["replayed"] for value in values) == [False, True]
    assert values[0]["nextCursor"] == values[1]["nextCursor"]
    consumer.refresh_from_db()
    assert consumer.checkpoint_sequence == 1
    assert (
        AgentccSettledEntriesCursor.objects.filter(
            consumer=consumer, after_sequence=1
        ).count()
        == 1
    )


# --- the enterprise-ledger fixture ----------------------------------------------------------


def test_a_broken_enterprise_ledger_fails_the_tests_instead_of_skipping_them():
    from agentcc.tests import test_settled_entries_r21b as module

    with mock.patch.object(
        importlib, "import_module", side_effect=ImportError("broken")
    ):
        with pytest.raises(ImportError):
            module.load_ledger()


def test_a_missing_enterprise_ledger_skips():
    from agentcc.tests import test_settled_entries_r21b as module

    with mock.patch.object(importlib.util, "find_spec", return_value=None):
        with pytest.raises(pytest.skip.Exception):
            module.load_ledger()
