"""
Unified Scores API Tests.

Tests cover:
- Score CRUD (create, read, list, delete)
- Bulk create scores
- For-source endpoint
- Observation span annotation endpoint → Score
- Auto-complete queue items when all required labels scored
- Backfill management command
- Annotation type value roundtrips
"""

import uuid

import pytest
from rest_framework import status

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    ItemAnnotation,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)
from model_hub.utils.annotation_queue_helpers import DEFAULT_QUEUE_ARCHIVED_MESSAGE
from tracer.models.trace_annotation import TraceAnnotation

SCORE_URL = "/model-hub/scores/"
LABEL_URL = "/model-hub/annotations-labels/"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def observe_project(db, organization, workspace):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.objects.create(
        name="Score Test Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def trace(db, observe_project):
    from tracer.models.trace import Trace

    # CH-native note: a trace resolves from its CH root span, so tests that annotate
    # a *bare* trace seed one (via ``observation_span`` or ``seed_ch_span``); this
    # fixture stays PG-only so it never adds a competing root to another test's span.
    return Trace.objects.create(
        project=observe_project,
        name="Test Trace",
        input={"prompt": "hello"},
        output={"response": "world"},
    )


@pytest.fixture
def trace_session(db, observe_project):
    from tracer.models.trace_session import TraceSession
    from tracer.tests._ch_seed import seed_ch_trace_sessions

    session = TraceSession.objects.create(
        project=observe_project,
        name="Test Session",
    )
    # CH-native: session resolution reads the CH ``trace_sessions`` table.
    seed_ch_trace_sessions([session])
    return session


@pytest.fixture
def observation_span(db, observe_project, trace):
    from datetime import timedelta

    from django.utils import timezone

    from tracer.models.observation_span import ObservationSpan
    from tracer.tests._ch_seed import seed_ch_span

    span_id = f"span_{uuid.uuid4().hex[:16]}"
    span = ObservationSpan.objects.create(
        id=span_id,
        project=observe_project,
        trace=trace,
        name="Test Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "Hello"}]},
        output={"choices": [{"message": {"content": "Hi"}}]},
        model="gpt-4",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost=0.001,
        latency_ms=500,
        status="OK",
    )
    # CH-native: annotation resolves the span from ClickHouse — seed it there.
    seed_ch_span(span)
    return span


def _seed_ch_trace_root(trace):
    """Seed a CH root span so a *bare* trace resolves under CH-native annotation
    (trace resolution reads the trace's root span from CH, not the PG row)."""
    from datetime import timedelta

    from django.utils import timezone

    from tracer.models.observation_span import ObservationSpan
    from tracer.tests._ch_seed import seed_ch_span

    span = ObservationSpan.objects.create(
        id=f"chroot_{uuid.uuid4().hex[:16]}",
        project=trace.project,
        trace=trace,
        name="trace root",
        observation_type="agent",
        start_time=timezone.now() - timedelta(seconds=1),
        end_time=timezone.now(),
        status="OK",
    )
    seed_ch_span(span)


@pytest.fixture
def star_label(db, organization, workspace, observe_project):
    return AnnotationsLabels.objects.create(
        name="Quality Rating",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )


@pytest.fixture
def thumbs_label(db, organization, workspace, observe_project):
    return AnnotationsLabels.objects.create(
        name="Thumbs Feedback",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        settings={},
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )


@pytest.fixture
def categorical_label(db, organization, workspace, observe_project):
    return AnnotationsLabels.objects.create(
        name="Category",
        type=AnnotationTypeChoices.CATEGORICAL.value,
        settings={
            "options": [{"label": "Good"}, {"label": "Bad"}, {"label": "Neutral"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )


@pytest.fixture
def text_label(db, organization, workspace, observe_project):
    return AnnotationsLabels.objects.create(
        name="Notes",
        type=AnnotationTypeChoices.TEXT.value,
        settings={"placeholder": "Enter notes", "max_length": 1000, "min_length": 0},
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )


@pytest.fixture
def numeric_label(db, organization, workspace, observe_project):
    return AnnotationsLabels.objects.create(
        name="Accuracy",
        type=AnnotationTypeChoices.NUMERIC.value,
        settings={
            "min": 0,
            "max": 100,
            "step_size": 1,
            "display_type": "slider",
        },
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )


def create_same_org_other_workspace_trace(user):
    from accounts.models.workspace import Workspace
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project
    from tracer.models.trace import Trace

    hidden_workspace = Workspace.objects.create(
        name="Hidden Score Workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden_project = Project.objects.create(
        name="Hidden Score Project",
        organization=user.organization,
        workspace=hidden_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        user=user,
    )
    hidden_trace = Trace.objects.create(
        project=hidden_project,
        name="Hidden Score Trace",
        input={"prompt": "hidden"},
        output={"response": "hidden"},
    )
    return hidden_workspace, hidden_project, hidden_trace


# ---------------------------------------------------------------------------
# 1 – Score CRUD
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCreateScore:
    def test_create_score_on_observation_span(
        self, auth_client, observation_span, star_label
    ):
        """Create a score on an observation span."""
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(star_label.id),
            "value": {"rating": 4},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, f"Response: {resp.data}"
        result = resp.data["result"]
        assert result["source_type"] == "observation_span"
        assert result["value"] == {"rating": 4}

    def test_create_score_on_trace(self, auth_client, trace, thumbs_label):
        """Create a score on a trace."""
        _seed_ch_trace_root(trace)
        payload = {
            "source_type": "trace",
            "source_id": str(trace.id),
            "label_id": str(thumbs_label.id),
            "value": {"value": "up"},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK

    def test_create_score_on_trace_session(
        self, auth_client, trace_session, star_label
    ):
        """Create a score on a trace session."""
        payload = {
            "source_type": "trace_session",
            "source_id": str(trace_session.id),
            "label_id": str(star_label.id),
            "value": {"rating": 5},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK

    def test_upsert_existing_score(self, auth_client, observation_span, star_label):
        """Creating a score with same source+label+annotator updates existing."""
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(star_label.id),
            "value": {"rating": 3},
        }
        resp1 = auth_client.post(SCORE_URL, payload, format="json")
        assert resp1.status_code == status.HTTP_200_OK
        score_id = resp1.data["result"]["id"]

        payload["value"] = {"rating": 5}
        resp2 = auth_client.post(SCORE_URL, payload, format="json")
        assert resp2.status_code == status.HTTP_200_OK
        assert resp2.data["result"]["id"] == score_id
        assert resp2.data["result"]["value"] == {"rating": 5}

        # Only one Score exists
        assert Score.objects.filter(deleted=False).count() == 1

    def test_invalid_source_type(self, auth_client, star_label):
        """Invalid source type returns 400."""
        payload = {
            "source_type": "invalid_type",
            "source_id": str(uuid.uuid4()),
            "label_id": str(star_label.id),
            "value": {"rating": 3},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_rejects_legacy_label_alias(
        self, auth_client, observation_span, star_label
    ):
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "labelId": str(star_label.id),
            "value": {"rating": 3},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "labelId" in str(resp.data)

    def test_source_not_found(self, auth_client, star_label):
        """Non-existent source returns 404."""
        payload = {
            "source_type": "trace",
            "source_id": str(uuid.uuid4()),
            "label_id": str(star_label.id),
            "value": {"rating": 3},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_label_not_found(self, auth_client, observation_span):
        """Non-existent label returns 404."""
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(uuid.uuid4()),
            "value": {"rating": 3},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_create_rejects_same_org_other_workspace_trace(
        self, auth_client, user, star_label
    ):
        """Known trace ids from another same-org workspace cannot be scored."""
        _, hidden_project, hidden_trace = create_same_org_other_workspace_trace(user)

        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "trace",
                "source_id": str(hidden_trace.id),
                "label_id": str(star_label.id),
                "value": {"rating": 4},
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data
        assert not Score.no_workspace_objects.filter(
            trace=hidden_trace,
            deleted=False,
        ).exists()
        assert not AnnotationQueue.no_workspace_objects.filter(
            project=hidden_project,
            is_default=True,
            deleted=False,
        ).exists()


@pytest.mark.django_db
class TestScoreWriteDefaultQueueMembership:
    def test_score_write_then_archive_then_remove_member_leaves_no_active_membership(
        self, auth_client, user, observation_span, star_label
    ):
        queues_url = "/model-hub/annotation-queues/"
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(star_label.id),
            "value": {"rating": 4},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data

        # The score write auto-creates the default queue and adds the writer.
        queue = AnnotationQueue.objects.get(
            project=observation_span.project, is_default=True, deleted=False
        )
        membership = AnnotationQueueAnnotator.objects.get(
            queue=queue, user=user, deleted=False
        )

        resp = auth_client.delete(f"{queues_url}{queue.pk}/")
        assert resp.status_code == status.HTTP_200_OK, resp.data

        resp = auth_client.post(
            f"{queues_url}{queue.pk}/remove-member/",
            {"member_id": str(membership.pk)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert not AnnotationQueueAnnotator.objects.filter(
            queue=queue, deleted=False
        ).exists()
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is True

        # A later score write that resolves the default queue (no queue item)
        # neither restores the archived queue nor adds the writer back.
        payload["value"] = {"rating": 5}
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert DEFAULT_QUEUE_ARCHIVED_MESSAGE in str(resp.data)
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is True
        assert not AnnotationQueueAnnotator.objects.filter(
            queue=queue, user=user, deleted=False
        ).exists()

    @pytest.mark.parametrize("bulk", [False, True])
    def test_writer_score_on_archived_default_queue_is_refused(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        star_label,
        bulk,
    ):
        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 4},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        queue = AnnotationQueue.objects.get(
            project=observation_span.project, is_default=True, deleted=False
        )
        resp = auth_client.delete(f"/model-hub/annotation-queues/{queue.pk}/")
        assert resp.status_code == status.HTTP_200_OK, resp.data

        writer = create_workspace_member(
            organization, workspace, email_prefix="score-writer"
        )
        auth_client.stop_workspace_injection()
        client = jwt_workspace_client(writer, organization, workspace)
        if bulk:
            url = f"{SCORE_URL}bulk/"
            body = {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "scores": [{"label_id": str(star_label.id), "value": {"rating": 2}}],
            }
        else:
            url = SCORE_URL
            body = {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 2},
            }
        resp = client.post(url, body, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert DEFAULT_QUEUE_ARCHIVED_MESSAGE in str(resp.data)
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is True
        assert not AnnotationQueueAnnotator.all_objects.filter(
            queue=queue, user=writer
        ).exists()

    def test_writer_score_on_active_default_queue_joins_as_annotator(
        self, auth_client, organization, workspace, observation_span, star_label
    ):
        body = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(star_label.id),
            "value": {"rating": 4},
        }
        resp = auth_client.post(SCORE_URL, body, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        queue = AnnotationQueue.objects.get(
            project=observation_span.project, is_default=True, deleted=False
        )

        writer = create_workspace_member(
            organization, workspace, email_prefix="score-joiner"
        )
        auth_client.stop_workspace_injection()
        client = jwt_workspace_client(writer, organization, workspace)
        resp = client.post(SCORE_URL, {**body, "value": {"rating": 2}}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        joined = AnnotationQueueAnnotator.objects.get(
            queue=queue, user=writer, deleted=False
        )
        assert joined.role == AnnotatorRole.ANNOTATOR.value
        assert AnnotatorRole.MANAGER.value not in joined.normalized_roles

    def test_score_write_on_explicit_item_leaves_removed_membership_removed(
        self, auth_client, user, observation_span, star_label
    ):
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(star_label.id),
            "value": {"rating": 4},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        queue = AnnotationQueue.objects.get(
            project=observation_span.project, is_default=True, deleted=False
        )
        item_id = Score.objects.get(label=star_label, annotator=user).queue_item_id
        membership = AnnotationQueueAnnotator.objects.get(
            queue=queue, user=user, deleted=False
        )

        resp = auth_client.post(
            f"/model-hub/annotation-queues/{queue.pk}/remove-member/",
            {"member_id": str(membership.pk)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data

        # A score on an explicit queue item does not resolve the default
        # queue, so it does not add the writer back.
        resp = auth_client.post(
            SCORE_URL,
            {**payload, "value": {"rating": 5}, "queue_item_id": str(item_id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = Score.objects.get(label=star_label, annotator=user)
        assert score.value == {"rating": 5}
        assert str(score.queue_item_id) == str(item_id)
        assert not AnnotationQueueAnnotator.objects.filter(
            queue=queue, user=user, deleted=False
        ).exists()


@pytest.mark.django_db
class TestArchivedQueueLabels:
    @pytest.mark.parametrize("read", ["default", "detail", "for-source"])
    def test_drawer_returns_only_active_labels(
        self, read, auth_client, observation_span, star_label, thumbs_label
    ):
        queues_url = "/model-hub/annotation-queues/"
        scope = {"project_id": str(observation_span.project_id)}
        default_url = f"{queues_url}get-or-create-default/"
        created = auth_client.post(default_url, scope, format="json")
        assert created.status_code == status.HTTP_200_OK, created.data
        queue = created.data["result"]["queue"]
        for label in (star_label, thumbs_label):
            AnnotationQueueLabel.objects.create(queue_id=queue["id"], label=label)
        thumbs_label.delete()

        if read == "default":
            response = auth_client.post(default_url, scope, format="json")
            entry = response.data["result"]
        elif read == "detail":
            response = auth_client.get(f"{queues_url}{queue['id']}/")
            entry = response.data
        else:
            response = auth_client.get(
                f"{queues_url}for-source/",
                {"source_type": "observation_span", "source_id": observation_span.id},
            )
            (entry,) = response.data["result"]
        assert response.status_code == status.HTTP_200_OK, response.data
        key = "label_id" if read == "detail" else "id"
        assert [str(label[key]) for label in entry["labels"]] == [str(star_label.id)]

    def test_settings_round_trip_preserves_archived_membership(
        self, auth_client, observe_project, star_label, thumbs_label
    ):
        queues_url = "/model-hub/annotation-queues/"
        created = auth_client.post(
            f"{queues_url}get-or-create-default/",
            {"project_id": str(observe_project.pk)},
            format="json",
        )
        assert created.status_code == status.HTTP_200_OK, created.data
        queue_id = created.data["result"]["queue"]["id"]
        detail_url = f"{queues_url}{queue_id}/"
        AnnotationQueueLabel.objects.create(queue_id=queue_id, label=star_label)
        membership = AnnotationQueueLabel.objects.create(
            queue_id=queue_id, label=thumbs_label, required=True, order=7
        )
        thumbs_label.delete()

        detail = auth_client.get(detail_url)
        assert detail.status_code == status.HTTP_200_OK, detail.data
        label_ids = [str(label["label_id"]) for label in detail.data["labels"]]
        assert label_ids == [str(star_label.pk)]
        updated = auth_client.patch(
            detail_url,
            {"description": "New description", "label_ids": label_ids},
            format="json",
        )
        assert updated.status_code == status.HTTP_200_OK, updated.data
        assert updated.data["description"] == "New description"

        restored = auth_client.post(f"{LABEL_URL}{thumbs_label.pk}/restore/")
        assert restored.status_code == status.HTTP_200_OK, restored.data
        detail = auth_client.get(detail_url)
        assert detail.status_code == status.HTTP_200_OK, detail.data
        labels = {str(label["label_id"]): label for label in detail.data["labels"]}
        assert set(labels) == {str(star_label.pk), str(thumbs_label.pk)}
        restored_label = labels[str(thumbs_label.pk)]
        assert restored_label["id"] == str(membership.pk)
        assert restored_label["required"] is True
        assert restored_label["order"] == 7

    def test_stale_save_skips_archived_but_reports_unknown_labels(
        self, auth_client, observation_span, star_label, thumbs_label
    ):
        source = {"source_type": "observation_span", "source_id": observation_span.id}
        stale = {"label_id": str(thumbs_label.id), "value": {"value": "up"}}
        previous = auth_client.post(SCORE_URL, {**source, **stale}, format="json")
        assert previous.status_code == status.HTTP_200_OK, previous.data
        thumbs_label.delete()
        unknown = str(uuid.uuid4())
        scores = [
            {**stale, "value": {"value": "down"}},
            {"label_id": unknown, "value": {"rating": 1}},
            {"label_id": str(star_label.id), "value": {"rating": 4}},
        ]
        response = auth_client.post(
            f"{SCORE_URL}bulk/", {**source, "scores": scores}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors"] == [f"Label not found: {unknown}"]
        assert [score["label_id"] for score in result["scores"]] == [str(star_label.id)]
        assert Score.objects.get(label=star_label).value == {"rating": 4}
        assert Score.objects.get(label=thumbs_label).value == stale["value"]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("revisions_enabled", [False, True])
    def test_bulk_save_overlapping_archive_preserves_score_history(
        self,
        auth_client,
        observation_span,
        star_label,
        thumbs_label,
        settings,
        revisions_enabled,
    ):
        import time
        from concurrent.futures import ThreadPoolExecutor

        from django.db import connection, connections, transaction

        from tracer.services.derived_metrics.pg_response_hooks import (
            cooperative_pg_response_writer,
        )

        source = {"source_type": "observation_span", "source_id": observation_span.id}
        original = {"label_id": str(thumbs_label.pk), "value": {"value": "up"}}
        previous = auth_client.post(SCORE_URL, {**source, **original}, format="json")
        assert previous.status_code == status.HTTP_200_OK, previous.data
        score = Score.objects.get(label=thumbs_label)
        history = score.value_history
        active = {"label_id": str(star_label.pk), "value": {"rating": 4}}

        def save_both():
            try:
                return auth_client.post(
                    f"{SCORE_URL}bulk/",
                    {
                        **source,
                        "queue_item_id": str(score.queue_item_id),
                        "scores": [active, {**original, "value": {"value": "down"}}],
                    },
                    format="json",
                )
            finally:
                connections.close_all()

        settings.FI_SESSIONS_PG_REVISIONS_ENABLED = revisions_enabled
        with ThreadPoolExecutor(max_workers=1) as pool:
            with cooperative_pg_response_writer(), transaction.atomic():
                # Without revisions the row is the first lock. With revisions,
                # pause the archive between taking the writer and taking the row.
                if not revisions_enabled:
                    thumbs_label.delete()
                saving = pool.submit(save_both)
                deadline = time.monotonic() + 15
                with connection.cursor() as cursor:
                    while not saving.done():
                        cursor.execute(
                            "SELECT 1 FROM pg_locks WHERE NOT granted "
                            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                        )
                        if cursor.fetchone():
                            break
                        assert time.monotonic() < deadline, "save did not reach archive"
                        time.sleep(0.02)
                    if revisions_enabled:
                        assert not saving.done(), "save bypassed the revision writer"
                        # Fail promptly if the waiting save already holds this row.
                        cursor.execute("SET LOCAL lock_timeout = '2s'")
                        thumbs_label.delete()
            response = saving.result(timeout=15)

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors"] == []
        assert [entry["label_id"] for entry in result["scores"]] == [active["label_id"]]
        assert Score.objects.get(label=star_label).value == active["value"]
        score.refresh_from_db()
        assert score.value == original["value"]
        assert score.value_history == history

    def test_only_archived_labels_do_not_start_a_review(
        self, auth_client, observation_span, star_label
    ):
        star_label.delete()
        response = auth_client.post(
            f"{SCORE_URL}bulk/",
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "scores": [{"label_id": str(star_label.id), "value": {"rating": 4}}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"] == {
            "scores": [],
            "errors": [],
            "failed_labels": [],
            "failed_reasons": {},
            "success_labels": [],
        }
        assert not Score.objects.filter(label=star_label).exists()
        assert not QueueItem.objects.filter(observation_span=observation_span).exists()


@pytest.mark.django_db
class TestBulkCreateScores:
    def test_bulk_create(self, auth_client, observation_span, star_label, thumbs_label):
        """Bulk create multiple scores on one source."""
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "scores": [
                {"label_id": str(star_label.id), "value": {"rating": 4}},
                {"label_id": str(thumbs_label.id), "value": {"value": "up"}},
            ],
        }
        resp = auth_client.post(f"{SCORE_URL}bulk/", payload, format="json")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data["result"]
        assert len(result["scores"]) == 2
        assert len(result["errors"]) == 0

    def test_bulk_create_partial_failure(
        self, auth_client, observation_span, star_label
    ):
        """Bulk create with one invalid label continues for valid ones."""
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "scores": [
                {"label_id": str(star_label.id), "value": {"rating": 4}},
                {"label_id": str(uuid.uuid4()), "value": {"value": "up"}},
            ],
        }
        resp = auth_client.post(f"{SCORE_URL}bulk/", payload, format="json")
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data["result"]
        assert len(result["scores"]) == 1
        assert len(result["errors"]) == 1

    def test_bulk_create_rejects_legacy_nested_label_alias(
        self, auth_client, observation_span, star_label
    ):
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "scores": [
                {"labelId": str(star_label.id), "value": {"rating": 4}},
            ],
        }
        resp = auth_client.post(f"{SCORE_URL}bulk/", payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "labelId" in str(resp.data)

    def test_trace_bulk_create_can_save_notes_on_root_span(
        self, auth_client, trace, observation_span, thumbs_label, user
    ):
        """Call drawer labels save on trace while item notes stay on root span."""
        from tracer.models.span_notes import SpanNotes

        payload = {
            "source_type": "trace",
            "source_id": str(trace.id),
            "scores": [
                {"label_id": str(thumbs_label.id), "value": {"value": "up"}},
            ],
            "span_notes": "whole call note",
            "span_notes_source_id": observation_span.id,
        }
        resp = auth_client.post(f"{SCORE_URL}bulk/", payload, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert Score.objects.filter(
            trace=trace,
            label=thumbs_label,
            annotator=user,
            deleted=False,
        ).exists()
        assert (
            SpanNotes.objects.get(
                span=observation_span,
                created_by_user=user,
            ).notes
            == "whole call note"
        )

        clear_resp = auth_client.post(
            f"{SCORE_URL}bulk/",
            {**payload, "span_notes": ""},
            format="json",
        )

        assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.data
        assert not SpanNotes.objects.filter(
            span=observation_span,
            created_by_user=user,
        ).exists()

    def test_for_source_does_not_prefill_orphan_span_notes(
        self,
        auth_client,
        observe_project,
        trace,
        observation_span,
        thumbs_label,
        user,
        workspace,
    ):
        """A pre-existing SpanNote on the root span must NOT prefill a
        fresh queue's editable ``existing_notes`` box. The SpanNote
        belongs to a different (or no) queue context — bleeding it into
        every queue containing the same span is the leak the per-queue
        scoping work removes. The note is still surfaced as read-only
        context in the ``span_notes`` list."""
        import json

        from tracer.models.span_notes import SpanNotes

        queue = AnnotationQueue.objects.create(
            name="Trace call queue",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            project=observe_project,
            organization=user.organization,
            workspace=workspace,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(queue=queue, label=thumbs_label)
        QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace=trace,
            organization=user.organization,
            workspace=workspace,
        )
        SpanNotes.objects.create(
            span=observation_span,
            notes="whole call note",
            created_by_user=user,
            created_by_annotator=user.email,
        )

        resp = auth_client.get(
            "/model-hub/annotation-queues/for-source/",
            {
                "sources": json.dumps(
                    [
                        {
                            "source_type": "trace",
                            "source_id": str(trace.id),
                            "span_notes_source_id": observation_span.id,
                        }
                    ]
                )
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        result = resp.data["result"]
        assert len(result) == 1
        assert result[0]["item"]["source_id"] == str(trace.id)
        # Editable existing_notes is empty for this queue — the SpanNote
        # was not written via this queue's flow.
        assert result[0]["existing_notes"] == ""
        # The requester's own SpanNote is filtered out of the read-only
        # span_notes list to avoid the "you see your note but can't edit
        # it" UX trap — they'd only see this if a *different* user had
        # written a SpanNote on the same span.
        assert not any(
            note.get("notes") == "whole call note" for note in result[0]["span_notes"]
        )
        assert result[0]["span_notes_source_id"] == observation_span.id

    def test_queue_annotate_detail_prefills_and_saves_item_notes(
        self,
        auth_client,
        observe_project,
        trace,
        observation_span,
        thumbs_label,
        user,
        workspace,
    ):
        """Queue workspace whole-item notes use the trace root span."""
        from tracer.models.span_notes import SpanNotes
        from tracer.tests._ch_seed import seed_ch_span

        # The annotate-detail endpoint reads the root span from CH
        # to resolve span_notes_source_id for trace-source items.
        seed_ch_span(observation_span)

        queue = AnnotationQueue.objects.create(
            name="Trace workspace queue",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            project=observe_project,
            organization=user.organization,
            workspace=workspace,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(queue=queue, label=thumbs_label)
        item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace=trace,
            organization=user.organization,
            workspace=workspace,
        )
        SpanNotes.objects.create(
            span=observation_span,
            notes="existing whole item note",
            created_by_user=user,
            created_by_annotator=user.email,
        )

        detail_resp = auth_client.get(
            f"/model-hub/annotation-queues/{queue.id}/items/{item.id}/annotate-detail/",
        )

        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
        detail = detail_resp.data["result"]
        # Editable existing_notes is strictly per-queue: pre-existing
        # SpanNote does not prefill this queue's notes box anymore.
        # The requester's own SpanNote is also filtered from the read-only
        # span_notes list (would otherwise be a "see-but-can't-edit"
        # UX trap). It would appear there only if a *different* user
        # had created the SpanNote on the same span.
        assert detail["existing_notes"] == ""
        assert not any(
            note.get("notes") == "existing whole item note"
            for note in detail.get("span_notes", [])
        )
        assert detail["span_notes_source_id"] == observation_span.id

        submit_resp = auth_client.post(
            f"/model-hub/annotation-queues/{queue.id}/items/{item.id}/annotations/submit/",
            {
                "annotations": [
                    {
                        "label_id": str(thumbs_label.id),
                        "value": {"value": "up"},
                    }
                ],
                "item_notes": "updated whole item note",
            },
            format="json",
        )

        assert submit_resp.status_code == status.HTTP_200_OK, submit_resp.data
        assert (
            SpanNotes.objects.get(
                span=observation_span,
                created_by_user=user,
            ).notes
            == "updated whole item note"
        )

    def test_for_source_scores_include_queue_target(
        self,
        auth_client,
        observe_project,
        trace,
        thumbs_label,
        user,
        workspace,
    ):
        """Read-only annotation tables can deep-link back to the queue item."""
        queue = AnnotationQueue.objects.create(
            name="Trace linked score queue",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            project=observe_project,
            organization=user.organization,
            workspace=workspace,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(queue=queue, label=thumbs_label)
        item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace=trace,
            organization=user.organization,
            workspace=workspace,
        )

        submit_resp = auth_client.post(
            f"/model-hub/annotation-queues/{queue.id}/items/{item.id}/annotations/submit/",
            {
                "annotations": [
                    {
                        "label_id": str(thumbs_label.id),
                        "value": {"value": "up"},
                    }
                ]
            },
            format="json",
        )
        assert submit_resp.status_code == status.HTTP_200_OK, submit_resp.data

        resp = auth_client.get(
            f"{SCORE_URL}for-source/",
            {"source_type": "trace", "source_id": str(trace.id)},
        )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        result = resp.data["result"]
        assert len(result) == 1
        assert str(result[0]["queue_item"]) == str(item.id)
        assert result[0]["queue_id"] == str(queue.id)


@pytest.mark.django_db
class TestListScores:
    def test_list_scores_empty(self, auth_client):
        """Empty list returns 200."""
        resp = auth_client.get(SCORE_URL)
        assert resp.status_code == status.HTTP_200_OK

    def test_list_scores_filtered_by_source(
        self, auth_client, observation_span, star_label
    ):
        """Filter by source_type and source_id."""
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 4},
            },
            format="json",
        )
        resp = auth_client.get(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
            },
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_list_scores_rejects_legacy_source_alias(
        self, auth_client, observation_span
    ):
        resp = auth_client.get(
            SCORE_URL,
            {
                "sourceType": "observation_span",
                "source_id": observation_span.id,
            },
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "sourceType" in str(resp.data)


@pytest.mark.django_db
class TestGeneratedScoreRoutes:
    def test_detail_put_patch_and_list_round_trip(
        self, auth_client, observation_span, star_label
    ):
        created_resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 3},
                "notes": "initial note",
            },
            format="json",
        )
        assert created_resp.status_code == status.HTTP_200_OK, created_resp.data
        score_id = created_resp.data["result"]["id"]

        detail_resp = auth_client.get(f"{SCORE_URL}{score_id}/")
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
        assert detail_resp.data["id"] == score_id
        assert detail_resp.data["source_type"] == "observation_span"

        list_resp = auth_client.get(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
            },
        )
        assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
        assert any(row["id"] == score_id for row in list_resp.data["results"])

        put_resp = auth_client.put(
            f"{SCORE_URL}{score_id}/",
            {
                "value": {"rating": 4},
                "notes": "put note",
                "score_source": "human",
            },
            format="json",
        )
        assert put_resp.status_code == status.HTTP_200_OK, put_resp.data
        assert put_resp.data["value"] == {"rating": 4}
        assert put_resp.data["notes"] == "put note"
        assert put_resp.data["source_type"] == "observation_span"

        patch_resp = auth_client.patch(
            f"{SCORE_URL}{score_id}/",
            {"notes": "patched note"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.data
        assert patch_resp.data["value"] == {"rating": 4}
        assert patch_resp.data["notes"] == "patched note"

    def test_put_requires_value_and_patch_rejects_source_changes(
        self, auth_client, observation_span, star_label
    ):
        created_resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 3},
            },
            format="json",
        )
        score_id = created_resp.data["result"]["id"]

        put_resp = auth_client.put(
            f"{SCORE_URL}{score_id}/",
            {"notes": "missing value"},
            format="json",
        )
        assert put_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "value" in str(put_resp.data)

        patch_resp = auth_client.patch(
            f"{SCORE_URL}{score_id}/",
            {"source_type": "trace"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "source_type" in str(patch_resp.data)

    def test_same_org_other_workspace_score_detail_and_update_are_hidden(
        self, auth_client, user, star_label
    ):
        hidden_workspace, _, hidden_trace = create_same_org_other_workspace_trace(user)
        hidden_score = Score.no_workspace_objects.create(
            source_type="trace",
            trace=hidden_trace,
            label=star_label,
            value={"rating": 2},
            annotator=user,
            organization=user.organization,
            workspace=hidden_workspace,
        )

        detail_resp = auth_client.get(f"{SCORE_URL}{hidden_score.id}/")
        assert detail_resp.status_code == status.HTTP_404_NOT_FOUND

        patch_resp = auth_client.patch(
            f"{SCORE_URL}{hidden_score.id}/",
            {"notes": "blocked"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_404_NOT_FOUND

        hidden_score.refresh_from_db()
        assert hidden_score.notes in (None, "")


@pytest.mark.django_db
class TestForSourceEndpoint:
    def test_for_source(self, auth_client, observation_span, star_label, thumbs_label):
        """Get all scores for a specific source."""
        for label, val in [
            (star_label, {"rating": 4}),
            (thumbs_label, {"value": "down"}),
        ]:
            auth_client.post(
                SCORE_URL,
                {
                    "source_type": "observation_span",
                    "source_id": observation_span.id,
                    "label_id": str(label.id),
                    "value": val,
                },
                format="json",
            )

        resp = auth_client.get(
            f"{SCORE_URL}for-source/",
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
            },
        )
        assert resp.status_code == status.HTTP_200_OK
        assert len(resp.data["result"]) == 2

    def test_for_source_missing_params(self, auth_client):
        """Missing params returns 400."""
        resp = auth_client.get(f"{SCORE_URL}for-source/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_for_source_rejects_legacy_source_alias(
        self, auth_client, observation_span
    ):
        resp = auth_client.get(
            f"{SCORE_URL}for-source/",
            {
                "sourceType": "observation_span",
                "sourceId": observation_span.id,
            },
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "sourceType" in str(resp.data)
        assert "sourceId" in str(resp.data)

    def test_span_scope_uses_lean_projection(
        self, mocker, auth_client, observe_project, observation_span, star_label
    ):
        """The span-note org-scope check must read only project_id/trace_id via
        ``scope_by_ids`` — reading the full span row (``reader.get``) OOMs the
        shared ClickHouse cluster on fat voice spans (code 241). Guard that the
        wide read is never used, and scores still return.
        """
        from unittest.mock import MagicMock

        from tracer.services.clickhouse.v2.span_reader import SpanScope

        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 4},
            },
            format="json",
        )

        fake_reader = MagicMock()
        fake_reader.__enter__.return_value = fake_reader
        fake_reader.__exit__.return_value = False
        fake_reader.scope_by_ids.return_value = {
            observation_span.id: SpanScope(
                project_id=str(observe_project.id), trace_id=None
            )
        }
        fake_reader.get.side_effect = AssertionError(
            "scores for-source must not read full span rows (OOMs shared ClickHouse)"
        )
        mocker.patch(
            "tracer.services.clickhouse.v2.get_reader", return_value=fake_reader
        )

        resp = auth_client.get(
            f"{SCORE_URL}for-source/",
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
            },
        )
        assert resp.status_code == status.HTTP_200_OK
        fake_reader.scope_by_ids.assert_called_once()
        assert len(resp.data["result"]) == 1


@pytest.mark.django_db
class TestDeleteScore:
    def test_soft_delete(self, auth_client, observation_span, star_label):
        """Soft-delete a score."""
        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 3},
            },
            format="json",
        )
        score_id = resp.data["result"]["id"]

        resp = auth_client.delete(f"{SCORE_URL}{score_id}/")
        assert resp.status_code == status.HTTP_200_OK

        # Score still exists but is soft-deleted
        assert Score.all_objects.filter(pk=score_id).exists()
        assert not Score.all_objects.filter(pk=score_id, deleted=False).exists()


# ---------------------------------------------------------------------------
# 2 – Observation span annotation endpoint → Score
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestObservationSpanAnnotationCreatesScore:
    def test_add_annotation_creates_score(
        self, auth_client, observation_span, star_label
    ):
        """Annotating via the observation_span endpoint creates a Score."""
        url = "/tracer/observation-span/add_annotations/"
        payload = {
            "observation_span_id": observation_span.id,
            "annotation_values": {
                str(star_label.id): 4,
            },
        }
        resp = auth_client.post(url, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK

        score = Score.objects.filter(
            observation_span=observation_span,
            label=star_label,
            deleted=False,
        ).first()
        assert score is not None
        assert score.source_type == "observation_span"
        assert score.value.get("rating") == 4.0


# ---------------------------------------------------------------------------
# 3 – Auto-complete queue items
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAutoCompleteQueueItems:
    @pytest.fixture
    def queue_setup(
        self,
        db,
        organization,
        workspace,
        observe_project,
        observation_span,
        star_label,
        thumbs_label,
    ):
        """Create a queue with required labels and a queue item."""
        queue = AnnotationQueue.objects.create(
            name="Test Queue",
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue,
            label=star_label,
            required=True,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue,
            label=thumbs_label,
            required=True,
        )
        item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span=observation_span,
            organization=organization,
            status=QueueItemStatus.PENDING.value,
        )
        return queue, item

    def test_auto_complete_when_all_required_scored(
        self,
        auth_client,
        observation_span,
        star_label,
        thumbs_label,
        queue_setup,
    ):
        """Queue item auto-completes when all required labels are scored
        *in that queue's context*.

        Scores are now per-queue: the caller must pass ``queue_item_id``
        (or score via the queue's submit endpoint) so the Score lands in
        the right queue. An "inline" /scores/ POST without queue_item_id
        attributes the score to the source's default queue, which leaves
        a non-default test queue's item pending — that's the intended
        per-queue isolation, exercised by ``test_no_auto_complete_partial_scoring``.

        Auto-complete still runs in ``transaction.on_commit`` (so a
        side-effect failure can't poison the Score write transaction).
        Pytest's default ``django_db`` mark wraps the test in a
        transaction that rolls back, so on_commit hooks never fire. Wrap
        calls in ``captureOnCommitCallbacks(execute=True)`` to force them.
        """
        from django.test import TestCase

        queue, item = queue_setup

        # Score first label (attribute to the test queue's item explicitly).
        with TestCase.captureOnCommitCallbacks(execute=True):
            auth_client.post(
                SCORE_URL,
                {
                    "source_type": "observation_span",
                    "source_id": observation_span.id,
                    "label_id": str(star_label.id),
                    "value": {"rating": 4},
                    "queue_item_id": str(item.id),
                },
                format="json",
            )
        item.refresh_from_db()
        assert item.status != QueueItemStatus.COMPLETED.value

        # Score second required label in the same queue → should auto-complete.
        with TestCase.captureOnCommitCallbacks(execute=True):
            auth_client.post(
                SCORE_URL,
                {
                    "source_type": "observation_span",
                    "source_id": observation_span.id,
                    "label_id": str(thumbs_label.id),
                    "value": {"value": "up"},
                    "queue_item_id": str(item.id),
                },
                format="json",
            )
        item.refresh_from_db()
        assert item.status == QueueItemStatus.COMPLETED.value

    def test_no_auto_complete_partial_scoring(
        self,
        auth_client,
        observation_span,
        star_label,
        queue_setup,
    ):
        """Queue item stays pending when only some required labels scored."""
        queue, item = queue_setup

        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 3},
            },
            format="json",
        )
        item.refresh_from_db()
        assert item.status != QueueItemStatus.COMPLETED.value


# ---------------------------------------------------------------------------
# 4 – Session scores in list endpoint
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSessionScores:
    @pytest.fixture
    def session_with_span(self, db, observe_project, trace_session):
        from datetime import timedelta

        from django.utils import timezone

        from tracer.models.observation_span import ObservationSpan
        from tracer.models.trace import Trace

        t = Trace.objects.create(
            project=observe_project,
            session=trace_session,
            name="Session Trace",
            input={"prompt": "hi"},
            output={"response": "hey"},
        )
        span_id = f"session_span_{uuid.uuid4().hex[:10]}"
        span = ObservationSpan.objects.create(
            id=span_id,
            project=observe_project,
            trace=t,
            name="Root Span",
            observation_type="llm",
            start_time=timezone.now() - timedelta(seconds=5),
            end_time=timezone.now(),
            input={"hello": "world"},
            output={"result": "ok"},
            latency_ms=500,
            status="OK",
            cost=0.001,
            total_tokens=15,
            prompt_tokens=10,
            completion_tokens=5,
        )
        return span

    def test_session_list_includes_score_columns(
        self,
        auth_client,
        observe_project,
        trace_session,
        star_label,
        session_with_span,
    ):
        """Session list API returns annotation metric columns in config."""
        from tracer.tests._ch_seed import seed_ch_span

        # list_sessions reads session aggregation data from CH — seed the
        # span so the session appears in results and triggers config building.
        seed_ch_span(session_with_span)

        # Create a score on the session
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "trace_session",
                "source_id": str(trace_session.id),
                "label_id": str(star_label.id),
                "value": {"rating": 5},
            },
            format="json",
        )

        resp = auth_client.get(
            "/tracer/trace-session/list_sessions/",
            {"project_id": str(observe_project.id)},
        )
        assert resp.status_code == status.HTTP_200_OK
        result = resp.data["result"]
        config = result["config"]

        # Find annotation metric column
        annotation_cols = [
            c for c in config if c.get("group_by") == "Annotation Metrics"
        ]
        assert len(annotation_cols) >= 1
        assert annotation_cols[0]["id"] == str(star_label.id)
        assert (
            annotation_cols[0]["annotation_label_type"]
            == AnnotationTypeChoices.STAR.value
        )


# ---------------------------------------------------------------------------
# 5 – Backfill management command
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestBackfillCommand:
    def test_backfill_trace_annotations(
        self,
        db,
        user,
        organization,
        workspace,
        observation_span,
        star_label,
        thumbs_label,
    ):
        """Backfill converts TraceAnnotation → Score."""
        from django.core.management import call_command

        # Create legacy TraceAnnotation records
        TraceAnnotation.objects.create(
            observation_span=observation_span,
            trace=observation_span.trace,
            annotation_label=star_label,
            annotation_value_float=4.0,
            user=user,
            updated_by=str(user.id),
        )
        TraceAnnotation.objects.create(
            observation_span=observation_span,
            trace=observation_span.trace,
            annotation_label=thumbs_label,
            annotation_value_bool=True,
            user=user,
            updated_by=str(user.id),
        )

        assert Score.objects.count() == 0

        call_command("backfill_scores", source="trace")

        scores = Score.objects.filter(deleted=False)
        assert scores.count() == 2

        star_score = scores.get(label=star_label)
        assert star_score.value == {"rating": 4.0}
        assert star_score.source_type == "observation_span"
        assert star_score.annotator == user

        thumbs_score = scores.get(label=thumbs_label)
        assert thumbs_score.value == {"value": "up"}

    def test_backfill_item_annotations(
        self,
        db,
        user,
        organization,
        workspace,
        observe_project,
        observation_span,
        star_label,
    ):
        """Backfill converts ItemAnnotation → Score."""
        from django.core.management import call_command

        queue = AnnotationQueue.objects.create(
            name="Backfill Queue",
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
        )
        qi = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span=observation_span,
            organization=organization,
            status=QueueItemStatus.PENDING.value,
        )
        ItemAnnotation.objects.create(
            queue_item=qi,
            annotator=user,
            label=star_label,
            value={"rating": 3},
            score_source="human",
            organization=organization,
            workspace=workspace,
        )

        assert Score.objects.count() == 0

        call_command("backfill_scores", source="item")

        scores = Score.objects.filter(deleted=False)
        assert scores.count() == 1
        score = scores.first()
        assert score.value == {"rating": 3}
        assert score.queue_item == qi

    def test_backfill_dry_run(
        self, db, user, organization, workspace, observation_span, star_label
    ):
        """Dry run does not create any Score records."""
        from django.core.management import call_command

        TraceAnnotation.objects.create(
            observation_span=observation_span,
            trace=observation_span.trace,
            annotation_label=star_label,
            annotation_value_float=4.0,
            user=user,
            updated_by=str(user.id),
        )

        call_command("backfill_scores", source="trace", dry_run=True)
        assert Score.objects.count() == 0

    def test_backfill_idempotent(
        self, db, user, organization, workspace, observation_span, star_label
    ):
        """Running backfill twice doesn't duplicate scores."""
        from django.core.management import call_command

        TraceAnnotation.objects.create(
            observation_span=observation_span,
            trace=observation_span.trace,
            annotation_label=star_label,
            annotation_value_float=4.0,
            user=user,
            updated_by=str(user.id),
        )

        call_command("backfill_scores", source="trace")
        assert Score.objects.filter(deleted=False).count() == 1

        call_command("backfill_scores", source="trace")
        assert Score.objects.filter(deleted=False).count() == 1


# ---------------------------------------------------------------------------
# 6 – All annotation types value roundtrip
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAnnotationTypeRoundtrip:
    """Verify all 5 annotation types create correct Score values."""

    def test_star_roundtrip(self, auth_client, observation_span, star_label):
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 3},
            },
            format="json",
        )
        score = Score.objects.get(label=star_label, deleted=False)
        assert score.value == {"rating": 3}

    def test_numeric_roundtrip(self, auth_client, observation_span, numeric_label):
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(numeric_label.id),
                "value": {"value": 85},
            },
            format="json",
        )
        score = Score.objects.get(label=numeric_label, deleted=False)
        assert score.value == {"value": 85}

    def test_thumbs_up_roundtrip(self, auth_client, observation_span, thumbs_label):
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(thumbs_label.id),
                "value": {"value": "up"},
            },
            format="json",
        )
        score = Score.objects.get(label=thumbs_label, deleted=False)
        assert score.value == {"value": "up"}

    def test_thumbs_down_roundtrip(self, auth_client, observation_span, thumbs_label):
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(thumbs_label.id),
                "value": {"value": "down"},
            },
            format="json",
        )
        score = Score.objects.get(label=thumbs_label, deleted=False)
        assert score.value == {"value": "down"}

    def test_categorical_roundtrip(
        self, auth_client, observation_span, categorical_label
    ):
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(categorical_label.id),
                "value": {"selected": ["Good"]},
            },
            format="json",
        )
        score = Score.objects.get(label=categorical_label, deleted=False)
        assert score.value == {"selected": ["Good"]}

    def test_text_roundtrip(self, auth_client, observation_span, text_label):
        auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(text_label.id),
                "value": {"text": "This response is very helpful"},
            },
            format="json",
        )
        score = Score.objects.get(label=text_label, deleted=False)
        assert score.value == {"text": "This response is very helpful"}


@pytest.mark.django_db
class TestScoreOnCollectorOnlySpan:
    """Annotating a collector-only span (no PG row) resolves via CH fallback, not 404."""

    def _fake_reader(self, monkeypatch, ch_span_id, project, organization, trace):
        from types import SimpleNamespace

        fake = SimpleNamespace(
            id=ch_span_id,
            pk=ch_span_id,
            project_id=str(project.id),
            org_id=str(organization.id),
            trace_id=str(trace.id),
        )

        class _R:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, sid, *, project_id=None, project_ids=None):
                if project_ids is not None and fake.project_id not in project_ids:
                    return None
                return fake if str(sid) == ch_span_id else None

            def close(self):
                pass

        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: _R())

    def _fake_reader_with_org(self, monkeypatch, ch_span_id, project, org_id, trace):
        """Like _fake_reader but with explicit org_id to exercise the org-scope gate."""
        from types import SimpleNamespace

        fake = SimpleNamespace(
            id=ch_span_id,
            pk=ch_span_id,
            project_id=str(project.id),
            org_id=org_id,
            trace_id=str(trace.id),
        )

        class _R:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, sid, *, project_id=None, project_ids=None):
                if project_ids is not None and fake.project_id not in project_ids:
                    return None
                return fake if str(sid) == ch_span_id else None

            def close(self):
                pass

        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: _R())

    def test_ch_only_span_denied_cross_org(
        self,
        auth_client,
        trace,
        organization,
        star_label,
        monkeypatch,
    ):
        """A CH span whose PROJECT belongs to another org must 404. The project is
        the tenant boundary (``_tenant_scoped_project``) — a span is cross-org iff
        its project is, so seed the span under a foreign-org project."""
        from accounts.models.organization import Organization
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project

        foreign_org = Organization.objects.create(
            name=f"Foreign {uuid.uuid4().hex[:8]}"
        )
        foreign_project = Project.objects.create(
            name="Foreign project",
            organization=foreign_org,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        ch_span_id = "ch_" + uuid.uuid4().hex[:16]
        self._fake_reader_with_org(
            monkeypatch, ch_span_id, foreign_project, str(foreign_org.id), trace
        )
        payload = {
            "source_type": "observation_span",
            "source_id": ch_span_id,
            "label_id": str(star_label.id),
            "value": {"rating": 4},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content
        assert not Score.objects.filter(observation_span_id=ch_span_id).exists()

    def test_create_score_on_ch_only_span(
        self, auth_client, observe_project, trace, organization, star_label, monkeypatch
    ):
        ch_span_id = "ch_" + uuid.uuid4().hex[:16]
        self._fake_reader(monkeypatch, ch_span_id, observe_project, organization, trace)
        payload = {
            "source_type": "observation_span",
            "source_id": ch_span_id,
            "label_id": str(star_label.id),
            "value": {"rating": 4},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.content  # NOT 404
        s = Score.objects.get(observation_span_id=ch_span_id, deleted=False)
        assert s.source_type == "observation_span"
        # denormalized trace locator stamped so it rolls up to the trace
        assert str(s.trace_id) == str(trace.id)

    def test_bulk_score_and_spannote_on_ch_only_span(
        self, auth_client, observe_project, trace, organization, star_label, monkeypatch
    ):
        from tracer.models.span_notes import SpanNotes

        ch_span_id = "ch_" + uuid.uuid4().hex[:16]
        self._fake_reader(monkeypatch, ch_span_id, observe_project, organization, trace)
        payload = {
            "source_type": "observation_span",
            "source_id": ch_span_id,
            "span_notes": "looks correct",
            "scores": [{"label_id": str(star_label.id), "value": {"rating": 5}}],
        }
        resp = auth_client.post(SCORE_URL + "bulk/", payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.content  # NOT 404/500
        assert Score.objects.filter(
            observation_span_id=ch_span_id, deleted=False
        ).exists()
        # SpanNotes written by id (the FK rejects a CHSpan OBJECT) on the CH span id
        assert SpanNotes.objects.filter(span_id=ch_span_id).exists()


@pytest.mark.django_db
class TestScoreOnCollectorOnlyTrace:
    """Annotating a collector-only trace (no PG row) resolves via CH, not 404.

    TH-6647: the Observe grid stores a source_type=trace item; scoring it must
    CH-resolve the trace (via its root span) and attribute the score to a queue.
    """

    def _fake_trace_reader(self, monkeypatch, trace_id, project):
        from types import SimpleNamespace

        root_span = SimpleNamespace(
            id="ch_" + uuid.uuid4().hex[:16],
            project_id=str(project.id),
            trace_id=str(trace_id),
            parent_span_id="",  # root span
            observation_type="agent",
            status="OK",  # terminal → not "in progress"
        )

        class _R:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False

            def list_by_trace(self_inner, tid, *, project_id=None):
                return [root_span] if str(tid) == str(trace_id) else []

            def roots_by_trace_ids(
                self_inner,
                tids,
                *,
                include_heavy=False,
                project_id=None,
                org_id=None,
                **_,
            ):
                return [root_span] if str(trace_id) in {str(t) for t in tids} else []

            def close(self_inner):
                pass

        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: _R())

    def test_create_score_on_ch_only_trace(
        self, auth_client, observe_project, organization, star_label, monkeypatch
    ):
        """A collector trace scores end-to-end (200, not the TH-6647 404). Uses the
        default-queue path, so it also exercises the CH `_resolve_default_queue_scope`
        project fallback."""
        trace_id = str(uuid.uuid4())  # collector trace: NO PG row
        self._fake_trace_reader(monkeypatch, trace_id, observe_project)
        payload = {
            "source_type": "trace",
            "source_id": trace_id,
            "label_id": str(star_label.id),
            "value": {"rating": 4},
        }
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.content  # NOT 404
        s = Score.objects.get(trace_id=trace_id, deleted=False)
        assert s.source_type == "trace"
        assert s.queue_item_id is not None  # attributed to a queue


# ---------------------------------------------------------------------------
# Score value rules on the write routes
# ---------------------------------------------------------------------------


def _bulk(client, span, scores, **extra):
    from django.test import TestCase

    with TestCase.captureOnCommitCallbacks(execute=True):
        return client.post(
            f"{SCORE_URL}bulk/",
            {
                "source_type": "observation_span",
                "source_id": span.id,
                "scores": scores,
                **extra,
            },
            format="json",
        )


@pytest.mark.django_db
class TestScoreValueRules:
    def test_bulk_create_reports_out_of_range_value_per_label(
        self, auth_client, observation_span, star_label, numeric_label, user
    ):
        from tracer.models.span_notes import SpanNotes

        resp = _bulk(
            auth_client,
            observation_span,
            [
                {"label_id": str(star_label.id), "value": {"rating": 3}},
                {"label_id": str(numeric_label.id), "value": {"value": 999}},
            ],
            span_notes="kept note",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        result = resp.data["result"]
        assert result["success_labels"] == [str(star_label.id)]
        assert result["failed_labels"] == [str(numeric_label.id)]
        assert "between" in result["failed_reasons"][str(numeric_label.id)]
        assert len(result["errors"]) == 1
        assert Score.objects.get(label=star_label, deleted=False).value == {"rating": 3}
        assert not Score.objects.filter(label=numeric_label).exists()
        assert SpanNotes.objects.filter(
            span=observation_span, created_by_user=user, notes="kept note"
        ).exists()

    def test_bulk_create_reports_unknown_label_and_invalid_value_per_label(
        self, auth_client, observation_span, star_label
    ):
        unknown = str(uuid.uuid4())
        resp = _bulk(
            auth_client,
            observation_span,
            [
                {"label_id": unknown, "value": {"rating": 3}},
                {"label_id": str(star_label.id), "value": {"rating": 9}},
            ],
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        result = resp.data["result"]
        assert result["failed_labels"] == [unknown, str(star_label.id)]
        assert result["failed_reasons"][unknown] == "Annotation label not found"
        assert str(star_label.id) in result["failed_reasons"]
        assert result["success_labels"] == []
        assert len(result["errors"]) == 2

    def test_bulk_create_refuses_out_of_range_star(
        self, auth_client, observation_span, star_label
    ):
        resp = _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 9}}],
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["result"]["failed_labels"] == [str(star_label.id)]
        assert not Score.objects.filter(label=star_label).exists()

    def test_bulk_create_keeps_unchanged_stored_value(
        self, auth_client, observation_span, star_label, thumbs_label
    ):
        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 5}}],
        )
        star_label.settings = {"no_of_stars": 3}
        star_label.save(update_fields=["settings"])

        resp = _bulk(
            auth_client,
            observation_span,
            [
                {"label_id": str(star_label.id), "value": {"rating": 5}},
                {"label_id": str(thumbs_label.id), "value": {"value": "up"}},
            ],
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["result"]["failed_labels"] == []
        assert Score.objects.filter(label=thumbs_label, deleted=False).exists()

    def test_bulk_create_blank_value_clears_existing_score(
        self, auth_client, observation_span, star_label, thumbs_label
    ):
        _bulk(
            auth_client,
            observation_span,
            [
                {"label_id": str(star_label.id), "value": {"rating": 3}},
                {"label_id": str(thumbs_label.id), "value": {"value": "up"}},
            ],
        )
        saved = {s.label_id: s.updated_at for s in Score.objects.filter(deleted=False)}
        queue_items_before = QueueItem.objects.count()

        resp = _bulk(
            auth_client,
            observation_span,
            [
                {"label_id": str(star_label.id), "value": {"rating": 0}},
                {"label_id": str(thumbs_label.id), "value": {"value": None}},
            ],
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        result = resp.data["result"]
        assert result["scores"] == []
        assert result["errors"] == []
        assert result["failed_labels"] == []
        assert not Score.objects.filter(deleted=False).exists()
        for score in Score.all_objects.filter(label__in=[star_label, thumbs_label]):
            assert score.deleted is True
            assert score.updated_at > saved[score.label_id]
        assert QueueItem.objects.count() == queue_items_before

        listed = auth_client.get(
            f"{SCORE_URL}for-source/",
            {"source_type": "observation_span", "source_id": observation_span.id},
        )
        assert listed.status_code == status.HTTP_200_OK, listed.data
        assert listed.data["result"] == []

    def test_bulk_create_clear_without_stored_score_is_noop(
        self, auth_client, observation_span, star_label
    ):
        resp = _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 0}}],
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["result"]["failed_labels"] == []
        assert resp.data["result"]["errors"] == []
        assert not Score.all_objects.filter(label=star_label).exists()

    def test_bulk_create_blank_value_only_clears_own_score(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        star_label,
    ):
        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 3}}],
        )
        other = create_workspace_member(
            organization, workspace, email_prefix="other-annotator"
        )
        other_score = Score.objects.get(label=star_label, deleted=False)
        other_score.pk = None
        other_score.annotator = other
        other_score.save()

        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 0}}],
        )
        remaining = Score.objects.filter(label=star_label, deleted=False)
        assert [s.annotator_id for s in remaining] == [other.pk]

    def test_bulk_create_mixed_clear_and_write_passes_only_written_labels(
        self, auth_client, observation_span, star_label, thumbs_label
    ):
        from unittest import mock

        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 3}}],
        )
        with mock.patch(
            "model_hub.views.scores._safe_auto_create_queue_items_for_default_queues"
        ) as auto_create:
            resp = _bulk(
                auth_client,
                observation_span,
                [
                    {"label_id": str(star_label.id), "value": {"rating": 0}},
                    {"label_id": str(thumbs_label.id), "value": {"value": "down"}},
                ],
            )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["result"]["success_labels"] == [str(thumbs_label.id)]
        auto_create.assert_called_once()
        assert auto_create.call_args.args[2] == [thumbs_label.pk]

    def test_bulk_create_clear_reopens_completed_item(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        trace,
        star_label,
    ):
        queue = AnnotationQueue.objects.create(
            name="Required Queue",
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue, label=star_label, required=True
        )
        item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span=observation_span,
            organization=organization,
            status=QueueItemStatus.PENDING.value,
        )
        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 4}}],
            queue_item_id=str(item.id),
        )
        item.refresh_from_db()
        assert item.status == QueueItemStatus.COMPLETED.value
        # Also short on the required label, but not the item being cleared.
        sibling = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace=trace,
            organization=organization,
            status=QueueItemStatus.COMPLETED.value,
        )

        resp = _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 0}}],
            queue_item_id=str(item.id),
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        item.refresh_from_db()
        assert item.status == QueueItemStatus.IN_PROGRESS.value
        sibling.refresh_from_db()
        assert sibling.status == QueueItemStatus.COMPLETED.value

    def test_delete_reopens_completed_item(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        trace,
        star_label,
        django_capture_on_commit_callbacks,
    ):
        queue = AnnotationQueue.objects.create(
            name="Required Queue",
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue, label=star_label, required=True
        )
        item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span=observation_span,
            organization=organization,
            status=QueueItemStatus.PENDING.value,
        )
        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 4}}],
            queue_item_id=str(item.id),
        )
        QueueItem.objects.filter(pk=item.pk).update(
            status=QueueItemStatus.COMPLETED.value
        )
        score = Score.objects.get(label=star_label, queue_item=item)
        # Also short on the required label, but not the deleted score's item.
        sibling = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace=trace,
            organization=organization,
            status=QueueItemStatus.COMPLETED.value,
        )

        with django_capture_on_commit_callbacks(execute=True):
            resp = auth_client.delete(f"{SCORE_URL}{score.id}/")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        item.refresh_from_db()
        assert item.status == QueueItemStatus.IN_PROGRESS.value
        sibling.refresh_from_db()
        assert sibling.status == QueueItemStatus.COMPLETED.value

    @pytest.mark.parametrize(
        "value",
        [{"rating": 0}, {"rating": 9}, {"rating": 2.5}],
    )
    def test_create_refuses_blank_or_invalid_star(
        self, auth_client, observation_span, star_label, value
    ):
        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": value,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert not Score.all_objects.filter(label=star_label).exists()

    @pytest.mark.parametrize("value", [{"value": ["up"]}, {"value": {}}])
    def test_thumbs_refuses_non_text_value(
        self, auth_client, observation_span, thumbs_label, value
    ):
        create_resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(thumbs_label.id),
                "value": value,
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_400_BAD_REQUEST
        bulk_resp = _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(thumbs_label.id), "value": value}],
        )
        assert bulk_resp.status_code == status.HTTP_200_OK, bulk_resp.data
        assert bulk_resp.data["result"]["failed_labels"] == [str(thumbs_label.id)]
        assert not Score.all_objects.filter(label=thumbs_label).exists()

    def test_create_refuses_off_step_numeric(
        self, auth_client, observation_span, numeric_label
    ):
        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(numeric_label.id),
                "value": {"value": 85.5},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data

    def test_create_refuses_two_options_on_single_choice(
        self, auth_client, observation_span, categorical_label
    ):
        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(categorical_label.id),
                "value": {"selected": ["Good", "Neutral"]},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize("value", [{"rating": 9}, {"rating": 0}])
    def test_put_patch_refuse_blank_or_invalid_value(
        self, auth_client, observation_span, star_label, method, value
    ):
        created = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 3},
            },
            format="json",
        )
        score_id = created.data["result"]["id"]
        resp = getattr(auth_client, method)(
            f"{SCORE_URL}{score_id}/", {"value": value}, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert Score.objects.get(pk=score_id).value == {"rating": 3}
