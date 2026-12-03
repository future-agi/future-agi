"""Writes and reads stay inside the organization the request acts for.

Each test sets up a second organization and checks that ids from it cannot
be written into, linked to, or read through the caller's own records.
"""

import uuid
from dataclasses import dataclass

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import QueueItemNote
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.models.score import Score
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.saved_view import SavedView
from tracer.models.trace import Trace

pytestmark = pytest.mark.django_db

TEXT_LABEL_SETTINGS = {"placeholder": "", "min_length": 0, "max_length": 1000}


@dataclass
class OtherOrganization:
    organization: Organization
    workspace: Workspace
    project: Project
    project_version: ProjectVersion
    trace: Trace
    span: ObservationSpan


def make_other_organization(user):
    suffix = uuid.uuid4().hex[:8]
    organization = Organization.objects.create(name=f"Second Org {suffix}")
    workspace = Workspace.no_workspace_objects.create(
        name=f"Second Workspace {suffix}",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    project = Project.no_workspace_objects.create(
        name=f"Second Project {suffix}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    project_version = ProjectVersion.no_workspace_objects.create(
        project=project,
        name=f"Second Run {suffix}",
        version="v1",
        metadata={},
    )
    trace = Trace.no_workspace_objects.create(
        project=project,
        project_version=project_version,
        name=f"Second Trace {suffix}",
    )
    span = ObservationSpan.no_workspace_objects.create(
        id=f"second_span_{suffix}",
        project=project,
        project_version=project_version,
        trace=trace,
        name="Second Span",
        observation_type="llm",
        start_time=timezone.now(),
        end_time=timezone.now(),
    )
    return OtherOrganization(
        organization=organization,
        workspace=workspace,
        project=project,
        project_version=project_version,
        trace=trace,
        span=span,
    )


def make_label(organization, workspace, name):
    return AnnotationsLabels.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        type=AnnotationTypeChoices.TEXT.value,
        settings=TEXT_LABEL_SETTINGS,
    )


def make_prompt_version(organization, workspace, name):
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    return PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
    )


def label_ids_of(annotation):
    labels = AnnotationsLabels.no_workspace_objects.filter(annotation_label=annotation)
    return list(labels.values_list("id", flat=True))


def add_member(user, organization, workspace):
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )


class TestProjectVersionAddAnnotations:
    URL = "/tracer/project-version/add_annotations/"

    def test_update_rejects_label_from_other_organization(
        self, auth_client, organization, workspace, project_version, user
    ):
        other = make_other_organization(user)
        other_label = make_label(other.organization, other.workspace, "Second label")
        own_annotation = Annotations.no_workspace_objects.create(
            name="Run annotations",
            organization=organization,
            workspace=workspace,
        )
        ProjectVersion.no_workspace_objects.filter(id=project_version.id).update(
            annotations=own_annotation
        )

        response = auth_client.post(
            self.URL,
            {
                "project_version_id": str(project_version.id),
                "annotation_values": {"labels": [str(other_label.id)]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert label_ids_of(own_annotation) == []

    def test_update_rejects_label_from_other_workspace(
        self, auth_client, organization, workspace, project_version, user
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name=f"Other Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        other_label = make_label(organization, other_workspace, "Other label")
        own_annotation = Annotations.no_workspace_objects.create(
            name="Run annotations",
            organization=organization,
            workspace=workspace,
        )
        ProjectVersion.no_workspace_objects.filter(id=project_version.id).update(
            annotations=own_annotation
        )

        response = auth_client.post(
            self.URL,
            {
                "project_version_id": str(project_version.id),
                "annotation_values": {"labels": [str(other_label.id)]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert label_ids_of(own_annotation) == []

    def test_update_does_not_write_other_organization_annotation(
        self, auth_client, organization, workspace, project_version, user
    ):
        other = make_other_organization(user)
        other_annotation = Annotations.no_workspace_objects.create(
            name="Second annotations",
            organization=other.organization,
            workspace=other.workspace,
        )
        own_annotation = Annotations.no_workspace_objects.create(
            name="Run annotations",
            organization=organization,
            workspace=workspace,
        )
        ProjectVersion.no_workspace_objects.filter(id=project_version.id).update(
            annotations=own_annotation
        )

        response = auth_client.post(
            self.URL,
            {
                "project_version_id": str(project_version.id),
                "annotation_values": {
                    "id": str(other_annotation.id),
                    "name": "Renamed run annotations",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        other_annotation = Annotations._base_manager.get(id=other_annotation.id)
        assert other_annotation.name == "Second annotations"
        assert other_annotation.organization_id == other.organization.id
        own_annotation = Annotations._base_manager.get(id=own_annotation.id)
        assert own_annotation.name == "Renamed run annotations"

    def test_update_keeps_own_label(
        self, auth_client, organization, workspace, project_version
    ):
        own_label = make_label(organization, workspace, "Own label")
        own_annotation = Annotations.no_workspace_objects.create(
            name="Run annotations",
            organization=organization,
            workspace=workspace,
        )
        ProjectVersion.no_workspace_objects.filter(id=project_version.id).update(
            annotations=own_annotation
        )

        response = auth_client.post(
            self.URL,
            {
                "project_version_id": str(project_version.id),
                "annotation_values": {"labels": [str(own_label.id)]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert label_ids_of(own_annotation) == [own_label.id]


class TestTraceBulkCreate:
    URL = "/tracer/trace/bulk_create/"

    @pytest.fixture(autouse=True)
    def disable_trace_mirror(self, monkeypatch):
        monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")

    def test_rejects_project_id_of_other_organization(self, auth_client, project, user):
        other = make_other_organization(user)
        name = f"bulk trace {uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            self.URL,
            {
                "traces": [
                    {
                        "project": str(project.id),
                        "project_id": str(other.project.id),
                        "name": name,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Trace._base_manager.filter(name=name).exists()

    def test_accepts_project_id_matching_project(self, auth_client, project):
        name = f"bulk trace {uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            self.URL,
            {
                "traces": [
                    {
                        "project": str(project.id),
                        "project_id": str(project.id),
                        "name": name,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert Trace._base_manager.get(name=name).project_id == project.id


class TestObservationSpanBulkCreate:
    URL = "/tracer/observation-span/bulk_create/"

    @pytest.mark.parametrize(
        "key, attr",
        [
            ("project_id", "project"),
            ("trace_id", "trace"),
            ("project_version_id", "project_version"),
        ],
    )
    def test_rejects_relation_id_of_other_organization(
        self, auth_client, project, trace, user, key, attr
    ):
        other = make_other_organization(user)
        span_id = f"bulk_span_{uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            self.URL,
            {
                "observation_spans": [
                    {
                        "id": span_id,
                        "project": str(project.id),
                        "trace": str(trace.id),
                        key: str(getattr(other, attr).id),
                        "name": "Bulk Span",
                        "observation_type": "llm",
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan._base_manager.filter(id=span_id).exists()

    def test_rejects_prompt_version_id_of_other_organization(
        self, auth_client, project, trace, user
    ):
        other = make_other_organization(user)
        other_version = make_prompt_version(
            other.organization, other.workspace, "Second bulk prompt"
        )
        span_id = f"bulk_span_{uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            self.URL,
            {
                "observation_spans": [
                    {
                        "id": span_id,
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "prompt_version_id": str(other_version.id),
                        "name": "Bulk Span",
                        "observation_type": "llm",
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan._base_manager.filter(id=span_id).exists()

    def test_accepts_relation_ids_matching_resolved_rows(
        self, auth_client, project, trace
    ):
        span_id = f"bulk_span_{uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            self.URL,
            {
                "observation_spans": [
                    {
                        "id": span_id,
                        "project": str(project.id),
                        "project_id": str(project.id),
                        "trace": str(trace.id),
                        "trace_id": str(trace.id),
                        "name": "Bulk Span",
                        "observation_type": "llm",
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        span = ObservationSpan._base_manager.get(id=span_id)
        assert span.project_id == project.id
        assert span.trace_id == trace.id


class TestObservationSpanAddAnnotations:
    def test_writes_use_the_organization_of_the_request(self, api_client, user):
        other = make_other_organization(user)
        add_member(user, other.organization, other.workspace)
        label = make_label(other.organization, other.workspace, "Second org label")
        assert user.organization_id != other.organization.id

        api_client.force_authenticate(user=user)
        api_client.set_workspace(other.workspace)
        response = api_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": other.span.id,
                "annotation_values": {str(label.id): "accepted"},
                "notes": "kept with the span",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["success_labels"] == [str(label.id)]
        score = Score.no_workspace_objects.get(
            observation_span_id=other.span.id,
            label=label,
            annotator=user,
            deleted=False,
        )
        assert score.organization_id == other.organization.id
        assert score.queue_item.organization_id == other.organization.id
        assert score.queue_item.queue.organization_id == other.organization.id
        note = QueueItemNote.no_workspace_objects.get(
            queue_item=score.queue_item, annotator=user, deleted=False
        )
        assert note.organization_id == other.organization.id


class TestObservationSpanRetrieveLoading:
    def test_skips_eval_config_of_other_organization(
        self,
        auth_client,
        observation_span,
        project_version,
        custom_eval_config,
        eval_template,
        user,
    ):
        other = make_other_organization(user)
        other_config = CustomEvalConfig.no_workspace_objects.create(
            name="Second org eval",
            project=other.project,
            eval_template=eval_template,
            config={},
            mapping={},
            filters={},
        )
        ObservationSpan.no_workspace_objects.filter(id=observation_span.id).update(
            project_version=project_version
        )
        ProjectVersion.no_workspace_objects.filter(id=project_version.id).update(
            eval_tags=[
                {
                    "type": "OBSERVATION_SPAN_TYPE",
                    "value": observation_span.observation_type,
                    "custom_eval_config_id": str(config.id),
                }
                for config in (custom_eval_config, other_config)
            ]
        )

        response = auth_client.get(
            "/tracer/observation-span/retrieve_loading/",
            {"observation_span_id": observation_span.id},
        )

        assert response.status_code == status.HTTP_200_OK
        keys = set(response.json()["result"]["evals_metrics"])
        assert f"{custom_eval_config.id}**{observation_span.id}" in keys
        assert f"{other_config.id}**{observation_span.id}" not in keys


class TestObservationSpanPromptVersion:
    URL = "/tracer/observation-span/"

    def _create(self, auth_client, project, trace, prompt_version):
        span_id = f"prompt_span_{uuid.uuid4().hex[:8]}"
        response = auth_client.post(
            self.URL,
            {
                "id": span_id,
                "project": str(project.id),
                "trace": str(trace.id),
                "name": "Prompt Span",
                "observation_type": "llm",
                "prompt_version": str(prompt_version.id),
            },
            format="json",
        )
        return span_id, response

    def test_rejects_prompt_version_of_other_organization(
        self, auth_client, project, trace, user
    ):
        other = make_other_organization(user)
        other_version = make_prompt_version(
            other.organization, other.workspace, "Second prompt"
        )

        span_id, response = self._create(auth_client, project, trace, other_version)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan._base_manager.filter(id=span_id).exists()

    def test_accepts_own_prompt_version(
        self, auth_client, organization, workspace, project, trace
    ):
        own_version = make_prompt_version(organization, workspace, "Own prompt")

        span_id, response = self._create(auth_client, project, trace, own_version)

        assert response.status_code == status.HTTP_201_CREATED
        span = ObservationSpan._base_manager.get(id=span_id)
        assert span.prompt_version_id == own_version.id


class TestSavedViewReorderWithoutWorkspace:
    def test_reorder_ignores_view_of_other_organization(self, api_client, user):
        other = make_other_organization(user)
        other_view = SavedView.no_workspace_objects.create(
            project=other.project,
            workspace=other.workspace,
            created_by=user,
            name="Second org view",
            tab_type="traces",
            visibility="project",
            position=0,
        )

        api_client.force_authenticate(user=user)
        response = api_client.post(
            "/tracer/saved-views/reorder/",
            {
                "project_id": str(other.project.id),
                "order": [{"id": str(other_view.id), "position": 9}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert SavedView._base_manager.get(id=other_view.id).position == 0

    def test_list_hides_project_of_other_organization(self, api_client, user):
        other = make_other_organization(user)
        SavedView.no_workspace_objects.create(
            project=other.project,
            workspace=other.workspace,
            created_by=user,
            name="Second org view",
            tab_type="traces",
            visibility="project",
            position=0,
        )

        api_client.force_authenticate(user=user)
        response = api_client.get(
            "/tracer/saved-views/", {"project_id": str(other.project.id)}
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestUserCodeExampleWithoutWorkspace:
    URL = "/tracer/users/get_code_example/"

    def test_project_of_other_organization_is_not_found(self, api_client, user):
        other = make_other_organization(user)

        api_client.force_authenticate(user=user)
        response = api_client.get(self.URL, {"project_id": str(other.project.id)})

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert other.project.name not in response.content.decode()

    def test_own_project_is_returned(self, api_client, user, observe_project):
        api_client.force_authenticate(user=user)
        response = api_client.get(self.URL, {"project_id": str(observe_project.id)})

        assert response.status_code == status.HTTP_200_OK
        assert observe_project.name in response.content.decode()
