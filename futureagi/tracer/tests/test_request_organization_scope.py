"""Writes and reads stay inside the organization the request acts for.

Each test sets up a second organization and checks that ids from it cannot
be written into, linked to, or read through the caller's own records.
"""

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import QueueItemNote
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.models.score import Score
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EndUser, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.saved_view import SavedView
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession

pytestmark = pytest.mark.django_db

TEXT_LABEL_SETTINGS = {"placeholder": "", "min_length": 0, "max_length": 1000}

# ``<relation>_id`` keys a bulk span row may use to name the caller's own rows.
SPAN_RELATION_ID_KEYS = [
    "prompt_version_id",
    "end_user_id",
    "prompt_label_id",
    "custom_eval_config_id",
    "project_version_id",
]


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


def make_span_relation(key, organization, workspace, project, eval_template):
    """Build the row a bulk span row names through ``key``."""
    suffix = uuid.uuid4().hex[:8]
    if key == "prompt_version_id":
        return make_prompt_version(organization, workspace, f"Bulk prompt {suffix}")
    if key == "prompt_label_id":
        return PromptLabel.no_workspace_objects.create(
            name=f"Bulk label {suffix}",
            organization=organization,
            workspace=workspace,
            type=LabelTypeChoices.CUSTOM.value,
        )
    if key == "end_user_id":
        return EndUser.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=project,
            user_id=f"user-{suffix}@example.com",
            user_id_type="email",
        )
    if key == "custom_eval_config_id":
        return CustomEvalConfig.no_workspace_objects.create(
            name=f"Bulk eval {suffix}",
            project=project,
            eval_template=eval_template,
            config={},
            mapping={},
            filters={},
        )
    return ProjectVersion.no_workspace_objects.create(
        project=project, name=f"Bulk run {suffix}", version=f"v{suffix}", metadata={}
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


@contextmanager
def bound_without_workspace(organization):
    """Bind ``organization`` and no workspace to each request, as
    authentication does for a request that selects no workspace;
    ``force_authenticate`` binds neither."""
    original = APIView.initial

    def initial(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return original(view, request, *args, **kwargs)

    with mock.patch.object(APIView, "initial", initial):
        yield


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

    def _post(self, auth_client, project, key, value):
        name = f"bulk trace {uuid.uuid4().hex[:8]}"
        response = auth_client.post(
            self.URL,
            {
                "traces": [
                    {
                        "project": str(project.id),
                        key: str(value.id),
                        "name": name,
                    }
                ]
            },
            format="json",
        )
        return name, response

    def test_accepts_own_project_version_id(
        self, auth_client, project, project_version
    ):
        name, response = self._post(
            auth_client, project, "project_version_id", project_version
        )

        assert response.status_code == status.HTTP_200_OK
        trace = Trace._base_manager.get(name=name)
        assert trace.project_version_id == project_version.id

    def test_accepts_own_session_id(self, auth_client, observe_project, trace_session):
        name, response = self._post(
            auth_client, observe_project, "session_id", trace_session
        )

        assert response.status_code == status.HTTP_200_OK
        trace = Trace._base_manager.get(name=name)
        assert trace.session_id == trace_session.id

    @pytest.mark.parametrize("key", ["project_version_id", "session_id"])
    def test_refuses_relation_id_key_of_other_organization(
        self, auth_client, project, user, key
    ):
        other = make_other_organization(user)
        if key == "session_id":
            foreign = TraceSession.no_workspace_objects.create(project=other.project)
        else:
            foreign = other.project_version

        name, response = self._post(auth_client, project, key, foreign)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Trace._base_manager.filter(name=name).exists()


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

    def _post(self, auth_client, project, trace, extra):
        span_id = f"bulk_span_{uuid.uuid4().hex[:8]}"
        response = auth_client.post(
            self.URL,
            {
                "observation_spans": [
                    {
                        "id": span_id,
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Bulk Span",
                        "observation_type": "llm",
                        **extra,
                    }
                ]
            },
            format="json",
        )
        return span_id, response

    @pytest.mark.parametrize("key", SPAN_RELATION_ID_KEYS)
    def test_accepts_own_relation_id(
        self, auth_client, organization, workspace, project, trace, eval_template, key
    ):
        own = make_span_relation(key, organization, workspace, project, eval_template)

        span_id, response = self._post(auth_client, project, trace, {key: str(own.id)})

        assert response.status_code == status.HTTP_200_OK, response.data
        span = ObservationSpan._base_manager.get(id=span_id)
        assert getattr(span, key) == own.id

    @pytest.mark.parametrize("key", SPAN_RELATION_ID_KEYS)
    def test_refuses_relation_id_key_of_other_organization(
        self, auth_client, project, trace, eval_template, user, key
    ):
        other = make_other_organization(user)
        foreign = make_span_relation(
            key, other.organization, other.workspace, other.project, eval_template
        )

        span_id, response = self._post(
            auth_client, project, trace, {key: str(foreign.id)}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan._base_manager.filter(id=span_id).exists()

    def test_accepts_global_system_prompt_label_id(self, auth_client, project, trace):
        label = PromptLabel.no_workspace_objects.create(
            name=f"System label {uuid.uuid4().hex[:8]}",
            organization=None,
            workspace=None,
            type=LabelTypeChoices.SYSTEM.value,
        )

        span_id, response = self._post(
            auth_client, project, trace, {"prompt_label_id": str(label.id)}
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        span = ObservationSpan._base_manager.get(id=span_id)
        assert span.prompt_label_id == label.id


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


class TestObservationSpanEvalConfig:
    URL = "/tracer/observation-span/"

    def _config(self, project, eval_template, name):
        return CustomEvalConfig.no_workspace_objects.create(
            name=name,
            project=project,
            eval_template=eval_template,
            config={},
            mapping={},
            filters={},
        )

    def _create(self, auth_client, project, trace, config):
        span_id = f"eval_span_{uuid.uuid4().hex[:8]}"
        response = auth_client.post(
            self.URL,
            {
                "id": span_id,
                "project": str(project.id),
                "trace": str(trace.id),
                "name": "Eval Span",
                "observation_type": "llm",
                "custom_eval_config": str(config.id),
            },
            format="json",
        )
        return span_id, response

    def test_create_refuses_eval_config_of_other_organization(
        self, auth_client, project, trace, eval_template, user
    ):
        other = make_other_organization(user)
        config = self._config(other.project, eval_template, "Second org eval")

        span_id, response = self._create(auth_client, project, trace, config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan._base_manager.filter(id=span_id).exists()

    def test_update_refuses_eval_config_of_other_organization(
        self, auth_client, observation_span, eval_template, user
    ):
        other = make_other_organization(user)
        config = self._config(other.project, eval_template, "Second org eval")

        response = auth_client.patch(
            f"{self.URL}{observation_span.id}/",
            {"custom_eval_config": str(config.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        span = ObservationSpan._base_manager.get(id=observation_span.id)
        assert span.custom_eval_config_id is None

    def test_create_refuses_eval_config_of_another_project(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        config = self._config(observe_project, eval_template, "Observe eval")

        span_id, response = self._create(auth_client, project, trace, config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan._base_manager.filter(id=span_id).exists()

    def test_create_accepts_own_eval_config(
        self, auth_client, project, trace, custom_eval_config
    ):
        span_id, response = self._create(
            auth_client, project, trace, custom_eval_config
        )

        assert response.status_code == status.HTTP_201_CREATED
        span = ObservationSpan._base_manager.get(id=span_id)
        assert span.custom_eval_config_id == custom_eval_config.id


class TestObservationSpanRunAnnotation:
    def test_leaves_run_annotation_of_other_organization(
        self,
        auth_client,
        organization,
        workspace,
        observation_span,
        project_version,
        user,
    ):
        other = make_other_organization(user)
        other_annotation = Annotations.no_workspace_objects.create(
            name="Second annotations",
            organization=other.organization,
            workspace=other.workspace,
        )
        ProjectVersion.no_workspace_objects.filter(id=project_version.id).update(
            annotations=other_annotation
        )
        ObservationSpan.no_workspace_objects.filter(id=observation_span.id).update(
            project_version=project_version
        )
        label = make_label(organization, workspace, "Own span label")

        response = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "observation_span_id": observation_span.id,
                "annotation_values": {str(label.id): "accepted"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["success_labels"] == [str(label.id)]
        assert label_ids_of(other_annotation) == []
        version = ProjectVersion._base_manager.get(id=project_version.id)
        assert version.annotations_id == other_annotation.id


class TestProjectVersionCreateAnnotations:
    URL = "/tracer/project-version/"

    def _create(self, client, project, annotation):
        name = f"Run {uuid.uuid4().hex[:8]}"
        response = client.post(
            self.URL,
            {
                "project": str(project.id),
                "name": name,
                "annotations": str(annotation.id),
            },
            format="json",
        )
        return name, response

    def test_refuses_other_organization_annotation(self, api_client, user, project):
        # No workspace header: the default manager then has no workspace to
        # narrow by, so only the serializer's organization scope refuses this.
        other = make_other_organization(user)
        annotation = Annotations.no_workspace_objects.create(
            name="Second annotations",
            organization=other.organization,
            workspace=other.workspace,
        )

        api_client.force_authenticate(user=user)
        name, response = self._create(api_client, project, annotation)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ProjectVersion._base_manager.filter(name=name).exists()

    def test_accepts_own_annotation_without_workspace(
        self, api_client, user, organization, workspace, project
    ):
        annotation = Annotations.no_workspace_objects.create(
            name="Run annotations", organization=organization, workspace=workspace
        )

        api_client.force_authenticate(user=user)
        name, response = self._create(api_client, project, annotation)

        assert response.status_code == status.HTTP_200_OK, response.data
        version = ProjectVersion._base_manager.get(name=name)
        assert version.annotations_id == annotation.id

    def test_refuses_annotation_of_other_workspace(
        self, auth_client, user, organization, project
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name=f"Second Workspace {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        annotation = Annotations.no_workspace_objects.create(
            name="Other workspace annotations",
            organization=organization,
            workspace=other_workspace,
        )

        name, response = self._create(auth_client, project, annotation)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ProjectVersion._base_manager.filter(name=name).exists()

    def test_accepts_own_annotation(
        self, auth_client, organization, workspace, project
    ):
        annotation = Annotations.no_workspace_objects.create(
            name="Run annotations", organization=organization, workspace=workspace
        )

        name, response = self._create(auth_client, project, annotation)

        assert response.status_code == status.HTTP_200_OK, response.data
        version = ProjectVersion._base_manager.get(name=name)
        assert version.annotations_id == annotation.id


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

    def test_own_project_is_returned(
        self, api_client, user, organization, observe_project
    ):
        api_client.force_authenticate(user=user)
        with bound_without_workspace(organization):
            response = api_client.get(self.URL, {"project_id": str(observe_project.id)})

        assert response.status_code == status.HTTP_200_OK
        assert observe_project.name in response.content.decode()

    def test_member_without_a_workspace_is_not_shown_the_project(
        self, api_client, organization, observe_project
    ):
        member = User.objects.create_user(
            email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Synthetic Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=member,
            organization=organization,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )

        api_client.force_authenticate(user=member)
        with bound_without_workspace(organization):
            response = api_client.get(self.URL, {"project_id": str(observe_project.id)})

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert observe_project.name not in response.content.decode()
