"""Multi-organization regression tests verifying that query and serializer
helpers fail closed (empty queryset / None / ValidationError) when no
organization resolves, while continuing to return strictly the caller's
organization rows when a valid organization is present.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agent_playground.services.node_crud import (
    _resolve_prompt_template,
    _scoped_prompt_template_queryset,
)
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue, AnnotationQueueLabel
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.column_config import ColumnConfig
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.models.run_prompt import PromptTemplate
from model_hub.serializers.annotation_queues import AnnotationQueueSerializer
from model_hub.serializers.dataset_optimization import (
    DatasetOptimizationCreateSerializer,
    DatasetOptimizationSerializer,
)
from model_hub.utils.annotation_queue_helpers import source_project
from model_hub.utils.workspace_scope import (
    request_organization,
    scoped_ai_model_queryset,
    scoped_column_config_for_identifier,
    scoped_column_queryset,
    scoped_dataset_queryset,
    scoped_optimization_queryset,
    scoped_optimize_dataset_queryset,
    scoped_user_eval_metric_queryset,
)
from simulate.models import SimulatorAgent
from simulate.views.simulator_agent import (
    SimulatorAgentListView,
    simulator_agent_queryset,
)
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.tests.sign_in import password_sign_in
from tfc.utils.base_viewset import no_rows_q
from tracer.models.project import Project
from tracer.models.trace_session import TraceSession
from tracer.utils import workspace_scope as tracer_workspace_scope
from tracer.utils.helper import get_annotation_labels_by_project
from tracer.views import trace_session as trace_session_views

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture
def two_orgs(user, workspace):
    """Two distinct organizations, each with a default workspace and owner."""
    org_a = user.organization
    ws_a = workspace
    org_b = Organization.objects.create(name=f"Org B {uuid.uuid4().hex[:6]}")
    user_b = User.objects.create_user(
        email=f"org-b-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Org B Owner",
        organization=org_b,
        organization_role=OrganizationRoles.OWNER,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Org B Default",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user_b,
    )
    return SimpleNamespace(
        org_a=org_a,
        ws_a=ws_a,
        user_a=user,
        org_b=org_b,
        ws_b=ws_b,
        user_b=user_b,
    )


def _create_org_workspace_scope_rows(org, ws, owner_user, tag: str):
    dataset = Dataset.no_workspace_objects.create(
        name=f"ds-{tag}",
        organization=org,
        workspace=ws,
        user=owner_user,
    )
    column = Column.no_workspace_objects.create(
        name=f"col-{tag}",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"tmpl-{tag}-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        owner="user",
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name=f"metric-{tag}",
        organization=org,
        workspace=ws,
        template=template,
        dataset=dataset,
        config={"mapping": {"output": "output"}},
    )
    opt_ds = OptimizationDataset.no_workspace_objects.create(
        name=f"opt-{tag}",
        dataset=dataset,
        column=column,
        optimize_type="RIGHT_ANSWER",
    )
    ai_model = AIModel.objects.create(
        user_model_id=f"model-{tag}-{uuid.uuid4().hex[:6]}",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=org,
        workspace=ws,
    )
    opt_run = OptimizeDataset.no_workspace_objects.create(
        name=f"run-{tag}",
        organization=org,
        workspace=ws,
        column=column,
        model=ai_model,
        optimizer_model=ai_model,
        optimizer_algorithm=OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
        optimizer_config={"num_variations": 1},
        status=OptimizeDataset.StatusType.PENDING,
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
    )
    col_cfg = ColumnConfig.objects.create(
        table_name=ColumnConfig.TableName.DATASET,
        identifier="shared-table-id",
        columns=[{"id": tag}],
        organization=org,
        workspace=ws,
    )
    return SimpleNamespace(
        dataset=dataset,
        column=column,
        template=template,
        metric=metric,
        opt_ds=opt_ds,
        ai_model=ai_model,
        opt_run=opt_run,
        col_cfg=col_cfg,
    )


class TestWorkspaceScopeHelpersEmptyWithoutOrg:
    """All model_hub.utils.workspace_scope helpers fail closed with no org."""

    def test_scoped_helpers_return_empty_when_no_org_resolves(self, two_orgs):
        rows_a = _create_org_workspace_scope_rows(
            two_orgs.org_a, two_orgs.ws_a, two_orgs.user_a, "orga"
        )
        rows_b = _create_org_workspace_scope_rows(
            two_orgs.org_b, two_orgs.ws_b, two_orgs.user_b, "orgb"
        )

        # Ambient context bound to org_a must not leak into a request with no org.
        set_workspace_context(
            workspace=two_orgs.ws_a,
            organization=two_orgs.org_a,
            user=two_orgs.user_a,
        )
        no_org_requests = [
            SimpleNamespace(organization=None, workspace=None, user=None),
            SimpleNamespace(organization=None, workspace=two_orgs.ws_a, user=None),
        ]
        for req in no_org_requests:
            assert request_organization(req) is None
            assert scoped_dataset_queryset(req).count() == 0
            assert scoped_column_queryset(req).count() == 0
            assert scoped_user_eval_metric_queryset(req).count() == 0
            assert scoped_optimization_queryset(req).count() == 0
            assert scoped_ai_model_queryset(req).count() == 0
            assert scoped_optimize_dataset_queryset(req).count() == 0
            no_org_cfg = scoped_column_config_for_identifier(
                req, ColumnConfig.TableName.DATASET, "shared-table-id"
            )
            assert no_org_cfg is None

        # Non-request calls (request=None) with no ambient org also fail closed.
        clear_workspace_context()
        assert request_organization(None) is None
        assert scoped_dataset_queryset(None).count() == 0
        assert scoped_column_queryset(None).count() == 0
        assert scoped_user_eval_metric_queryset(None).count() == 0
        assert scoped_optimization_queryset(None).count() == 0
        assert scoped_ai_model_queryset(None).count() == 0
        assert scoped_optimize_dataset_queryset(None).count() == 0
        none_req_cfg = scoped_column_config_for_identifier(
            None, ColumnConfig.TableName.DATASET, "shared-table-id"
        )
        assert none_req_cfg is None

        # Positive control: valid org_a request returns strictly org_a rows.
        req_a = SimpleNamespace(
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            user=two_orgs.user_a,
        )
        assert list(scoped_dataset_queryset(req_a).values_list("id", flat=True)) == [
            rows_a.dataset.id
        ]
        assert list(scoped_column_queryset(req_a).values_list("id", flat=True)) == [
            rows_a.column.id
        ]
        assert list(
            scoped_user_eval_metric_queryset(req_a).values_list("id", flat=True)
        ) == [rows_a.metric.id]
        assert list(
            scoped_optimization_queryset(req_a).values_list("id", flat=True)
        ) == [rows_a.opt_ds.id]
        assert list(scoped_ai_model_queryset(req_a).values_list("id", flat=True)) == [
            rows_a.ai_model.id
        ]
        assert list(
            scoped_optimize_dataset_queryset(req_a).values_list("id", flat=True)
        ) == [rows_a.opt_run.id]
        cfg = scoped_column_config_for_identifier(
            req_a, ColumnConfig.TableName.DATASET, "shared-table-id"
        )
        assert cfg is not None and cfg.id == rows_a.col_cfg.id
        assert rows_b.dataset.id not in set(
            scoped_dataset_queryset(req_a).values_list("id", flat=True)
        )


class TestSimulatorAgentAndPromptTemplateHelpersEmptyWithoutOrg:
    """simulator_agent_queryset and _scoped_prompt_template_queryset fail closed."""

    def test_simulator_agent_queryset_and_http_view_fail_closed(self, two_orgs):
        agent_a = SimulatorAgent.no_workspace_objects.create(
            name="Agent Org A",
            prompt="Prompt A",
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
        )
        agent_b = SimulatorAgent.no_workspace_objects.create(
            name="Agent Org B",
            prompt="Prompt B",
            organization=two_orgs.org_b,
            workspace=two_orgs.ws_b,
        )

        # Direct helper with no organization returns zero rows.
        no_org_req = SimpleNamespace(organization=None, workspace=None, user=None)
        assert simulator_agent_queryset(no_org_req).count() == 0

        # Real DRF view dispatch reached with an authenticated orgless user
        # returns an empty list rather than cross-organization rows.
        clear_workspace_context()
        orgless_user = User.objects.create_user(
            email=f"no-org-sim-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="No Org User",
            organization=None,
        )
        assert orgless_user.organization is None
        factory = APIRequestFactory()
        raw_req = factory.get("/simulate/simulator-agents/", {"limit": 50})
        force_authenticate(raw_req, user=orgless_user)
        raw_req.organization = None
        raw_req.workspace = None
        view_resp = SimulatorAgentListView.as_view()(raw_req)
        assert view_resp.status_code == status.HTTP_200_OK
        assert view_resp.data["results"] == []

        # Real JWT HTTP positive control: org_a caller sees only agent_a.
        client_a = password_sign_in(two_orgs.user_a, two_orgs.ws_a)
        http_resp = client_a.get("/simulate/simulator-agents/", {"limit": 50})
        assert http_resp.status_code == status.HTTP_200_OK
        listed_ids = {row["id"] for row in http_resp.json()["results"]}
        assert str(agent_a.id) in listed_ids
        assert str(agent_b.id) not in listed_ids

    def test_prompt_template_helper_returns_empty_and_rejects_without_org(
        self, two_orgs
    ):
        pt_a = PromptTemplate.no_workspace_objects.create(
            name="Prompt Org A",
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            created_by=two_orgs.user_a,
        )
        pt_b = PromptTemplate.no_workspace_objects.create(
            name="Prompt Org B",
            organization=two_orgs.org_b,
            workspace=two_orgs.ws_b,
            created_by=two_orgs.user_b,
        )

        assert _scoped_prompt_template_queryset(None, None).count() == 0
        assert _scoped_prompt_template_queryset(None, two_orgs.ws_a).count() == 0
        with pytest.raises(DjangoValidationError):
            _resolve_prompt_template(pt_a.id, None, None)
        with pytest.raises(DjangoValidationError):
            _resolve_prompt_template(pt_a.id, None, two_orgs.ws_a)

        # Positive control: valid org_a resolves pt_a and refuses pt_b.
        resolved = _resolve_prompt_template(pt_a.id, two_orgs.org_a, two_orgs.ws_a)
        assert resolved.id == pt_a.id
        with pytest.raises(DjangoValidationError):
            _resolve_prompt_template(pt_b.id, two_orgs.org_a, two_orgs.ws_a)


class TestTracerAndAnnotationHelpersEmptyWithoutOrg:
    """source_project, get_annotation_labels_by_project, and session scope helpers."""

    def test_source_project_returns_none_without_org_on_id_lookup(self, two_orgs):
        proj_a = Project.no_workspace_objects.create(
            name="Proj A",
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            user=two_orgs.user_a,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        ch_source = SimpleNamespace(project_id=proj_a.id)

        assert source_project(ch_source, organization=None) is None
        assert source_project(ch_source, organization=two_orgs.org_b) is None
        assert source_project(ch_source, organization=two_orgs.org_a) == proj_a
        # PG-backed source carrying an already-loaded .project still resolves.
        pg_source = SimpleNamespace(project=proj_a)
        assert source_project(pg_source, organization=None) == proj_a

    def test_get_annotation_labels_by_project_returns_empty_without_org(self, two_orgs):
        proj_a = Project.no_workspace_objects.create(
            name="Labels Proj A",
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            user=two_orgs.user_a,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        proj_b = Project.no_workspace_objects.create(
            name="Labels Proj B",
            organization=two_orgs.org_b,
            workspace=two_orgs.ws_b,
            user=two_orgs.user_b,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        label_a = AnnotationsLabels.objects.create(
            name=f"Label A {uuid.uuid4().hex[:6]}",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            project=proj_a,
        )
        AnnotationsLabels.objects.create(
            name=f"Label B {uuid.uuid4().hex[:6]}",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=two_orgs.org_b,
            workspace=two_orgs.ws_b,
            project=proj_b,
        )

        no_org_map = get_annotation_labels_by_project(
            [str(proj_a.id), str(proj_b.id)], organization=None
        )
        assert no_org_map == {str(proj_a.id): [], str(proj_b.id): []}

        org_a_map = get_annotation_labels_by_project(
            [str(proj_a.id), str(proj_b.id)], organization=two_orgs.org_a
        )
        assert [lbl.id for lbl in org_a_map[str(proj_a.id)]] == [label_a.id]
        assert org_a_map[str(proj_b.id)] == []

    def test_trace_session_and_tracer_workspace_scope_fail_closed_without_org(
        self, two_orgs
    ):
        proj_a = Project.no_workspace_objects.create(
            name="Session Proj A",
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            user=two_orgs.user_a,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        proj_b = Project.no_workspace_objects.create(
            name="Session Proj B",
            organization=two_orgs.org_b,
            workspace=two_orgs.ws_b,
            user=two_orgs.user_b,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        sess_a = TraceSession.objects.create(
            project=proj_a, name="Session A", bookmarked=False
        )
        TraceSession.objects.create(project=proj_b, name="Session B", bookmarked=False)

        for no_org_req in (
            SimpleNamespace(organization=None, workspace=None, user=None),
            SimpleNamespace(organization=None, workspace=two_orgs.ws_a, user=None),
        ):
            session_q = trace_session_views._project_workspace_scope_q(no_org_req)
            util_q = tracer_workspace_scope.project_workspace_scope_q(no_org_req)
            session_projs = trace_session_views._project_queryset_for_request(
                no_org_req
            )
            util_projs = tracer_workspace_scope.project_queryset_for_request(no_org_req)
            sessions = trace_session_views._trace_session_queryset_for_request(
                no_org_req
            )
            assert session_q == no_rows_q()
            assert util_q == no_rows_q()
            assert session_projs.count() == 0
            assert util_projs.count() == 0
            assert sessions.count() == 0

        req_a = SimpleNamespace(
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            user=two_orgs.user_a,
        )
        session_projs_a = trace_session_views._project_queryset_for_request(req_a)
        util_projs_a = tracer_workspace_scope.project_queryset_for_request(req_a)
        sessions_a = trace_session_views._trace_session_queryset_for_request(req_a)
        assert list(session_projs_a.values_list("id", flat=True)) == [proj_a.id]
        assert list(util_projs_a.values_list("id", flat=True)) == [proj_a.id]
        assert list(sessions_a.values_list("id", flat=True)) == [sess_a.id]


class TestSerializerHelpersEmptyWithoutOrg:
    """AnnotationQueueSerializer and DatasetOptimization serializers fail closed."""

    def test_annotation_queue_serializer_rejects_labels_and_annotators_without_org(
        self, two_orgs
    ):
        label_a = AnnotationsLabels.objects.create(
            name=f"Queue Label A {uuid.uuid4().hex[:6]}",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
        )
        archived_a = AnnotationsLabels.objects.create(
            name=f"Archived Label A {uuid.uuid4().hex[:6]}",
            type=AnnotationTypeChoices.STAR.value,
            settings={"no_of_stars": 5},
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
        )
        archived_a.deleted = True
        archived_a.save(update_fields=["deleted"])

        queue_a = AnnotationQueue.objects.create(
            name="Queue A",
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
        )
        AnnotationQueueLabel.objects.create(queue=queue_a, label=archived_a)

        for ctx in (
            {},
            {"request": SimpleNamespace(organization=None, workspace=None, user=None)},
            {
                "request": SimpleNamespace(
                    organization=None, workspace=two_orgs.ws_a, user=None
                )
            },
        ):
            create_ser = AnnotationQueueSerializer(context=ctx)
            assert create_ser._visible_label_queryset([label_a.id]).count() == 0
            with pytest.raises(DRFValidationError) as lbl_exc:
                create_ser.validate({"label_ids": [label_a.id]})
            assert "label_ids" in lbl_exc.value.detail

            with pytest.raises(DRFValidationError) as ann_exc:
                create_ser.validate({"annotator_ids": [two_orgs.user_a.id]})
            assert "annotator_ids" in ann_exc.value.detail

            update_ser = AnnotationQueueSerializer(instance=queue_a, context=ctx)
            with pytest.raises(DRFValidationError) as arch_exc:
                update_ser.validate({"label_ids": [archived_a.id]})
            assert "label_ids" in arch_exc.value.detail

            with pytest.raises(DRFValidationError) as upd_ann_exc:
                update_ser.validate({"annotator_ids": [two_orgs.user_a.id]})
            assert "annotator_ids" in upd_ann_exc.value.detail

        # Positive control: valid org_a request accepts org_a label & archived label.
        req_a = SimpleNamespace(
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            user=two_orgs.user_a,
        )
        ok_ser = AnnotationQueueSerializer(instance=queue_a, context={"request": req_a})
        validated = ok_ser.validate({"label_ids": [label_a.id, archived_a.id]})
        assert validated["label_ids"] == [label_a.id, archived_a.id]

    def test_dataset_optimization_serializers_fail_closed_without_org(self, two_orgs):
        rows_a = _create_org_workspace_scope_rows(
            two_orgs.org_a, two_orgs.ws_a, two_orgs.user_a, "dopt-a"
        )
        rows_b = _create_org_workspace_scope_rows(
            two_orgs.org_b, two_orgs.ws_b, two_orgs.user_b, "dopt-b"
        )
        random_search = OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH

        for ctx in (
            {},
            {"request": SimpleNamespace(organization=None, workspace=None, user=None)},
            {
                "request": SimpleNamespace(
                    organization=None, workspace=two_orgs.ws_a, user=None
                )
            },
        ):
            create_ser = DatasetOptimizationCreateSerializer(
                data={
                    "name": "No Org Opt",
                    "column_id": str(rows_a.column.id),
                    "optimizer_algorithm": random_search,
                    "optimizer_config": {"num_variations": 1},
                    "user_eval_template_ids": [str(rows_a.metric.id)],
                },
                context=ctx,
            )
            assert create_ser._scoped_column_queryset().count() == 0
            assert create_ser._scoped_ai_model_queryset().count() == 0
            assert create_ser._scoped_eval_metric_queryset(rows_a.dataset).count() == 0
            assert not create_ser.is_valid()
            assert "column_id" in create_ser.errors

            full_ser = DatasetOptimizationSerializer(context=ctx)
            assert full_ser._scoped_column_queryset().count() == 0
            assert full_ser._scoped_ai_model_queryset().count() == 0
            with pytest.raises(DRFValidationError):
                full_ser.validate_column(rows_a.column)
            with pytest.raises(DRFValidationError):
                full_ser.validate_optimizer_model(rows_a.ai_model)

        # Positive control: valid org_a request accepts org_a and rejects org_b.
        req_a = SimpleNamespace(
            organization=two_orgs.org_a,
            workspace=two_orgs.ws_a,
            user=two_orgs.user_a,
        )
        ok_ser = DatasetOptimizationCreateSerializer(
            data={
                "name": "Valid Org A Opt",
                "column_id": str(rows_a.column.id),
                "optimizer_algorithm": random_search,
                "optimizer_config": {"num_variations": 1},
                "user_eval_template_ids": [str(rows_a.metric.id)],
            },
            context={"request": req_a},
        )
        assert ok_ser.is_valid(), ok_ser.errors

        bad_org_ser = DatasetOptimizationSerializer(context={"request": req_a})
        assert bad_org_ser.validate_column(rows_a.column) == rows_a.column
        assert bad_org_ser.validate_optimizer_model(rows_a.ai_model) == rows_a.ai_model
        with pytest.raises(DRFValidationError):
            bad_org_ser.validate_column(rows_b.column)
        with pytest.raises(DRFValidationError):
            bad_org_ser.validate_optimizer_model(rows_b.ai_model)
