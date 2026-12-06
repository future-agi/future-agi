"""Bulk annotation of spans that exist only in ClickHouse.

The collector writes exported spans to ClickHouse only, so the SDK bulk path
must resolve a span id there (inside the caller's organization and workspace)
when PostgreSQL has no row for it. No ``ObservationSpan`` row is created for
the collector span in these tests. One test seeds the span in ClickHouse and
goes through the real read; the others fake the reader with per-project
copies that honour the project scope the real read binds.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import AnnotationQueueStatusChoices, AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.span_notes import SpanNotes
from tracer.tests._ch_seed import _pg_row_from_django_span

URL = "/tracer/bulk-annotation/"
CH_READER_PATH = "tracer.services.clickhouse.v2.get_reader"
# The collector stores span ids as lowercase hex.
SPAN_ID = "4bf92f3577b34da6"


class _CollectorReader:
    """``get_reader()`` stand-in over collector span copies.

    Each copy is ``(span_id, project_id, version)``. Like the real read, only
    copies in ``project_ids`` are candidates and the newest write wins.
    """

    def __init__(self, copies):
        self.copies = copies
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def newest_span_projects(self, span_ids, project_ids):
        self.calls.append((list(span_ids), list(project_ids)))
        wanted = {str(span_id) for span_id in span_ids}
        scope = {str(project_id) for project_id in project_ids}
        newest = {}
        for span_id, project_id, _version in sorted(
            self.copies, key=lambda copy: copy[2]
        ):
            if span_id in wanted and project_id in scope:
                newest[span_id] = project_id
        return newest


class _FailingReader:
    def __enter__(self):
        raise ConnectionError("clickhouse unavailable")

    def __exit__(self, *exc):
        return False


def _project(organization, workspace, name):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _default_queue(project, label):
    queue = AnnotationQueue.objects.create(
        name=f"Default - {project.name}",
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        is_default=True,
    )
    AnnotationQueueLabel.objects.create(queue=queue, label=label)
    return queue


@pytest.fixture
def star_label(db, organization, workspace, project):
    return AnnotationsLabels.objects.create(
        name="Collector Quality",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )


@pytest.fixture
def collector_reader(monkeypatch, project):
    reader = _CollectorReader([(SPAN_ID, str(project.id), 10)])
    monkeypatch.setattr(CH_READER_PATH, lambda: reader)
    return reader


def _post(auth_client, span_id, *, rating_label=None, rating=None, notes=()):
    record = {"observation_span_id": span_id}
    if rating_label is not None:
        record["annotations"] = [
            {"annotation_label_id": str(rating_label.id), "value_float": rating}
        ]
    if notes:
        record["notes"] = [{"text": text} for text in notes]
    return auth_client.post(URL, {"records": [record]}, format="json")


def _scores(span_id):
    return Score.no_workspace_objects.filter(
        observation_span_id=span_id, deleted=False
    )


@pytest.mark.django_db
class TestBulkAnnotationCollectorSpans:
    def test_notes_only_record_saves_note(self, auth_client, user, collector_reader):
        assert not ObservationSpan.all_objects.filter(pk=SPAN_ID).exists()

        response = _post(auth_client, SPAN_ID, notes=["reviewed"])

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["errors"] is None
        assert result["notes_created"] == 1
        assert result["annotations_created"] == 0
        notes = SpanNotes.objects.filter(span_id=SPAN_ID)
        assert [(n.notes, n.created_by_user_id) for n in notes] == [
            ("reviewed", user.id)
        ]

    def test_rating_and_note_persist(
        self, auth_client, user, project, star_label, collector_reader
    ):
        response = _post(
            auth_client,
            SPAN_ID,
            rating_label=star_label,
            rating=4,
            notes=["reviewed"],
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["notes_created"]) == (1, 1)
        assert result["succeeded_count"] == 2
        score = _scores(SPAN_ID).get()
        assert score.label_id == star_label.id
        assert score.annotator_id == user.id
        assert score.value == {"rating": 4.0}
        assert score.source_type == "observation_span"
        assert str(score.tracer_project_id) == str(project.id)
        assert score.organization_id == project.organization_id
        assert SpanNotes.objects.filter(span_id=SPAN_ID, notes="reviewed").count() == 1
        assert not ObservationSpan.all_objects.filter(pk=SPAN_ID).exists()

    def test_rating_and_note_on_span_seeded_in_clickhouse(
        self, auth_client, user, project, star_label, ch_seed
    ):
        # The span exists only in the ClickHouse ``spans`` table, under the
        # collector's lowercase-hex id; the request goes through the real read.
        span_id = uuid.uuid4().hex[:16]
        now = timezone.now()
        ch_seed(
            [
                _pg_row_from_django_span(
                    SimpleNamespace(
                        id=span_id,
                        project=project,
                        project_id=project.id,
                        trace_id=str(uuid.uuid4()),
                        name="collector span",
                        observation_type="llm",
                        start_time=now - timedelta(seconds=5),
                        end_time=now,
                        status="OK",
                    )
                )
            ]
        )
        assert not ObservationSpan.all_objects.filter(pk=span_id).exists()

        response = _post(
            auth_client,
            span_id,
            rating_label=star_label,
            rating=4,
            notes=["reviewed"],
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["notes_created"]) == (1, 1)
        score = _scores(span_id).get()
        assert score.label_id == star_label.id
        assert score.annotator_id == user.id
        assert score.value == {"rating": 4.0}
        assert str(score.tracer_project_id) == str(project.id)
        assert SpanNotes.objects.filter(span_id=span_id, notes="reviewed").count() == 1
        assert not ObservationSpan.all_objects.filter(pk=span_id).exists()

    def test_resubmit_updates_score_and_skips_duplicate_note(
        self, auth_client, star_label, collector_reader
    ):
        first = _post(
            auth_client, SPAN_ID, rating_label=star_label, rating=4, notes=["reviewed"]
        )
        second = _post(
            auth_client, SPAN_ID, rating_label=star_label, rating=5, notes=["reviewed"]
        )

        assert first.status_code == status.HTTP_200_OK, first.data
        assert second.status_code == status.HTTP_200_OK, second.data
        result = second.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (
            result["annotations_created"],
            result["annotations_updated"],
            result["notes_created"],
        ) == (0, 1, 0)
        assert [s.value for s in _scores(SPAN_ID)] == [{"rating": 5.0}]
        assert SpanNotes.objects.filter(span_id=SPAN_ID).count() == 1

    @pytest.mark.parametrize("boundary", ["organization", "workspace"])
    def test_copy_outside_caller_scope_is_not_found(
        self, auth_client, user, organization, star_label, monkeypatch, boundary
    ):
        if boundary == "organization":
            other_org = Organization.objects.create(
                name=f"Foreign {uuid.uuid4().hex[:8]}"
            )
            other_workspace = Workspace.no_workspace_objects.create(
                name="Foreign workspace",
                organization=other_org,
                is_default=True,
                is_active=True,
                created_by=user,
            )
        else:
            other_org = organization
            other_workspace = Workspace.no_workspace_objects.create(
                name="Other workspace",
                organization=organization,
                is_default=False,
                is_active=True,
                created_by=user,
            )
        other_project = _project(other_org, other_workspace, "other")
        reader = _CollectorReader([(SPAN_ID, str(other_project.id), 10)])
        monkeypatch.setattr(CH_READER_PATH, lambda: reader)

        response = _post(
            auth_client, SPAN_ID, rating_label=star_label, rating=4, notes=["leaked"]
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 1
        assert result["errors"][0]["error"] == "Span not found"
        assert (result["annotations_created"], result["notes_created"]) == (0, 0)
        # The read was limited to the caller's projects.
        assert reader.calls
        assert all(str(other_project.id) not in pids for _, pids in reader.calls)
        assert not _scores(SPAN_ID).exists()
        assert not SpanNotes.objects.filter(span_id=SPAN_ID).exists()

    def test_newest_copy_in_caller_scope_is_annotated(
        self, auth_client, user, organization, workspace, project, monkeypatch
    ):
        # A replayed span id: copies in two of the caller's projects and a
        # newer one in another organization. The newest in-scope copy wins.
        newer = _project(organization, workspace, "newer")
        other_org = Organization.objects.create(name=f"Foreign {uuid.uuid4().hex[:8]}")
        other_workspace = Workspace.no_workspace_objects.create(
            name="Foreign workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        foreign = _project(other_org, other_workspace, "foreign")
        reader = _CollectorReader(
            [
                (SPAN_ID, str(project.id), 10),
                (SPAN_ID, str(newer.id), 20),
                (SPAN_ID, str(foreign.id), 30),
            ]
        )
        monkeypatch.setattr(CH_READER_PATH, lambda: reader)
        label = AnnotationsLabels.objects.create(
            name="Any project quality",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=organization,
            workspace=workspace,
        )

        response = _post(auth_client, SPAN_ID, rating_label=label, rating=4)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["errors_count"] == 0
        assert str(_scores(SPAN_ID).get().tracer_project_id) == str(newer.id)

    @pytest.mark.parametrize(
        "stray_by_caller", [True, False], ids=["same-annotator", "no-annotator"]
    )
    def test_default_queue_item_stays_in_project_of_annotated_copy(
        self,
        auth_client,
        user,
        organization,
        workspace,
        project,
        monkeypatch,
        stray_by_caller,
    ):
        # The same span id in two of the caller's projects, each with a
        # default queue for the label. This request resolves the copy in
        # ``project`` (newest). The other copy already has a score that no
        # queue item has picked up, and its own queue item.
        other = _project(organization, workspace, "other copy")
        reader = _CollectorReader(
            [(SPAN_ID, str(other.id), 10), (SPAN_ID, str(project.id), 20)]
        )
        monkeypatch.setattr(CH_READER_PATH, lambda: reader)
        label = AnnotationsLabels.objects.create(
            name="Shared quality",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=organization,
            workspace=workspace,
        )
        queue = _default_queue(project, label)
        other_queue = _default_queue(other, label)
        other_item = QueueItem.no_workspace_objects.create(
            queue=other_queue,
            source_type="observation_span",
            observation_span_id=SPAN_ID,
            organization=organization,
            workspace=workspace,
            project=other,
        )
        stray = Score.no_workspace_objects.create(
            observation_span_id=SPAN_ID,
            label=label,
            annotator=user if stray_by_caller else None,
            source_type="observation_span",
            value={"rating": 2.0},
            score_source="human",
            organization=organization,
            workspace=workspace,
            tracer_project_id=other.id,
        )

        response = _post(auth_client, SPAN_ID, rating_label=label, rating=4)

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 1
        score = _scores(SPAN_ID).get(tracer_project_id=project.id)
        item = QueueItem.no_workspace_objects.get(
            queue=queue, observation_span_id=SPAN_ID, deleted=False
        )
        assert item.project_id == project.id
        assert score.queue_item_id == item.id
        attached = Score.no_workspace_objects.filter(queue_item=item)
        assert [s.id for s in attached] == [score.id]
        # The other copy's score and queue item are left alone.
        stray.refresh_from_db()
        assert stray.queue_item_id is None
        assert not Score.no_workspace_objects.filter(queue_item=other_item).exists()

    def test_clickhouse_read_error_reports_span_not_found(
        self, auth_client, star_label, monkeypatch
    ):
        monkeypatch.setattr(CH_READER_PATH, lambda: _FailingReader())

        response = _post(
            auth_client, SPAN_ID, rating_label=star_label, rating=4, notes=["reviewed"]
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 1
        assert result["errors"][0]["error"] == "Span not found"
        assert not _scores(SPAN_ID).exists()
        assert not SpanNotes.objects.filter(span_id=SPAN_ID).exists()

    def test_postgres_span_still_annotated_without_clickhouse_read(
        self, auth_client, observation_span, star_label, monkeypatch
    ):
        reader = _CollectorReader([])
        opened = []

        def _get_reader():
            opened.append(True)
            return reader

        monkeypatch.setattr(CH_READER_PATH, _get_reader)

        response = _post(
            auth_client,
            observation_span.id,
            rating_label=star_label,
            rating=4,
            notes=["reviewed"],
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["notes_created"]) == (1, 1)
        assert Score.objects.filter(
            observation_span=observation_span, label=star_label, value={"rating": 4.0}
        ).exists()
        assert SpanNotes.objects.filter(
            span=observation_span, notes="reviewed"
        ).exists()
        # A span found in PostgreSQL needs no ClickHouse read.
        assert opened == []
