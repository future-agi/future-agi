import dataclasses
import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.span_notes import SpanNotes
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.span_reader import CHSpan

TRACE_ANNOTATION_URL = "/tracer/trace-annotation/"
BULK_ANNOTATION_URL = "/tracer/bulk-annotation/"
GET_ANNOTATION_LABELS_URL = "/tracer/get-annotation-labels/"
CH_READER_PATH = "tracer.services.clickhouse.v2.get_reader"


@pytest.fixture
def star_label(db, organization, workspace, project):
    return AnnotationsLabels.objects.create(
        name=f"Trace Quality {uuid.uuid4().hex[:8]}",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )


def _make_project(organization, workspace, name_prefix="Trace Annotation Project"):
    return Project.objects.create(
        name=f"{name_prefix} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={},
        config=[],
    )


def _make_span(project, name_prefix="Trace Annotation Span", span_id=None):
    trace = Trace.objects.create(
        project=project,
        name=f"{name_prefix} Trace",
        metadata={},
        input={"prompt": "hello"},
        output={"response": "world"},
    )
    return ObservationSpan.objects.create(
        id=span_id or f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name=f"{name_prefix} {uuid.uuid4().hex[:8]}",
        observation_type="llm",
        start_time=timezone.now(),
        end_time=timezone.now(),
        status="OK",
    )


def _make_other_workspace_span(organization, user):
    other_workspace = Workspace.objects.create(
        name=f"Other Trace Annotation Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        created_by=user,
    )
    other_project = _make_project(
        organization, other_workspace, name_prefix="Other Workspace Project"
    )
    other_span = _make_span(other_project, name_prefix="Other Workspace Span")
    return other_workspace, other_project, other_span


def _make_other_org_project():
    """A project in a second organization, with its own owner and workspace."""
    other_organization = Organization.objects.create(
        name=f"Other Collector Org {uuid.uuid4().hex[:8]}"
    )
    other_user = User.objects.create_user(
        email=f"other-collector-user-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Collector User",
        organization=other_organization,
        organization_role=OrganizationRoles.OWNER,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Org Collector Workspace {uuid.uuid4().hex[:8]}",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    return Project.no_workspace_objects.create(
        name=f"Other Org Collector Project {uuid.uuid4().hex[:8]}",
        organization=other_organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={},
        config=[],
    )


def _make_collector_span(project, span_id=None):
    """A span as the collector writes it: ClickHouse only, no Postgres row."""
    now = timezone.now()
    return CHSpan(
        id=span_id or uuid.uuid4().hex[:16],
        project_id=str(project.id),
        trace_id=uuid.uuid4().hex,
        parent_span_id="",
        name="collector span",
        observation_type="llm",
        operation_name="chat",
        start_time=now,
        end_time=now,
        latency_ms=0,
        model="",
        provider="",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=None,
        status="OK",
        status_message="",
        org_id=str(project.organization_id),
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input="{}",
        output="{}",
        tags="[]",
        span_events="[]",
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
    )


class _CollectorReader:
    """Stands in for ``get_reader()``: serves the given spans by id, only
    within the projects the read is scoped to. A span given later is the
    newer copy of its id, or the newer version of the same physical row.
    As in the real reader, a row whose newest version is deleted
    (``is_deleted``) is left out; its older live version never comes back."""

    def __init__(self, *spans):
        self._spans = list(spans)
        self.get_calls = []
        self.list_calls = []
        self.list_scopes = []
        self.newest_span_projects_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _copies(self, span_ids, project_ids):
        ids = {str(span_id) for span_id in span_ids}
        newest = {}
        for span in self._spans:
            if span.id not in ids:
                continue
            if project_ids is not None and span.project_id not in project_ids:
                continue
            row = (span.project_id, span.trace_id, span.id, span.start_time)
            newest.pop(row, None)
            newest[row] = span
        return [span for span in newest.values() if not span.is_deleted]

    def get(self, span_id, *, project_id=None, project_ids=None):
        self.get_calls.append(str(span_id))
        copies = self._copies([span_id], project_ids)
        return copies[-1] if copies else None

    def list_by_ids(
        self,
        span_ids,
        *,
        include_heavy=True,
        project_ids=None,
        dedup_via_limit_by=False,
    ):
        assert project_ids is not None, "span reads must be project scoped"
        self.list_calls.append(len(span_ids))
        self.list_scopes.append({str(project_id) for project_id in project_ids})
        return self._copies(span_ids, project_ids)

    def newest_span_projects(self, span_ids, project_ids):
        """``{span_id: project_id}`` of the copy ``get`` returns for each id."""
        assert project_ids is not None, "span reads must be project scoped"
        self.newest_span_projects_calls.append([str(s) for s in span_ids])
        return {
            str(span.id): str(span.project_id)
            for span in self._copies(span_ids, project_ids)
        }


class _UnscopedCollectorReader(_CollectorReader):
    """A ``_CollectorReader`` whose reads ignore their project scope: rows of
    any project, in any organization, come back."""

    def _copies(self, span_ids, project_ids):
        return super()._copies(span_ids, None)


class _FailingCollectorReader(_CollectorReader):
    """A ``_CollectorReader`` whose ``fail_on_call``-th ``list_by_ids`` read
    raises, as a trace store error would."""

    def __init__(self, *spans, fail_on_call):
        super().__init__(*spans)
        self.fail_on_call = fail_on_call

    def list_by_ids(self, span_ids, **kwargs):
        rows = super().list_by_ids(span_ids, **kwargs)
        if len(self.list_calls) == self.fail_on_call:
            raise RuntimeError("trace store unavailable")
        return rows


def _collector_record(span, label=None, note=None):
    record = {"observation_span_id": span.id}
    if label is not None:
        annotation = {"annotation_label_id": str(label.id), "value_float": 4}
        record["annotations"] = [annotation]
    if note is not None:
        record["notes"] = [{"text": note}]
    return record


def _response_result(response):
    return response.json().get("result", response.json())


def _create_label(
    *,
    name,
    organization,
    workspace,
    project=None,
    label_type=AnnotationTypeChoices.STAR.value,
    settings=None,
    deleted=False,
):
    label = AnnotationsLabels.no_workspace_objects.create(
        name=name,
        type=label_type,
        settings=settings or {"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )
    if deleted:
        label.delete()
    return label


@pytest.mark.django_db
class TestGetAnnotationLabelsAPI:
    def test_lists_current_workspace_labels_and_legacy_null_workspace_labels(
        self, auth_client, organization, workspace, user, project
    ):
        current_project_label = _create_label(
            name=f"Current Project Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            project=project,
        )
        legacy_null_workspace_label = _create_label(
            name=f"Legacy Null Workspace Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=None,
        )
        deleted_label = _create_label(
            name=f"Deleted Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            project=project,
            deleted=True,
        )

        other_workspace = Workspace.no_workspace_objects.create(
            name=f"Other Label Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_workspace_project = _make_project(
            organization,
            other_workspace,
            name_prefix="Other Label Workspace Project",
        )
        same_org_other_workspace_label = _create_label(
            name=f"Other Workspace Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=other_workspace,
            project=other_workspace_project,
        )

        other_organization = Organization.objects.create(
            name=f"Other Label Org {uuid.uuid4().hex[:8]}"
        )
        other_user = User.objects.create_user(
            email=f"other-label-user-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other Label User",
            organization=other_organization,
            organization_role=OrganizationRoles.OWNER,
        )
        other_org_workspace = Workspace.no_workspace_objects.create(
            name=f"Other Org Label Workspace {uuid.uuid4().hex[:8]}",
            organization=other_organization,
            is_default=True,
            is_active=True,
            created_by=other_user,
        )
        other_org_project = Project.no_workspace_objects.create(
            name=f"Other Org Label Project {uuid.uuid4().hex[:8]}",
            organization=other_organization,
            workspace=other_org_workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="experiment",
            metadata={},
            config=[],
        )
        other_org_label = _create_label(
            name=f"Other Org Label {uuid.uuid4().hex[:8]}",
            organization=other_organization,
            workspace=other_org_workspace,
            project=other_org_project,
        )

        response = auth_client.get(GET_ANNOTATION_LABELS_URL)

        assert response.status_code == status.HTTP_200_OK
        label_ids = {str(label["id"]) for label in _response_result(response)}
        assert str(current_project_label.id) in label_ids
        assert str(legacy_null_workspace_label.id) in label_ids
        assert str(deleted_label.id) not in label_ids
        assert str(same_org_other_workspace_label.id) not in label_ids
        assert str(other_org_label.id) not in label_ids

    def test_project_filter_uses_request_scoped_project(
        self, auth_client, organization, workspace, user, project
    ):
        project_label = _create_label(
            name=f"Scoped Project Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            project=project,
        )
        global_label = _create_label(
            name=f"Scoped Global Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )

        other_workspace = Workspace.no_workspace_objects.create(
            name=f"Other Project Filter Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_workspace_project = _make_project(
            organization,
            other_workspace,
            name_prefix="Other Project Filter Project",
        )
        other_workspace_label = _create_label(
            name=f"Other Project Filter Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=other_workspace,
            project=other_workspace_project,
        )

        response = auth_client.get(
            GET_ANNOTATION_LABELS_URL,
            data={"project_id": str(project.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        label_ids = {str(label["id"]) for label in _response_result(response)}
        assert str(project_label.id) in label_ids
        assert str(global_label.id) not in label_ids
        assert str(other_workspace_label.id) not in label_ids

        out_of_scope_response = auth_client.get(
            GET_ANNOTATION_LABELS_URL,
            data={"project_id": str(other_workspace_project.id)},
        )
        assert out_of_scope_response.status_code == status.HTTP_404_NOT_FOUND
        assert (
            other_workspace_project.name.encode() not in out_of_scope_response.content
        )

    def test_non_default_workspace_excludes_default_and_null_workspace_labels(
        self, api_client, organization, workspace, user, project
    ):
        default_label = _create_label(
            name=f"Default Workspace Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            project=project,
        )
        null_workspace_label = _create_label(
            name=f"Null Workspace Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=None,
        )
        non_default_workspace = Workspace.no_workspace_objects.create(
            name=f"Non Default Label Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        non_default_project = _make_project(
            organization,
            non_default_workspace,
            name_prefix="Non Default Label Project",
        )
        non_default_label = _create_label(
            name=f"Non Default Workspace Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=non_default_workspace,
            project=non_default_project,
        )

        api_client.force_authenticate(user=user)
        api_client.set_workspace(non_default_workspace)
        response = api_client.get(GET_ANNOTATION_LABELS_URL)

        assert response.status_code == status.HTTP_200_OK
        label_ids = {str(label["id"]) for label in _response_result(response)}
        assert str(non_default_label.id) in label_ids
        assert str(default_label.id) not in label_ids
        assert str(null_workspace_label.id) not in label_ids

    def test_rejects_legacy_project_id_alias(self, auth_client, project):
        response = auth_client.get(
            GET_ANNOTATION_LABELS_URL,
            data={"projectId": str(project.id)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "projectId" in str(response.data)

    def _member_without_workspace(self, organization):
        from accounts.models.organization_membership import OrganizationMembership
        from tfc.constants.levels import Level

        member = User.objects.create_user(
            email=f"no-seat-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="No Seat Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=member,
            organization=organization,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )
        return member

    def test_member_without_workspace_gets_no_labels(
        self, api_client, organization, workspace
    ):
        _create_label(
            name=f"Seat Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        _create_label(
            name=f"Seat Null Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=None,
        )
        member = self._member_without_workspace(organization)

        api_client.force_authenticate(user=member)
        response = api_client.get(GET_ANNOTATION_LABELS_URL)

        assert response.status_code == status.HTTP_200_OK
        assert list(_response_result(response)) == []

    def test_admin_without_workspace_gets_organization_labels(
        self, api_client, organization, workspace, user
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name=f"Admin Other Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        mine = _create_label(
            name=f"Admin Label A {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        theirs = _create_label(
            name=f"Admin Label B {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=other_workspace,
        )

        api_client.force_authenticate(user=user)
        response = api_client.get(GET_ANNOTATION_LABELS_URL)

        assert response.status_code == status.HTTP_200_OK
        label_ids = {str(label["id"]) for label in _response_result(response)}
        assert str(mine.id) in label_ids
        assert str(theirs.id) in label_ids


@pytest.mark.django_db
class TestTraceAnnotationAPI:
    def test_trace_annotation_crud_routes_return_405(self, auth_client):
        detail_url = f"{TRACE_ANNOTATION_URL}{uuid.uuid4()}/"

        responses = [
            auth_client.get(TRACE_ANNOTATION_URL),
            auth_client.post(TRACE_ANNOTATION_URL, {}, format="json"),
            auth_client.get(detail_url),
            auth_client.put(detail_url, {}, format="json"),
            auth_client.patch(detail_url, {}, format="json"),
            auth_client.delete(detail_url),
        ]

        for response in responses:
            assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
            assert "bulk-annotation" in response.data["detail"]
            assert "get_annotation_values" in response.data["detail"]

    def test_bulk_annotation_sets_score_workspace_and_values_are_readable(
        self, auth_client, user, organization, workspace, observation_span, star_label
    ):
        from tracer.tests._ch_seed import seed_ch_score

        response = auth_client.post(
            BULK_ANNOTATION_URL,
            {
                "records": [
                    {
                        "observation_span_id": observation_span.id,
                        "annotations": [
                            {
                                "annotation_label_id": str(star_label.id),
                                "value_float": 4,
                            }
                        ],
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["annotations_created"] == 1

        score = Score.objects.get(
            observation_span=observation_span,
            label=star_label,
            annotator=user,
            deleted=False,
        )
        assert score.organization == organization
        assert score.workspace == workspace
        assert score.value == {"rating": 4.0}

        seed_ch_score(score)

        values_response = auth_client.get(
            f"{TRACE_ANNOTATION_URL}get_annotation_values/",
            {"observation_span_id": observation_span.id},
        )

        assert values_response.status_code == status.HTTP_200_OK, values_response.data
        annotations = values_response.data["result"]["annotations"]
        assert len(annotations) == 1
        assert annotations[0]["id"] == str(score.id)
        assert annotations[0]["annotation_label_id"] == str(star_label.id)
        assert annotations[0]["annotation_value"] == 4.0

    def test_get_annotation_values_span_excludes_trace_level_scores(
        self, auth_client, user, organization, workspace, project, observation_span
    ):
        from tracer.tests._ch_seed import seed_ch_score
        from tracer.views.annotation import TraceAnnotationView

        trace_label = AnnotationsLabels.objects.create(
            name=f"Trace Score {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.NUMERIC.value,
            settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
            organization=organization,
            workspace=workspace,
            project=project,
        )
        span_label = AnnotationsLabels.objects.create(
            name=f"Span Score {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.NUMERIC.value,
            settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
            organization=organization,
            workspace=workspace,
            project=project,
        )
        trace_score = Score.objects.create(
            trace=observation_span.trace,
            observation_span=None,
            label=trace_label,
            annotator=user,
            source_type="trace",
            value={"value": 5.0},
            score_source="human",
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
        )
        span_score = Score.objects.create(
            trace=observation_span.trace,
            observation_span=observation_span,
            label=span_label,
            annotator=user,
            source_type="observation_span",
            value={"value": 7.0},
            score_source="human",
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
        )
        seed_ch_score(trace_score)
        seed_ch_score(span_score)

        with mock.patch.object(
            TraceAnnotationView,
            "_get_annotations_from_postgres",
            side_effect=TraceAnnotationView._get_annotations_from_postgres,
            autospec=True,
        ) as pg_spy:
            ch_response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {"observation_span_id": observation_span.id},
            )

        assert ch_response.status_code == status.HTTP_200_OK, ch_response.data
        pg_spy.assert_not_called()
        ch_annotations = ch_response.data["result"]["annotations"]
        assert [(a["id"], a["annotation_value"]) for a in ch_annotations] == [
            (str(span_score.id), 7.0)
        ]

        with mock.patch.object(
            TraceAnnotationView, "_get_annotations_from_clickhouse", return_value=[]
        ):
            pg_response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {"observation_span_id": observation_span.id},
            )

        assert pg_response.status_code == status.HTTP_200_OK, pg_response.data
        pg_annotations = pg_response.data["result"]["annotations"]
        assert [(a["id"], a["annotation_value"]) for a in pg_annotations] == [
            (str(span_score.id), 7.0)
        ]

    def test_get_annotation_values_trace_returns_root_span_scores_only(
        self, auth_client, user, organization, workspace, project, observation_span
    ):
        from tracer.tests._ch_seed import seed_ch_score
        from tracer.views.annotation import TraceAnnotationView

        root_span = observation_span
        child_span = ObservationSpan.objects.create(
            id=f"child_{uuid.uuid4().hex[:16]}",
            project=project,
            trace=root_span.trace,
            parent_span_id=root_span.id,
            name=f"Child Span {uuid.uuid4().hex[:8]}",
            observation_type="llm",
            start_time=timezone.now(),
            end_time=timezone.now(),
            status="OK",
        )
        score_label = AnnotationsLabels.objects.create(
            name=f"Root Only {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.NUMERIC.value,
            settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
            organization=organization,
            workspace=workspace,
            project=project,
        )
        legacy_label = AnnotationsLabels.objects.create(
            name=f"Legacy Root {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.NUMERIC.value,
            settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
            organization=organization,
            workspace=workspace,
            project=project,
        )
        child_score = Score.objects.create(
            trace=root_span.trace,
            observation_span=child_span,
            label=score_label,
            annotator=user,
            source_type="observation_span",
            value={"value": 3.0},
            score_source="human",
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
        )
        root_score = Score.objects.create(
            trace=root_span.trace,
            observation_span=root_span,
            label=score_label,
            annotator=user,
            source_type="observation_span",
            value={"value": 6.0},
            score_source="human",
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
        )
        legacy_root_score = Score.objects.create(
            trace=None,
            observation_span=root_span,
            label=legacy_label,
            annotator=user,
            source_type="observation_span",
            value={"value": 9.0},
            score_source="human",
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
        )
        seed_ch_score(child_score)
        seed_ch_score(root_score)
        seed_ch_score(legacy_root_score)

        expected = {
            (str(root_score.id), 6.0),
            (str(legacy_root_score.id), 9.0),
        }

        with mock.patch.object(
            TraceAnnotationView,
            "_get_annotations_from_postgres",
            side_effect=TraceAnnotationView._get_annotations_from_postgres,
            autospec=True,
        ) as pg_spy:
            ch_response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {"trace_id": str(root_span.trace_id)},
            )

        assert ch_response.status_code == status.HTTP_200_OK, ch_response.data
        pg_spy.assert_not_called()
        ch_annotations = ch_response.data["result"]["annotations"]
        assert {(a["id"], a["annotation_value"]) for a in ch_annotations} == expected

        with mock.patch.object(
            TraceAnnotationView, "_get_annotations_from_clickhouse", return_value=[]
        ):
            pg_response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {"trace_id": str(root_span.trace_id)},
            )

        assert pg_response.status_code == status.HTTP_200_OK, pg_response.data
        pg_annotations = pg_response.data["result"]["annotations"]
        assert {(a["id"], a["annotation_value"]) for a in pg_annotations} == expected

    def test_get_annotation_values_excludes_other_workspace_scores(
        self, auth_client, user, organization
    ):
        other_workspace, other_project, other_span = _make_other_workspace_span(
            organization, user
        )
        other_label = AnnotationsLabels.objects.create(
            name=f"Other Workspace Quality {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=organization,
            workspace=other_workspace,
            project=other_project,
        )
        Score.objects.create(
            observation_span=other_span,
            label=other_label,
            annotator=user,
            source_type="observation_span",
            value={"rating": 5.0},
            score_source="human",
            organization=organization,
            workspace=other_workspace,
        )

        response = auth_client.get(
            f"{TRACE_ANNOTATION_URL}get_annotation_values/",
            {"observation_span_id": other_span.id},
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["annotations"] == []
        assert response.data["result"]["notes"] == []

    def test_bulk_annotation_rejects_same_org_other_workspace_span(
        self, auth_client, user, organization, star_label
    ):
        _, _, other_span = _make_other_workspace_span(organization, user)

        # The span is outside this workspace, so the collector lookup runs too;
        # an empty trace store keeps the test off a real ClickHouse.
        with mock.patch(CH_READER_PATH, return_value=_CollectorReader()):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {
                    "records": [
                        {
                            "observation_span_id": other_span.id,
                            "annotations": [
                                {
                                    "annotation_label_id": str(star_label.id),
                                    "value_float": 4,
                                }
                            ],
                        }
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["annotations_created"] == 0
        assert result["errors_count"] == 1
        assert result["errors"][0]["error"] == "Span not found"
        assert not Score.objects.filter(observation_span=other_span).exists()

    def test_bulk_annotation_collector_only_span_saves_score_and_note(
        self, auth_client, user, organization, workspace, project, star_label
    ):
        span = _make_collector_span(project)

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span)):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(span, star_label, "reviewed")]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert (result["annotations_created"], result["notes_created"]) == (1, 1)
        assert result["errors_count"] == 0, result["errors"]
        assert not ObservationSpan.all_objects.filter(id=span.id).exists()
        score = Score.no_workspace_objects.get(
            observation_span_id=span.id,
            label=star_label,
            annotator=user,
            deleted=False,
        )
        assert score.value == {"rating": 4.0}
        assert score.tracer_project_id == project.id
        assert score.workspace == workspace
        assert str(score.trace_id) == str(uuid.UUID(span.trace_id))
        note = SpanNotes.objects.get(span_id=span.id, created_by_user=user)
        assert note.notes == "reviewed"
        assert note.organization_id == organization.id
        assert note.project_id == project.id

    def test_bulk_annotation_note_only_on_collector_only_span_is_saved_and_deduped(
        self, auth_client, user, organization, project
    ):
        span = _make_collector_span(project)
        payload = {"records": [_collector_record(span, note="reviewed")]}

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span)):
            first = auth_client.post(BULK_ANNOTATION_URL, payload, format="json")
            second = auth_client.post(BULK_ANNOTATION_URL, payload, format="json")

        assert first.status_code == status.HTTP_200_OK, first.data
        assert second.status_code == status.HTTP_200_OK, second.data
        first_result = first.data["result"]
        second_result = second.data["result"]
        assert (first_result["annotations_created"], first_result["notes_created"]) == (
            0,
            1,
        )
        assert first_result["errors_count"] == 0, first_result["errors"]
        assert second_result["notes_created"] == 0
        assert second_result["errors_count"] == 0, second_result["errors"]
        notes = list(SpanNotes.objects.filter(span_id=span.id, created_by_user=user))
        assert len(notes) == 1
        assert notes[0].organization_id == organization.id
        assert notes[0].project_id == project.id

    def test_bulk_annotation_collector_span_notes_isolated_across_organizations(
        self, auth_client, user, organization, project
    ):
        other_org = Organization.objects.create(
            name=f"Other Note Org {uuid.uuid4().hex[:8]}"
        )
        other_user = User.objects.create_user(
            email=f"other-note-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other Org User",
            organization=other_org,
            organization_role=OrganizationRoles.ADMIN,
        )
        OrganizationMembership.objects.create(
            organization=other_org,
            user=other_user,
            level=Level.ADMIN,
        )
        other_ws = Workspace.no_workspace_objects.create(
            name=f"Other Note Workspace {uuid.uuid4().hex[:8]}",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other_user,
        )
        other_project = Project.no_workspace_objects.create(
            name=f"Other Collector Project {uuid.uuid4().hex[:8]}",
            organization=other_org,
            workspace=other_ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="experiment",
            metadata={},
            config=[],
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)

        shared_span_id = str(uuid.uuid4())
        span_a = _make_collector_span(project, span_id=shared_span_id)
        span_b = _make_collector_span(other_project, span_id=shared_span_id)

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span_a)):
            resp_a = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(span_a, note="org-a collector note")]},
                format="json",
            )
        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span_b)):
            resp_b = other_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(span_b, note="org-b collector note")]},
                format="json",
            )

        assert resp_a.status_code == status.HTTP_200_OK, resp_a.data
        assert resp_b.status_code == status.HTTP_200_OK, resp_b.data
        assert resp_a.data["result"]["notes_created"] == 1
        assert resp_b.data["result"]["notes_created"] == 1

        import json

        read_a = auth_client.get(
            f"{TRACE_ANNOTATION_URL}get_annotation_values/",
            {
                "observation_span_id": shared_span_id,
                "annotators": json.dumps([str(user.id)]),
            },
        )
        read_b = other_client.get(
            f"{TRACE_ANNOTATION_URL}get_annotation_values/",
            {
                "observation_span_id": shared_span_id,
                "annotators": json.dumps([str(other_user.id)]),
            },
        )
        assert read_a.status_code == status.HTTP_200_OK, read_a.data
        assert read_b.status_code == status.HTTP_200_OK, read_b.data
        assert [n["notes"] for n in read_a.data["result"]["notes"]] == [
            "org-a collector note"
        ]
        assert [n["notes"] for n in read_b.data["result"]["notes"]] == [
            "org-b collector note"
        ]

    def test_bulk_annotation_repeat_on_collector_only_span_updates(
        self, auth_client, user, project, star_label
    ):
        span = _make_collector_span(project)
        payload = {"records": [_collector_record(span, star_label)]}

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span)):
            first = auth_client.post(BULK_ANNOTATION_URL, payload, format="json")
            second = auth_client.post(BULK_ANNOTATION_URL, payload, format="json")

        assert first.status_code == status.HTTP_200_OK, first.data
        assert second.status_code == status.HTTP_200_OK, second.data
        result = second.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (
            result["annotations_created"],
            result["annotations_updated"],
            result["notes_created"],
        ) == (0, 1, 0)
        assert (
            Score.no_workspace_objects.filter(
                observation_span_id=span.id, annotator=user, deleted=False
            ).count()
            == 1
        )

    def test_bulk_annotation_rejects_other_workspace_collector_span(
        self, auth_client, user, organization, star_label
    ):
        other_workspace = Workspace.objects.create(
            name=f"Other Collector Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            created_by=user,
        )
        other_project = _make_project(
            organization, other_workspace, name_prefix="Other Collector Project"
        )
        span = _make_collector_span(other_project)

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span)):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(span, star_label, "reviewed")]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 1
        assert result["errors"][0]["error"] == "Span not found"
        assert (result["annotations_created"], result["notes_created"]) == (0, 0)
        assert not Score.no_workspace_objects.filter(
            observation_span_id=span.id
        ).exists()
        assert not SpanNotes.objects.filter(span_id=span.id).exists()

    def test_bulk_annotation_rejects_other_org_collector_span(
        self, auth_client, project, star_label
    ):
        foreign = _make_collector_span(_make_other_org_project())
        own = _make_collector_span(project)
        records = [
            _collector_record(foreign, star_label, "reviewed"),
            _collector_record(own, star_label),
        ]
        reader = _CollectorReader(own, foreign)

        with mock.patch(CH_READER_PATH, return_value=reader):
            response = auth_client.post(
                BULK_ANNOTATION_URL, {"records": records}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        # The read is scoped to the caller's workspace, which here already
        # excludes the other organization's project, so this checks the
        # workspace scope rather than the organization filter. The view's own
        # re-check of a span the read returns anyway is covered by
        # test_bulk_annotation_refuses_other_org_span_the_read_returns.
        assert reader.list_scopes
        for scope in reader.list_scopes:
            assert str(project.id) in scope
            assert str(foreign.project_id) not in scope
        assert result["errors_count"] == 1
        assert result["errors"][0]["span_id"] == foreign.id
        assert result["errors"][0]["error"] == "Span not found"
        # The caller's own span in the same request is still saved.
        assert (result["annotations_created"], result["notes_created"]) == (1, 0)
        assert Score.no_workspace_objects.filter(
            observation_span_id=own.id, tracer_project_id=project.id
        ).exists()
        assert not Score.no_workspace_objects.filter(
            observation_span_id=foreign.id
        ).exists()
        assert not SpanNotes.objects.filter(span_id=foreign.id).exists()

    def test_bulk_annotation_refuses_other_org_span_the_read_returns(
        self, auth_client, project, star_label
    ):
        # The stand-in read ignores its project scope and returns the other
        # organization's span anyway, so the view's own check of the span's
        # project against the caller's organization is what refuses it.
        foreign = _make_collector_span(_make_other_org_project())
        own = _make_collector_span(project)
        reader = _UnscopedCollectorReader(own, foreign)
        records = [
            _collector_record(foreign, star_label),
            _collector_record(own, star_label),
        ]

        with mock.patch(CH_READER_PATH, return_value=reader):
            response = auth_client.post(
                BULK_ANNOTATION_URL, {"records": records}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert reader.list_calls == [2]
        assert result["errors_count"] == 1
        assert result["errors"][0]["span_id"] == foreign.id
        assert result["errors"][0]["error"] == "Span not found"
        assert result["annotations_created"] == 1
        assert not Score.no_workspace_objects.filter(
            observation_span_id=foreign.id
        ).exists()
        assert Score.no_workspace_objects.filter(
            observation_span_id=own.id, tracer_project_id=project.id
        ).exists()

    def test_bulk_annotation_trace_store_read_error_saves_nothing(
        self, auth_client, project, star_label
    ):
        # The first batch is read, then the next one fails: the spans of the
        # batch already read must not be saved either.
        spans = [_make_collector_span(project) for _ in range(2)]
        reader = _FailingCollectorReader(*spans, fail_on_call=2)
        records = [_collector_record(span, star_label) for span in spans]

        with (
            mock.patch("tracer.views.annotation._CH_TRACE_ID_BATCH", 1),
            mock.patch(CH_READER_PATH, return_value=reader),
        ):
            response = auth_client.post(
                BULK_ANNOTATION_URL, {"records": records}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert reader.list_calls == [1, 1]
        assert result["errors_count"] == 2
        assert {error["span_id"] for error in result["errors"]} == {
            span.id for span in spans
        }
        assert {error["error"] for error in result["errors"]} == {"Span not found"}
        assert (
            result["annotations_created"],
            result["annotations_updated"],
            result["notes_created"],
        ) == (0, 0, 0)
        assert not Score.no_workspace_objects.filter(
            observation_span_id__in=[span.id for span in spans]
        ).exists()

    def test_bulk_annotation_same_span_id_in_other_org_annotates_own_copy(
        self, auth_client, user, organization, project, star_label
    ):
        other_project = _make_other_org_project()
        own = _make_collector_span(project)
        foreign = _make_collector_span(other_project, span_id=own.id)
        # The other org's copy is given last, so the fake reader would treat it
        # as the newest: only the project scope of the read keeps it out.
        reader = _CollectorReader(own, foreign)

        with mock.patch(CH_READER_PATH, return_value=reader):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(own, star_label)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 1
        assert reader.newest_span_projects_calls == []
        score = Score.no_workspace_objects.get(
            observation_span_id=own.id, deleted=False
        )
        assert score.tracer_project_id == project.id
        assert score.organization == organization
        assert str(score.trace_id) == str(uuid.UUID(own.trace_id))
        assert not Score.no_workspace_objects.filter(
            organization=other_project.organization
        ).exists()

    def test_bulk_annotation_deleted_collector_span_is_not_found(
        self, auth_client, project, star_label
    ):
        live = _make_collector_span(project)
        reader = _CollectorReader(live, dataclasses.replace(live, is_deleted=1))

        with mock.patch(CH_READER_PATH, return_value=reader):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(live, star_label, "reviewed")]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 1
        assert result["errors"][0]["span_id"] == live.id
        assert result["errors"][0]["error"] == "Span not found"
        assert (
            result["annotations_created"],
            result["annotations_updated"],
            result["notes_created"],
        ) == (0, 0, 0)
        assert reader.get_calls == []
        assert not Score.no_workspace_objects.filter(
            observation_span_id=live.id
        ).exists()
        assert not SpanNotes.objects.filter(span_id=live.id).exists()

    def test_bulk_annotation_resolves_collector_spans_in_one_read(
        self, auth_client, user, project, star_label
    ):
        spans = [_make_collector_span(project) for _ in range(3)]
        reader = _CollectorReader(*spans)
        records = [_collector_record(span, star_label) for span in spans]
        missing_id = uuid.uuid4().hex[:16]
        records.append(
            {"observation_span_id": missing_id, "notes": [{"text": "reviewed"}]}
        )

        with mock.patch(CH_READER_PATH, return_value=reader) as get_reader:
            response = auth_client.post(
                BULK_ANNOTATION_URL, {"records": records}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["annotations_created"] == 3
        assert result["errors_count"] == 1
        assert result["errors"][0]["span_id"] == missing_id
        assert result["errors"][0]["error"] == "Span not found"
        assert get_reader.call_count == 1
        assert reader.list_calls == [4]
        assert reader.get_calls == []
        for span in spans:
            assert Score.no_workspace_objects.filter(
                observation_span_id=span.id, annotator=user, deleted=False
            ).exists()

    def test_bulk_annotation_chunks_collector_span_reads(
        self, auth_client, project, star_label
    ):
        spans = [_make_collector_span(project) for _ in range(3)]
        reader = _CollectorReader(*spans)
        records = [_collector_record(span, star_label) for span in spans]

        with (
            mock.patch("tracer.views.annotation._CH_TRACE_ID_BATCH", 2),
            mock.patch(CH_READER_PATH, return_value=reader) as get_reader,
        ):
            response = auth_client.post(
                BULK_ANNOTATION_URL, {"records": records}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 3
        assert get_reader.call_count == 1
        assert reader.list_calls == [2, 1]

    def test_bulk_annotation_collector_span_in_two_projects_uses_newest(
        self, auth_client, user, organization, workspace, project, star_label
    ):
        other_project = _make_project(
            organization, workspace, name_prefix="Older Copy Project"
        )
        older = _make_collector_span(other_project)
        newer = _make_collector_span(project, span_id=older.id)
        reader = _CollectorReader(older, newer)

        with mock.patch(CH_READER_PATH, return_value=reader):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(newer, star_label)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 1
        assert reader.newest_span_projects_calls == [[newer.id]]
        assert reader.get_calls == []
        score = Score.no_workspace_objects.get(
            observation_span_id=newer.id, annotator=user, deleted=False
        )
        assert score.tracer_project_id == project.id
        assert str(score.trace_id) == str(uuid.UUID(newer.trace_id))

    def test_bulk_annotation_collector_span_newer_copy_in_other_project(
        self, auth_client, user, organization, workspace, project
    ):
        other_project = _make_project(
            organization, workspace, name_prefix="Newer Copy Project"
        )
        label = _create_label(
            name=f"Newer Copy Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            project=other_project,
        )
        older = _make_collector_span(project)
        newer = _make_collector_span(other_project, span_id=older.id)
        reader = _CollectorReader(older, newer)

        with mock.patch(CH_READER_PATH, return_value=reader):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(newer, label)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 1
        assert len(reader.newest_span_projects_calls) == 1
        assert reader.get_calls == []
        score = Score.no_workspace_objects.get(
            observation_span_id=newer.id, annotator=user, deleted=False
        )
        assert score.tracer_project_id == other_project.id
        assert str(score.trace_id) == str(uuid.UUID(newer.trace_id))

    def _annotate_copy(self, auth_client, copy, label, rating):
        record = _collector_record(copy, label)
        record["annotations"][0]["value_float"] = rating
        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(copy)):
            return auth_client.post(
                BULK_ANNOTATION_URL, {"records": [record]}, format="json"
            )

    def test_bulk_annotation_scores_each_project_copy_of_a_span_separately(
        self, auth_client, user, organization, workspace, project
    ):
        other_project = _make_project(
            organization, workspace, name_prefix="Second Copy Project"
        )
        label = _create_label(
            name=f"Per Copy Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        copy_a = _make_collector_span(project)
        copy_b = _make_collector_span(other_project, span_id=copy_a.id)

        first = self._annotate_copy(auth_client, copy_a, label, 4)
        second = self._annotate_copy(auth_client, copy_b, label, 2)

        assert first.status_code == status.HTTP_200_OK, first.data
        assert second.status_code == status.HTTP_200_OK, second.data
        result = second.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["annotations_updated"]) == (1, 0)
        scores = Score.no_workspace_objects.filter(
            observation_span_id=copy_a.id, label=label, annotator=user, deleted=False
        )
        by_project = {score.tracer_project_id: score.value for score in scores}
        # A's score is untouched; B's copy got its own.
        assert by_project == {
            project.id: {"rating": 4.0},
            other_project.id: {"rating": 2.0},
        }

    def test_bulk_annotation_reannotating_the_same_copy_updates_one_score(
        self, auth_client, user, organization, workspace, project
    ):
        label = _create_label(
            name=f"Same Copy Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        copy = _make_collector_span(project)

        self._annotate_copy(auth_client, copy, label, 4)
        again = self._annotate_copy(auth_client, copy, label, 2)

        assert again.status_code == status.HTTP_200_OK, again.data
        result = again.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["annotations_updated"]) == (0, 1)
        score = Score.no_workspace_objects.get(
            observation_span_id=copy.id, label=label, annotator=user, deleted=False
        )
        assert score.value == {"rating": 2.0}
        assert score.tracer_project_id == project.id

    def _annotate_relational_span(self, auth_client, span, label, rating):
        record = _collector_record(span, label)
        record["annotations"][0]["value_float"] = rating
        return auth_client.post(
            BULK_ANNOTATION_URL, {"records": [record]}, format="json"
        )

    def test_bulk_annotation_scores_relational_span_apart_from_other_copy(
        self, auth_client, user, organization, workspace, project
    ):
        other_project = _make_project(
            organization, workspace, name_prefix="Collector Copy Project"
        )
        label = _create_label(
            name=f"Relational Copy Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        copy = _make_collector_span(other_project)
        first = self._annotate_copy(auth_client, copy, label, 4)
        # The same span id then gets a relational row in another project.
        span = _make_span(project, span_id=copy.id)

        second = self._annotate_relational_span(auth_client, span, label, 2)

        assert first.status_code == status.HTTP_200_OK, first.data
        assert first.data["result"]["annotations_created"] == 1
        assert second.status_code == status.HTTP_200_OK, second.data
        result = second.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["annotations_updated"]) == (1, 0)
        scores = Score.no_workspace_objects.filter(
            observation_span_id=span.id, label=label, annotator=user, deleted=False
        )
        by_project = {score.tracer_project_id: score.value for score in scores}
        # The collector copy's score is untouched; the relational span got its own.
        assert by_project == {
            other_project.id: {"rating": 4.0},
            project.id: {"rating": 2.0},
        }

    def test_bulk_annotation_reannotating_a_relational_span_updates_one_score(
        self, auth_client, user, organization, workspace, project
    ):
        label = _create_label(
            name=f"Same Relational Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        span = _make_span(project)

        self._annotate_relational_span(auth_client, span, label, 4)
        again = self._annotate_relational_span(auth_client, span, label, 2)

        assert again.status_code == status.HTTP_200_OK, again.data
        result = again.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["annotations_updated"]) == (0, 1)
        score = Score.no_workspace_objects.get(
            observation_span_id=span.id, label=label, annotator=user, deleted=False
        )
        assert score.value == {"rating": 2.0}
        assert score.tracer_project_id == project.id

    def test_bulk_annotation_updates_a_relational_spans_score_with_no_project(
        self, auth_client, user, organization, workspace, project
    ):
        label = _create_label(
            name=f"Unstamped Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        span = _make_span(project)
        # Written before scores recorded their project.
        unstamped = Score.no_workspace_objects.create(
            source_type="observation_span",
            observation_span_id=span.id,
            label=label,
            value={"rating": 1.0},
            score_source="human",
            annotator=user,
            organization=organization,
            workspace=workspace,
        )

        response = self._annotate_relational_span(auth_client, span, label, 2)

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert (result["annotations_created"], result["annotations_updated"]) == (0, 1)
        score = Score.no_workspace_objects.get(
            observation_span_id=span.id, label=label, annotator=user, deleted=False
        )
        assert score.pk == unstamped.pk
        assert score.value == {"rating": 2.0}

    def test_bulk_annotation_default_queue_attaches_only_the_annotated_copy(
        self, auth_client, user, organization, workspace, project
    ):
        other_project = _make_project(
            organization, workspace, name_prefix="Queued Copy Project"
        )
        label = _create_label(
            name=f"Queued Copy Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        copy_a = _make_collector_span(project)
        copy_b = _make_collector_span(other_project, span_id=copy_a.id)
        first = self._annotate_copy(auth_client, copy_a, label, 4)
        # Only the second copy's project has a default queue with the label.
        queue = AnnotationQueue.objects.create(
            name=f"Default Copy Queue {uuid.uuid4().hex[:8]}",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            is_default=True,
            organization=organization,
            workspace=workspace,
            project=other_project,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue, label=label, order=0, required=False
        )

        second = self._annotate_copy(auth_client, copy_b, label, 2)

        assert first.status_code == status.HTTP_200_OK, first.data
        assert second.status_code == status.HTTP_200_OK, second.data
        result = second.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 1
        item = QueueItem.no_workspace_objects.get(
            queue=queue, observation_span_id=copy_b.id, deleted=False
        )
        scores = Score.no_workspace_objects.filter(
            observation_span_id=copy_a.id, label=label, annotator=user, deleted=False
        )
        by_project = {score.tracer_project_id: score.queue_item_id for score in scores}
        # B's score is on B's queue item; A's score stays off it.
        assert by_project == {project.id: None, other_project.id: item.id}

    def test_bulk_annotation_picks_the_newest_row_of_a_span_in_one_project(
        self, auth_client, project, star_label
    ):
        older_trace = "f" * 32
        newer_trace = "0" * 31 + "1"
        now = timezone.now()
        older = dataclasses.replace(
            _make_collector_span(project), trace_id=older_trace, created_at=now
        )
        newer = dataclasses.replace(
            older, trace_id=newer_trace, created_at=now + timedelta(minutes=1)
        )
        reader = _CollectorReader(older, newer)

        with mock.patch(CH_READER_PATH, return_value=reader):
            response = auth_client.post(
                BULK_ANNOTATION_URL,
                {"records": [_collector_record(older, star_label)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        score = Score.no_workspace_objects.get(
            observation_span_id=older.id, deleted=False
        )
        # The older row has the higher trace id; the newest version still wins.
        assert str(score.trace_id) == str(uuid.UUID(newer_trace))

    def test_bulk_annotation_chunks_newest_copy_reads(
        self, auth_client, organization, workspace, project, star_label
    ):
        other_project = _make_project(
            organization, workspace, name_prefix="Older Copy Project"
        )
        older = [_make_collector_span(other_project) for _ in range(3)]
        newer = [_make_collector_span(project, span_id=span.id) for span in older]
        reader = _CollectorReader(*older, *newer)
        records = [_collector_record(span, star_label) for span in newer]

        with (
            mock.patch("tracer.views.annotation._CH_TRACE_ID_BATCH", 2),
            mock.patch(CH_READER_PATH, return_value=reader) as get_reader,
        ):
            response = auth_client.post(
                BULK_ANNOTATION_URL, {"records": records}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 3
        assert get_reader.call_count == 1
        assert reader.list_calls == [2, 1]
        assert [len(ids) for ids in reader.newest_span_projects_calls] == [2, 1]
        assert reader.get_calls == []

    def test_bulk_annotation_reports_project_cap_for_collector_spans(
        self, auth_client, user, organization, workspace, project
    ):
        _make_project(organization, workspace, name_prefix="Second Project")
        postgres_span = _make_span(project)
        collector_span = _make_collector_span(project)
        reader = _CollectorReader(collector_span)
        records = [
            _collector_record(postgres_span, note="reviewed"),
            _collector_record(collector_span, note="reviewed"),
        ]

        with (
            mock.patch(
                "model_hub.utils.annotation_queue_helpers._MAX_SOURCE_SCOPE_PROJECTS",
                1,
            ),
            mock.patch(CH_READER_PATH, return_value=reader) as get_reader,
        ):
            response = auth_client.post(
                BULK_ANNOTATION_URL, {"records": records}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["notes_created"] == 1
        assert result["errors_count"] == 1
        assert result["errors"][0]["span_id"] == collector_span.id
        assert result["errors"][0]["error"] == (
            "Span not found: this workspace has too many projects to look up"
            " spans recorded only by the collector"
        )
        assert get_reader.call_count == 0
        assert reader.list_calls == []
        assert SpanNotes.objects.filter(
            span_id=postgres_span.id, created_by_user=user, notes="reviewed"
        ).exists()
        assert not SpanNotes.objects.filter(span_id=collector_span.id).exists()

    def _relational_span_with_other_copy_score(self, user, organization, workspace):
        """A relational span in a new project with a default queue for a label,
        and an SDK score on another project's collector copy of the same span
        id: on no queue item, by another annotator, same organization."""
        project = _make_project(organization, workspace, name_prefix="Queued Project")
        label = _create_label(
            name=f"Relational Copy Label {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        span = _make_span(project)
        queue = AnnotationQueue.objects.create(
            name=f"Default Relational Queue {uuid.uuid4().hex[:8]}",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            is_default=True,
            organization=organization,
            workspace=workspace,
            project=project,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue, label=label, order=0, required=False
        )
        other_project = _make_project(
            organization, workspace, name_prefix="Collector Copy Project"
        )
        annotator = User.objects.create_user(
            email=f"sdk-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="SDK annotator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        other_copy_score = Score.no_workspace_objects.create(
            source_type="observation_span",
            observation_span_id=span.id,
            label=label,
            value={"rating": 1.0},
            score_source="human",
            annotator=annotator,
            organization=organization,
            workspace=workspace,
            tracer_project_id=other_project.id,
        )
        return span, label, queue, other_copy_score

    def _assert_only_own_score_attached(self, user, span, queue, other_copy_score):
        item = QueueItem.no_workspace_objects.get(
            queue=queue, observation_span_id=span.id, deleted=False
        )
        own = Score.no_workspace_objects.get(
            observation_span_id=span.id, annotator=user, deleted=False
        )
        assert own.queue_item_id == item.id
        other_copy_score.refresh_from_db()
        assert other_copy_score.queue_item_id is None

    def test_bulk_annotation_relational_span_attaches_only_its_projects_scores(
        self, auth_client, user, organization, workspace
    ):
        span, label, queue, other_copy_score = (
            self._relational_span_with_other_copy_score(user, organization, workspace)
        )

        response = auth_client.post(
            BULK_ANNOTATION_URL,
            {"records": [_collector_record(span, label)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["errors_count"] == 0, result["errors"]
        assert result["annotations_created"] == 1
        self._assert_only_own_score_attached(user, span, queue, other_copy_score)

    def test_add_annotations_attaches_only_its_projects_scores(
        self, auth_client, user, organization, workspace
    ):
        span, label, queue, other_copy_score = (
            self._relational_span_with_other_copy_score(user, organization, workspace)
        )

        response = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": span.id,
                "annotation_values": {str(label.id): 4},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["success_labels"] == [str(label.id)]
        self._assert_only_own_score_attached(user, span, queue, other_copy_score)

    def test_add_annotations_empty_notes_deletes_span_note(
        self, auth_client, user, organization, workspace
    ):
        import json

        span, label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )

        first = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": span.id,
                "annotation_values": {str(label.id): 4},
                "notes": "hello",
            },
            format="json",
        )
        assert first.status_code == status.HTTP_200_OK, first.data

        cleared = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": span.id,
                "annotation_values": {str(label.id): 4},
                "notes": "",
            },
            format="json",
        )
        assert cleared.status_code == status.HTTP_200_OK, cleared.data

        read = auth_client.get(
            f"{TRACE_ANNOTATION_URL}get_annotation_values/",
            {
                "observation_span_id": span.id,
                "annotators": json.dumps([str(user.id)]),
                "exclude_annotators": "[]",
            },
        )
        assert read.status_code == status.HTTP_200_OK, read.data
        assert read.data["result"]["notes"] == []

    def test_get_annotation_values_filters_notes_by_annotators(
        self, auth_client, user, organization, workspace
    ):
        import json
        import uuid

        span, label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        created = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": span.id,
                "annotation_values": {str(label.id): 5},
                "notes": "A private note",
            },
            format="json",
        )
        assert created.status_code == status.HTTP_200_OK, created.data

        other_annotator_id = str(uuid.uuid4())
        other_read = auth_client.get(
            f"{TRACE_ANNOTATION_URL}get_annotation_values/",
            {
                "observation_span_id": span.id,
                "annotators": json.dumps([other_annotator_id]),
                "exclude_annotators": "[]",
            },
        )
        assert other_read.status_code == status.HTTP_200_OK, other_read.data
        assert other_read.data["result"]["notes"] == []

        own_read = auth_client.get(
            f"{TRACE_ANNOTATION_URL}get_annotation_values/",
            {
                "observation_span_id": span.id,
                "annotators": json.dumps([str(user.id)]),
                "exclude_annotators": "[]",
            },
        )
        assert own_read.status_code == status.HTTP_200_OK, own_read.data
        assert len(own_read.data["result"]["notes"]) == 1
        assert own_read.data["result"]["notes"][0]["notes"] == "A private note"

    def test_current_per_label_annotator_keeps_newest_and_preserves_anonymous(self):
        from tracer.views.annotation import _current_per_label_annotator

        rows = [
            {
                "id": "newest",
                "annotation_label_id": "lbl-1",
                "annotator_id": "user-1",
                "annotation_value": 7,
            },
            {
                "id": "older",
                "annotation_label_id": "lbl-1",
                "annotator_id": "user-1",
                "annotation_value": 2,
            },
            {
                "id": "anon-1",
                "annotation_label_id": "lbl-1",
                "annotator_id": None,
                "annotation_value": 3,
            },
            {
                "id": "anon-2",
                "annotation_label_id": "lbl-1",
                "annotator_id": None,
                "annotation_value": 4,
            },
        ]
        result = _current_per_label_annotator(rows)
        assert [row["id"] for row in result] == ["newest", "anon-1", "anon-2"]

    def test_get_annotation_values_deduplicates_by_updated_at_per_label_annotator(
        self, auth_client, user, organization, workspace
    ):
        import json

        from model_hub.models.choices import QueueItemStatus

        span, label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        queue_a = AnnotationQueue.objects.create(
            name=f"Queue A {uuid.uuid4().hex[:6]}",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            organization=organization,
            workspace=workspace,
            project=span.project,
            created_by=user,
        )
        queue_b = AnnotationQueue.objects.create(
            name=f"Queue B {uuid.uuid4().hex[:6]}",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            organization=organization,
            workspace=workspace,
            project=span.project,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue_a, label=label, order=0, required=False
        )
        AnnotationQueueLabel.objects.create(
            queue=queue_b, label=label, order=0, required=False
        )
        item_a = QueueItem.objects.create(
            queue=queue_a,
            source_type="observation_span",
            observation_span=span,
            organization=organization,
            workspace=workspace,
            project=span.project,
            status=QueueItemStatus.PENDING.value,
        )
        item_b = QueueItem.objects.create(
            queue=queue_b,
            source_type="observation_span",
            observation_span=span,
            organization=organization,
            workspace=workspace,
            project=span.project,
            status=QueueItemStatus.PENDING.value,
        )
        now = timezone.now()
        score_a = Score.objects.create(
            organization=organization,
            workspace=workspace,
            observation_span=span,
            tracer_project_id=span.project_id,
            label=label,
            annotator=user,
            source_type="observation_span",
            score_source="human",
            queue_item=item_a,
            value={"rating": 7},
        )
        score_b = Score.objects.create(
            organization=organization,
            workspace=workspace,
            observation_span=span,
            tracer_project_id=span.project_id,
            label=label,
            annotator=user,
            source_type="observation_span",
            score_source="human",
            queue_item=item_b,
            value={"rating": 5},
        )
        # score_a was created earlier than score_b, but updated more recently.
        Score.objects.filter(pk=score_a.pk).update(
            created_at=now - timedelta(minutes=10),
            updated_at=now,
        )
        Score.objects.filter(pk=score_b.pk).update(
            created_at=now - timedelta(minutes=5),
            updated_at=now - timedelta(minutes=2),
        )

        with mock.patch(
            "tracer.views.annotation.TraceAnnotationView."
            "_get_annotations_from_clickhouse",
            return_value=[],
        ):
            response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {
                    "observation_span_id": span.id,
                    "annotators": json.dumps([str(user.id)]),
                    "exclude_annotators": "[]",
                },
            )
        assert response.status_code == status.HTTP_200_OK, response.data
        anns = response.data["result"]["annotations"]
        assert len(anns) == 1
        assert anns[0]["id"] == str(score_a.id)
        assert anns[0]["annotation_value"] == 7

    def test_get_annotation_values_reads_own_span_answers_from_postgres(
        self, auth_client, user, organization, workspace
    ):
        import json

        span, label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        saved = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": span.id,
                "annotation_values": {str(label.id): 5},
                "notes": "Fresh note",
            },
            format="json",
        )
        assert saved.status_code == status.HTTP_200_OK, saved.data

        stale_ch = [
            {
                "id": "stale",
                "annotation_label_id": str(label.id),
                "annotation_label_name": label.name,
                "annotation_value": 1,
                "annotator": user.email,
                "annotator_id": str(user.id),
                "updated_at": None,
                "annotation_type": label.type,
                "settings": label.settings,
            }
        ]
        with mock.patch(
            "tracer.views.annotation.TraceAnnotationView."
            "_get_annotations_from_clickhouse",
            return_value=stale_ch,
        ) as ch_mock:
            response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {
                    "observation_span_id": span.id,
                    "annotators": json.dumps([str(user.id)]),
                    "exclude_annotators": "[]",
                },
            )
        assert response.status_code == status.HTTP_200_OK, response.data
        ch_mock.assert_not_called()
        anns = response.data["result"]["annotations"]
        assert len(anns) == 1
        assert anns[0]["annotation_value"] == 5

    def test_get_annotation_values_keeps_clickhouse_for_other_annotators_and_traces(
        self, auth_client, user, organization, workspace
    ):
        import json

        span, label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        ch_rows = [
            {
                "id": "ch-row",
                "annotation_label_id": str(label.id),
                "annotation_label_name": label.name,
                "annotation_value": 4,
                "annotator": user.email,
                "annotator_id": str(user.id),
                "updated_at": None,
                "annotation_type": label.type,
                "settings": label.settings,
            }
        ]
        with mock.patch(
            "tracer.views.annotation.TraceAnnotationView."
            "_get_annotations_from_clickhouse",
            return_value=ch_rows,
        ) as ch_mock:
            other_resp = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {
                    "observation_span_id": span.id,
                    "annotators": json.dumps([str(uuid.uuid4())]),
                    "exclude_annotators": "[]",
                },
            )
            assert other_resp.status_code == status.HTTP_200_OK
            assert ch_mock.call_count == 1

            trace_resp = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {
                    "trace_id": str(span.trace_id),
                    "annotators": json.dumps([str(user.id)]),
                    "exclude_annotators": "[]",
                },
            )
            assert trace_resp.status_code == status.HTTP_200_OK
            assert ch_mock.call_count == 2

    def test_build_annotation_score_query_uses_indexed_span_predicates(
        self, organization, workspace
    ):
        from tracer.views.annotation import _build_annotation_score_query

        span_built = _build_annotation_score_query(
            organization_id=str(organization.id),
            workspace=workspace,
            observation_span_id="span-123",
        )
        assert span_built is not None
        span_sql, span_params = span_built
        assert "FROM model_hub_score FINAL" in span_sql
        assert "observation_span_id = %(span_id)s" in span_sql
        assert "ORDER BY updated_at DESC, created_at DESC" in span_sql
        assert span_params["span_id"] == "span-123"

        trace_built = _build_annotation_score_query(
            organization_id=str(organization.id),
            workspace=workspace,
            observation_span_id=None,
            root_span_ids=("root-1", "root-2"),
        )
        assert trace_built is not None
        trace_sql, trace_params = trace_built
        assert "observation_span_id IN %(root_span_ids)s" in trace_sql
        assert trace_params["root_span_ids"] == ("root-1", "root-2")

        empty_built = _build_annotation_score_query(
            organization_id=str(organization.id),
            workspace=workspace,
            observation_span_id=None,
        )
        assert empty_built is None

    def test_get_annotation_values_ch_read_uses_skip_indexes_and_cap(
        self, auth_client, user, organization, workspace
    ):
        from tracer.services.clickhouse.query_service import AnalyticsQueryService
        from tracer.views.annotation import (
            _ANNOTATION_POINT_READ_SETTINGS,
            _ANNOTATION_READ_CAP_MS,
        )

        span, _label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        with mock.patch.object(
            AnalyticsQueryService,
            "execute_ch_query",
            return_value=mock.Mock(data=[]),
        ) as exec_mock:
            response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {
                    "observation_span_id": span.id,
                    "annotators": "[]",
                    "exclude_annotators": "[]",
                },
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert exec_mock.call_count == 1
        kwargs = exec_mock.call_args.kwargs
        assert kwargs["timeout_ms"] is None
        assert kwargs["settings"] == _ANNOTATION_POINT_READ_SETTINGS
        assert kwargs["settings"]["use_skip_indexes_if_final"] == 1
        assert kwargs["settings"]["optimize_move_to_prewhere_if_final"] == 0
        assert kwargs["server_execution_cap_ms"] == _ANNOTATION_READ_CAP_MS

    @pytest.mark.parametrize(
        "exc_kind",
        ["read_deadline", "network_error", "socket_timeout"],
    )
    def test_get_annotation_values_falls_back_to_pg_on_transient_ch_error(
        self, auth_client, user, organization, workspace, exc_kind
    ):
        from clickhouse_driver.errors import NetworkError, SocketTimeoutError

        from tracer.services.clickhouse.query_service import AnalyticsQueryService
        from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

        exc_map = {
            "read_deadline": ReadDeadlineExceeded("cap exceeded"),
            "network_error": NetworkError("connection lost"),
            "socket_timeout": SocketTimeoutError("socket timeout"),
        }
        span, label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        saved = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": span.id,
                "annotation_values": {str(label.id): 5},
                "notes": "Fallback note",
            },
            format="json",
        )
        assert saved.status_code == status.HTTP_200_OK, saved.data

        with mock.patch.object(
            AnalyticsQueryService,
            "execute_ch_query",
            side_effect=exc_map[exc_kind],
        ):
            response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {
                    "observation_span_id": span.id,
                    "annotators": "[]",
                    "exclude_annotators": "[]",
                },
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        anns = response.data["result"]["annotations"]
        assert len(anns) == 1
        assert anns[0]["annotation_value"] == 5

    def test_get_annotation_values_ch_server_error_is_not_masked(
        self, auth_client, user, organization, workspace
    ):
        from clickhouse_driver.errors import ErrorCodes, ServerException

        from tracer.services.clickhouse.query_service import AnalyticsQueryService

        span, _label, _, _ = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        with (
            mock.patch.object(
                AnalyticsQueryService,
                "execute_ch_query",
                side_effect=ServerException(
                    "missing table", code=ErrorCodes.UNKNOWN_TABLE
                ),
            ),
            mock.patch(
                "tracer.views.annotation.TraceAnnotationView."
                "_get_annotations_from_postgres",
            ) as pg_mock,
        ):
            response = auth_client.get(
                f"{TRACE_ANNOTATION_URL}get_annotation_values/",
                {
                    "observation_span_id": span.id,
                    "annotators": "[]",
                    "exclude_annotators": "[]",
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        pg_mock.assert_not_called()

    def test_add_annotations_attaches_older_scores_of_its_project(
        self, auth_client, user, organization, workspace
    ):
        span, label, queue, older_score = self._relational_span_with_other_copy_score(
            user, organization, workspace
        )
        older_score.tracer_project_id = span.project_id
        older_score.save(update_fields=["tracer_project_id"])

        response = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": span.id,
                "annotation_values": {str(label.id): 4},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        item = QueueItem.no_workspace_objects.get(
            queue=queue, observation_span_id=span.id, deleted=False
        )
        older_score.refresh_from_db()
        assert older_score.queue_item_id == item.id


ADD_ANNOTATIONS_URL = "/tracer/observation-span/add_annotations/"


class _CollectorTraceReader(_CollectorReader):
    """A ``_CollectorReader`` that also serves a trace's parentless spans."""

    def roots_by_trace_ids(
        self, trace_ids, *, include_heavy=True, dedup_via_limit_by=False, project_id
    ):
        assert project_id is not None, "root reads must be project scoped"
        wanted = {uuid.UUID(str(trace_id)) for trace_id in trace_ids}
        return [
            span
            for span in self._spans
            if uuid.UUID(span.trace_id) in wanted
            and span.project_id == str(project_id)
            and not span.parent_span_id
        ]


def _make_run(project, name="Run"):
    from tracer.models.project_version import ProjectVersion

    return ProjectVersion.objects.create(
        project=project, name=f"{name} {uuid.uuid4().hex[:8]}", version="v1"
    )


@pytest.mark.django_db
class TestAddAnnotationsCollectorSpans:
    def _post(self, auth_client, payload):
        return auth_client.post(ADD_ANNOTATIONS_URL, payload, format="json")

    def _live_scores(self, span_id):
        return Score.no_workspace_objects.filter(
            observation_span_id=span_id, deleted=False
        )

    def test_add_annotations_collector_only_span_saves_score(
        self, auth_client, user, project, star_label
    ):
        from model_hub.models.annotation_queues import QueueItemNote

        span = _make_collector_span(project)

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span)):
            response = self._post(
                auth_client,
                {
                    "observation_span_id": span.id,
                    "project_id": str(project.id),
                    "annotation_values": {str(star_label.id): 4},
                    "notes": "reviewed",
                },
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        result = response.data["result"]
        assert result["success_labels"] == [str(star_label.id)]
        assert result["failed_labels"] == []
        score = self._live_scores(span.id).get(annotator=user)
        assert score.label_id == star_label.id
        assert score.tracer_project_id == project.id
        assert str(score.trace_id) == str(uuid.UUID(span.trace_id))
        assert score.queue_item_id is not None
        assert QueueItemNote.no_workspace_objects.filter(
            queue_item_id=score.queue_item_id,
            annotator=user,
            notes="reviewed",
            deleted=False,
        ).exists()
        assert not ObservationSpan.all_objects.filter(id=span.id).exists()
        assert not SpanNotes.objects.filter(span_id=span.id).exists()

    def test_add_annotations_collector_span_repeat_updates(
        self, auth_client, user, project, star_label
    ):
        span = _make_collector_span(project)

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(span)):
            for value in (2, 5):
                response = self._post(
                    auth_client,
                    {
                        "observation_span_id": span.id,
                        "annotation_values": {str(star_label.id): value},
                    },
                )
                assert response.status_code == status.HTTP_200_OK, response.data

        scores = self._live_scores(span.id).filter(annotator=user)
        assert scores.count() == 1
        assert scores.get().value == {"rating": 5.0}

    def test_add_annotations_collector_span_updates_run_annotations(
        self, auth_client, organization, workspace, project, star_label
    ):
        own_run = _make_run(project)
        other_org_run = _make_run(_make_other_org_project())
        other_project_run = _make_run(_make_project(organization, workspace))
        spans = [
            dataclasses.replace(
                _make_collector_span(project), project_version_id=str(run.id)
            )
            for run in (own_run, other_org_run, other_project_run)
        ]

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(*spans)):
            for span in spans:
                response = self._post(
                    auth_client,
                    {
                        "observation_span_id": span.id,
                        "annotation_values": {str(star_label.id): 3},
                    },
                )
                assert response.status_code == status.HTTP_200_OK, response.data
                assert response.data["result"]["success_labels"] == [str(star_label.id)]

        for run in (own_run, other_org_run, other_project_run):
            run.refresh_from_db()
        assert own_run.annotations is not None
        assert list(own_run.annotations.labels.all()) == [star_label]
        assert other_org_run.annotations is None
        assert other_project_run.annotations is None

    def test_add_annotations_null_project_id_is_no_pin(
        self, auth_client, project, star_label
    ):
        span = _make_span(project)

        response = self._post(
            auth_client,
            {
                "observation_span_id": span.id,
                "project_id": None,
                "annotation_values": {str(star_label.id): 4},
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["success_labels"] == [str(star_label.id)]

    def test_add_annotations_collector_trace_id_annotates_root_span(
        self, auth_client, user, project, star_label
    ):
        root = _make_collector_span(project)
        child = dataclasses.replace(
            _make_collector_span(project),
            trace_id=root.trace_id,
            parent_span_id=root.id,
        )

        with mock.patch(
            CH_READER_PATH, return_value=_CollectorTraceReader(root, child)
        ):
            response = self._post(
                auth_client,
                {
                    "trace_id": str(uuid.UUID(root.trace_id)),
                    "project_id": str(project.id),
                    "annotation_values": {str(star_label.id): 4},
                },
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["id"] == root.id
        assert self._live_scores(root.id).filter(annotator=user).count() == 1
        assert not self._live_scores(child.id).exists()

    def test_add_annotations_project_pin_prefers_opened_copy(
        self, auth_client, user, organization, workspace, project, star_label
    ):
        pg_span = _make_span(project)
        opened_project = _make_project(organization, workspace)
        collector_copy = _make_collector_span(opened_project, span_id=pg_span.id)

        with mock.patch(CH_READER_PATH, return_value=_CollectorReader(collector_copy)):
            response = self._post(
                auth_client,
                {
                    "observation_span_id": pg_span.id,
                    "project_id": str(opened_project.id),
                    "annotation_values": {str(star_label.id): 4},
                },
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        score = self._live_scores(pg_span.id).get(annotator=user)
        assert score.tracer_project_id == opened_project.id

    def test_add_annotations_rejects_other_org_collector_span(
        self, auth_client, star_label
    ):
        foreign = _make_collector_span(_make_other_org_project())

        with mock.patch(CH_READER_PATH, return_value=_UnscopedCollectorReader(foreign)):
            response = self._post(
                auth_client,
                {
                    "observation_span_id": foreign.id,
                    "annotation_values": {str(star_label.id): 4},
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert not Score.no_workspace_objects.filter(
            observation_span_id=foreign.id
        ).exists()

    def test_add_annotations_rejects_other_org_project_pin(
        self, auth_client, project, star_label
    ):
        span = _make_collector_span(project)
        other_project = _make_other_org_project()

        with mock.patch(CH_READER_PATH, return_value=_UnscopedCollectorReader(span)):
            response = self._post(
                auth_client,
                {
                    "observation_span_id": span.id,
                    "project_id": str(other_project.id),
                    "annotation_values": {str(star_label.id): 4},
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert not Score.no_workspace_objects.filter(
            observation_span_id=span.id
        ).exists()

    def test_add_annotations_pg_span_still_updates_project_version(
        self, auth_client, project, star_label
    ):
        run = _make_run(project)
        span = _make_span(project)
        span.project_version = run
        span.save(update_fields=["project_version"])

        response = self._post(
            auth_client,
            {
                "observation_span_id": span.id,
                "annotation_values": {str(star_label.id): 4},
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        run.refresh_from_db()
        assert run.annotations is not None
        assert list(run.annotations.labels.all()) == [star_label]
