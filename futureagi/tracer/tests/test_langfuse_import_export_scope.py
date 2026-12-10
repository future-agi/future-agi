"""A score imported from Langfuse is copied only into its own project's export.

The import stores each score as an eval result with no eval config, linked to
the imported trace. The Observe to dataset export copies such a result only
when that trace is in the export's project and organization.
"""

import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from integrations.transformers.langfuse_transformer import LangfuseTransformer
from model_hub.models.ai_model import AIModel
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tasks.dataset import _eval_metrics_by_pair, _row_metric_pairs
from tracer.utils.langfuse_upsert import upsert_langfuse_trace

pytestmark = pytest.mark.django_db

TRACE_ID = "imported-trace"
SPAN_ID = "imported-span"
SCORE_ID = "imported-score"
IMPORTED_METRIC = {
    "helpfulness": {
        "score": 0.75,
        "explanation": {},
        "error": False,
        "error_message": None,
    }
}


@pytest.fixture(autouse=True)
def disable_external_mirrors(monkeypatch):
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")


@pytest.fixture
def sibling_project(db, observe_project):
    """Another observe project in the same organization and workspace."""
    return Project.no_workspace_objects.create(
        name="Sibling Observe Project",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def foreign_project(db, observe_project):
    """An observe project in another organization and workspace."""
    org = Organization.objects.create(name="Other organization")
    owner = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex}@example.invalid", organization=org
    )
    workspace = Workspace.objects.create(
        name="Other workspace", organization=org, created_by=owner
    )
    return Project.no_workspace_objects.create(
        name="Other Observe Project",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _import_scored_trace(project):
    """Import one Langfuse trace with one observation and one score on it.
    Returns the stored Trace row."""
    result = upsert_langfuse_trace(
        assembled_trace={
            "id": TRACE_ID,
            "name": "support turn",
            "observations": [
                {
                    "id": SPAN_ID,
                    "type": "SPAN",
                    "name": "answer",
                    "startTime": "2026-01-01T00:00:00+00:00",
                    "endTime": "2026-01-01T00:00:01+00:00",
                }
            ],
            "scores": [
                {
                    "id": SCORE_ID,
                    "name": "helpfulness",
                    "observationId": SPAN_ID,
                    "value": 0.75,
                    "dataType": "NUMERIC",
                }
            ],
        },
        transformer=LangfuseTransformer(),
        project_id=str(project.id),
        org=project.organization,
        workspace=project.workspace,
        org_id=project.organization_id,
    )
    assert result == (True, 1, 1)
    return Trace.no_workspace_objects.using("default").get(
        project=project, external_id=TRACE_ID
    )


def _exported_pairs(trace):
    """The (trace id, span id) pair the export matches for the imported span.
    Built from the stored span row, whose trace id the ClickHouse copy keeps."""
    span_row = (
        ObservationSpan.no_workspace_objects.using("default")
        .values("id", "trace_id")
        .get(id=SPAN_ID)
    )
    pairs = set(_row_metric_pairs([span_row]).values())
    assert pairs == {(str(trace.id), SPAN_ID)}
    return pairs


def _export_metrics(pairs, project_id, org_id):
    # The worker receives the ids as strings.
    return _eval_metrics_by_pair(pairs, str(project_id), str(org_id))


def _eval_config(project, eval_template):
    return CustomEvalConfig.objects.create(
        name=f"Groundedness {uuid.uuid4().hex[:8]}",
        project=project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )


def test_an_imported_score_is_copied_to_its_projects_export(observe_project):
    trace = _import_scored_trace(observe_project)

    # No eval config: the export finds the owner through the linked trace.
    eval_log = EvalLogger.no_workspace_objects.using("default").get(eval_id=SCORE_ID)
    assert eval_log.trace_id == trace.id
    assert eval_log.observation_span_id == SPAN_ID
    assert eval_log.custom_eval_config_id is None

    pairs = _exported_pairs(trace)
    metrics = _export_metrics(
        pairs, observe_project.id, observe_project.organization_id
    )
    assert metrics == {(str(trace.id), SPAN_ID): IMPORTED_METRIC}


@pytest.mark.parametrize(
    "export_for",
    [
        "another_project",
        "another_organization",
        "the_project_under_another_organization",
    ],
)
def test_an_imported_score_is_left_out_of_another_scopes_export(
    observe_project, sibling_project, foreign_project, export_for
):
    trace = _import_scored_trace(observe_project)
    pairs = _exported_pairs(trace)
    # The same pair is copied for its own project, so the empty result below
    # comes from the export's scope alone.
    own = _export_metrics(pairs, observe_project.id, observe_project.organization_id)
    assert own == {(str(trace.id), SPAN_ID): IMPORTED_METRIC}

    if export_for == "another_project":
        project_id = sibling_project.id
        org_id = sibling_project.organization_id
    elif export_for == "another_organization":
        project_id = foreign_project.id
        org_id = foreign_project.organization_id
    else:
        # The owner's project id with another organization's id: only the
        # organization filter leaves the result out.
        project_id = observe_project.id
        org_id = foreign_project.organization_id

    assert _export_metrics(pairs, project_id, org_id) == {}


def test_a_result_whose_trace_id_has_no_trace_row_is_left_out(observe_project):
    trace = _import_scored_trace(observe_project)
    # The owner's span under a trace id with no Trace row, as for a trace kept
    # only in ClickHouse. A matching trace id alone is not an owner.
    unowned_trace_id = str(uuid.uuid4())
    EvalLogger.objects.create(
        trace_id=unowned_trace_id,
        observation_span_id=SPAN_ID,
        eval_type_id="unowned",
        output_float=0.5,
    )
    assert not Trace.all_objects.filter(id=unowned_trace_id).exists()

    pairs = _exported_pairs(trace) | {(unowned_trace_id, SPAN_ID)}
    metrics = _export_metrics(
        pairs, observe_project.id, observe_project.organization_id
    )
    assert metrics == {(str(trace.id), SPAN_ID): IMPORTED_METRIC}


def test_a_result_with_an_eval_config_is_owned_by_its_configs_project(
    observe_project, sibling_project, foreign_project, eval_template
):
    trace = _import_scored_trace(observe_project)
    # Both on the imported trace and span, so the linked trace would own both.
    EvalLogger.objects.create(
        trace=trace,
        observation_span_id=SPAN_ID,
        custom_eval_config=_eval_config(observe_project, eval_template),
        eval_type_id="groundedness",
        output_float=1.0,
    )
    EvalLogger.objects.create(
        trace=trace,
        observation_span_id=SPAN_ID,
        custom_eval_config=_eval_config(sibling_project, eval_template),
        eval_type_id="sibling_check",
        output_float=0.0,
    )
    pairs = _exported_pairs(trace)

    metrics = _export_metrics(
        pairs, observe_project.id, observe_project.organization_id
    )
    assert metrics == {
        (str(trace.id), SPAN_ID): {
            **IMPORTED_METRIC,
            "groundedness": {
                "score": 1.0,
                "explanation": {},
                "error": False,
                "error_message": None,
            },
        }
    }
    # The owner's project id with another organization's id: only the eval
    # config's organization filter leaves the configured result out.
    foreign_org_id = foreign_project.organization_id
    assert _export_metrics(pairs, observe_project.id, foreign_org_id) == {}
