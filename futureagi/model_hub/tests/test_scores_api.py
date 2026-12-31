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
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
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
    ScoreSource,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)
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

    @pytest.mark.parametrize("managers_scoped", [True, False])
    def test_create_rejects_a_label_of_another_organization(
        self, auth_client, user, observation_span, monkeypatch, managers_scoped
    ):
        """The view names the organization itself: it does not lean on the one
        the managers read from the request's context."""
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace

        foreign_org = Organization.objects.create(name="Foreign Label Org")
        foreign_workspace = Workspace.objects.create(
            name="Foreign Label Workspace",
            organization=foreign_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        foreign_label = AnnotationsLabels.no_workspace_objects.create(
            name="Foreign Rating",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=foreign_org,
            workspace=foreign_workspace,
        )
        if not managers_scoped:
            for bound in ("get_current_workspace", "get_current_organization"):
                monkeypatch.setattr(f"tfc.utils.base_model.{bound}", lambda: None)

        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(foreign_label.id),
                "value": {"rating": 3},
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data
        assert "Label not found" in str(resp.data)
        assert not Score.no_workspace_objects.filter(label=foreign_label).exists()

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
class TestLabelOfAnotherProject:
    """A project's label is not saved on another project's trace or span,
    unless somebody put the label in the queue the answer is given in."""

    @pytest.fixture
    def make_label(self, organization, workspace):
        def make(project):
            return AnnotationsLabels.objects.create(
                name="Other Rating",
                type=AnnotationTypeChoices.STAR.value,
                settings={"no_of_stars": 5},
                organization=organization,
                workspace=workspace,
                project=project,
            )

        return make

    @pytest.fixture
    def other_label(self, organization, workspace, make_label):
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project

        return make_label(
            Project.objects.create(
                name="Other Score Project",
                organization=organization,
                workspace=workspace,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            )
        )

    def _save(self, client, span, labels, *, bulk, item=None, **notes):
        given = [{"label_id": str(one.id), "value": {"rating": 4}} for one in labels]
        return client.post(
            f"{SCORE_URL}bulk/" if bulk else SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": span.id,
                **({"scores": given} if bulk else given[0]),
                **({"queue_item_id": str(item.id)} if item else {}),
                **notes,
            },
            format="json",
        )

    def _item(self, client, span, label):
        """The span's item in its default queue, made by a first answer."""
        response = self._save(client, span, [label], bulk=False)
        assert response.status_code == status.HTTP_200_OK, response.data
        return QueueItem.objects.get(observation_span_id=span.id, deleted=False)

    @pytest.mark.parametrize("explicit_item", [False, True])
    def test_a_single_score_is_refused(
        self, auth_client, observation_span, star_label, other_label, explicit_item
    ):
        item = None
        if explicit_item:
            item = self._item(auth_client, observation_span, star_label)

        response = self._save(
            auth_client, observation_span, [other_label], bulk=False, item=item
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
        assert "Label not found" in str(response.data)
        assert not Score.no_workspace_objects.filter(label=other_label).exists()
        # Nothing was put in the queue for it either.
        assert QueueItem.no_workspace_objects.filter(
            observation_span_id=observation_span.id
        ).count() == int(explicit_item)

    @pytest.mark.parametrize("explicit_item", [False, True])
    def test_a_bulk_save_keeps_only_the_labels_of_the_project(
        self, auth_client, observation_span, star_label, other_label, explicit_item
    ):
        item = None
        if explicit_item:
            item = self._item(auth_client, observation_span, star_label)

        response = self._save(
            auth_client,
            observation_span,
            [other_label, star_label],
            bulk=True,
            item=item,
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors"] == [f"Label not found: {other_label.id}"]
        assert [one["label_id"] for one in result["scores"]] == [str(star_label.id)]
        assert not Score.no_workspace_objects.filter(label=other_label).exists()

    @pytest.mark.parametrize(
        ("notes", "items"),
        [({}, 0), ({"span_notes": ""}, 0), ({"span_notes": "Look here"}, 1)],
        ids=["no-notes", "cleared-notes", "a-note"],
    )
    def test_a_bulk_save_of_no_label_leaves_no_empty_item(
        self, auth_client, observation_span, other_label, notes, items
    ):
        """An item is made for the answers. With all of them refused it stays
        only for a note that was kept on it."""
        response = self._save(
            auth_client, observation_span, [other_label], bulk=True, **notes
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"] == {
            "scores": [],
            "errors": [f"Label not found: {other_label.id}"],
            "failed_labels": [str(other_label.id)],
            "failed_reasons": {str(other_label.id): "Annotation label not found"},
            "success_labels": [],
        }
        assert not Score.no_workspace_objects.filter(label=other_label).exists()
        kept = QueueItem.objects.filter(
            observation_span_id=observation_span.id, deleted=False
        )
        assert kept.count() == items

    def test_a_bulk_save_of_no_label_keeps_an_answered_item(
        self, auth_client, observation_span, star_label, other_label
    ):
        item = self._item(auth_client, observation_span, star_label)
        before = QueueItem.objects.filter(pk=item.pk).values().get()

        response = self._save(auth_client, observation_span, [other_label], bulk=True)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert QueueItem.objects.filter(pk=item.pk).values().get() == before

    @pytest.mark.parametrize("bulk", [False, True])
    def test_a_label_the_queue_holds_is_saved(
        self, auth_client, observation_span, star_label, other_label, bulk
    ):
        """The label pickers offer every label of the workspace."""
        item = self._item(auth_client, observation_span, star_label)
        AnnotationQueueLabel.objects.create(queue=item.queue, label=other_label)

        response = self._save(auth_client, observation_span, [other_label], bulk=bulk)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert Score.objects.get(label=other_label).queue_item_id == item.pk

    @pytest.mark.parametrize("bulk", [False, True])
    def test_a_label_of_no_project_is_saved(
        self, auth_client, observation_span, make_label, bulk
    ):
        label = make_label(None)

        response = self._save(auth_client, observation_span, [label], bulk=bulk)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert Score.objects.filter(label=label, deleted=False).count() == 1


@pytest.mark.django_db
class TestScoreWriteDefaultQueueMembership:
    def test_score_write_after_archive_and_remove_member_restores_queue_and_member(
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
        # restores the archived queue and adds the writer back as an annotator.
        payload["value"] = {"rating": 5}
        resp = auth_client.post(SCORE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is False
        joined = AnnotationQueueAnnotator.objects.get(
            queue=queue, user=user, deleted=False
        )
        assert joined.role == AnnotatorRole.ANNOTATOR.value

    @staticmethod
    def _score_then_archive_default_queue(auth_client, observation_span, star_label):
        """Score a span, archive its project's default queue and return the queue."""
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
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is True
        return queue

    @pytest.mark.parametrize("bulk", [False, True])
    def test_writer_score_restores_archived_default_queue(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        star_label,
        bulk,
    ):
        queue = self._score_then_archive_default_queue(
            auth_client, observation_span, star_label
        )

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
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is False
        score = Score.no_workspace_objects.get(label=star_label, annotator=writer)
        assert score.value == {"rating": 2}
        assert score.queue_item.queue_id == queue.pk
        membership = AnnotationQueueAnnotator.objects.get(
            queue=queue, user=writer, deleted=False
        )
        assert membership.role == AnnotatorRole.ANNOTATOR.value
        assert AnnotatorRole.MANAGER.value not in membership.normalized_roles

    def test_api_key_score_restores_archived_default_queue(
        self,
        auth_client,
        organization,
        workspace,
        user,
        observation_span,
        star_label,
    ):
        queue = self._score_then_archive_default_queue(
            auth_client, observation_span, star_label
        )
        key = OrgApiKey.no_workspace_objects.create(
            name="score key",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        auth_client.stop_workspace_injection()
        client = APIClient()
        client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
        resp = client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 1},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is False
        score = Score.no_workspace_objects.get(label=star_label, annotator=user)
        assert score.value == {"rating": 1}

    def test_score_on_item_of_archived_default_queue_keeps_it_archived(
        self, auth_client, user, observation_span, star_label
    ):
        queue = self._score_then_archive_default_queue(
            auth_client, observation_span, star_label
        )
        item_id = Score.objects.get(label=star_label, annotator=user).queue_item_id
        resp = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 5},
                "queue_item_id": str(item_id),
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        score = Score.objects.get(label=star_label, annotator=user)
        assert score.value == {"rating": 5}
        assert score.queue_item_id == item_id
        assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is True

    def test_bulk_score_uses_the_default_queue_that_became_active_meanwhile(
        self, auth_client, organization, workspace, user, observation_span, star_label
    ):
        archived = self._score_then_archive_default_queue(
            auth_client, observation_span, star_label
        )
        active = AnnotationQueue.objects.create(
            name="Active default",
            is_default=True,
            project=observation_span.project,
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
        )
        real_filter = AnnotationQueue.objects.filter
        lookups = []

        def filter_before_the_queue_is_active(*args, **kwargs):
            if kwargs.get("is_default") is True and kwargs.get("deleted") is False:
                lookups.append(kwargs)
                if len(lookups) == 1:
                    return AnnotationQueue.objects.none()
            return real_filter(*args, **kwargs)

        with patch.object(
            AnnotationQueue.objects,
            "filter",
            side_effect=filter_before_the_queue_is_active,
        ):
            resp = auth_client.post(
                f"{SCORE_URL}bulk/",
                {
                    "source_type": "observation_span",
                    "source_id": observation_span.id,
                    "scores": [
                        {"label_id": str(star_label.id), "value": {"rating": 3}}
                    ],
                },
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert len(lookups) >= 2
        assert Score.objects.filter(
            label=star_label,
            annotator=user,
            queue_item__queue=active,
            value={"rating": 3},
        ).exists()
        assert AnnotationQueue.all_objects.get(pk=archived.pk).deleted is True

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
class TestRemoveFromDefaultQueue:
    """A default queue's items hold answers given in the trace and session
    screens, and older ones of other people that had no item. Removing an item
    takes none of them."""

    QUEUES = "/model-hub/annotation-queues/"
    ADD_ANNOTATIONS = "/tracer/observation-span/add_annotations/"
    BULK_ANNOTATION = "/tracer/bulk-annotation/"

    @pytest.fixture
    def queue(self, auth_client, observe_project, star_label):
        response = auth_client.post(
            f"{self.QUEUES}get-or-create-default/",
            {"project_id": str(observe_project.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        queue = AnnotationQueue.objects.get(
            project=observe_project, is_default=True, deleted=False
        )
        self._require(queue, star_label)
        return queue

    def _require(self, queue, label):
        AnnotationQueueLabel.objects.update_or_create(
            queue=queue, label=label, defaults={"required": True}
        )

    def _answer(self, client, span, label, rating):
        from django.test import TestCase

        with TestCase.captureOnCommitCallbacks(execute=True):
            response = client.post(
                SCORE_URL,
                {
                    "source_type": "observation_span",
                    "source_id": span.id,
                    "label_id": str(label.id),
                    "value": {"rating": rating},
                },
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.data

    def _older(self, person, span, label, rating):
        """An answer with no item, as the bulk annotation API saves it."""
        return Score.objects.create(
            source_type="observation_span",
            observation_span_id=span.id,
            label=label,
            annotator=person,
            value={"rating": rating},
            organization=label.organization,
            workspace=label.workspace,
            tracer_project_id=span.project_id,
        )

    @pytest.mark.parametrize("bulk", [False, True])
    def test_every_answer_stays_and_one_given_again_replaces_its_own(
        self,
        auth_client,
        user,
        organization,
        workspace,
        observation_span,
        star_label,
        queue,
        bulk,
    ):
        anna = create_workspace_member(organization, workspace, email_prefix="anna")
        older = self._older(anna, observation_span, star_label, 2)
        self._answer(auth_client, observation_span, star_label, 4)
        older.refresh_from_db()
        item = older.queue_item
        assert item.queue_id == queue.pk
        remove = f"{self.QUEUES}{queue.pk}/items/bulk-remove/"
        body = {"item_ids": [str(item.pk)]}

        counted = auth_client.post(remove, {**body, "dry_run": True}, format="json")

        assert counted.status_code == status.HTTP_200_OK, counted.data
        expected = {"removed": 1, "answers_removed": 0, "answers_kept": 2}
        assert counted.data["result"] == expected
        item.refresh_from_db()
        assert item.deleted is False

        if bulk:
            removed = auth_client.post(remove, body, format="json")
            assert removed.data["result"] == expected
        else:
            removed = auth_client.delete(f"{self.QUEUES}{queue.pk}/items/{item.pk}/")
            assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.data

        assert QueueItem.all_objects.get(pk=item.pk).deleted is True
        live = Score.objects.filter(label=star_label, deleted=False)
        assert {s.annotator_id: s.value["rating"] for s in live} == {
            anna.pk: 2,
            user.pk: 4,
        }
        shown = auth_client.get(
            f"{SCORE_URL}for-source/",
            {"source_type": "observation_span", "source_id": observation_span.id},
        )
        assert len(shown.data["result"]) == 2

        # The same person answers again: one answer each, on a new item.
        self._answer(auth_client, observation_span, star_label, 5)
        rows = [(s.annotator_id, s.value["rating"], s.queue_item) for s in live.all()]
        assert {row[:2] for row in rows} == {(anna.pk, 2), (user.pk, 5)}
        assert len(rows) == 2
        assert {row[2].queue_id for row in rows} == {queue.pk}
        assert {row[2].deleted for row in rows} == {False}

    def _items(self, queue):
        return QueueItem.objects.filter(queue=queue, deleted=False)

    def _take_back(self, client, label):
        score = Score.objects.get(label=label, deleted=False)
        response = client.delete(f"{SCORE_URL}{score.pk}/")
        assert response.status_code == status.HTTP_200_OK, response.data
        return score

    def test_an_item_only_an_answer_made_goes_with_it_and_comes_back(
        self, auth_client, observation_span, star_label, queue
    ):
        self._answer(auth_client, observation_span, star_label, 4)
        item = self._items(queue).get()

        self._take_back(auth_client, star_label)

        assert not self._items(queue).exists()
        # Undo gives the answer again and names the item it stood on.
        response = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 4},
                "queue_item_id": str(item.pk),
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        again = Score.objects.get(label=star_label, deleted=False)
        assert again.queue_item_id == self._items(queue).get().pk != item.pk

    def test_an_item_somebody_added_stays_as_work_to_do(
        self, auth_client, observation_span, star_label, queue
    ):
        self._answer(auth_client, observation_span, star_label, 4)
        item = self._items(queue).get()
        assert item.status == QueueItemStatus.COMPLETED.value
        # Added by hand after an answer had made it.
        response = auth_client.post(
            f"{self.QUEUES}{queue.pk}/items/add-items/",
            {
                "items": [
                    {
                        "source_type": "observation_span",
                        "source_id": observation_span.id,
                    }
                ]
            },
            format="json",
        )
        assert response.data["result"]["duplicates"] == 1

        self._take_back(auth_client, star_label)

        item.refresh_from_db()
        assert item.deleted is False
        assert item.status == QueueItemStatus.PENDING.value

    @pytest.mark.parametrize("answered_first", [False, True])
    def test_an_end_users_feedback_is_taken_after_an_answer_was_taken_back(
        self, auth_client, observation_span, star_label, queue, answered_first
    ):
        """The token names the item it was minted for, which then stays, also
        when an answer had made it."""
        if answered_first:
            self._answer(auth_client, observation_span, star_label, 4)
        minted = auth_client.post(
            f"{SCORE_URL}feedback-token/",
            {"source_type": "span", "source_id": observation_span.id, "key": "liked"},
            format="json",
        )
        assert minted.status_code == status.HTTP_200_OK, minted.data
        if not answered_first:
            self._answer(auth_client, observation_span, star_label, 4)
        self._take_back(auth_client, star_label)

        given = auth_client.post(
            f"{SCORE_URL}feedback/",
            {"token": minted.data["result"]["token"], "score": 1},
            format="json",
        )

        assert given.status_code == status.HTTP_200_OK, given.data
        feedback = Score.no_workspace_objects.get(deleted=False)
        assert feedback.value == {"value": 1}
        assert feedback.queue_item_id == self._items(queue).get().pk

    @pytest.mark.parametrize(
        "conditions",
        [
            {"filter": []},
            {"rules": [{"field": "name", "op": "equals", "value": "Test Span"}]},
        ],
    )
    def test_an_item_an_automation_rule_picked_stays_as_work_to_do(
        self, auth_client, user, observation_span, star_label, queue, conditions
    ):
        from model_hub.models.annotation_queues import AutomationRule
        from model_hub.services.bulk_selection import ResolveResult
        from model_hub.utils.annotation_queue_helpers import evaluate_rule

        self._answer(auth_client, observation_span, star_label, 4)
        item = self._items(queue).get()
        rule = AutomationRule.objects.create(
            queue=queue,
            name="Every span",
            source_type="observation_span",
            conditions=conditions,
            organization=queue.organization,
            created_by=user,
        )
        with patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            return_value=ResolveResult(
                ids=[observation_span.id], total_matching=1, truncated=False
            ),
        ):
            result = evaluate_rule(rule, user=user)
        assert (result["added"], result["duplicates"]) == (0, 1), result

        self._take_back(auth_client, star_label)

        item.refresh_from_db()
        assert item.deleted is False
        assert item.status == QueueItemStatus.PENDING.value

    @pytest.mark.parametrize(
        ("held", "stays"),
        [("assigned", True), ("open", True), ("open no more", False)],
    )
    def test_an_item_another_person_works_on_stays(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        star_label,
        queue,
        held,
        stays,
    ):
        from datetime import timedelta

        from django.utils import timezone

        anna = create_workspace_member(organization, workspace, email_prefix="anna")
        self._answer(auth_client, observation_span, star_label, 4)
        item = self._items(queue).get()
        if held == "assigned":
            # Only on the item, as a change of the queue's strategy assigns it.
            self._items(queue).update(assigned_to=anna)
        else:
            hours = 1 if held == "open" else -1
            self._items(queue).update(
                reserved_by=anna,
                reservation_expires_at=timezone.now() + timedelta(hours=hours),
            )

        self._take_back(auth_client, star_label)

        item.refresh_from_db()
        assert item.deleted is not stays
        if stays:
            assert item.status == QueueItemStatus.PENDING.value

    def _lose_answers(self, item):
        """Somebody takes the item's answers back."""
        from model_hub.views.scores import _settle_queue_item

        Score.no_workspace_objects.filter(queue_item=item).update(deleted=True)
        _settle_queue_item(item.pk)

    @pytest.mark.parametrize("bulk", [False, True])
    def test_an_answer_saved_while_the_last_one_is_taken_back_has_a_live_item(
        self,
        auth_client,
        observation_span,
        star_label,
        thumbs_label,
        queue,
        monkeypatch,
        bulk,
    ):
        from model_hub.views import scores as views

        self._answer(auth_client, observation_span, star_label, 4)
        item = self._items(queue).get()
        resolve = views._resolve_queue_item
        resolved = []

        def resolve_then_lose(*args, **kwargs):
            found = resolve(*args, **kwargs)
            if not resolved:
                self._lose_answers(found)
            resolved.append(found.pk)
            return found

        monkeypatch.setattr(views, "_resolve_queue_item", resolve_then_lose)
        source = {"source_type": "observation_span", "source_id": observation_span.id}
        given = {"label_id": str(thumbs_label.id), "value": {"value": "up"}}
        response = auth_client.post(
            f"{SCORE_URL}bulk/" if bulk else SCORE_URL,
            {**source, "scores": [given]} if bulk else {**source, **given},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert resolved[0] == item.pk
        saved = Score.objects.get(label=thumbs_label, deleted=False)
        assert saved.queue_item_id == self._items(queue).get().pk != item.pk

    @pytest.mark.parametrize("bulk", [False, True])
    def test_an_annotation_given_while_the_last_answer_is_taken_back_has_a_live_item(
        self,
        auth_client,
        observation_span,
        star_label,
        thumbs_label,
        queue,
        monkeypatch,
        bulk,
    ):
        """The span's own endpoint and the bulk annotation API."""
        from model_hub.utils import annotation_queue_helpers as helpers
        from model_hub.views import scores as views

        self._require(queue, thumbs_label)
        self._answer(auth_client, observation_span, star_label, 4)
        item = self._items(queue).get()
        get_item = helpers.get_or_create_source_queue_item
        found = []

        def get_then_lose(*args, **kwargs):
            got, created = get_item(*args, **kwargs)
            if not found:
                self._lose_answers(got)
            found.append(got.pk)
            return got, created

        for module in (helpers, views):
            monkeypatch.setattr(
                module, "get_or_create_source_queue_item", get_then_lose
            )
        label_id = str(thumbs_label.id)
        span = {"observation_span_id": observation_span.id}
        given = {"annotation_label_id": label_id, "value_bool": True}
        response = auth_client.post(
            self.BULK_ANNOTATION if bulk else self.ADD_ANNOTATIONS,
            {"records": [{**span, "annotations": [given]}]}
            if bulk
            else {**span, "annotation_values": {label_id: "up"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert found[0] == item.pk
        saved = Score.objects.get(label=thumbs_label, deleted=False)
        assert saved.queue_item_id == self._items(queue).get().pk != item.pk

    @pytest.mark.parametrize("action", ["submit", "import"])
    def test_answers_in_the_queue_are_refused_once_their_item_went(
        self, auth_client, observation_span, star_label, queue, monkeypatch, action
    ):
        from model_hub.utils import annotation_queue_helpers as helpers

        self._answer(auth_client, observation_span, star_label, 4)
        item = self._items(queue).get()
        locate = helpers.span_locators_for_queue_item

        def locate_then_lose(*args, **kwargs):
            located = locate(*args, **kwargs)
            self._lose_answers(item)
            return located

        monkeypatch.setattr(helpers, "span_locators_for_queue_item", locate_then_lose)
        response = auth_client.post(
            f"{self.QUEUES}{queue.pk}/items/{item.pk}/annotations/{action}/",
            {"annotations": [{"label_id": str(star_label.id), "value": {"rating": 5}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
        assert not Score.objects.filter(deleted=False).exists()

    def test_an_import_replaces_the_answer_kept_from_a_removed_item(
        self, auth_client, observation_span, star_label, queue
    ):
        self._answer(auth_client, observation_span, star_label, 4)
        items_url = f"{self.QUEUES}{queue.pk}/items/"
        removed = auth_client.delete(f"{items_url}{self._items(queue).get().pk}/")
        assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.data
        source = {"source_type": "observation_span", "source_id": observation_span.id}
        added = auth_client.post(
            f"{items_url}add-items/", {"items": [source]}, format="json"
        )
        assert added.data["result"]["added"] == 1, added.data
        item = self._items(queue).get()

        response = auth_client.post(
            f"{items_url}{item.pk}/annotations/import/",
            {"annotations": [{"label_id": str(star_label.id), "value": {"rating": 5}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        score = Score.objects.get(label=star_label, deleted=False)
        assert score.value == {"rating": 5}
        assert score.queue_item_id == item.pk

    @pytest.mark.parametrize(
        "action",
        [
            "take back",
            "edit",
            "save",
            "bulk save",
            "submit",
            "import",
            "annotate span",
            "feedback",
            "remove",
            "delete queue",
        ],
    )
    def test_an_item_is_locked_before_its_answers(
        self, auth_client, observation_span, star_label, queue, settings, action
    ):
        """One order everywhere, so no two of these ever wait for each other."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._answer(auth_client, observation_span, star_label, 4)
        score = Score.objects.get(label=star_label, deleted=False)
        source = {"source_type": "observation_span", "source_id": observation_span.id}
        given = {"label_id": str(star_label.id), "value": {"rating": 5}}
        queue_url = f"{self.QUEUES}{queue.pk}/"
        item_url = f"{queue_url}items/{score.queue_item_id}/"
        requests = {
            "take back": ("delete", f"{SCORE_URL}{score.pk}/", None),
            "edit": ("patch", f"{SCORE_URL}{score.pk}/", {"value": {"rating": 5}}),
            "save": ("post", SCORE_URL, {**source, **given}),
            "bulk save": ("post", f"{SCORE_URL}bulk/", {**source, "scores": [given]}),
            "submit": (
                "post",
                f"{item_url}annotations/submit/",
                {"annotations": [given]},
            ),
            "import": (
                "post",
                f"{item_url}annotations/import/",
                {"annotations": [given]},
            ),
            "annotate span": (
                "post",
                self.ADD_ANNOTATIONS,
                {
                    "observation_span_id": observation_span.id,
                    "annotation_values": {str(star_label.id): 5},
                },
            ),
            "remove": ("delete", item_url, None),
            "delete queue": (
                "post",
                f"{queue_url}hard-delete/",
                {"force": True, "confirm_name": queue.name},
            ),
        }
        if action == "feedback":
            minted = auth_client.post(
                f"{SCORE_URL}feedback-token/",
                {
                    "source_type": "span",
                    "source_id": observation_span.id,
                    "key": "liked",
                },
                format="json",
            )
            token = minted.data["result"]["token"]
            requests[action] = (
                "post",
                f"{SCORE_URL}feedback/",
                {"token": token, "score": 1},
            )
        method, url, body = requests[action]
        settings.FI_SESSIONS_PG_REVISIONS_ENABLED = True

        with CaptureQueriesContext(connection) as asked:
            response = getattr(auth_client, method)(url, body, format="json")

        assert status.is_success(response.status_code), response.data

        def takes(sql, model):
            table = f'"{model._meta.db_table}"'
            is_lock = "FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql
            return (is_lock and f"FROM {table}" in sql) or sql.startswith(
                (f"UPDATE {table}", f"INSERT INTO {table}")
            )

        steps = []
        for sql in (query["sql"] for query in asked):
            if "pg_advisory_xact_lock" in sql:
                steps.append("writer")
            elif takes(sql, QueueItem):
                steps.append("item")
                # An answer's foreign key check does not wait for the item.
                assert "FOR UPDATE" not in sql or action == "delete queue"
            elif takes(sql, Score):
                steps.append("answer")
        order = [] if action == "delete queue" else ["writer"]
        assert list(dict.fromkeys(steps)) == [*order, "item", "answer"]

    def test_the_bulk_annotation_api_takes_the_revision_writer_first(
        self, auth_client, observation_span, star_label, queue, settings
    ):
        """Its own locks and the answers come after, as in every other save."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        given = {"annotation_label_id": str(star_label.id), "value_float": 4}
        record = {"observation_span_id": observation_span.id, "annotations": [given]}
        settings.FI_SESSIONS_PG_REVISIONS_ENABLED = True

        with CaptureQueriesContext(connection) as asked:
            response = auth_client.post(
                self.BULK_ANNOTATION, {"records": [record]}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["annotations_created"] == 1, response.data
        table = f'FROM "{Score._meta.db_table}"'
        locks = [
            sql
            for sql in (query["sql"] for query in asked)
            if "pg_advisory_xact_lock" in sql or (table in sql and "FOR UPDATE" in sql)
        ]
        assert "pg_advisory_xact_lock" in locks[0]
        assert "hashtextextended" not in locks[0]

    def test_a_feedback_token_holds_up_no_save_that_adds_a_note_of_the_project(
        self, auth_client, observation_span, star_label, queue, settings
    ):
        """That save holds the item the token waits for, and its note's foreign
        key check waits for a project locked FOR UPDATE."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._answer(auth_client, observation_span, star_label, 4)
        settings.FI_SESSIONS_PG_REVISIONS_ENABLED = True

        with CaptureQueriesContext(connection) as asked:
            minted = auth_client.post(
                f"{SCORE_URL}feedback-token/",
                {
                    "source_type": "span",
                    "source_id": observation_span.id,
                    "key": "liked",
                },
                format="json",
            )

        assert minted.status_code == status.HTTP_200_OK, minted.data
        steps = []
        for sql in (query["sql"] for query in asked):
            if "pg_advisory_xact_lock" in sql:
                steps.append("writer")
                continue
            for table in ("tracer_project", QueueItem._meta.db_table):
                if f'FROM "{table}"' in sql and " UPDATE" in sql:
                    assert "FOR NO KEY UPDATE" in sql, sql
                    steps.append(table)
        assert list(dict.fromkeys(steps)) == [
            "writer",
            "tracer_project",
            QueueItem._meta.db_table,
        ]

    def test_an_item_with_an_answer_left_is_done_no_more_once_one_is_missing(
        self, auth_client, observation_span, star_label, numeric_label, queue
    ):
        self._require(queue, numeric_label)
        self._answer(auth_client, observation_span, star_label, 4)
        Score.objects.create(
            source_type="observation_span",
            observation_span_id=observation_span.id,
            label=numeric_label,
            annotator=Score.objects.get(label=star_label).annotator,
            value={"value": 1},
            organization=star_label.organization,
            workspace=star_label.workspace,
            tracer_project_id=observation_span.project_id,
            queue_item=self._items(queue).get(),
        )
        self._items(queue).update(status=QueueItemStatus.COMPLETED.value)

        self._take_back(auth_client, numeric_label)

        assert self._items(queue).get().status == QueueItemStatus.IN_PROGRESS.value

    def test_two_older_answers_of_one_person_hold_no_other_back(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        star_label,
        queue,
    ):
        anna = create_workspace_member(organization, workspace, email_prefix="anna")
        cara = create_workspace_member(organization, workspace, email_prefix="cara")
        first = self._older(anna, observation_span, star_label, 1)
        newest = self._older(anna, observation_span, star_label, 2)
        other = self._older(cara, observation_span, star_label, 3)

        self._answer(auth_client, observation_span, star_label, 4)

        for score in (first, newest, other):
            score.refresh_from_db()
        assert first.queue_item_id is None
        assert newest.queue_item_id == other.queue_item_id
        assert newest.queue_item.queue_id == queue.pk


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

    @staticmethod
    def _seed_scores(organization, workspace, user, label, count=5):
        from datetime import timedelta

        from django.utils import timezone

        from model_hub.models.ai_model import AIModel
        from model_hub.models.develop_dataset import Dataset, Row

        dataset = Dataset.objects.create(
            name=f"Score Pagination Dataset {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        rows = [
            Row.objects.create(dataset=dataset, order=index) for index in range(count)
        ]
        base_time = timezone.now()
        for index, row in enumerate(rows):
            score = Score.objects.create(
                source_type=QueueItemSourceType.DATASET_ROW.value,
                dataset_row=row,
                label=label,
                annotator=user,
                value={"rating": index + 1},
                score_source=ScoreSource.HUMAN.value,
                organization=organization,
                workspace=workspace,
            )
            Score.no_workspace_objects.filter(pk=score.pk).update(
                created_at=base_time + timedelta(seconds=index)
            )

    def test_list_scores_accepts_page_size(
        self, auth_client, organization, workspace, user, star_label
    ):
        self._seed_scores(organization, workspace, user, star_label, count=5)

        response = auth_client.get(SCORE_URL, {"page_size": 2})

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["count"] == 5
        assert len(response.data["results"]) == 2
        assert response.data["total_pages"] == 3
        assert response.data["current_page"] == 1

        max_response = auth_client.get(SCORE_URL, {"page_size": 1000})

        assert max_response.status_code == status.HTTP_200_OK, max_response.data
        assert max_response.data["count"] == 5
        assert len(max_response.data["results"]) == 5

    def test_list_scores_next_link_keeps_page_size(
        self, auth_client, organization, workspace, user, star_label
    ):
        self._seed_scores(organization, workspace, user, star_label, count=5)

        page_one_response = auth_client.get(SCORE_URL, {"page": 1, "page_size": 2})

        assert page_one_response.status_code == status.HTTP_200_OK, (
            page_one_response.data
        )
        next_url = page_one_response.data["next"]
        assert next_url is not None
        next_query = parse_qs(urlparse(next_url).query)
        assert next_query["page"] == ["2"]
        assert next_query["page_size"] == ["2"]
        assert "limit" not in next_query

        page_two_response = auth_client.get(next_url)

        assert page_two_response.status_code == status.HTTP_200_OK, (
            page_two_response.data
        )
        assert page_two_response.data["current_page"] == 2
        assert len(page_two_response.data["results"]) == 2
        page_one_ids = {row["id"] for row in page_one_response.data["results"]}
        page_two_ids = {row["id"] for row in page_two_response.data["results"]}
        assert page_one_ids.isdisjoint(page_two_ids)
        page_two_next_query = parse_qs(urlparse(page_two_response.data["next"]).query)
        assert page_two_next_query["page"] == ["3"]
        assert page_two_next_query["page_size"] == ["2"]

    def test_list_scores_limit_wins_over_page_size(
        self, auth_client, organization, workspace, user, star_label
    ):
        self._seed_scores(organization, workspace, user, star_label, count=5)

        response = auth_client.get(SCORE_URL, {"limit": 3, "page_size": 2})

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["count"] == 5
        assert len(response.data["results"]) == 3
        assert response.data["total_pages"] == 2

    @pytest.mark.parametrize("invalid_page_size", [0, 1001, -1, "abc"])
    def test_list_scores_rejects_invalid_page_size(
        self, auth_client, invalid_page_size
    ):
        response = auth_client.get(SCORE_URL, {"page_size": invalid_page_size})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "page_size" in response.data["details"]

    def test_list_scores_limit_alone_unchanged(
        self, auth_client, organization, workspace, user, star_label
    ):
        self._seed_scores(organization, workspace, user, star_label, count=5)

        response = auth_client.get(SCORE_URL, {"limit": 2})

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["count"] == 5
        assert len(response.data["results"]) == 2
        assert response.data["total_pages"] == 3
        next_query = parse_qs(urlparse(response.data["next"]).query)
        assert next_query["page"] == ["2"]
        assert next_query["limit"] == ["2"]
        assert "page_size" not in next_query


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


@pytest.mark.django_db
class TestEditScoreMeanwhile:
    """An edit reads the score again once it holds the item: what was done to
    the score before that is neither undone nor answered with."""

    @pytest.fixture
    def score(self, auth_client, observation_span, star_label):
        response = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 3},
                "notes": "first",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        return Score.no_workspace_objects.get(pk=response.data["result"]["id"])

    def _meanwhile(self, monkeypatch, score, **changes):
        """``changes`` land just before the edit gets the item."""
        from model_hub.views import scores as views

        hold = views.hold_queue_item

        def change_then_hold(item_id):
            Score.no_workspace_objects.filter(pk=score.pk).update(**changes)
            return hold(item_id)

        monkeypatch.setattr(views, "hold_queue_item", change_then_hold)

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_a_score_deleted_meanwhile_is_not_edited(
        self, auth_client, score, monkeypatch, method
    ):
        self._meanwhile(monkeypatch, score, deleted=True)

        response = getattr(auth_client, method)(
            f"{SCORE_URL}{score.pk}/", {"value": {"rating": 5}}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
        row = Score.all_objects.get(pk=score.pk)
        assert (row.deleted, row.value) == (True, {"rating": 3})

    def test_an_edit_answers_with_what_another_one_saved_meanwhile(
        self, auth_client, score, monkeypatch
    ):
        self._meanwhile(monkeypatch, score, value={"rating": 4})

        response = auth_client.patch(
            f"{SCORE_URL}{score.pk}/", {"notes": "second"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["value"] == {"rating": 4}
        score.refresh_from_db()
        assert (score.value, score.notes) == ({"rating": 4}, "second")

    @pytest.mark.parametrize("keeps_answer", [False, True])
    def test_an_answer_whose_item_went_meanwhile(
        self, auth_client, score, monkeypatch, keeps_answer
    ):
        """It is not edited on an item that is gone. Removing a default queue's
        item leaves its answers without one, and those can be edited."""
        from model_hub.views import scores as views

        hold, item_id = views.hold_queue_item, score.queue_item_id

        def remove_then_hold(held_id):
            QueueItem.no_workspace_objects.filter(pk=item_id).update(deleted=True)
            if keeps_answer:
                Score.no_workspace_objects.filter(pk=score.pk).update(queue_item=None)
            return hold(held_id)

        monkeypatch.setattr(views, "hold_queue_item", remove_then_hold)

        response = auth_client.patch(
            f"{SCORE_URL}{score.pk}/", {"value": {"rating": 5}}, format="json"
        )

        score.refresh_from_db()
        if keeps_answer:
            assert response.status_code == status.HTTP_200_OK, response.data
            assert (score.value, score.queue_item_id) == ({"rating": 5}, None)
        else:
            assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
            assert (score.value, score.queue_item_id) == ({"rating": 3}, item_id)

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("revisions_enabled", [False, True])
    def test_an_edit_waits_for_a_delete_that_came_first(
        self, auth_client, score, settings, revisions_enabled
    ):
        import time
        from concurrent.futures import ThreadPoolExecutor

        from django.db import connection, connections, transaction

        from model_hub.utils.annotation_queue_helpers import hold_queue_item
        from tracer.services.derived_metrics.pg_response_hooks import (
            cooperative_pg_response_writer,
        )

        def edit():
            try:
                return auth_client.patch(
                    f"{SCORE_URL}{score.pk}/", {"value": {"rating": 5}}, format="json"
                )
            finally:
                connections.close_all()

        settings.FI_SESSIONS_PG_REVISIONS_ENABLED = revisions_enabled
        with ThreadPoolExecutor(max_workers=1) as pool:
            with cooperative_pg_response_writer(), transaction.atomic():
                assert hold_queue_item(score.queue_item_id)
                editing = pool.submit(edit)
                deadline = time.monotonic() + 15
                with connection.cursor() as cursor:
                    while True:
                        assert not editing.done(), "the edit did not wait"
                        cursor.execute(
                            "SELECT 1 FROM pg_locks WHERE NOT granted "
                            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                        )
                        if cursor.fetchone():
                            break
                        assert time.monotonic() < deadline, "the edit never came"
                        time.sleep(0.02)
                    # Fail promptly if the waiting edit already holds the score.
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                Score.no_workspace_objects.filter(pk=score.pk).update(deleted=True)
            response = editing.result(timeout=15)

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
        row = Score.all_objects.get(pk=score.pk)
        assert (row.deleted, row.value) == (True, {"rating": 3})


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

    @pytest.mark.parametrize("bulk", [False, True])
    @pytest.mark.parametrize(
        "queue_state", ["draft", "paused", "completed", "archived"]
    )
    def test_scores_on_an_item_are_saved_in_every_state_of_its_queue(
        self,
        auth_client,
        user,
        observation_span,
        star_label,
        thumbs_label,
        queue_setup,
        queue_state,
        bulk,
    ):
        from django.test import TestCase

        queue, item = queue_setup
        if queue_state == "archived":
            resp = auth_client.delete(f"/model-hub/annotation-queues/{queue.pk}/")
            assert resp.status_code == status.HTTP_200_OK, resp.data
        else:
            queue.status = queue_state
            queue.save(update_fields=["status"])

        target = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "queue_item_id": str(item.id),
        }
        scores = [
            {"label_id": str(star_label.id), "value": {"rating": 4}},
            {"label_id": str(thumbs_label.id), "value": {"value": "up"}},
        ]
        requests = (
            [(f"{SCORE_URL}bulk/", {**target, "scores": scores})]
            if bulk
            else [(SCORE_URL, {**target, **score}) for score in scores]
        )
        for url, body in requests:
            with TestCase.captureOnCommitCallbacks(execute=True):
                resp = auth_client.post(url, body, format="json")
            assert resp.status_code == status.HTTP_200_OK, resp.data

        saved = Score.no_workspace_objects.filter(
            queue_item=item, annotator=user, deleted=False
        )
        assert {str(score.label_id): score.value for score in saved} == {
            score["label_id"]: score["value"] for score in scores
        }
        item.refresh_from_db()
        assert item.status == QueueItemStatus.COMPLETED.value
        queue = AnnotationQueue.all_objects.get(pk=queue.pk)
        assert queue.deleted is (queue_state == "archived")
        assert queue.status == ("active" if queue.deleted else queue_state)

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
        # The default item this save made has no answer, so it does not stay.
        assert not QueueItem.objects.filter(observation_span=observation_span).exists()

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
        (item_id,) = {s.queue_item_id for s in Score.objects.filter(deleted=False)}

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
        # As DELETE: the default item only these answers made goes with them.
        assert QueueItem.all_objects.get(pk=item_id).deleted is True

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
        # The default item this save made has no answer, so it does not stay.
        assert not QueueItem.objects.filter(observation_span=observation_span).exists()

    @pytest.mark.parametrize(
        "value, extra",
        [
            ({"rating": 9}, {}),
            ({"rating": 9}, {"span_notes": "still here"}),
            ({"rating": 0}, {"span_notes": "still here"}),
        ],
    )
    def test_bulk_save_taking_nothing_back_keeps_worked_item_status(
        self, auth_client, observation_span, star_label, value, extra
    ):
        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 4}}],
            span_notes="first note",
        )
        item_id = Score.objects.get(label=star_label, deleted=False).queue_item_id
        Score.objects.filter(queue_item_id=item_id).update(deleted=True)
        QueueItem.objects.filter(pk=item_id).update(
            status=QueueItemStatus.IN_PROGRESS.value,
            review_status="pending_review",
        )

        resp = _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": value}],
            **extra,
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["result"]["success_labels"] == []
        item = QueueItem.all_objects.get(pk=item_id)
        assert item.deleted is False
        assert item.status == QueueItemStatus.IN_PROGRESS.value
        assert item.review_status == "pending_review"

    def test_bulk_notes_keep_unanswered_default_item_until_cleared(
        self, auth_client, observation_span, star_label
    ):
        blank = [{"label_id": str(star_label.id), "value": {"rating": 0}}]
        resp = _bulk(auth_client, observation_span, blank, span_notes="a note")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        item = QueueItem.objects.get(observation_span=observation_span)
        assert item.status == QueueItemStatus.PENDING.value

        resp = _bulk(auth_client, observation_span, blank, span_notes="")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert QueueItem.all_objects.get(pk=item.pk).deleted is True

    @pytest.mark.parametrize("route", ["bulk", "delete"])
    @pytest.mark.parametrize("made_by_answer", [True, False])
    def test_taking_back_last_answer_settles_item_the_same_way(
        self, auth_client, observation_span, star_label, route, made_by_answer
    ):
        from django.test import TestCase

        _bulk(
            auth_client,
            observation_span,
            [{"label_id": str(star_label.id), "value": {"rating": 4}}],
        )
        score = Score.objects.get(label=star_label, deleted=False)
        item_id = score.queue_item_id
        if not made_by_answer:
            QueueItem.objects.filter(pk=item_id).update(
                metadata={}, status=QueueItemStatus.COMPLETED.value
            )

        if route == "bulk":
            resp = _bulk(
                auth_client,
                observation_span,
                [{"label_id": str(star_label.id), "value": {"rating": 0}}],
            )
        else:
            with TestCase.captureOnCommitCallbacks(execute=True):
                resp = auth_client.delete(f"{SCORE_URL}{score.id}/")
        assert resp.status_code == status.HTTP_200_OK, resp.data

        item = QueueItem.all_objects.get(pk=item_id)
        if made_by_answer:
            assert item.deleted is True
        else:
            assert item.deleted is False
            assert item.status == QueueItemStatus.PENDING.value
            assert item.review_status is None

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

    @pytest.mark.parametrize("requires_review", [False, True])
    def test_bulk_create_clear_reopens_completed_item(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        trace,
        star_label,
        requires_review,
    ):
        queue = AnnotationQueue.objects.create(
            name="Required Queue",
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            requires_review=requires_review,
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
        if requires_review:
            assert item.status == QueueItemStatus.IN_PROGRESS.value
            assert item.review_status == "pending_review"
        else:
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
        # No answer is left: the item is work to do, as in a default queue.
        assert item.status == QueueItemStatus.PENDING.value
        assert item.review_status is None
        sibling.refresh_from_db()
        assert sibling.status == QueueItemStatus.COMPLETED.value

    @pytest.mark.parametrize("requires_review", [False, True])
    def test_delete_reopens_completed_item(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        trace,
        star_label,
        django_capture_on_commit_callbacks,
        requires_review,
    ):
        from django.utils import timezone

        queue = AnnotationQueue.objects.create(
            name="Required Queue",
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            requires_review=requires_review,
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
        if requires_review:
            QueueItem.objects.filter(pk=item.pk).update(
                status=QueueItemStatus.IN_PROGRESS.value,
                review_status="pending_review",
            )
        else:
            QueueItem.objects.filter(pk=item.pk).update(
                status=QueueItemStatus.COMPLETED.value,
                review_status="approved",
                reviewed_at=timezone.now(),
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
        # No answer is left: the item is work to do, as in a default queue.
        assert item.status == QueueItemStatus.PENDING.value
        assert item.review_status is None
        assert item.reviewed_at is None
        sibling.refresh_from_db()
        assert sibling.status == QueueItemStatus.COMPLETED.value

    @pytest.mark.parametrize("route", ["bulk", "delete"])
    def test_clearing_required_label_keeps_requested_changes(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        star_label,
        django_capture_on_commit_callbacks,
        route,
    ):
        queue = AnnotationQueue.objects.create(
            name="Review Queue",
            organization=organization,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            requires_review=True,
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
            status=QueueItemStatus.IN_PROGRESS.value,
            review_status="rejected",
        )

        if route == "bulk":
            resp = _bulk(
                auth_client,
                observation_span,
                [{"label_id": str(star_label.id), "value": {"rating": 0}}],
                queue_item_id=str(item.id),
            )
        else:
            score = Score.objects.get(label=star_label, queue_item=item)
            with django_capture_on_commit_callbacks(execute=True):
                resp = auth_client.delete(f"{SCORE_URL}{score.id}/")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        item.refresh_from_db()
        assert item.review_status == "rejected"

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
        assert not QueueItem.objects.filter(observation_span=observation_span).exists()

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

    def test_create_resaves_own_stored_value_after_label_change(
        self, auth_client, observation_span, star_label
    ):
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(star_label.id),
            "value": {"rating": 5},
        }
        created = auth_client.post(SCORE_URL, payload, format="json")
        assert created.status_code == status.HTTP_200_OK, created.data
        star_label.settings = {"no_of_stars": 3}
        star_label.save(update_fields=["settings"])

        resaved = auth_client.post(SCORE_URL, payload, format="json")
        assert resaved.status_code == status.HTTP_200_OK, resaved.data
        assert resaved.data["result"]["id"] == created.data["result"]["id"]

        changed = auth_client.post(
            SCORE_URL, {**payload, "value": {"rating": 4}}, format="json"
        )
        assert changed.status_code == status.HTTP_400_BAD_REQUEST, changed.data
        assert Score.objects.get(label=star_label, deleted=False).value == {"rating": 5}

    def test_create_restores_own_earlier_value_after_label_change(
        self, auth_client, observation_span, star_label
    ):
        """Take-back: stored S, a label change makes S invalid, press N, restore S."""
        payload = {
            "source_type": "observation_span",
            "source_id": observation_span.id,
            "label_id": str(star_label.id),
            "value": {"rating": 5},
        }
        created = auth_client.post(SCORE_URL, payload, format="json")
        assert created.status_code == status.HTTP_200_OK, created.data
        star_label.settings = {"no_of_stars": 3}
        star_label.save(update_fields=["settings"])

        pressed = auth_client.post(
            SCORE_URL, {**payload, "value": {"rating": 2}}, format="json"
        )
        assert pressed.status_code == status.HTTP_200_OK, pressed.data

        restored = auth_client.post(SCORE_URL, payload, format="json")
        assert restored.status_code == status.HTTP_200_OK, restored.data
        assert restored.data["result"]["id"] == created.data["result"]["id"]
        assert Score.objects.get(label=star_label, deleted=False).value == {"rating": 5}

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_put_patch_resave_own_stored_value_after_label_change(
        self, auth_client, observation_span, star_label, method
    ):
        created = auth_client.post(
            SCORE_URL,
            {
                "source_type": "observation_span",
                "source_id": observation_span.id,
                "label_id": str(star_label.id),
                "value": {"rating": 5},
            },
            format="json",
        )
        score_id = created.data["result"]["id"]
        star_label.settings = {"no_of_stars": 3}
        star_label.save(update_fields=["settings"])

        resp = getattr(auth_client, method)(
            f"{SCORE_URL}{score_id}/", {"value": {"rating": 5}}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert Score.objects.get(pk=score_id).value == {"rating": 5}
