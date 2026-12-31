"""Pages a workspace Viewer opens whose reads travel as POST.

Every request signs in for real, through the mounted route: the write check of
the sign-in and the dataset access check of the route both decide. For each
read: a Viewer gets the answer and nothing is stored, the same Viewer still
cannot write, and a member of another workspace gets nothing.
"""

import json
import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import (
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.tests.dataset_collab_tenants import make_tenant
from model_hub.views import prompt_template as prompt_views
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace

pytestmark = pytest.mark.django_db

WRITE_REFUSED = "Write access denied to this workspace"
STORES = re.compile(r'\s*(INSERT INTO|UPDATE|DELETE FROM) "(model_hub|tracer)_', re.I)


@pytest.fixture
def viewer(organization, workspace):
    return _viewer_client(organization, workspace)


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Second team", organization=organization, is_active=True, created_by=user
    )


@pytest.fixture
def outsider(organization, other_workspace):
    """A Member of the same organization's second workspace only."""
    return _member_client(organization, other_workspace)


def _text_column(dataset, name, source=SourceChoices.OTHERS.value, **fields):
    return Column.objects.create(
        name=name,
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=source,
        **fields,
    )


def _dataset(organization, workspace, name="Regions", **fields):
    return Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        **{"source": DatasetSourceChoices.BUILD.value, **fields},
    )


@pytest.fixture
def rows(organization, workspace):
    """Two rows; the cells carry today's and an older stored ``value_infos``."""
    dataset = _dataset(organization, workspace)
    question = _text_column(dataset, "question")
    answer = _text_column(dataset, "answer")
    first = Row.objects.create(dataset=dataset, order=0)
    second = Row.objects.create(dataset=dataset, order=1)
    usage = {"response_time": 12, "usage": {"total_tokens": 7}}
    for column, value, value_infos in (
        (question, "Which region?", None),
        (answer, "Paris", json.dumps({"metadata": json.dumps(usage)})),
    ):
        Cell.objects.create(
            dataset=dataset,
            row=first,
            column=column,
            value=value,
            value_infos=value_infos,
            status=CellStatus.PASS.value,
        )
    Cell.objects.create(
        dataset=dataset, row=second, column=answer, value="Rome", value_infos=[]
    )
    return SimpleNamespace(
        dataset=dataset, answer=answer, question=question, first=first, second=second
    )


def _row_request(rows):
    return (
        f"/model-hub/develops/{rows.dataset.pk}/get-row-data/",
        {"row_id": str(rows.first.pk), "filters": [], "sort": []},
    )


def _refused_write(response):
    assert response.status_code == 403, response.content
    assert WRITE_REFUSED in response.content.decode()


def _read(client, url, body):
    """Post a read and prove that no product table was written."""
    with CaptureQueriesContext(connection) as queries:
        response = client.post(url, body, format="json")
    assert [q["sql"] for q in queries if STORES.match(q["sql"])] == []
    return response


def _nothing_for(outsider, workspace, url, body, *hidden):
    own = outsider.post(url, body, format="json")
    assert own.status_code in (400, 404), own.content
    # The same person names the workspace they have no seat in.
    outsider.defaults["HTTP_X_WORKSPACE_ID"] = str(workspace.pk)
    outsider._credentials.pop("HTTP_X_WORKSPACE_ID")
    foreign = outsider.post(url, body, format="json")
    assert foreign.status_code == 403, foreign.content
    for text in hidden:
        assert text not in own.content.decode() + foreign.content.decode()


def test_a_viewer_opens_a_dataset_row(viewer, rows):
    response = _read(viewer, *_row_request(rows))

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["next"] == {"row_id": [str(rows.second.pk)]}
    answer = result["current"][str(rows.answer.pk)]
    assert answer["cell_value"] == "Paris"
    assert answer["metadata"]["response_time_ms"] == 12
    assert answer["metadata"]["token_count"] == 7
    assert result["current"][str(rows.question.pk)]["cell_value"] == "Which region?"


def test_a_viewer_opens_a_row_of_a_dataset_stored_without_a_workspace(viewer, rows):
    Dataset.no_workspace_objects.filter(pk=rows.dataset.pk).update(workspace=None)

    response = _read(viewer, *_row_request(rows))

    assert response.status_code == 200, response.content
    assert Dataset.no_workspace_objects.get(pk=rows.dataset.pk).workspace_id is None


def test_a_viewers_api_key_reads_a_row_and_cannot_delete_it(
    organization, workspace, rows
):
    person = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="viewer-key",
    )
    key = OrgApiKey.objects.create(
        name="viewer key", organization=organization, type="user", user=person
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )

    assert _read(client, *_row_request(rows)).status_code == 200
    _refused_write(
        client.delete(
            f"/model-hub/develops/{rows.dataset.pk}/delete_row/",
            {"row_ids": [str(rows.first.pk)]},
            format="json",
        )
    )
    assert Row.no_workspace_objects.filter(pk=rows.first.pk, deleted=False).exists()


def test_a_viewer_still_cannot_delete_the_row(viewer, rows):
    _refused_write(
        viewer.delete(
            f"/model-hub/develops/{rows.dataset.pk}/delete_row/",
            {"row_ids": [str(rows.first.pk)]},
            format="json",
        )
    )
    assert Row.no_workspace_objects.filter(pk=rows.first.pk, deleted=False).exists()


def test_a_row_stays_inside_its_workspace(outsider, workspace, rows):
    _nothing_for(outsider, workspace, *_row_request(rows), "Paris", "Which region?")


@pytest.mark.parametrize("workspace_level", [None, "none", "view"])
def test_a_row_is_open_to_exactly_who_sees_the_table(viewer, rows, workspace_level):
    """An access level an earlier build saved decides the same for both."""
    if workspace_level:
        DatasetAccessRecord.objects.create(
            dataset=rows.dataset, workspace_level=workspace_level
        )

    table = viewer.get(f"/model-hub/develops/{rows.dataset.pk}/get-dataset-table/")
    row = viewer.post(*_row_request(rows), format="json")

    assert row.status_code == table.status_code, (row.content, table.content)
    assert ("Paris" in row.content.decode()) is ("Paris" in table.content.decode())


@pytest.fixture
def experiment(organization, workspace, rows):
    snapshot = _dataset(
        organization,
        workspace,
        name="Regions snapshot",
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    base = _text_column(snapshot, "answer", source_id=str(rows.answer.pk))
    run = _text_column(
        snapshot,
        "run",
        source=SourceChoices.EXPERIMENT.value,
        status=StatusType.COMPLETED.value,
    )
    row = Row.objects.create(dataset=snapshot, order=0)
    for column, value, value_infos in (
        (base, "Paris", json.dumps({"reason": "older text"})),
        (run, "Paris, France", {"reason": "stored as an object"}),
    ):
        Cell.objects.create(
            dataset=snapshot,
            row=row,
            column=column,
            value=value,
            value_infos=value_infos,
            status=CellStatus.PASS.value,
        )
    item = ExperimentsTable.objects.create(
        name="Two prompts",
        dataset=rows.dataset,
        snapshot_dataset=snapshot,
        column=base,
        status=StatusType.COMPLETED.value,
    )
    return SimpleNamespace(
        item=item,
        row=row,
        base=base,
        run=run,
        url="/model-hub/experiments/v2/row-diff/",
        body={
            "experiment_id": str(item.pk),
            "column_ids": [str(base.pk), str(run.pk)],
            "row_ids": [str(row.pk)],
            "compare_column_ids": [str(run.pk)],
        },
    )


def test_a_viewer_steps_through_an_experiments_rows(viewer, experiment):
    response = _read(viewer, experiment.url, experiment.body)

    assert response.status_code == 200, response.content
    cells = response.json()["result"][str(experiment.row.pk)]
    assert cells[str(experiment.run.pk)]["cell_value"] == "Paris, France"
    assert cells[str(experiment.run.pk)]["cell_diff_value"]
    assert cells[str(experiment.base.pk)]["value_infos"] == {"reason": "older text"}


def test_a_viewer_still_cannot_choose_an_experiments_winner(viewer, experiment):
    _refused_write(
        viewer.post(
            f"/model-hub/experiments/v2/{experiment.item.pk}/compare-experiments/",
            {"weights": {}},
            format="json",
        )
    )


def test_an_experiments_rows_stay_inside_its_workspace(outsider, workspace, experiment):
    _nothing_for(outsider, workspace, experiment.url, experiment.body, "Paris")


@pytest.fixture
def tree(organization, workspace):
    child = EvalTemplate.no_workspace_objects.create(
        name="child-of-this-workspace",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        template_type="single",
        config={"required_keys": ["output", "expected"]},
        output_type_normalized="pass_fail",
    )
    return {
        "root": "n1",
        "output_type": "score",
        "nodes": [
            {
                "id": "n1",
                "kind": "eval",
                "template_id": str(child.pk),
                "answers": [
                    {"label": "Pass", "next": "yes"},
                    {"label": "Fail", "next": "no"},
                ],
            },
            {"id": "yes", "kind": "leaf", "label": "Near", "score": 1},
            {"id": "no", "kind": "leaf", "label": "No", "score": 0},
        ],
    }


TREE_INPUTS = "/model-hub/eval-templates/dag/inputs/"


def test_a_viewer_reads_a_decision_trees_inputs_and_cannot_run_it(viewer, tree):
    response = _read(viewer, TREE_INPUTS, {"dag": tree})

    assert response.status_code == 200, response.content
    assert response.json()["result"] == {"required_keys": ["output", "expected"]}
    _refused_write(
        viewer.post(
            "/model-hub/eval-templates/dag/execute-adhoc/",
            {"dag": tree, "output": "answer", "values": {"expected": "Paris"}},
            format="json",
        )
    )


def test_a_decision_trees_evals_stay_inside_their_workspace(outsider, workspace, tree):
    _nothing_for(outsider, workspace, TREE_INPUTS, {"dag": tree}, "expected")


@pytest.fixture
def prompt(organization, workspace, user, monkeypatch):
    template = PromptTemplate.no_workspace_objects.create(
        name="Describe a region",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    for version in ("v1", "v2"):
        PromptVersion.no_workspace_objects.create(
            original_template=template,
            template_version=version,
            prompt_config_snapshot={
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": f"Region of {version}"}],
                    }
                ],
                "configuration": {"model": "gpt-4o-mini"},
            },
            variable_names={},
            is_draft=False,
        )
    runs = Mock()
    monkeypatch.setattr(prompt_views, "_PROMPT_TEMPLATE_EXECUTOR", runs)
    return SimpleNamespace(
        runs=runs,
        url=f"/model-hub/prompt-templates/{template.pk}/compare-versions/",
        body={"versions": ["v1", "v2"]},
    )


@pytest.mark.parametrize("extra", [{}, {"is_run": False}, {"is_run": None}])
def test_a_viewer_opens_two_prompt_versions(viewer, prompt, extra):
    response = _read(viewer, prompt.url, {**prompt.body, **extra})

    assert response.status_code == 200, response.content
    versions = response.json()["result"]["data"]
    assert [item["template_version"] for item in versions] == ["v1", "v2"]
    assert "Region of v2" in json.dumps(versions[1]["prompt_config_snapshot"])
    prompt.runs.submit.assert_not_called()


@pytest.mark.parametrize(
    "is_run", [True, "true", "prompt", "eval", '"prompt"', "", 0, 1, [], {}]
)
def test_a_viewer_cannot_run_the_compared_versions(viewer, prompt, is_run):
    _refused_write(
        viewer.post(prompt.url, {**prompt.body, "is_run": is_run}, format="json")
    )
    prompt.runs.submit.assert_not_called()


def test_a_member_still_runs_the_compared_versions(organization, workspace, prompt):
    member = _member_client(organization, workspace)

    response = member.post(prompt.url, {**prompt.body, "is_run": True}, format="json")

    assert response.status_code == 200, response.content
    assert prompt.runs.submit.call_count == 2


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"data": "{", "content_type": "application/json"}, id="broken"),
        pytest.param(
            {"data": "{}", "content_type": "application/json; charset=utf-16"},
            id="charset",
        ),
        pytest.param({"data": "v1", "content_type": "text/plain"}, id="type"),
        pytest.param(
            {"data": {"versions": "v" * 80}, "format": "multipart"}, id="too large"
        ),
    ],
)
def test_a_body_that_cannot_be_read_is_no_bad_sign_in(
    organization, workspace, prompt, settings, body
):
    """The sign-in looks into this body; the view is the one to refuse it."""
    member = _member_client(organization, workspace)
    viewer = _viewer_client(organization, workspace)
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 64

    response = member.post(prompt.url, **body)

    assert response.status_code == 400, response.content
    _refused_write(viewer.post(prompt.url, **body))
    prompt.runs.submit.assert_not_called()


def test_prompt_versions_stay_inside_their_workspace(outsider, workspace, prompt):
    _nothing_for(outsider, workspace, prompt.url, prompt.body, "Region of")


@pytest.fixture
def runs(organization, workspace):
    project = Project.objects.create(
        name="Prototype",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={},
    )
    version = ProjectVersion.objects.create(
        project=project, name="Visible run", version="v1", metadata={}, config=[]
    )
    trace = Trace.objects.create(project=project, project_version=version, name="One")
    ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:12]}",
        project=project,
        project_version=version,
        trace=trace,
        name="Root",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=3),
        end_time=timezone.now(),
        latency_ms=250,
        cost=0.02,
        status="OK",
    )
    return SimpleNamespace(
        version=version,
        url="/tracer/project-version/get_export_data/",
        body={"project_id": str(project.pk)},
    )


def test_a_viewer_exports_the_runs_on_the_page(viewer, runs):
    response = _read(viewer, runs.url, runs.body)

    assert response.status_code == 200
    header, line = b"".join(response.streaming_content).decode().strip().splitlines()
    assert header == "id,rank,avg_cost,avg_latency,run_name"
    assert line == f"{runs.version.pk},0,0.02,250.0,Visible run - v1"


def test_a_viewer_still_cannot_delete_a_run(viewer, runs):
    _refused_write(
        viewer.post(
            "/tracer/project-version/delete_runs/",
            {"ids": [str(runs.version.pk)]},
            format="json",
        )
    )
    assert ProjectVersion.no_workspace_objects.filter(
        pk=runs.version.pk, deleted=False
    ).exists()


def test_a_projects_runs_stay_inside_their_workspace(outsider, workspace, runs):
    _nothing_for(outsider, workspace, runs.url, runs.body, "Visible run")


def test_a_person_of_no_workspace_here_reads_none_of_it(rows, experiment, runs):
    """Someone of another organization, signed in to their own workspace."""
    tenant = make_tenant("viewer-reads")
    tenant["user"].set_password("testpassword123")
    tenant["user"].save()
    stranger = _jwt_client(tenant["user"], tenant["org"], tenant["workspace"])

    for url, body in (
        _row_request(rows),
        (experiment.url, experiment.body),
        (runs.url, runs.body),
    ):
        response = stranger.post(url, body, format="json")
        assert response.status_code in (400, 404), response.content
        assert "Paris" not in response.content.decode()
        assert "Visible run" not in response.content.decode()
