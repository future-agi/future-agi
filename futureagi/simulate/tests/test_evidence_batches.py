"""A large import drafts DRAFT_BATCH cases at a time: one batch in flight per
import, the next started by the server when one settles, stopped between
batches on request. Real chats and jobs on an environment built to versions;
sandboxes and the scheduler are stand-ins (test_evidence_dispatch)."""

from __future__ import annotations

import uuid

import pytest

from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessConversationMessage,
)
from simulate.selectors.evidence_import import DRAFT_BATCH
from simulate.selectors.evidence_review import batches
from simulate.services import evidence_drafts
from simulate.tests.test_evidence_dispatch import BASE_URL
from simulate.tests.test_evidence_dispatch import deletable as deletable
from simulate.tests.test_evidence_dispatch import scheduled as scheduled
from simulate.tests.test_evidence_drafts import cases as cases
from simulate.tests.test_evidence_drafts import environment as environment
from simulate.tests.test_evidence_drafts import storage as storage
from simulate.tests.test_evidence_drafts import versioning_on as versioning_on

pytestmark = pytest.mark.django_db

QUEUED = EvidenceImportCase.Status.QUEUED
PENDING = EvidenceImportCase.Status.PENDING
BLOCKED = EvidenceImportCase.Status.BLOCKED


@pytest.fixture(autouse=True)
def callbacks(settings):
    """Where a batch's sandbox calls back; a chained batch needs it."""
    settings.HARNESS_PUBLIC_BASE_URL = BASE_URL


@pytest.fixture
def large(cases):
    """An import of 45 read sources, none drafted yet."""
    evidence_import = cases[0].evidence_import
    EvidenceImportCase.objects.filter(evidence_import=evidence_import).delete()
    EvidenceImportCase.objects.bulk_create(
        EvidenceImportCase(
            evidence_import=evidence_import,
            position=i,
            source_id=str(uuid.uuid4()),
            digest="d" * 64,
            parts={},
        )
        for i in range(45)
    )
    return evidence_import


def _draft(evidence_import, user, case_ids=None):
    return evidence_drafts.start_drafting(
        evidence_import, case_ids, user=user, endpoint_base_url=BASE_URL
    )


def _fresh(evidence_import) -> EvidenceImport:
    return EvidenceImport._base_manager.get(id=evidence_import.id)


def _in_flight(evidence_import) -> list[str]:
    """The case ids the running batch's builder turn was asked to draft."""
    command = HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job_id=_fresh(evidence_import).drafting_job_id,
        role="user",
        payload___origin=evidence_drafts.ORIGIN,
    )
    return command.payload["_case_ids"]


def _count(evidence_import, status) -> int:
    return evidence_import.cases.filter(status=status).count()


def _end_badly(evidence_import):
    """The running batch's turn failed: its cases are blocked."""
    command = HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job_id=_fresh(evidence_import).drafting_job_id,
        role="user",
        payload___origin=evidence_drafts.ORIGIN,
    )
    evidence_drafts.turn_ended(str(command.conversation_id), str(command.id), "failure")


def _settle(evidence_import):
    """The running batch's turn settled and its job was deleted."""
    evidence_drafts.forget(
        str(evidence_import.id), str(_fresh(evidence_import).drafting_job_id)
    )


def test_twenty_of_forty_five_start_and_a_settled_batch_starts_the_next(
    large, user, scheduled
):
    _draft(large, user)

    first = _in_flight(large)
    assert len(first) == DRAFT_BATCH
    assert _count(large, QUEUED) == 45

    # The turn landed its drafts, then settled.
    large.cases.filter(id__in=first).update(status=EvidenceImportCase.Status.DRAFTED)
    _settle(large)

    second = _in_flight(large)
    assert len(second) == DRAFT_BATCH
    assert not set(first) & set(second)
    assert _fresh(large).drafting_batches_done == 1


def test_a_failed_turn_blocks_only_its_batch_and_the_chain_goes_on(
    large, user, scheduled
):
    conversation = _draft(large, user)
    first = _in_flight(large)
    command = HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation=conversation, role="user", payload___origin=evidence_drafts.ORIGIN
    )

    evidence_drafts.turn_ended(str(conversation.id), str(command.id), "failure")
    _settle(large)

    blocked = large.cases.filter(status=BLOCKED)
    assert sorted(str(one) for one in blocked.values_list("id", flat=True)) == sorted(
        first
    )
    assert set(blocked.values_list("reason_code", flat=True)) == {"drafting_failed"}
    assert len(_in_flight(large)) == DRAFT_BATCH
    assert _count(large, QUEUED) == 45 - DRAFT_BATCH


def test_a_request_while_a_batch_drafts_queues_and_never_starts_a_second_turn(
    large, user, scheduled
):
    ids = [str(one) for one in large.cases.values_list("id", flat=True)]
    _draft(large, user, ids[:25])
    running = _fresh(large).drafting_job_id

    assert _draft(large, user, ids[25:]) is None

    assert _fresh(large).drafting_job_id == running
    assert _count(large, QUEUED) == 45
    assert (
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            payload___origin=evidence_drafts.ORIGIN
        ).count()
        == 1
    )


def test_stop_returns_the_waiting_cases_and_keeps_the_running_batch(
    large, user, scheduled
):
    _draft(large, user)
    first = set(_in_flight(large))

    evidence_drafts.stop_batches(large)
    stopped_at = _fresh(large).drafting_stopped_at

    queued = {
        str(one)
        for one in large.cases.filter(status=QUEUED).values_list("id", flat=True)
    }
    assert queued == first
    assert _count(large, PENDING) == 45 - DRAFT_BATCH

    _end_badly(large)
    _settle(large)

    assert _fresh(large).drafting_job_id is None
    assert _count(large, BLOCKED) == DRAFT_BATCH

    evidence_drafts.stop_batches(large)

    assert _fresh(large).drafting_stopped_at == stopped_at
    assert _count(large, PENDING) == 45 - DRAFT_BATCH


def test_a_new_draft_clears_a_stop(large, user, scheduled):
    evidence_drafts.stop_batches(large)

    _draft(large, user)

    assert _fresh(large).drafting_stopped_at is None
    assert len(_in_flight(large)) == DRAFT_BATCH


def test_blocked_starting_data_blocks_every_case_with_no_builder_turn(
    large, user, scheduled
):
    EvidenceImport.objects.filter(id=large.id).update(
        starting_data=EvidenceImport.StartingData.BLOCKED
    )

    assert _draft(_fresh(large), user) is None

    assert _count(large, BLOCKED) == 45
    assert set(large.cases.values_list("reason_code", flat=True)) == {
        "no_starting_state"
    }
    assert _fresh(large).drafting_job_id is None
    assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
        payload___origin=evidence_drafts.ORIGIN
    ).exists()


@pytest.mark.parametrize(
    ("cases_left", "expected"), [(0, 0), (1, 1), (20, 1), (21, 2), (1284, 65)]
)
def test_the_batch_count_rounds_up(cases_left, expected):
    assert batches(cases_left) == expected
