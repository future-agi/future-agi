"""One case, however many sources hold it: a source imported again, or the same
conversation imported from two sources, is proposed once, and the case it repeats
keeps every source as provenance. Over HTTP, for Observe sessions, transcripts and
dataset rows."""

from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from unittest.mock import patch

import pytest
from django.db import IntegrityError, connection, transaction
from rest_framework import status

from model_hub.models.develop_dataset import Cell
from simulate.models import EvidenceImport, EvidenceImportCase, HostedHarnessJob
from simulate.selectors.evidence_import import RETRIED_LATER, evidence_origins
from simulate.services import evidence_import as evidence_import_service
from simulate.services.evidence_import import (
    TranscriptInput,
    create_transcript_import,
    discard_evidence_import,
    merge_cases,
    reject_cases,
    unreject_cases,
)
from simulate.services.hosted_harness import HostedHarnessError
from tracer.models.project import Project
from tracer.selectors.observe_evidence import Label, Turn

from .test_evidence_datasets import CHAT, EXPECTED, _column, _mapping, _row
from .test_evidence_datasets import _create as _create_rows
from .test_evidence_datasets import _read as _read_rows
from .test_evidence_datasets import columns as columns
from .test_evidence_datasets import dataset as dataset
from .test_evidence_import_api import ENVIRONMENTS, SESSION, T0, _evidence, _observe
from .test_evidence_import_api import _create as _create_sessions
from .test_evidence_import_api import client as client
from .test_evidence_import_api import environment as environment
from .test_evidence_import_api import project as project
from .test_evidence_import_list import _list
from .test_evidence_transcripts import _post as _post_transcripts
from .test_evidence_transcripts import _transcript

pytestmark = pytest.mark.django_db

OTHER = str(uuid.uuid4())


def _sessions(client, environment, project, found, ids):
    with _observe(found):
        response = _create_sessions(client, environment, project, ids=ids)
    assert response.status_code == status.HTTP_201_CREATED, response.data
    return response.json()


def _review(client, environment, made, found=None):
    with _observe(found or {}):
        response = client.get(
            f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{made['id']}/"
        )
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.json()


def _stored(made):
    return list(
        EvidenceImportCase.objects.filter(evidence_import_id=made["id"]).order_by(
            "position"
        )
    )


class TestObserve:
    @pytest.mark.parametrize("same_content", [False, True])
    def test_same_session_id_in_another_project_matches_only_by_content(
        self, client, environment, project, same_content
    ):
        other = Project.objects.create(
            organization=project.organization,
            workspace=project.workspace,
            model_type=project.model_type,
            trace_type=project.trace_type,
            name="Other agent",
        )
        first = _evidence()
        second = (
            first
            if same_content
            else _evidence(
                turns=(Turn("user", "Another conversation", False, "trace", T0),)
            )
        )
        _sessions(client, environment, project, {SESSION: first}, [SESSION])
        with patch(
            "simulate.selectors.evidence_import.observe_evidence",
            side_effect=lambda owner, kind, ids: {
                SESSION: first if owner == project else second
            },
        ):
            response = _create_sessions(client, environment, other, ids=[SESSION])
        assert response.status_code == status.HTTP_201_CREATED, response.data
        [case] = response.json()["cases"]
        assert case["status"] == ("duplicate" if same_content else "pending")

    def test_a_session_imported_again_is_no_second_case_and_counts_as_a_source(
        self, client, environment, project
    ):
        found = {SESSION: _evidence()}
        first = _sessions(client, environment, project, found, [SESSION])
        again = _sessions(client, environment, project, found, [SESSION])

        [case] = again["cases"]
        assert case["status"] == "duplicate"
        assert case["duplicate_of"] == {
            "import_id": first["id"],
            "case_id": first["cases"][0]["id"],
            "scenario_name": "",
        }
        # Nothing of it is left to draft: only the first import is listed.
        assert [one["id"] for one in _list(client, environment)] == [first["id"]]
        [original] = _review(client, environment, first, found)["cases"]
        assert (original["status"], original["also_from"]) == ("pending", 1)

    def test_changed_label_allows_reimport(self, client, environment, project):
        label = Label("Quality", "text", "good", "", "session")
        source = _evidence(labels=(label,))
        _sessions(client, environment, project, {SESSION: source}, [SESSION])

        changed = replace(source, labels=(replace(label, value="poor"),))
        again = _sessions(client, environment, project, {SESSION: changed}, [SESSION])

        [case] = again["cases"]
        assert (case["status"], case["duplicate_of"]) == ("pending", None)

    def test_two_sessions_holding_the_same_conversation_are_one_case(
        self, client, environment, project
    ):
        # Different ids, traces and times; the same turns and tool calls.
        found = {SESSION: _evidence(), OTHER: _evidence(OTHER)}
        made = _sessions(client, environment, project, found, [SESSION, OTHER])

        [case] = made["cases"]
        assert (case["source_id"], case["also_from"]) == (SESSION, 1)
        kept, repeated = _stored(made)
        assert (repeated.status, repeated.duplicate_of_id) == ("duplicate", kept.id)

    def test_a_different_conversation_is_its_own_case(
        self, client, environment, project
    ):
        found = {
            SESSION: _evidence(),
            OTHER: _evidence(OTHER, turns=_evidence().turns[:1]),
        }
        made = _sessions(client, environment, project, found, [SESSION, OTHER])

        assert [one["status"] for one in made["cases"]] == ["pending", "pending"]
        assert [one["also_from"] for one in made["cases"]] == [0, 0]

    def test_a_blocked_case_is_retried_by_importing_it_again(
        self, client, environment, project
    ):
        found = {SESSION: _evidence()}
        first = _sessions(client, environment, project, found, [SESSION])
        EvidenceImportCase.objects.filter(evidence_import_id=first["id"]).update(
            status=EvidenceImportCase.Status.BLOCKED
        )

        again = _sessions(client, environment, project, found, [SESSION])

        [case] = again["cases"]
        assert (case["status"], case["duplicate_of"]) == ("pending", None)

    def test_a_source_nothing_was_found_for_is_never_a_duplicate(
        self, client, environment, project
    ):
        missing = str(uuid.uuid4())
        _sessions(client, environment, project, {}, [missing])
        again = _sessions(client, environment, project, {}, [missing])

        assert [one["status"] for one in again["cases"]] == ["unavailable"]


class TestTranscripts:
    def test_the_same_transcript_twice_in_one_import_is_one_case(
        self, client, environment
    ):
        response = _post_transcripts(
            client,
            environment,
            _transcript(name="Monday"),
            _transcript(name="Monday again"),
        )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        [case] = response.json()["cases"]
        assert (case["name"], case["also_from"]) == ("Monday", 1)

    def test_a_transcript_added_again_later_is_already_imported(
        self, client, environment
    ):
        first = _post_transcripts(client, environment, _transcript()).json()
        again = _post_transcripts(
            client, environment, _transcript(name="Same chat, new name")
        ).json()

        [case] = again["cases"]
        assert case["status"] == "duplicate"
        assert case["duplicate_of"]["import_id"] == first["id"]


class TestDataset:
    @pytest.mark.parametrize(
        "next_source", ["edited_original", "old_content", "removed_original"]
    )
    def test_changed_or_removed_original_no_longer_holds_a_case(
        self, client, environment, dataset, columns, next_source
    ):
        values = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
        original = _row(dataset, 0, values)
        first = _create_rows(client, environment, dataset, [original], columns)
        assert first.status_code == status.HTTP_201_CREATED, first.data
        if next_source == "removed_original":
            original.delete()
        else:
            Cell.objects.filter(row=original, column=columns["expected"]).update(
                value="Refuse."
            )
        row = original if next_source == "edited_original" else _row(dataset, 1, values)
        again = _create_rows(client, environment, dataset, [row], columns)
        assert again.status_code == status.HTTP_201_CREATED, again.data
        [case] = again.json()["cases"]
        assert case["status"] == "pending"

    def test_a_row_imported_again_is_already_imported(
        self, client, environment, dataset, columns
    ):
        row = _row(dataset, 0, {columns["chat"]: CHAT, columns["expected"]: EXPECTED})
        first = _create_rows(client, environment, dataset, [row], columns).json()
        again = _create_rows(client, environment, dataset, [row], columns).json()

        [case] = again["cases"]
        assert case["status"] == "duplicate"
        assert case["duplicate_of"]["case_id"] == first["cases"][0]["id"]
        [original] = _read_rows(client, environment, first)["cases"]
        assert original["also_from"] == 1

    def test_two_rows_holding_the_same_conversation_are_one_case(
        self, client, environment, dataset, columns
    ):
        same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
        rows = [_row(dataset, 0, same), _row(dataset, 1, same)]

        made = _create_rows(client, environment, dataset, rows, columns).json()

        [case] = made["cases"]
        assert case["also_from"] == 1

    def test_the_same_conversation_with_another_expected_outcome_is_another_case(
        self, client, environment, dataset, columns
    ):
        rows = [
            _row(dataset, 0, {columns["chat"]: CHAT, columns["expected"]: EXPECTED}),
            _row(dataset, 1, {columns["chat"]: CHAT, columns["expected"]: "Refuse."}),
        ]

        made = _create_rows(
            client,
            environment,
            dataset,
            rows,
            columns,
            mapping=_mapping(columns, labels=[]),
        ).json()

        assert [one["status"] for one in made["cases"]] == ["pending", "pending"]


BLOCKED_BECAUSE = "The draft changed the environment beyond new checks."


def _block(made):
    EvidenceImportCase.objects.filter(evidence_import_id=made["id"]).update(
        status=EvidenceImportCase.Status.BLOCKED, reason=BLOCKED_BECAUSE
    )


class TestRetry:
    """A blocked case is retried by importing its source again; the new case
    supersedes it, so one source shows one row."""

    def test_a_retry_supersedes_the_blocked_case(self, client, environment, project):
        found = {SESSION: _evidence()}
        first = _sessions(client, environment, project, found, [SESSION])
        _block(first)

        again = _sessions(client, environment, project, found, [SESSION])

        [case] = again["cases"]
        assert case["status"] == "pending"
        [old] = _stored(first)
        assert (old.status, old.reason) == ("discarded", RETRIED_LATER)
        # Only the retry is left to finish.
        assert [one["id"] for one in _list(client, environment)] == [again["id"]]
        # The old import's review says why, not that a person discarded it.
        [shown] = _review(client, environment, first, found)["cases"]
        assert (shown["status"], shown["reason"]) == ("discarded", RETRIED_LATER)

    def test_the_same_conversation_retries_a_blocked_transcript(
        self, client, environment
    ):
        first = _post_transcripts(client, environment, _transcript()).json()
        _block(first)

        again = _post_transcripts(
            client, environment, _transcript(name="Same chat, new name")
        ).json()

        assert [one["status"] for one in again["cases"]] == ["pending"]
        [old] = _stored(first)
        assert (old.status, old.reason) == ("discarded", RETRIED_LATER)

    def test_a_retry_that_fails_to_save_leaves_the_blocked_case(
        self, environment, user
    ):
        chat = "User: Where is my parcel?\nAgent: It left the depot today."
        first = create_transcript_import(
            environment=environment,
            transcripts=[TranscriptInput("first", "text", chat)],
            production=True,
            user=user,
        )
        first.cases.update(
            status=EvidenceImportCase.Status.BLOCKED, reason=BLOCKED_BECAUSE
        )

        with (
            patch.object(
                EvidenceImportCase.objects,
                "bulk_create",
                side_effect=IntegrityError("refused"),
            ),
            pytest.raises(IntegrityError),
        ):
            create_transcript_import(
                environment=environment,
                transcripts=[TranscriptInput("retry", "text", chat)],
                production=True,
                user=user,
            )

        [old] = first.cases.all()
        assert (old.status, old.reason) == ("blocked", BLOCKED_BECAUSE)
        assert (
            EvidenceImport.no_workspace_objects.filter(environment=environment).count()
            == 1
        )

    def test_a_retried_call_supersedes_its_blocked_case(
        self, client, environment, project
    ):
        found = {SESSION: _evidence()}

        def calls():
            with _observe(found):
                response = _create_sessions(
                    client, environment, project, ids=[SESSION], source_kind="call"
                )
            assert response.status_code == status.HTTP_201_CREATED, response.data
            return response.json()

        first = calls()
        _block(first)
        again = calls()

        assert [one["status"] for one in again["cases"]] == ["pending"]
        [old] = _stored(first)
        assert (old.status, old.reason) == ("discarded", RETRIED_LATER)

    def test_a_retried_dataset_row_supersedes_its_blocked_case(
        self, client, environment, dataset, columns
    ):
        row = _row(dataset, 0, {columns["chat"]: CHAT, columns["expected"]: EXPECTED})
        first = _create_rows(client, environment, dataset, [row], columns).json()
        _block(first)

        again = _create_rows(client, environment, dataset, [row], columns).json()

        assert [one["status"] for one in again["cases"]] == ["pending"]
        [old] = _stored(first)
        assert (old.status, old.reason) == ("discarded", RETRIED_LATER)

    def test_the_cases_that_repeated_a_blocked_case_repeat_its_retry(
        self, client, environment, project
    ):
        found = {SESSION: _evidence()}
        first = _sessions(client, environment, project, found, [SESSION])
        # Imported again while the first was still waiting: a duplicate of it.
        repeat = _sessions(client, environment, project, found, [SESSION])
        _block(first)

        retry = _sessions(client, environment, project, found, [SESSION])

        [kept] = _stored(retry)
        [repeated] = _stored(repeat)
        assert (repeated.status, repeated.duplicate_of_id) == ("duplicate", kept.id)
        [case] = _review(client, environment, retry, found)["cases"]
        assert (case["status"], case["also_from"]) == ("pending", 1)

    def test_a_transcript_of_the_same_conversation_retries_a_blocked_session(
        self, client, environment, project
    ):
        # One key for repeats and retries: the source where one exists, else the
        # conversation, whatever kind of source holds it.
        turns = (
            Turn("user", "Where is my parcel?", False, "t", T0),
            Turn("agent", "It left the depot today.", False, "t", T0),
        )
        found = {SESSION: _evidence(turns=turns)}
        first = _sessions(client, environment, project, found, [SESSION])
        _block(first)

        again = _post_transcripts(
            client,
            environment,
            _transcript(
                text="User: Where is my parcel?\nAgent: It left the depot today."
            ),
        ).json()

        assert [one["status"] for one in again["cases"]] == ["pending"]
        [old] = _stored(first)
        assert (old.status, old.reason) == ("discarded", RETRIED_LATER)

    def test_a_blocked_case_of_another_source_stays_blocked(
        self, client, environment, project
    ):
        found = {
            SESSION: _evidence(),
            OTHER: _evidence(OTHER, turns=_evidence().turns[:1]),
        }
        first = _sessions(client, environment, project, found, [SESSION])
        _block(first)

        _sessions(client, environment, project, found, [OTHER])

        [old] = _stored(first)
        assert (old.status, old.reason) == ("blocked", BLOCKED_BECAUSE)


class TestImportHistory:
    def test_discard_promotes_only_the_current_version_of_a_repeated_source(
        self, client, environment, dataset, columns
    ):
        same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
        other = {**same, columns["expected"]: "Refuse."}
        a, d, b = [
            _row(dataset, i, values) for i, values in enumerate((same, other, same))
        ]
        first = _create_rows(client, environment, dataset, [a, d], columns).json()
        old = _create_rows(client, environment, dataset, [b], columns).json()
        Cell.objects.filter(row=b, column=columns["expected"]).update(value="Refuse.")
        fresh = _create_rows(client, environment, dataset, [b], columns).json()
        original_a, original_d = _stored(first)
        assert _stored(old)[0].duplicate_of_id == original_a.id
        assert _stored(fresh)[0].duplicate_of_id == original_d.id

        discard_evidence_import(EvidenceImport.no_workspace_objects.get(pk=first["id"]))

        [earlier] = _stored(old)
        [current] = _stored(fresh)
        assert (current.status, current.duplicate_of_id) == ("pending", None)
        assert (earlier.status, earlier.duplicate_of_id) == ("duplicate", current.id)

    def test_discard_reuses_current_original(
        self, client, environment, dataset, columns
    ):
        same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
        a, b = [_row(dataset, index, same) for index in range(2)]
        first = _create_rows(client, environment, dataset, [a], columns).json()
        repeat = _create_rows(client, environment, dataset, [b], columns).json()
        a.delete()
        fresh = _create_rows(client, environment, dataset, [b], columns).json()
        [current] = _stored(fresh)
        assert current.status == "pending"

        discard_evidence_import(EvidenceImport.no_workspace_objects.get(pk=first["id"]))

        [earlier] = _stored(repeat)
        assert (earlier.status, earlier.duplicate_of_id) == ("duplicate", current.id)

    def test_edited_source_retires_pending_history(
        self, client, environment, dataset, columns
    ):
        row = _row(dataset, 0, {columns["chat"]: CHAT, columns["expected"]: EXPECTED})
        first = _create_rows(client, environment, dataset, [row], columns).json()
        repeat = _create_rows(client, environment, dataset, [row], columns).json()
        Cell.objects.filter(row=row, column=columns["expected"]).update(value="Refuse.")
        fresh = _create_rows(client, environment, dataset, [row], columns).json()

        [new] = _stored(fresh)
        [old] = _stored(first)
        [historical] = _stored(repeat)
        assert (old.status, new.status) == ("discarded", "pending")
        assert historical.duplicate_of_id == old.id

    def test_unavailable_observe_history_does_not_abort_transcript(
        self, client, environment, project
    ):
        turns = (
            Turn("user", "Where is my parcel?", False, "t", T0),
            Turn("agent", "It left the depot today.", False, "t", T0),
        )
        first = _sessions(
            client, environment, project, {SESSION: _evidence(turns=turns)}, [SESSION]
        )
        with patch(
            "simulate.selectors.evidence_import.observe_evidence",
            side_effect=ConnectionError,
        ):
            response = _post_transcripts(client, environment, _transcript(text=_CHAT))
        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert _stored(response.json())[0].status == "pending"
        assert _stored(first)[0].status == "pending"


class TestAcrossSources:
    def test_a_conversation_with_an_email_is_one_case_as_transcript_and_dataset_row(
        self, client, environment, dataset, columns
    ):
        # The transcript is stored redacted and the row is read raw: both are
        # fingerprinted as redacted, so the email cannot split them.
        first = _post_transcripts(client, environment, _transcript(text=CHAT)).json()
        row = _row(dataset, 0, {columns["chat"]: CHAT})

        again = _create_rows(
            client,
            environment,
            dataset,
            [row],
            columns,
            mapping=_mapping(columns, labels=[], expected=None),
        ).json()

        [case] = again["cases"]
        assert case["status"] == "duplicate"
        assert case["duplicate_of"]["import_id"] == first["id"]


_CHAT = "User: Where is my parcel?\nAgent: It left the depot today."
# How long a thread may stand blocked on a row lock before it reads as waiting.
_BLOCKED = 2


def _transcript_import(environment, user, name):
    return create_transcript_import(
        environment=environment,
        transcripts=[TranscriptInput(name, "text", _CHAT)],
        production=True,
        user=user,
    )


def _in_thread(work, errors, results=None):
    def run():
        try:
            value = work()
            if results is not None:
                results.append(value)
        except Exception as exc:  # noqa: BLE001 - asserted empty by the test
            errors.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


class TestDiscardRaces:
    """Discard takes the environment's lock, as creating an import and adding
    to the suite do, so neither interleaves with it."""

    @pytest.mark.django_db(transaction=True)
    def test_an_import_made_during_a_discard_repeats_the_promoted_case(
        self, environment, user
    ):
        first = _transcript_import(environment, user, "first")
        second = _transcript_import(environment, user, "second")
        [promoted] = second.cases.all()
        promoting, resume = threading.Event(), threading.Event()
        promote = evidence_import_service._promote_duplicates

        def paused(*args, **kwargs):
            promote(*args, **kwargs)
            promoting.set()
            resume.wait(timeout=30)

        errors, made = [], []
        with patch.object(evidence_import_service, "_promote_duplicates", paused):
            discarding = _in_thread(lambda: discard_evidence_import(first), errors)
            assert promoting.wait(timeout=30)
            creating = _in_thread(
                lambda: _transcript_import(environment, user, "third"), errors, made
            )
            # Without the lock it commits now, repeating the case being discarded.
            creating.join(timeout=_BLOCKED)
            resume.set()
            discarding.join(timeout=30)
            creating.join(timeout=30)

        assert not errors
        [third] = made[0].cases.all()
        assert (third.status, third.duplicate_of_id) == ("duplicate", promoted.id)

    @pytest.mark.django_db(transaction=True)
    def test_a_discard_during_an_add_keeps_the_added_case(self, environment, user):
        first = _transcript_import(environment, user, "first")
        [case] = first.cases.all()
        holding, release = threading.Event(), threading.Event()

        def adding():
            # What add-to-suite does under the environment's lock: mark it added.
            with transaction.atomic():
                HostedHarnessJob.no_workspace_objects.select_for_update(
                    of=("self",)
                ).filter(id=environment.id).first()
                EvidenceImportCase.objects.filter(id=case.id).update(
                    status=EvidenceImportCase.Status.ADDED
                )
                holding.set()
                release.wait(timeout=30)

        errors, deleted = [], []
        adder = _in_thread(adding, errors)
        assert holding.wait(timeout=30)
        discarder = _in_thread(lambda: discard_evidence_import(first), errors, deleted)
        discarder.join(timeout=_BLOCKED)
        release.set()
        adder.join(timeout=30)
        discarder.join(timeout=30)

        assert not errors
        # The add committed first, so the discard keeps the import and its case.
        assert deleted == [False]
        case.refresh_from_db()
        first.refresh_from_db()
        assert (case.status, first.deleted) == ("added", False)


class TestDiscard:
    def test_discarding_the_case_it_repeats_makes_the_duplicate_the_case(
        self, environment, user
    ):
        chat = "User: Where is my parcel?\nAgent: It left the depot today."
        first = create_transcript_import(
            environment=environment,
            transcripts=[TranscriptInput("first", "text", chat)],
            production=True,
            user=user,
        )
        second = create_transcript_import(
            environment=environment,
            transcripts=[TranscriptInput("second", "text", chat)],
            production=True,
            user=user,
        )
        third = create_transcript_import(
            environment=environment,
            transcripts=[TranscriptInput("third", "text", chat)],
            production=True,
            user=user,
        )
        [promoted] = second.cases.all()
        [still] = third.cases.all()
        assert (promoted.status, still.status) == ("duplicate", "duplicate")

        assert discard_evidence_import(first) is True

        promoted.refresh_from_db()
        still.refresh_from_db()
        assert (promoted.status, promoted.duplicate_of_id) == ("pending", None)
        assert (still.status, still.duplicate_of_id) == ("duplicate", promoted.id)


class TestReview:
    """Rejecting or merging a case handles its repeats in other imports as a
    discard does."""

    def test_rejecting_the_case_it_repeats_makes_the_duplicate_the_case(
        self, environment, user
    ):
        first = _transcript_import(environment, user, "first")
        second = _transcript_import(environment, user, "second")
        third = _transcript_import(environment, user, "third")
        [rejected] = first.cases.all()
        [promoted] = second.cases.all()
        [still] = third.cases.all()
        assert (promoted.status, still.status) == ("duplicate", "duplicate")
        first.cases.update(status=EvidenceImportCase.Status.DRAFTED)

        reject_cases(first, [str(rejected.id)], reason="Not a real failure")

        rejected.refresh_from_db()
        promoted.refresh_from_db()
        still.refresh_from_db()
        assert rejected.status == "rejected"
        assert (promoted.status, promoted.duplicate_of_id) == ("pending", None)
        assert (still.status, still.duplicate_of_id) == ("duplicate", promoted.id)

    @pytest.mark.parametrize("copied_later", [True, False])
    def test_rejecting_a_case_relinks_its_repeats_in_the_same_import(
        self, client, environment, project, copied_later
    ):
        # Two sessions of one import hold the same conversation: one case, one repeat.
        found = {SESSION: _evidence(), OTHER: _evidence(OTHER)}
        made = _sessions(client, environment, project, found, [SESSION, OTHER])
        original, repeat = _stored(made)
        assert (repeat.status, repeat.duplicate_of_id) == ("duplicate", original.id)
        if copied_later:
            again = _sessions(
                client, environment, project, {SESSION: found[SESSION]}, [SESSION]
            )
            [copy] = _stored(again)
            assert (copy.status, copy.duplicate_of_id) == ("duplicate", original.id)
        EvidenceImportCase.objects.filter(id=original.id).update(
            status=EvidenceImportCase.Status.DRAFTED
        )
        evidence_import = EvidenceImport.no_workspace_objects.get(id=made["id"])

        reject_cases(evidence_import, [str(original.id)], reason="Not a real failure")

        repeat.refresh_from_db()
        if not copied_later:
            # No copy replaces the rejected case, so its repeat is left as it was.
            assert (repeat.status, repeat.duplicate_of_id) == (
                "duplicate",
                original.id,
            )
            return
        copy.refresh_from_db()
        assert (copy.status, copy.duplicate_of_id) == ("pending", None)
        assert (repeat.status, repeat.duplicate_of_id) == ("duplicate", copy.id)
        # As adding the copy to the suite leaves it: the repeated session counts too.
        EvidenceImportCase.objects.filter(id=copy.id).update(
            status=EvidenceImportCase.Status.ADDED, scenario_key="parcel"
        )
        origins = evidence_origins(environment, ["parcel"])
        assert [(one.import_id, one.source_ids) for one in origins] == [
            (made["id"], [OTHER]),
            (again["id"], [SESSION]),
        ]

    def _rejected_with_a_relinked_repeat(self, client, environment, project):
        """An import's original and its same-import repeat, a later import's copy,
        and a Reject of the original that relinked the repeat to the copy."""
        found = {SESSION: _evidence(), OTHER: _evidence(OTHER)}
        made = _sessions(client, environment, project, found, [SESSION, OTHER])
        original, repeat = _stored(made)
        again = _sessions(
            client, environment, project, {SESSION: found[SESSION]}, [SESSION]
        )
        [copy] = _stored(again)
        EvidenceImportCase.objects.filter(id=original.id).update(
            status=EvidenceImportCase.Status.DRAFTED
        )
        reject_cases(
            EvidenceImport.no_workspace_objects.get(id=made["id"]),
            [str(original.id)],
            reason="Not a real failure",
        )
        repeat.refresh_from_db()
        assert (repeat.status, repeat.duplicate_of_id) == ("duplicate", copy.id)
        return made, again, repeat

    def test_discarding_the_copy_never_makes_a_relinked_repeat_a_case(
        self, client, environment, project
    ):
        made, again, repeat = self._rejected_with_a_relinked_repeat(
            client, environment, project
        )

        discarded = EvidenceImport.no_workspace_objects.get(id=again["id"])
        assert discard_evidence_import(discarded) is True

        repeat.refresh_from_db()
        # Its own import rejected that conversation: it stays a repeat.
        assert repeat.status == "duplicate"
        cases = EvidenceImportCase.objects.filter(evidence_import_id=made["id"])
        statuses = set(cases.values_list("status", flat=True))
        assert statuses == {"rejected", "duplicate"}

    def test_reject_relinks_no_repeat_to_another_conversation(
        self, client, environment, project
    ):
        found = {SESSION: _evidence(), OTHER: _evidence(OTHER)}
        made = _sessions(client, environment, project, found, [SESSION, OTHER])
        original, repeat = _stored(made)
        again = _sessions(
            client, environment, project, {SESSION: found[SESSION]}, [SESSION]
        )
        [copy] = _stored(again)
        # The copy no longer holds the repeat's conversation.
        EvidenceImportCase.objects.filter(id=copy.id).update(
            content_digest="another-conversation"
        )
        EvidenceImportCase.objects.filter(id=original.id).update(
            status=EvidenceImportCase.Status.DRAFTED
        )

        reject_cases(
            EvidenceImport.no_workspace_objects.get(id=made["id"]),
            [str(original.id)],
            reason="Not a real failure",
        )

        repeat.refresh_from_db()
        assert (repeat.status, repeat.duplicate_of_id) == ("duplicate", original.id)

    @pytest.mark.django_db(transaction=True)
    def test_an_undo_that_waits_for_a_reject_sees_the_copy_it_promoted(
        self, environment, user
    ):
        first = _transcript_import(environment, user, "original")
        second = _transcript_import(environment, user, "copy")
        original = first.cases.get()
        copy = second.cases.get()
        assert copy.duplicate_of_id == original.id
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)
        # The Undo request read its import before the Reject committed.
        stale = EvidenceImport.no_workspace_objects.get(id=first.id)
        promoting, resume = threading.Event(), threading.Event()
        promote = evidence_import_service._promote_duplicates

        def paused(*args, **kwargs):
            replaced = promote(*args, **kwargs)
            promoting.set()
            resume.wait(timeout=30)
            return replaced

        errors, refused = [], []
        with patch.object(evidence_import_service, "_promote_duplicates", paused):
            rejecting = _in_thread(
                lambda: reject_cases(
                    first, [str(original.id)], reason="Not a real failure"
                ),
                errors,
            )
            assert promoting.wait(timeout=30)
            undoing = _in_thread(
                lambda: unreject_cases(stale, [str(original.id)]), refused
            )
            # Undo waits for the environment's lock the Reject holds.
            undoing.join(timeout=_BLOCKED)
            resume.set()
            rejecting.join(timeout=30)
            undoing.join(timeout=30)

        assert not errors
        assert not refused
        original.refresh_from_db()
        copy.refresh_from_db()
        assert original.status == "blocked"
        assert (copy.status, copy.duplicate_of_id) == ("duplicate", original.id)

    @pytest.mark.parametrize("selection", ["single", "batch", "stale_batch"])
    def test_undo_with_a_promoted_copy_changes_no_case(
        self, client, environment, user, selection
    ):
        first = create_transcript_import(
            environment=environment,
            transcripts=[
                TranscriptInput("other", "text", "User: Refund me\nAgent: Done."),
                TranscriptInput("original", "text", _CHAT),
            ],
            production=True,
            user=user,
        )
        second = _transcript_import(environment, user, "copy")
        other, original = first.cases.order_by("position")
        copy = second.cases.get()
        assert copy.duplicate_of_id == original.id
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)
        ids = [str(original.id), str(other.id)]
        environment.refresh_from_db()
        payload = environment.payload

        reject_cases(first, ids, reason="Not a real failure")

        environment.refresh_from_db()
        assert environment.payload == payload
        copy.refresh_from_db()
        assert (copy.status, copy.duplicate_of_id) == ("pending", None)
        assert set(first.cases.values_list("status", flat=True)) == {"rejected"}
        if selection == "stale_batch":
            # Only the original whose copy was promoted is ineligible.
            unreject_cases(first, [str(other.id)])
            other.refresh_from_db()
            assert other.status == "blocked"
        # Once the promoted copy moves on (e.g. drafted), Undo refuses with 409 and 0 writes.
        copy.status = EvidenceImportCase.Status.DRAFTED
        copy.save(update_fields=["status", "updated_at"])
        rows = EvidenceImportCase.objects.filter(
            id__in=[original.id, copy.id, other.id]
        )
        before = list(rows.order_by("id").values())

        response = client.post(
            f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{first.id}/unreject/",
            {"case_ids": [str(original.id)] if selection == "single" else ids},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT, response.data
        if selection == "stale_batch":
            assert response.data["error"] == "evidence_case_not_reviewable"
        else:
            assert response.data["error"] == "case_copy_promoted"
            assert response.data["message"] == (
                "A copy of this case is now the one to draft, "
                "so this rejection can't be undone."
            )
        assert list(rows.order_by("id").values()) == before

    def test_undo_read_before_the_reject_still_sees_the_promoted_copy(
        self, environment, user
    ):
        first = _transcript_import(environment, user, "original")
        second = _transcript_import(environment, user, "copy")
        original = first.cases.get()
        copy = second.cases.get()
        assert copy.duplicate_of_id == original.id
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)
        # The Undo request read its import before the Reject committed.
        stale = EvidenceImport.no_workspace_objects.get(id=first.id)
        rejecting = EvidenceImport.no_workspace_objects.get(id=first.id)
        reject_cases(rejecting, [str(original.id)], reason="Not a real failure")
        copy.refresh_from_db()
        assert (copy.status, copy.duplicate_of_id) == ("pending", None)
        unreject_cases(stale, [str(original.id)])

        original.refresh_from_db()
        copy.refresh_from_db()
        assert original.status == "blocked"
        assert (copy.status, copy.duplicate_of_id) == ("duplicate", original.id)

    @pytest.mark.parametrize(
        ("initial_status", "reason_code"),
        [("drafted", ""), ("blocked", EvidenceImportCase.ReasonCode.NO_STARTING_STATE)],
    )
    def test_undo_without_a_copy_restores_the_case(
        self, environment, user, initial_status, reason_code
    ):
        first = _transcript_import(environment, user, "original")
        case = first.cases.get()
        first.cases.update(
            status=initial_status,
            reason_code=reason_code,
            scenario_key="parcel" if initial_status == "drafted" else "",
            proposal_object_key="draft/parcel" if initial_status == "drafted" else "",
        )
        ids = [str(case.id)]
        reject_cases(first, ids, reason="Not a real failure")
        case.refresh_from_db()
        assert case.status == "rejected"

        unreject_cases(first, ids)

        case.refresh_from_db()
        assert case.status == initial_status
        assert (case.reason, case.reason_code) == ("", reason_code)

    def test_a_repeat_of_a_merged_case_counts_as_a_source_of_the_kept_one(
        self, environment, user
    ):
        made = create_transcript_import(
            environment=environment,
            transcripts=[
                TranscriptInput("merged", "text", _CHAT),
                TranscriptInput("kept", "text", "User: Refund me\nAgent: Done."),
            ],
            production=True,
            user=user,
        )
        again = _transcript_import(environment, user, "again")
        merged, kept = list(made.cases.order_by("position"))
        [repeat] = again.cases.all()
        assert (repeat.status, repeat.duplicate_of_id) == ("duplicate", merged.id)
        made.cases.update(status=EvidenceImportCase.Status.DRAFTED)

        merge_cases(made, [str(merged.id), str(kept.id)], keep=str(kept.id))

        repeat.refresh_from_db()
        assert (repeat.status, repeat.duplicate_of_id) == ("duplicate", kept.id)
        # As adding the kept case to the suite leaves it.
        EvidenceImportCase.objects.filter(id=kept.id).update(
            status=EvidenceImportCase.Status.ADDED, scenario_key="refund-twice"
        )
        origins = evidence_origins(environment, ["refund-twice"])
        assert [(one.import_id, one.source_ids) for one in origins] == [
            (str(made.id), [merged.source_id, kept.source_id]),
            (str(again.id), [repeat.source_id]),
        ]


def test_another_label_column_does_not_split_a_case(
    client, environment, dataset, columns
):
    """Labels are context for the builder, not the conversation: the same chat
    under two intents is one case."""
    intent = _column(dataset, "intent")
    rows = [
        _row(dataset, 0, {columns["chat"]: CHAT, intent: "refund"}),
        _row(dataset, 1, {columns["chat"]: CHAT, intent: "complaint"}),
    ]

    made = _create_rows(
        client,
        environment,
        dataset,
        rows,
        columns,
        mapping=_mapping(columns, labels=[str(intent.id)], expected=None),
    ).json()

    assert [one["also_from"] for one in made["cases"]] == [1]


class TestUndoPromotedCopyRelinking:
    """Undo after a promoting Reject restores the original and re-links copies
    when nothing moved on, or refuses with 409 and zero writes."""

    def test_undo_restores_original_and_relinks_promoted_copy_without_touching_env_payload(
        self, environment, user
    ):
        first = _transcript_import(environment, user, "original")
        second = _transcript_import(environment, user, "copy")
        original = first.cases.get()
        copy_case = second.cases.get()
        assert copy_case.duplicate_of_id == original.id
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)
        environment.refresh_from_db()
        env_payload_before = environment.payload

        reject_cases(first, [str(original.id)], reason="Mistake")
        environment.refresh_from_db()
        assert environment.payload == env_payload_before
        copy_case.refresh_from_db()
        assert (copy_case.status, copy_case.duplicate_of_id) == ("pending", None)

        unreject_cases(first, [str(original.id)])
        original.refresh_from_db()
        copy_case.refresh_from_db()
        environment.refresh_from_db()
        assert original.status == EvidenceImportCase.Status.BLOCKED
        assert (copy_case.status, copy_case.duplicate_of_id) == (
            EvidenceImportCase.Status.DUPLICATE,
            original.id,
        )
        assert environment.payload == env_payload_before

    def test_undo_refuses_when_competing_original_holds_evidence(
        self, environment, user
    ):
        first = _transcript_import(environment, user, "original")
        second = _transcript_import(environment, user, "copy")
        original = first.cases.get()
        copy_case = second.cases.get()
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)

        reject_cases(first, [str(original.id)], reason="Mistake")
        copy_case.refresh_from_db()
        assert copy_case.status == EvidenceImportCase.Status.PENDING

        third = EvidenceImport.no_workspace_objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            created_by=user,
        )
        EvidenceImportCase.objects.create(
            evidence_import=third,
            position=0,
            source_id="competing",
            content_digest=original.content_digest,
            status=EvidenceImportCase.Status.DRAFTED,
        )

        rows = EvidenceImportCase.objects.filter(id__in=[original.id, copy_case.id])
        before = list(rows.order_by("id").values())
        with pytest.raises(HostedHarnessError) as exc_info:
            unreject_cases(first, [str(original.id)])
        assert (exc_info.value.code, exc_info.value.status_code) == (
            "case_copy_promoted",
            409,
        )
        assert list(rows.order_by("id").values()) == before

    def test_undo_refuses_when_holder_source_is_unreadable_fail_closed(
        self, environment, project, user
    ):
        from simulate.services.evidence_import import RepeatReads

        first = _transcript_import(environment, user, "original")
        second = _transcript_import(environment, user, "copy")
        original = first.cases.get()
        copy_case = second.cases.get()
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)
        reject_cases(first, [str(original.id)], reason="Mistake")

        third = EvidenceImport.no_workspace_objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.TRACE,
            project=project,
            created_by=user,
        )
        holder = EvidenceImportCase.objects.create(
            evidence_import=third,
            position=0,
            source_id="trace-unreadable",
            digest="digest-old",
            content_digest=original.content_digest,
            status=EvidenceImportCase.Status.DRAFTED,
        )
        failed_reads = RepeatReads(failed={holder.id})

        rows = EvidenceImportCase.objects.filter(id__in=[original.id, copy_case.id])
        before = list(rows.order_by("id").values())
        with pytest.raises(HostedHarnessError) as exc_info:
            unreject_cases(first, [str(original.id)], repeat_reads=failed_reads)
        assert (exc_info.value.code, exc_info.value.status_code) == (
            "case_copy_promoted",
            409,
        )
        assert list(rows.order_by("id").values()) == before

    def test_undo_refuses_when_recorded_relinked_repeat_moved_on(
        self, environment, user
    ):
        first = _transcript_import(environment, user, "original")
        second = _transcript_import(environment, user, "copy")
        third = _transcript_import(environment, user, "repeat")
        original = first.cases.get()
        copy_case = second.cases.get()
        repeat_case = third.cases.get()
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)

        reject_cases(first, [str(original.id)], reason="Mistake")
        first.refresh_from_db()
        sel = dict(first.selection or {})
        rec = dict(sel["reject_promotions"][str(original.id)])
        rec["relinked"] = {str(copy_case.id): [str(repeat_case.id)]}
        sel["reject_promotions"][str(original.id)] = rec
        first.selection = sel
        first.save(update_fields=["selection", "updated_at"])

        repeat_case.status = EvidenceImportCase.Status.DISCARDED
        repeat_case.duplicate_of = None
        repeat_case.save(update_fields=["status", "duplicate_of", "updated_at"])

        rows = EvidenceImportCase.objects.filter(id__in=[original.id, copy_case.id])
        before = list(rows.order_by("id").values())
        with pytest.raises(HostedHarnessError) as exc_info:
            unreject_cases(first, [str(original.id)])
        assert (exc_info.value.code, exc_info.value.status_code) == (
            "case_copy_promoted",
            409,
        )
        assert list(rows.order_by("id").values()) == before

    @pytest.mark.parametrize("separate", [False, True])
    def test_batch_undo_preserves_historical_repeats_from_different_originals(
        self, environment, user, separate
    ):
        first = create_transcript_import(
            environment=environment,
            transcripts=[
                TranscriptInput("orig-a", "text", _CHAT),
                TranscriptInput("orig-b", "text", "User: Cancel plan\nAgent: Done."),
            ],
            production=True,
            user=user,
        )
        orig_a, orig_b = first.cases.order_by("position")
        second = _transcript_import(environment, user, "copy-a")
        copy_a = second.cases.get()
        assert copy_a.duplicate_of_id == orig_a.id
        first.cases.update(status=EvidenceImportCase.Status.BLOCKED)

        third = EvidenceImport.no_workspace_objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            created_by=user,
        )
        repeat_b = EvidenceImportCase.objects.create(
            evidence_import=third,
            position=0,
            source_id="repeat-b",
            content_digest=orig_a.content_digest,
            status=EvidenceImportCase.Status.DUPLICATE,
            duplicate_of=orig_b,
        )

        reject_cases(first, [str(orig_a.id), str(orig_b.id)], reason="Batch reject")
        copy_a.refresh_from_db()
        repeat_b.refresh_from_db()
        assert (copy_a.status, copy_a.duplicate_of_id) == ("pending", None)
        assert (repeat_b.status, repeat_b.duplicate_of_id) == ("duplicate", copy_a.id)

        if separate:
            unreject_cases(first, [str(orig_a.id)])
            unreject_cases(first, [str(orig_b.id)])
        else:
            unreject_cases(first, [str(orig_a.id), str(orig_b.id)])

        orig_a.refresh_from_db()
        orig_b.refresh_from_db()
        copy_a.refresh_from_db()
        repeat_b.refresh_from_db()
        assert orig_a.status == EvidenceImportCase.Status.BLOCKED
        assert orig_b.status == EvidenceImportCase.Status.BLOCKED
        assert (copy_a.status, copy_a.duplicate_of_id) == ("duplicate", orig_a.id)
        assert (repeat_b.status, repeat_b.duplicate_of_id) == ("duplicate", orig_b.id)
