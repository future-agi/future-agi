"""Regression tests for adding scored experiment rows to annotation queues."""

import json
import uuid

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.utils.annotation_queue_experiment_results import (
    resolve_source_content,
    resolve_source_preview,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context


def _make_tenant(prefix: str):
    org = Organization.objects.create(name=f"{prefix} Org")
    user = User.objects.create_user(
        email=f"{prefix.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Admin",
        organization=org,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix} Workspace",
        organization=org,
        is_default=True,
        created_by=user,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={"level": Level.OWNER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={"level": Level.WORKSPACE_ADMIN, "is_active": True},
    )
    return org, workspace, user


def _auth_client(user, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    set_workspace_context(workspace=workspace, organization=user.organization)
    return client


def _make_scored_experiment_fixture(prefix: str, *, score_refs=None):
    org, workspace, user = _make_tenant(prefix)
    client = _auth_client(user, workspace)

    dataset = Dataset.objects.create(
        name=f"{prefix} Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="What is 2+2?")

    version = DatasetVersion.objects.create(
        dataset=dataset,
        organization=org,
        workspace=workspace,
        created_by=user,
        content_hash=uuid.uuid4().hex,
    )
    ex_id = uuid.uuid4()
    DatasetVersionItem.objects.create(
        dataset_version=version,
        example_id=ex_id,
        legacy_row=row,
        input={"question": "What is 2+2?"},
        expected={"answer": "4"},
        metadata={"legacy_row_id": str(row.id)},
    )
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        expected_items=[(ex_id, 1)],
        metadata={"name": "Math Run"},
    )
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(
        status=ExperimentRun.Status.COMPLETED
    )
    run_item = ExperimentRunItem.objects.create(
        run=run,
        example_id=ex_id,
        trial_number=1,
        status=ExperimentRunItem.Status.COMPLETED,
        input={"question": "What is 2+2?"},
        expected={"answer": "4"},
        output={"answer": "4"},
        score_refs=list(score_refs) if score_refs is not None else [],
    )
    return {
        "org": org,
        "workspace": workspace,
        "user": user,
        "client": client,
        "dataset": dataset,
        "row": row,
        "version": version,
        "example_id": ex_id,
        "run": run,
        "run_item": run_item,
    }


@pytest.mark.django_db
def test_experiment_results_to_annotation_queue_e2e():
    """Experiment results expose row_id/legacy_row_id and round-trip into annotation queues."""
    fx = _make_scored_experiment_fixture("ResultsQueue")
    client = fx["client"]
    dataset = fx["dataset"]
    row = fx["row"]
    run = fx["run"]
    org = fx["org"]
    workspace = fx["workspace"]
    user = fx["user"]

    # AC1: /datasets/<id>/results/ exposes row_id & legacy_row_id
    results_resp = client.get(
        f"/model-hub/datasets/{dataset.id}/results/", {"runs": str(run.id)}
    )
    assert results_resp.status_code == status.HTTP_200_OK, results_resp.data
    rjson = results_resp.json()
    rows_data = rjson.get("rows") or rjson.get("result", {}).get("rows", [])
    assert len(rows_data) >= 1
    assert rows_data[0]["row_id"] == str(row.id)
    assert rows_data[0]["legacy_row_id"] == str(row.id)

    # AC2: Add experiment result row to annotation queue with experiment metadata
    queue = AnnotationQueue.objects.create(
        name="Experiment Review Queue",
        organization=org,
        workspace=workspace,
        created_by=user,
    )
    exp_meta = {
        "example_id": str(fx["example_id"]),
        "run_id": str(run.id),
        "input": {"question": "What is 2+2?"},
        "output": "4",
        "scores": {"accuracy": {"value": 1.0, "status": "passed"}},
    }
    add_url = f"/model-hub/annotation-queues/{queue.id}/items/add-items/"
    add_resp = client.post(
        add_url,
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(row.id),
                    "metadata": exp_meta,
                }
            ]
        },
        format="json",
    )
    assert add_resp.status_code == status.HTTP_200_OK, add_resp.data
    add_body = add_resp.json()
    result_block = add_body.get("result", add_body)
    assert result_block.get("added") == 1
    assert result_block.get("errors") == []

    qitem = QueueItem.objects.get(queue=queue, dataset_row_id=row.id, deleted=False)
    assert qitem.metadata.get("kind") == "experiment_result"
    assert qitem.metadata.get("output") == "4"
    assert qitem.metadata.get("scores") == {
        "accuracy": {"value": 1.0, "status": "passed"}
    }
    # Queue item list resolves source_preview with experiment input, output, and scores
    list_resp = client.get(f"/model-hub/annotation-queues/{queue.id}/items/")
    assert list_resp.status_code == status.HTTP_200_OK
    list_body = list_resp.json()
    list_result = list_body.get("result", list_body)
    items_list = list_result.get("results", list_result)
    assert len(items_list) == 1
    listed_preview = items_list[0]["source_preview"]
    assert listed_preview["experiment_result"]["kind"] == "experiment_result"
    assert listed_preview["input"] == {"question": "What is 2+2?"}
    assert listed_preview["output"] == "4"
    assert listed_preview["scores"] == {"accuracy": {"value": 1.0, "status": "passed"}}
    list_text = json.dumps(list_body)
    assert "What is 2+2?" in list_text
    assert "accuracy" in list_text

    # Annotate detail returns resolved source_content with experiment input, output, and scores
    detail_resp = client.get(
        f"/model-hub/annotation-queues/{queue.id}/items/{qitem.id}/annotate-detail/"
    )
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
    detail_payload = detail_resp.json()
    detail_result = detail_payload.get("result", detail_payload)
    detail_item = detail_result.get("item", detail_result)
    source_content = detail_item["source_content"]
    assert source_content["experiment_result"]["kind"] == "experiment_result"
    assert source_content["input"] == {"question": "What is 2+2?"}
    assert source_content["output"] == "4"
    assert source_content["scores"] == {"accuracy": {"value": 1.0, "status": "passed"}}
    assert source_content["fields"]["output"] == "4"
    assert source_content["fields"]["scores"] == {
        "accuracy": {"value": 1.0, "status": "passed"}
    }

    # AC3: Duplicate detection
    dup_resp = client.post(
        add_url,
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(row.id),
                    "metadata": exp_meta,
                }
            ]
        },
        format="json",
    )
    assert dup_resp.status_code == status.HTTP_200_OK
    dup_block = dup_resp.json().get("result", dup_resp.json())
    assert dup_block.get("added") == 0
    assert dup_block.get("duplicates") == 1

    # AC4: Posting an unknown id returns HTTP 400 with status=False
    bad_resp = client.post(
        add_url,
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(uuid.uuid4()),
                }
            ]
        },
        format="json",
    )
    assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert bad_resp.json().get("status") is False


@pytest.mark.django_db
def test_add_experiment_row_via_example_id_enriches_from_db():
    """Adding by example_id without explicit output/scores enriches from ExperimentRunItem."""
    fx = _make_scored_experiment_fixture(
        "ExampleEnrich",
        score_refs=[
            {
                "metric_id": "accuracy",
                "name": "accuracy",
                "value": 1.0,
                "status": "passed",
                "reason": "Exact match",
            }
        ],
    )
    client = fx["client"]
    queue = AnnotationQueue.objects.create(
        name="DB Enrich Queue",
        organization=fx["org"],
        workspace=fx["workspace"],
        created_by=fx["user"],
    )

    add_resp = client.post(
        f"/model-hub/annotation-queues/{queue.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(fx["example_id"]),
                }
            ]
        },
        format="json",
    )
    assert add_resp.status_code == status.HTTP_200_OK, add_resp.data
    qitem = QueueItem.objects.get(
        queue=queue, dataset_row_id=fx["row"].id, deleted=False
    )
    assert qitem.metadata["kind"] == "experiment_result"
    assert qitem.metadata["example_id"] == str(fx["example_id"])
    assert qitem.metadata["run_id"] == str(fx["run"].id)
    assert qitem.metadata["input"] == {"question": "What is 2+2?"}
    assert qitem.metadata["output"] == {"answer": "4"}
    assert qitem.metadata["scores"] == {
        "accuracy": {
            "value": 1.0,
            "status": "passed",
            "reason": "Exact match",
        }
    }

    preview = resolve_source_preview(qitem)
    assert preview["experiment_result"]["kind"] == "experiment_result"
    assert preview["output"] == {"answer": "4"}
    assert preview["scores"]["accuracy"]["value"] == 1.0

    content = resolve_source_content(qitem)
    assert content["experiment_result"]["kind"] == "experiment_result"
    assert content["output"] == {"answer": "4"}
    assert content["fields"]["output"] == {"answer": "4"}
    assert content["fields"]["scores"]["accuracy"]["value"] == 1.0


@pytest.mark.django_db
def test_plain_dataset_row_add_does_not_mark_experiment_result():
    """Plain dataset_row items without experiment metadata stay standard dataset rows."""
    fx = _make_scored_experiment_fixture("PlainRow")
    client = fx["client"]
    queue = AnnotationQueue.objects.create(
        name="Plain Row Queue",
        organization=fx["org"],
        workspace=fx["workspace"],
        created_by=fx["user"],
    )

    add_resp = client.post(
        f"/model-hub/annotation-queues/{queue.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(fx["row"].id),
                }
            ]
        },
        format="json",
    )
    assert add_resp.status_code == status.HTTP_200_OK, add_resp.data
    qitem = QueueItem.objects.get(
        queue=queue, dataset_row_id=fx["row"].id, deleted=False
    )
    assert qitem.metadata == {}
    preview = resolve_source_preview(qitem)
    assert "experiment_result" not in preview
    content = resolve_source_content(qitem)
    assert "experiment_result" not in content


@pytest.mark.django_db
def test_results_grid_exposes_row_id_from_metadata_fallback():
    """results_grid rows expose row_id/legacy_row_id even when only metadata carries legacy_row_id."""
    org, workspace, user = _make_tenant("MetaRowId")
    client = _auth_client(user, workspace)

    dataset = Dataset.objects.create(
        name="Meta RowId Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    row = Row.objects.create(dataset=dataset, order=0)
    version = DatasetVersion.objects.create(
        dataset=dataset,
        organization=org,
        workspace=workspace,
        created_by=user,
        content_hash=uuid.uuid4().hex,
    )
    ex_id = uuid.uuid4()
    DatasetVersionItem.objects.create(
        dataset_version=version,
        example_id=ex_id,
        legacy_row=None,
        input={"question": "Fallback?"},
        expected={"answer": "yes"},
        metadata={"legacy_row_id": str(row.id)},
    )
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        expected_items=[(ex_id, 1)],
        metadata={"name": "Fallback Run"},
    )
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(
        status=ExperimentRun.Status.COMPLETED
    )
    ExperimentRunItem.objects.create(
        run=run,
        example_id=ex_id,
        trial_number=1,
        status=ExperimentRunItem.Status.COMPLETED,
        input={"question": "Fallback?"},
        output="yes",
    )

    resp = client.get(
        f"/model-hub/datasets/{dataset.id}/results/", {"runs": str(run.id)}
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    rows_data = resp.json().get("rows") or resp.json().get("result", {}).get("rows", [])
    assert len(rows_data) == 1
    assert rows_data[0]["row_id"] == str(row.id)
    assert rows_data[0]["legacy_row_id"] == str(row.id)
