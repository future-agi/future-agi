"""A large import drafts DRAFT_BATCH cases at a time: one batch in flight per
import, the next started by the server when one settles, stopped between
batches on request. Real chats and jobs on an environment built to versions;
sandboxes and the scheduler are stand-ins (test_evidence_dispatch)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from unittest.mock import patch

import pytest

from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.selectors.evidence_import import DRAFT_BATCH
from simulate.selectors.evidence_review import batches, import_review
from simulate.services import evidence_drafts
from simulate.services.evidence_import import (
    ImportSettings,
    TranscriptInput,
    create_evidence_import,
    create_transcript_import,
)
from simulate.tests.test_evidence_dispatch import BASE_URL
from simulate.tests.test_evidence_dispatch import deletable as deletable
from simulate.tests.test_evidence_dispatch import scheduled as scheduled
from simulate.tests.test_evidence_drafts import cases as cases
from simulate.tests.test_evidence_drafts import environment as environment
from simulate.tests.test_evidence_drafts import storage as storage
from simulate.tests.test_evidence_drafts import versioning_on as versioning_on
from simulate.tests.test_evidence_import_api import T0, _evidence, _observe
from tracer.selectors.observe_evidence import SourceEvidence, Turn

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
    stopped = import_review(_fresh(large), epoch_blocker=None)["progress"]

    _draft(large, user)

    assert (stopped["stopped_reason"], stopped["stopped_message"]) == (
        "user",
        "You stopped drafting.",
    )
    fresh = _fresh(large)
    assert (fresh.drafting_stopped_at, fresh.drafting_stopped_reason) == (None, None)
    assert len(_in_flight(large)) == DRAFT_BATCH


def _usage_allows_only_the_first_batch(organization_id, action):
    """The organization's authoring usage runs out once one batch has settled."""
    spent = EvidenceImport.objects.filter(
        organization_id=organization_id, drafting_batches_done__gt=0
    ).exists()
    return {"allowed": not spent, "reason": "Usage limit reached"}


def test_usage_refusing_the_next_batch_stops_drafting_and_says_why(
    large, user, scheduled
):
    with (
        patch(
            "simulate.services.evidence_drafts.check_harness_action",
            side_effect=_usage_allows_only_the_first_batch,
        ),
        patch(
            "simulate.services.harness_usage.check_harness_action",
            side_effect=_usage_allows_only_the_first_batch,
        ),
    ):
        _draft(large, user)
        first = _in_flight(large)
        large.cases.filter(id__in=first).update(
            status=EvidenceImportCase.Status.DRAFTED
        )
        _settle(large)
        evidence_drafts.sweep()

    fresh = _fresh(large)
    assert fresh.drafting_job_id is None
    assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
        payload___origin=evidence_drafts.ORIGIN
    ).exists()
    assert fresh.drafting_stopped_at is not None
    assert _count(large, QUEUED) == 0
    assert _count(large, PENDING) == 45 - DRAFT_BATCH
    progress = import_review(fresh, epoch_blocker=None)["progress"]
    assert progress["stopped"] is True
    assert progress["stopped_reason"] == "usage_limit"
    assert progress["stopped_message"] == (
        "Drafting stopped: your organization has reached its usage limit. Raise"
        " the limit, then draft again."
    )


def test_a_batch_is_counted_only_by_the_call_that_deleted_its_job(
    large, user, scheduled
):
    _draft(large, user)
    job_id = _fresh(large).drafting_job_id
    retire = evidence_drafts._retire_drafting_chat

    def raced(job):
        # Another call deleted the job, and counted its batch, first.
        HostedHarnessJob._base_manager.filter(id=job_id).delete()
        return retire(job)

    with patch.object(evidence_drafts, "_retire_drafting_chat", side_effect=raced):
        evidence_drafts.forget(str(large.id), str(job_id))

    assert _fresh(large).drafting_batches_done == 0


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


def _said(source_id, text) -> SourceEvidence:
    """An Observe source holding one conversation of its own."""
    return _evidence(
        source_id,
        turns=(
            Turn("user", text, False, "t", T0),
            Turn("agent", "On its way.", False, "t", T0),
        ),
    )


def _imported(cases, user, found, goal=EvidenceImport.Goal.REPRODUCE):
    """An Observe import of ``found``'s sources in order, as the API makes one:
    only the first batch is read now."""
    project = cases[0].evidence_import.project
    made, _evidence_read = create_evidence_import(
        environment=cases[0].evidence_import.environment,
        project=project,
        source_kind="session",
        source_ids=list(found),
        user=user,
        settings=ImportSettings(goal=goal),
    )
    return made


def test_a_repeat_in_a_later_batch_is_caught_when_its_batch_is_read(
    cases, environment, user, scheduled, deletable
):
    ids = [str(uuid.uuid4()) for _ in range(DRAFT_BATCH + 2)]
    found = {
        one: _said(one, "Where is my parcel" + " please" * n)
        for n, one in enumerate(ids)
    }
    # The first of the second batch holds the conversation the fourth source holds.
    found[ids[DRAFT_BATCH]] = replace(found[ids[3]], source_id=ids[DRAFT_BATCH])

    with _observe(found):
        made = _imported(cases, user, found)
        later = made.cases.filter(position__gte=DRAFT_BATCH)
        assert set(later.values_list("parts", flat=True)) == {None}
        _draft(made, user)
        first = _in_flight(made)
        made.cases.filter(id__in=first).update(
            status=EvidenceImportCase.Status.DRAFTED,
            environment_hash=environment.environment_version.hash,
        )
        _settle(made)

    original = made.cases.get(position=3)
    repeat, fresh = made.cases.filter(position__gte=DRAFT_BATCH).order_by("position")
    assert (repeat.status, repeat.duplicate_of_id) == ("duplicate", original.id)
    assert _in_flight(made) == [str(fresh.id)]


def test_a_sources_variants_are_never_repeats_of_each_other(cases, user, scheduled):
    ids = [str(uuid.uuid4()) for _ in range(2)]
    found = {
        one: _said(one, "Where is my parcel" + " please" * n)
        for n, one in enumerate(ids)
    }

    with _observe(found):
        made = _imported(cases, user, found, goal=EvidenceImport.Goal.VARIANTS)
        _draft(made, user)

    assert made.cases.count() == 6
    assert not made.cases.filter(status="duplicate").exists()
    assert len(_in_flight(made)) == 6


def test_a_batch_holds_twenty_cases_counting_variants(cases, user, scheduled):
    """Seven sources with two variants each are 21 cases: the first builder turn
    drafts 20 of them, and the 21st waits for the next batch."""
    ids = [str(uuid.uuid4()) for _ in range(7)]
    found = {one: _said(one, f"Where is parcel {n}") for n, one in enumerate(ids)}

    with _observe(found):
        made = _imported(cases, user, found, goal=EvidenceImport.Goal.VARIANTS)
        _draft(made, user)

    first = made.cases.filter(id__in=_in_flight(made))
    assert made.cases.count() == 21
    assert first.count() == DRAFT_BATCH == 20
    assert first.filter(variant=0).count() == 7
    assert batches(_count(made, QUEUED)) == 2


def test_a_transcripts_variants_are_read_from_its_stored_text(cases, user, scheduled):
    """A transcript import is never read again, but its variants are made unread:
    their batch reads them from the stored text, so none is unavailable."""
    made = create_transcript_import(
        environment=cases[0].evidence_import.environment,
        transcripts=[
            TranscriptInput(f"chat {n}", "text", f"User: where is parcel {n}?")
            for n in range(7)
        ],
        production=False,
        user=user,
        settings=ImportSettings(goal=EvidenceImport.Goal.VARIANTS),
    )

    _draft(made, user)

    assert not made.cases.filter(status="unavailable").exists()
    assert len(_in_flight(made)) == DRAFT_BATCH
    assert made.cases.filter(parts__isnull=True).count() == 1


@pytest.mark.parametrize(
    ("cases_left", "expected"), [(0, 0), (1, 1), (20, 1), (21, 2), (1284, 65)]
)
def test_the_batch_count_rounds_up(cases_left, expected):
    assert batches(cases_left) == expected
