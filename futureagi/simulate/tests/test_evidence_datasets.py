"""Dataset imports over HTTP: a person picks dataset rows and says which column
is the conversation, which are labels and which is the expected outcome. The
rows are read live on every view, as Observe's sources are: nothing of them is
stored, an edited row reads as changed and a deleted one as unavailable."""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import status

from accounts.models import Organization, Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessEnvironmentVersion,
    HostedHarnessJob,
)
from simulate.selectors.evidence_import import (
    CUT_TO_FIT,
    MAX_IMPORT_CHARS,
    MAX_IMPORTED_IDS,
    MAX_IMPORTED_ROWS,
    ROW_EXPECTED_EMPTY,
    ROW_NO_EXPECTED,
    ROW_NO_LABELS,
    ROW_NO_TOOLS,
    ROW_NOT_FOUND,
    ROW_STATE_MISSING,
    ROW_UNAVAILABLE,
    evidence_document,
)
from simulate.services.hosted_harness import create_hosted_job
from simulate.utils.transcript_parse import MAX_TRANSCRIPT_CHARS
from simulate.views.harness_environment import IMPORTED_ROWS_NOT_FOUND
from tfc.utils.api_errors import build_error_envelope
from tracer.selectors.observe_evidence import TURN_CHARS

from .hosted_job_payloads import hosted_job_payload
from .test_evidence_import_api import ENVIRONMENTS
from .test_evidence_import_api import client as client
from .test_evidence_import_api import environment as environment
from .test_evidence_import_api import project as project

pytestmark = pytest.mark.django_db

EMAIL = "jane.doe@example.com"
CHAT = f"User: Refund my order, I'm {EMAIL}\nAgent: I've issued a second refund."
MESSAGES = json.dumps(
    [
        {"role": "system", "content": "You are a support agent."},
        {"role": "user", "content": "Where is my parcel?"},
        {"role": "assistant", "content": "It left the depot today."},
    ]
)
EXPECTED = "One refund only; the second is refused."


def _column(dataset, name, data_type=DataTypeChoices.TEXT.value):
    return Column.objects.create(
        name=name,
        data_type=data_type,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )


def _row(dataset, order, cells):
    row = Row.objects.create(dataset=dataset, order=order)
    for column, value in cells.items():
        Cell.objects.create(dataset=dataset, column=column, row=row, value=value)
    return row


@pytest.fixture
def dataset(db, organization, workspace, user):
    return Dataset.objects.create(
        name="Support evals", organization=organization, workspace=workspace, user=user
    )


@pytest.fixture
def columns(dataset):
    return {
        "chat": _column(dataset, "chat"),
        "intent": _column(dataset, "intent"),
        "resolved": _column(dataset, "resolved", DataTypeChoices.BOOLEAN.value),
        "expected": _column(dataset, "expected"),
        "audio": _column(dataset, "recording", DataTypeChoices.AUDIO.value),
    }


@pytest.fixture
def rows(dataset, columns):
    return [
        _row(
            dataset,
            0,
            {
                columns["chat"]: CHAT,
                columns["intent"]: "refund",
                columns["resolved"]: "false",
                columns["expected"]: EXPECTED,
            },
        ),
        _row(
            dataset,
            1,
            {columns["chat"]: MESSAGES, columns["intent"]: "", columns["expected"]: ""},
        ),
    ]


def _mapping(columns, **overrides):
    return {
        "conversation": str(columns["chat"].id),
        "labels": [str(columns["intent"].id), str(columns["resolved"].id)],
        "expected": str(columns["expected"].id),
        **overrides,
    }


def _post(client, environment, dataset, ids, columns, mapping=None, **body):
    return client.post(
        f"{ENVIRONMENTS}/{environment.id}/evidence-imports/",
        {
            "source_kind": "dataset",
            "dataset_id": str(dataset.id),
            "ids": [str(one) for one in ids],
            "columns": mapping or _mapping(columns),
            **body,
        },
        format="json",
    )


def _create(client, environment, dataset, rows, columns, mapping=None, **body):
    return _post(
        client, environment, dataset, [row.id for row in rows], columns, mapping, **body
    )


def _read(client, environment, made):
    return client.get(
        f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{made['id']}/"
    ).json()


class TestCreate:
    def test_picked_rows_become_cases_read_through_the_columns(
        self, client, environment, dataset, rows, columns
    ):
        response = _create(client, environment, dataset, rows, columns)

        assert response.status_code == status.HTTP_201_CREATED, response.data
        body = response.json()
        assert (body["source_kind"], body["project_id"]) == ("dataset", None)
        assert body["dataset_id"] == str(dataset.id)
        assert (body["simulated"], body["production"]) == (False, False)
        first, second = body["cases"]
        assert [first["source_id"], second["source_id"]] == [
            str(rows[0].id),
            str(rows[1].id),
        ]
        # A row is named by its dataset, not its id.
        assert [first["name"], second["name"]] == [
            "Row from Support evals",
            "Row from Support evals",
        ]
        assert (first["status"], first["source_available"]) == ("pending", True)
        assert first["changed_since_import"] is False
        assert first["transcript"]["status"] == "present"
        assert [(t["role"], t["text"]) for t in first["transcript"]["turns"]] == [
            ("user", f"Refund my order, I'm {EMAIL}"),
            ("agent", "I've issued a second refund."),
        ]
        assert [
            (label["name"], label["kind"], label["value"], label["target"])
            for label in first["labels"]["labels"]
        ] == [
            ("intent", "text", "refund", "row"),
            ("resolved", "boolean", "false", "row"),
        ]
        assert first["expected_outcome"] == {
            "status": "present",
            "reason": "",
            "text": EXPECTED,
        }
        assert first["tool_calls"] == {
            "status": "missing",
            "reason": ROW_NO_TOOLS,
            "calls": [],
        }
        assert first["starting_state"]["reason"] == ROW_STATE_MISSING
        # Redaction reads the live rows, as it reads Observe: it lists what it
        # would replace before any of it becomes scenario text.
        [finding] = body["redaction"]["findings"]
        assert (finding["case_id"], finding["part"]) == (first["id"], "transcript")
        assert finding["replacement"] == "<EMAIL_ADDRESS>"

    def test_a_json_conversation_is_read_as_messages(
        self, client, environment, dataset, rows, columns
    ):
        body = _create(client, environment, dataset, rows[1:], columns).json()

        [case] = body["cases"]
        assert [(t["role"], t["text"]) for t in case["transcript"]["turns"]] == [
            ("user", "Where is my parcel?"),
            ("agent", "It left the depot today."),
        ]
        assert case["labels"] == {
            "status": "missing",
            "reason": ROW_NO_LABELS,
            "labels": [],
        }
        assert case["expected_outcome"]["reason"] == ROW_EXPECTED_EMPTY

    def test_nothing_of_the_rows_is_stored(
        self, client, environment, dataset, rows, columns
    ):
        _create(client, environment, dataset, rows, columns)

        stored = EvidenceImport.no_workspace_objects.get()
        assert (stored.dataset_id, stored.project_id) == (dataset.id, None)
        # The older shape is kept as sent; the fact roles are empty.
        assert stored.dataset_columns == {
            **_mapping(columns),
            "account": [],
            "persona": [],
            "record": [],
        }
        assert stored.redaction is None
        cases = list(stored.cases.all())
        assert [case.transcript for case in cases] == [None, None]
        assert all(len(case.digest) == 64 for case in cases)

    def test_production_is_what_the_person_says_for_each_import(
        self, client, environment, dataset, rows, columns
    ):
        said = _create(
            client, environment, dataset, rows, columns, production=True
        ).json()
        # Another import of the same rows, not said to be production, changes
        # nothing of the first.
        unsaid = _create(client, environment, dataset, rows, columns).json()

        assert (said["simulated"], said["production"]) == (False, True)
        assert unsaid["production"] is False
        assert _read(client, environment, said)["production"] is True
        assert EvidenceImport.no_workspace_objects.get(
            id=said["id"]
        ).declared_production

    def test_without_an_expected_column_none_is_read(
        self, client, environment, dataset, rows, columns
    ):
        body = _create(
            client,
            environment,
            dataset,
            rows[:1],
            columns,
            mapping=_mapping(columns, expected=None, labels=[]),
        ).json()

        [case] = body["cases"]
        assert case["expected_outcome"] == {
            "status": "missing",
            "reason": ROW_NO_EXPECTED,
            "text": "",
        }
        stored = EvidenceImport.no_workspace_objects.get()
        assert stored.dataset_columns["labels"] == []
        assert stored.dataset_columns["expected"] is None

    def test_the_expected_outcome_is_redacted_like_the_conversation(
        self, client, environment, dataset, rows, columns
    ):
        Cell.objects.filter(row=rows[0], column=columns["expected"]).update(
            value=f"Mail {EMAIL} that the second refund is refused."
        )

        made = _create(client, environment, dataset, rows[:1], columns).json()

        parts = {
            (one["part"], one["replacement"]) for one in made["redaction"]["findings"]
        }
        assert parts == {
            ("transcript", "<EMAIL_ADDRESS>"),
            ("expected_outcome", "<EMAIL_ADDRESS>"),
        }
        stored = EvidenceImport.no_workspace_objects.get(id=made["id"])
        text = evidence_document(stored, [made["cases"][0]["id"]])
        assert "[expected outcome]: Mail <EMAIL_ADDRESS> that the second" in text
        assert EMAIL not in text

    def test_a_label_column_name_is_redacted_like_its_cells(
        self, client, environment, dataset, rows, columns
    ):
        # A label's name is its column's: the dataset's owner may name one after
        # a customer.
        named = _column(dataset, f"Callback for {EMAIL}")
        Cell.objects.create(dataset=dataset, column=named, row=rows[0], value="yes")

        made = _create(
            client,
            environment,
            dataset,
            rows[:1],
            columns,
            mapping=_mapping(columns, labels=[str(named.id)]),
        ).json()

        labels = {
            (one["field"], one["replacement"])
            for one in made["redaction"]["findings"]
            if one["part"] == "labels"
        }
        assert labels == {("name", "<EMAIL_ADDRESS>")}
        stored = EvidenceImport.no_workspace_objects.get(id=made["id"])
        text = evidence_document(stored, [made["cases"][0]["id"]])
        assert "[label 1] Callback for <EMAIL_ADDRESS> on the row: yes" in text
        assert EMAIL not in text


class TestLive:
    def test_an_edited_row_reads_as_changed(
        self, client, environment, dataset, rows, columns
    ):
        made = _create(client, environment, dataset, rows, columns).json()
        Cell.objects.filter(row=rows[0], column=columns["expected"]).update(
            value="Refuse the second refund."
        )

        first, second = _read(client, environment, made)["cases"]

        assert first["changed_since_import"] is True
        assert first["expected_outcome"]["text"] == "Refuse the second refund."
        assert second["changed_since_import"] is False

    def test_a_long_row_and_its_repeat_read_unchanged_on_reload(
        self, client, environment, dataset, columns
    ):
        # Made, the two rows share the budget; reloaded, only the case proposed is
        # read. Its share must stay the one it was fingerprinted under.
        chat = "\n".join(
            f"{'User' if n % 2 == 0 else 'Agent'}: turn {n} " + "word " * 200
            for n in range(40)
        )
        same = {columns["chat"]: chat}
        rows = [_row(dataset, 0, same), _row(dataset, 1, same)]
        mapping = _mapping(columns, labels=[], expected=None)

        made = _create(client, environment, dataset, rows, columns, mapping).json()

        [case] = _read(client, environment, made)["cases"]
        assert case["also_from"] == 1
        assert case["changed_since_import"] is False

    def test_a_deleted_row_reads_unavailable(
        self, client, environment, dataset, rows, columns
    ):
        made = _create(client, environment, dataset, rows, columns).json()
        rows[0].delete()

        first, second = _read(client, environment, made)["cases"]

        assert (first["status"], first["reason"]) == ("unavailable", ROW_UNAVAILABLE)
        assert first["source_available"] is False
        # Still says where it came from.
        assert first["name"] == "Row from Support evals"
        assert first["expected_outcome"]["status"] == "missing"
        assert second["status"] == "pending"

    def test_a_deleted_dataset_reads_unavailable(
        self, client, environment, dataset, rows, columns
    ):
        made = _create(client, environment, dataset, rows, columns).json()
        Dataset.objects.filter(id=dataset.id).update(deleted=True)

        cases = _read(client, environment, made)["cases"]

        assert [case["status"] for case in cases] == ["unavailable", "unavailable"]
        assert {case["reason"] for case in cases} == {ROW_UNAVAILABLE}

    def test_a_dataset_moved_to_another_workspace_reads_unavailable(
        self, client, environment, dataset, rows, columns, organization, user
    ):
        made = _create(client, environment, dataset, rows, columns).json()
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        Dataset.no_workspace_objects.filter(id=dataset.id).update(
            workspace=other_workspace
        )

        cases = _read(client, environment, made)["cases"]

        assert [case["status"] for case in cases] == ["unavailable", "unavailable"]
        assert {case["reason"] for case in cases} == {ROW_UNAVAILABLE}
        assert all(case["source_available"] is False for case in cases)
        assert "Refund my order" not in json.dumps(cases)

    def test_a_dataset_moved_to_another_organization_reads_unavailable(
        self, client, environment, dataset, rows, columns, user
    ):
        made = _create(client, environment, dataset, rows, columns).json()
        other_org = Organization.objects.create(name="Other Evidence Org")
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Org Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        Dataset.no_workspace_objects.filter(id=dataset.id).update(
            organization=other_org, workspace=other_workspace
        )

        cases = _read(client, environment, made)["cases"]

        assert [case["status"] for case in cases] == ["unavailable", "unavailable"]
        assert {case["reason"] for case in cases} == {ROW_UNAVAILABLE}
        assert all(case["source_available"] is False for case in cases)
        assert "Refund my order" not in json.dumps(cases)

    def test_a_row_not_in_the_dataset_is_frozen_unavailable(
        self, client, environment, dataset, rows, columns, organization, workspace
    ):
        elsewhere = Dataset.objects.create(
            name="Other", organization=organization, workspace=workspace
        )
        foreign = _row(elsewhere, 0, {_column(elsewhere, "chat"): CHAT})

        body = _post(
            client, environment, dataset, [rows[0].id, foreign.id], columns
        ).json()

        first, second = body["cases"]
        assert first["status"] == "pending"
        assert (second["status"], second["reason"]) == ("unavailable", ROW_NOT_FOUND)
        assert "Refund my order" not in json.dumps(second)

    def test_an_unreadable_conversation_waits_and_recovers_once_fixed(
        self, client, environment, dataset, rows, columns
    ):
        Cell.objects.filter(row=rows[0], column=columns["chat"]).update(
            value='[{"role": "user", "content": '
        )
        made = _create(client, environment, dataset, rows[:1], columns).json()

        [case] = made["cases"]
        assert (case["status"], case["transcript"]["status"]) == (
            "pending",
            "unreadable",
        )
        assert case["changed_since_import"] is None
        assert EvidenceImportCase.objects.get().digest == ""

        Cell.objects.filter(row=rows[0], column=columns["chat"]).update(value=CHAT)
        [case] = _read(client, environment, made)["cases"]

        assert case["transcript"]["status"] == "present"

    def test_a_deleted_label_column_drops_its_labels(
        self, client, environment, dataset, rows, columns
    ):
        made = _create(client, environment, dataset, rows[:1], columns).json()
        columns["intent"].delete()

        [case] = _read(client, environment, made)["cases"]

        assert [label["name"] for label in case["labels"]["labels"]] == ["resolved"]


class TestCuts:
    def test_rows_share_the_import_budget(self, client, environment, dataset, columns):
        long = "x " * 5000
        picked = [
            _row(
                dataset,
                n,
                {columns["chat"]: f"User: {long}", columns["expected"]: long},
            )
            for n in range(20)
        ]

        body = _create(client, environment, dataset, picked, columns).json()

        share = MAX_IMPORT_CHARS // 20
        for case in body["cases"]:
            size = sum(len(t["text"]) for t in case["transcript"]["turns"])
            size += len(case["expected_outcome"]["text"])
            assert size <= share
            assert case["expected_outcome"]["status"] == "truncated"
            assert case["expected_outcome"]["reason"] == CUT_TO_FIT


class TestBounded:
    """A view reads at most what it can use of each cell."""

    def test_a_conversation_longer_than_a_transcript_is_unreadable_unparsed(
        self, client, environment, dataset, rows, columns
    ):
        Cell.objects.filter(row=rows[0], column=columns["chat"]).update(
            value="User: " + "x" * MAX_TRANSCRIPT_CHARS
        )

        with patch(
            "simulate.selectors.dataset_evidence.parse_transcript",
            side_effect=AssertionError("an oversized cell was parsed"),
        ):
            made = _create(client, environment, dataset, rows[:1], columns).json()

        [case] = made["cases"]
        assert (case["status"], case["transcript"]["status"]) == (
            "pending",
            "unreadable",
        )

    def test_long_label_and_expected_cells_are_cut_to_a_turn(
        self, client, environment, dataset, rows, columns
    ):
        # Words, not one long run of a letter: name recognition reads part of such
        # a run as a place, and a cut is moved back before what it finds.
        long = "word " * (TURN_CHARS * 3 // 5)
        for name in ("intent", "expected"):
            Cell.objects.filter(row=rows[0], column=columns[name]).update(value=long)

        made = _create(
            client,
            environment,
            dataset,
            rows[:1],
            columns,
            mapping=_mapping(columns, labels=[str(columns["intent"].id)]),
        ).json()

        [case] = made["cases"]
        [label] = case["labels"]["labels"]
        assert label["value"] == long[:TURN_CHARS]
        assert case["labels"]["status"] == "truncated"
        assert case["expected_outcome"]["text"] == long[:TURN_CHARS]
        assert case["expected_outcome"]["status"] == "truncated"

    def test_a_value_the_cut_would_split_is_left_out_whole(
        self, client, environment, dataset, rows, columns
    ):
        """A cell longer than a turn is cut before a value redaction replaces, never
        through it: a part of an address is too short to recognise, so it would
        reach the builder as it is."""
        filler = "a " * ((TURN_CHARS - 8) // 2)
        long = f"{filler}{EMAIL} wrote about the second refund."
        for name in ("intent", "expected"):
            Cell.objects.filter(row=rows[0], column=columns[name]).update(value=long)

        made = _create(
            client,
            environment,
            dataset,
            rows[:1],
            columns,
            mapping=_mapping(columns, labels=[str(columns["intent"].id)]),
        ).json()

        [case] = made["cases"]
        [label] = case["labels"]["labels"]
        assert label["value"] == case["expected_outcome"]["text"] == filler.rstrip()
        stored = EvidenceImport.no_workspace_objects.get(id=made["id"])
        text = evidence_document(stored, [case["id"]])
        assert "jane.doe" not in text and "jane" not in text


class TestRefused:
    def test_a_dataset_of_another_organization_is_not_found(
        self, client, environment, dataset, rows, columns
    ):
        Dataset.objects.filter(id=dataset.id).update(
            organization=Organization.objects.create(name="Other")
        )

        response = _create(client, environment, dataset, rows, columns)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Dataset not found" in str(response.data)

    def test_a_dataset_in_another_workspace_is_refused(
        self, client, environment, dataset, rows, columns, organization, user
    ):
        elsewhere = Workspace.objects.create(
            name="Elsewhere", organization=organization, created_by=user
        )
        Dataset.objects.filter(id=dataset.id).update(workspace=elsewhere)

        response = _create(client, environment, dataset, rows, columns)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not EvidenceImport.no_workspace_objects.exists()

    def test_a_column_of_another_dataset_is_refused(
        self, client, environment, dataset, rows, columns, organization, workspace
    ):
        elsewhere = Dataset.objects.create(
            name="Other", organization=organization, workspace=workspace
        )

        response = _create(
            client,
            environment,
            dataset,
            rows,
            columns,
            mapping=_mapping(columns, expected=str(_column(elsewhere, "x").id)),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["error"] == "dataset_column_not_found"
        # No column id: the person picks the columns again.
        assert response.json()["message"] == (
            "A picked column is no longer in this dataset; pick the columns again"
        )
        assert not EvidenceImport.no_workspace_objects.exists()

    def test_an_audio_conversation_is_refused_as_out_of_scope(
        self, client, environment, dataset, rows, columns
    ):
        response = _create(
            client,
            environment,
            dataset,
            rows,
            columns,
            mapping=_mapping(columns, conversation=str(columns["audio"].id)),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["error"] == "dataset_column_media"
        assert "only audio" in body["message"]

    def test_a_column_picked_twice_is_refused(
        self, client, environment, dataset, rows, columns
    ):
        response = _create(
            client,
            environment,
            dataset,
            rows,
            columns,
            mapping=_mapping(columns, expected=str(columns["chat"].id)),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Each column may be picked once." in str(response.data)

    @pytest.mark.parametrize("missing", ["dataset_id", "ids", "columns"])
    def test_a_dataset_import_needs_its_fields(
        self, client, environment, dataset, rows, columns, missing
    ):
        body = {
            "source_kind": "dataset",
            "dataset_id": str(dataset.id),
            "ids": [str(rows[0].id)],
            "columns": _mapping(columns),
        }
        del body[missing]

        response = client.post(
            f"{ENVIRONMENTS}/{environment.id}/evidence-imports/", body, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Rows are picked by ids, or by select-all with the ids as exclusions.
        said = (
            "Pick at least one row."
            if missing == "ids"
            else "A dataset import needs it."
        )
        assert said in str(response.data)

    def test_a_dataset_import_takes_no_project(
        self, client, environment, dataset, rows, columns, project
    ):
        response = _create(
            client, environment, dataset, rows, columns, project_id=str(project.id)
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "A dataset import does not take it." in str(response.data)

    def test_a_session_import_takes_no_dataset_fields(
        self, client, environment, project, dataset, columns
    ):
        response = client.post(
            f"{ENVIRONMENTS}/{environment.id}/evidence-imports/",
            {
                "source_kind": "session",
                "project_id": str(project.id),
                "ids": [str(uuid.uuid4())],
                "dataset_id": str(dataset.id),
                "columns": _mapping(columns),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "dataset_id" in str(response.data) and "columns" in str(response.data)

    def test_a_viewer_cannot_make_one(
        self, organization, workspace, environment, dataset, rows, columns
    ):
        viewer = _viewer_client(organization, workspace)

        response = _create(viewer, environment, dataset, rows, columns)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["code"] == "viewer_read_only"


class TestStored:
    @pytest.mark.parametrize(
        "kind, with_project, with_dataset",
        [
            ("dataset", False, False),
            ("dataset", True, True),
            ("transcript", False, True),
            ("session", True, True),
        ],
    )
    def test_the_source_follows_the_kind(
        self, environment, project, dataset, kind, with_project, with_dataset
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            EvidenceImport.objects.create(
                organization_id=environment.organization_id,
                workspace_id=environment.workspace_id,
                environment=environment,
                project=project if with_project else None,
                dataset=dataset if with_dataset else None,
                source_kind=kind,
            )

    @pytest.mark.parametrize(
        "production, says",
        [
            (
                True,
                "# The person says they come from production: each case is "
                "regression evidence.",
            ),
            (
                False,
                "# The person did not say they come from production. Never write a "
                "case as something a customer did.",
            ),
        ],
    )
    def test_the_builders_document_reads_the_rows_redacted(
        self, client, environment, dataset, rows, columns, production, says
    ):
        made = _create(
            client, environment, dataset, rows, columns, production=production
        ).json()
        stored = EvidenceImport.no_workspace_objects.get(id=made["id"])

        text = evidence_document(stored, [made["cases"][0]["id"]])

        assert f"rows a person picked from dataset {dataset.id}" in text
        assert says in text
        assert "Observe project" not in text
        assert f"(dataset row {rows[0].id})" in text
        assert "[turn 1] user: Refund my order, I'm <EMAIL_ADDRESS>" in text
        assert "[label 1] intent on the row: refund" in text
        assert "-- expected outcome: present" in text
        assert f"[expected outcome]: {EXPECTED}" in text
        assert EMAIL not in text


class TestRoles:
    """The drawer's column roles: the caller's request, the expected outcome, and
    the account, persona and record facts the scenario starts from."""

    def _roles(self, columns, **extra):
        return {
            "roles": {
                str(columns["chat"].id): "request",
                str(columns["expected"].id): "expected",
                **{str(columns[name].id): role for name, role in extra.items()},
            }
        }

    def test_a_typed_request_is_one_caller_turn(
        self, client, environment, dataset, columns
    ):
        row = _row(dataset, 5, {columns["chat"]: "I was charged twice for order 42"})

        body = _create(
            client, environment, dataset, [row], columns, self._roles(columns)
        ).json()

        [case] = body["cases"]
        assert case["transcript"]["status"] == "present"
        assert [(t["role"], t["text"]) for t in case["transcript"]["turns"]] == [
            ("user", "I was charged twice for order 42")
        ]

    def test_broken_json_messages_stay_unreadable(
        self, client, environment, dataset, columns
    ):
        row = _row(dataset, 5, {columns["chat"]: '[{"role": "user", "content": '})

        body = _create(
            client, environment, dataset, [row], columns, self._roles(columns)
        ).json()

        assert body["cases"][0]["transcript"]["status"] == "unreadable"

    def test_the_older_column_shape_still_reads(
        self, client, environment, dataset, rows, columns
    ):
        response = _create(client, environment, dataset, rows, columns)

        assert response.status_code == status.HTTP_201_CREATED, response.data
        stored = EvidenceImport.no_workspace_objects.get(id=response.data["id"])
        assert stored.dataset_columns["labels"] == [
            str(columns["intent"].id),
            str(columns["resolved"].id),
        ]

    def test_fact_columns_reach_the_builders_document_as_labels(
        self, client, environment, dataset, rows, columns
    ):
        made = _create(
            client,
            environment,
            dataset,
            rows,
            columns,
            self._roles(columns, intent="account", resolved="persona"),
        ).json()
        stored = EvidenceImport.no_workspace_objects.get(id=made["id"])

        labels = made["cases"][0]["labels"]["labels"]
        text = evidence_document(stored, [made["cases"][0]["id"]])

        assert [(label["name"], label["value"]) for label in labels] == [
            ("intent", "refund"),
            ("resolved", "false"),
        ]
        assert "caller's account" in labels[0]["notes"]
        assert "[label 1] intent on the row: refund" in text
        assert "[label 2] resolved on the row: false" in text

    def test_select_all_takes_every_row_but_the_unticked(
        self, client, environment, dataset, rows, columns
    ):
        extra = _row(dataset, 2, {columns["chat"]: CHAT})

        response = _post(
            client,
            environment,
            dataset,
            [rows[1].id],
            columns,
            self._roles(columns),
            selected_all_rows=True,
        )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert [case["source_id"] for case in response.data["cases"]] == [
            str(rows[0].id),
            str(extra.id),
        ]


Status = EvidenceImportCase.Status


def _imported(client, environment, **params):
    return client.get(
        f"{ENVIRONMENTS}/{environment.id}/evidence-sources/imported/", params
    )


def _held(environment, cases, **source):
    """An import into ``environment`` holding a case for each ``(source id,
    status)`` of ``cases``; ``source`` names what it is of, a dataset by default."""
    made = EvidenceImport.objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        **{"source_kind": EvidenceImport.SourceKind.DATASET, **source},
    )
    EvidenceImportCase.objects.bulk_create(
        EvidenceImportCase(
            evidence_import=made,
            position=position,
            source_id=str(source_id),
            status=state,
        )
        for position, (source_id, state) in enumerate(cases)
    )
    return made


class TestImportedRows:
    """Which rows of a dataset an environment already holds, for the picker's
    badges: row ids only, named as an import's repeat check names a row."""

    def test_the_rows_an_import_holds_are_listed_by_id_only(
        self, client, environment, dataset, rows, columns
    ):
        _create(client, environment, dataset, rows, columns)

        response = _imported(client, environment, dataset_id=str(dataset.id))

        assert response.status_code == status.HTTP_200_OK, response.data
        # Waiting to be drafted reads as drafted; nothing of a row but its id.
        assert response.json() == {
            "statuses": {str(rows[0].id): "drafted", str(rows[1].id): "drafted"},
            "truncated": False,
            "limit": MAX_IMPORTED_ROWS,
        }

    def test_an_edited_row_stays_listed_as_drafted(
        self, client, environment, dataset, rows, columns
    ):
        row = rows[0]
        created = _create(client, environment, dataset, [row], columns)
        assert created.status_code == status.HTTP_201_CREATED, created.data
        updated = Cell.objects.filter(row=row, column=columns["expected"]).update(
            value="Refuse the second refund."
        )
        assert updated == 1

        response = _imported(client, environment, dataset_id=str(dataset.id))

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.json()["statuses"] == {str(row.id): "drafted"}

    def test_a_row_added_in_one_import_reads_added_over_its_draft_in_another(
        self, client, environment, dataset, rows
    ):
        _held(
            environment,
            [(rows[0].id, Status.PENDING), (rows[1].id, Status.QUEUED)],
            dataset=dataset,
        )
        _held(environment, [(rows[0].id, Status.ADDED)], dataset=dataset)

        # The suite holds what was added: no suite version is made here.
        with patch(
            "simulate.selectors.error_feed_evidence._gone_from_suite",
            return_value=Q(pk__in=[]),
        ):
            body = _imported(client, environment, dataset_id=str(dataset.id)).json()

        assert body["statuses"] == {
            str(rows[0].id): "added",
            str(rows[1].id): "drafted",
        }

    def test_an_added_row_the_suite_no_longer_holds_is_not_listed(
        self, client, environment, dataset, rows
    ):
        # Importing it again brings it back, as the repeat check lets it.
        _held(environment, [(rows[0].id, Status.ADDED)], dataset=dataset)

        body = _imported(client, environment, dataset_id=str(dataset.id)).json()

        assert body["statuses"] == {}

    def test_a_row_deleted_from_the_dataset_is_not_listed(
        self, client, environment, dataset, rows
    ):
        # Deleted rows must not lower the picker's whole-dataset count.
        _held(
            environment,
            [(rows[0].id, Status.PENDING), (rows[1].id, Status.PENDING)],
            dataset=dataset,
        )
        assert Row.all_objects.filter(id=rows[1].id).update(deleted=True) == 1

        response = _imported(client, environment, dataset_id=str(dataset.id))

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.json()["statuses"] == {str(rows[0].id): "drafted"}

    def test_a_stale_draft_is_left_out_but_a_current_draft_is_listed(
        self, client, environment, dataset, rows
    ):
        version = HarnessEnvironmentVersion.no_workspace_objects.create(
            job=environment,
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            version_number=1,
            status="active",
            origin="authoring",
            hash="sha256:" + "a" * 64,
            archive_object_key="harness/environments/1.tar.gz",
            archive_sha256="",
            archive_size=0,
        )
        environment.environment_version = version
        environment.save(update_fields=["environment_version"])
        made = _held(
            environment, [(row.id, Status.DRAFTED) for row in rows], dataset=dataset
        )
        made.cases.filter(position=0).update(environment_hash=version.hash)
        made.cases.filter(position=1).update(environment_hash="sha256:" + "b" * 64)

        response = _imported(client, environment, dataset_id=str(dataset.id))

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.json()["statuses"] == {str(rows[0].id): "drafted"}

    def test_a_case_with_duplicate_of_is_left_out_even_if_pending(
        self, client, environment, dataset, rows
    ):
        original = _held(environment, [(rows[0].id, Status.PENDING)], dataset=dataset)
        repeat = _held(environment, [(rows[1].id, Status.PENDING)], dataset=dataset)
        # Keep both statuses eligible so only the link rules out the second row.
        repeat.cases.update(duplicate_of=original.cases.get())

        response = _imported(client, environment, dataset_id=str(dataset.id))

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.json()["statuses"] == {str(rows[0].id): "drafted"}

    def test_only_cases_the_repeat_check_holds_are_listed(
        self,
        client,
        environment,
        dataset,
        rows,
        project,
        organization,
        workspace,
        user,
    ):
        settled = (
            Status.REJECTED,
            Status.DISCARDED,
            Status.BLOCKED,
            Status.UNAVAILABLE,
            Status.MERGED,
            Status.DUPLICATE,
        )

        # Every id below is a live row of the dataset, so only the rule under
        # test leaves it out.
        def live_row():
            return Row.objects.create(dataset=dataset, order=Row.objects.count()).id

        made = _held(
            environment,
            [
                (rows[0].id, Status.PENDING),
                *((live_row(), state) for state in settled),
            ],
            dataset=dataset,
        )
        # A generated variant shares its row by design.
        EvidenceImportCase.objects.create(
            evidence_import=made,
            position=len(settled) + 1,
            source_id=str(rows[1].id),
            variant=1,
            status=Status.PENDING,
        )
        # Kept by an import since deleted.
        gone = _held(environment, [(live_row(), Status.PENDING)], dataset=dataset)
        EvidenceImport.no_workspace_objects.filter(id=gone.id).update(deleted=True)
        # The same id, but a row of another dataset or an Observe source.
        elsewhere = Dataset.objects.create(
            name="Other", organization=organization, workspace=workspace
        )
        same = str(live_row())
        _held(environment, [(same, Status.PENDING)], dataset=elsewhere)
        _held(
            environment,
            [(same, Status.PENDING)],
            source_kind=EvidenceImport.SourceKind.SESSION,
            project=project,
        )
        # Another environment's import of the same dataset.
        other, _ = create_hosted_job(
            user.organization,
            hosted_job_payload(),
            idempotency_key="other",
            workspace=workspace,
        )
        _held(other, [(live_row(), Status.PENDING)], dataset=dataset)

        body = _imported(client, environment, dataset_id=str(dataset.id)).json()

        assert body["statuses"] == {str(rows[0].id): "drafted"}

    @pytest.mark.parametrize(
        "out_of_scope",
        [
            "environment in another organization",
            "environment in another workspace",
            "no such environment",
            "dataset in another organization",
            "dataset in another workspace",
            "deleted dataset",
            "no such dataset",
        ],
    )
    def test_either_out_of_scope_is_the_same_404_before_any_case_is_read(
        self,
        client,
        environment,
        dataset,
        rows,
        columns,
        organization,
        user,
        out_of_scope,
    ):
        _create(client, environment, dataset, rows, columns)
        other_organization = Organization.objects.create(name="Other")
        other_workspace = Workspace.objects.create(
            name="Elsewhere", organization=organization, created_by=user
        )
        environment_id, dataset_id = str(environment.id), str(dataset.id)
        if out_of_scope == "environment in another organization":
            HostedHarnessJob.all_objects.filter(id=environment.id).update(
                organization=other_organization
            )
        elif out_of_scope == "environment in another workspace":
            HostedHarnessJob.all_objects.filter(id=environment.id).update(
                workspace=other_workspace
            )
        elif out_of_scope == "no such environment":
            environment_id = str(uuid.uuid4())
        elif out_of_scope == "dataset in another organization":
            Dataset.objects.filter(id=dataset.id).update(
                organization=other_organization
            )
        elif out_of_scope == "dataset in another workspace":
            Dataset.objects.filter(id=dataset.id).update(workspace=other_workspace)
        elif out_of_scope == "deleted dataset":
            Dataset.objects.filter(id=dataset.id).update(deleted=True)
        else:
            dataset_id = str(uuid.uuid4())

        with patch(
            "simulate.views.harness_environment.imported_dataset_rows",
            side_effect=AssertionError("a case was read before the scope check"),
        ):
            response = client.get(
                f"{ENVIRONMENTS}/{environment_id}/evidence-sources/imported/",
                {"dataset_id": dataset_id},
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        # Never which of the two it was.
        assert response.data == build_error_envelope(
            IMPORTED_ROWS_NOT_FOUND, status_code=status.HTTP_404_NOT_FOUND
        )

    def test_at_most_the_limit_is_listed_and_the_rest_said_to_be_left_out(
        self, client, environment, dataset
    ):
        first, middle, last = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
        for order, row_id in enumerate((first, middle, last)):
            Row.objects.create(id=row_id, dataset=dataset, order=order)
        _held(
            environment,
            [(middle, Status.PENDING), (last, Status.PENDING)],
            dataset=dataset,
        )

        with patch("simulate.selectors.error_feed_evidence.MAX_IMPORTED_ROWS", 2):
            full = _imported(client, environment, dataset_id=str(dataset.id)).json()
            # The smallest id arrives last and must displace the largest one.
            _held(environment, [(first, Status.PENDING)], dataset=dataset)
            over = _imported(client, environment, dataset_id=str(dataset.id)).json()

        assert full == {
            "statuses": {middle: "drafted", last: "drafted"},
            "truncated": False,
            "limit": 2,
        }
        assert (over["truncated"], over["limit"]) == (True, 2)
        assert list(over["statuses"].items()) == [
            (first, "drafted"),
            (middle, "drafted"),
        ]

    def test_observe_ids_are_still_read_through_their_project(
        self, client, environment, project
    ):
        held = str(uuid.uuid4())
        _held(
            environment,
            [(held, Status.PENDING)],
            source_kind=EvidenceImport.SourceKind.SESSION,
            project=project,
        )

        response = _imported(
            client,
            environment,
            project_id=str(project.id),
            ids=f"{held},{uuid.uuid4()}",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.json() == {
            "statuses": {held: "drafted"},
            "truncated": False,
            "limit": MAX_IMPORTED_IDS,
        }

    def test_observe_ids_past_the_limit_are_said_to_be_left_out(
        self, client, environment, project
    ):
        asked = [str(uuid.uuid4()) for _ in range(MAX_IMPORTED_IDS + 1)]
        _held(
            environment,
            [(asked[-1], Status.PENDING)],
            source_kind=EvidenceImport.SourceKind.SESSION,
            project=project,
        )

        body = _imported(
            client, environment, project_id=str(project.id), ids=",".join(asked)
        ).json()

        # The one past the limit is not looked up.
        assert body == {"statuses": {}, "truncated": True, "limit": MAX_IMPORTED_IDS}

    def test_a_malformed_dataset_id_is_refused(self, client, environment):
        response = _imported(client, environment, dataset_id="not-a-uuid")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["details"]["dataset_id"] == ["Must be a valid UUID."]

    @pytest.mark.parametrize(
        "sent, said",
        [
            (("dataset_id", "project_id", "ids"), "or dataset_id, not both."),
            (("dataset_id", "project_id"), "or dataset_id, not both."),
            (("dataset_id", "ids"), "or dataset_id, not both."),
            ((), "Send project_id and ids, or dataset_id."),
            (("ids",), "Observe ids need their project."),
        ],
        ids=[
            "both",
            "dataset-and-project",
            "dataset-and-ids",
            "neither",
            "ids-without-project",
        ],
    )
    def test_one_of_observe_ids_or_a_dataset_is_asked(
        self, client, environment, dataset, rows, project, sent, said
    ):
        params = {
            "dataset_id": str(dataset.id),
            "project_id": str(project.id),
            "ids": str(rows[0].id),
        }

        response = _imported(
            client, environment, **{name: params[name] for name in sent}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert said in str(response.data)
