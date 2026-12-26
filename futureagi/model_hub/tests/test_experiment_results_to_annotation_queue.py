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


def _make_scored_experiment_fixture(
    prefix: str,
    *,
    score_refs=None,
    org=None,
    workspace=None,
    user=None,
    output=None,
):
    if org is None or workspace is None or user is None:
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
        output={"answer": "4"} if output is None else output,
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

    # Attach server-side score_refs to the run item before adding to the annotation queue
    fx["run_item"].score_refs = [
        {
            "metric_id": "accuracy",
            "name": "accuracy",
            "value": 1.0,
            "status": "passed",
            "reason": "Exact match",
        }
    ]
    fx["run_item"].save(update_fields=["score_refs"])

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

    expected_scores = {
        "accuracy": {
            "value": 1.0,
            "status": "passed",
            "reason": "Exact match",
        }
    }
    qitem = QueueItem.objects.get(queue=queue, dataset_row_id=row.id, deleted=False)
    assert qitem.metadata.get("kind") == "experiment_result"
    assert qitem.metadata.get("output") == {"answer": "4"}
    assert qitem.metadata.get("scores") == expected_scores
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
    assert listed_preview["output"] == {"answer": "4"}
    assert listed_preview["scores"] == expected_scores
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
    assert source_content["output"] == {"answer": "4"}
    assert source_content["scores"] == expected_scores
    assert source_content["fields"]["output"] == {"answer": "4"}
    assert source_content["fields"]["scores"] == expected_scores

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
@pytest.mark.parametrize(
    "metadata",
    [
        {"input": {"q": "mine"}, "scores": {"mine": 0.5}, "batch": "7"},
        {"output": "mine", "run_id": "nightly-7", "experiment_id": "mine"},
        {"example_id": "row-7", "input": "mine", "output": "mine"},
        {"example_id": str(uuid.uuid4()), "output": "mine", "run_id": None},
    ],
)
@pytest.mark.parametrize("has_run", [True, False])
def test_callers_own_metadata_is_stored_as_sent(metadata, has_run):
    """Metadata that names no recorded experiment result keeps the caller's
    values, on a row with a recorded run and on one without."""
    fx = _make_scored_experiment_fixture("OwnMetadata")
    if not has_run:
        ExperimentRunItem.no_workspace_objects.filter(pk=fx["run_item"].pk).delete()
    queue = AnnotationQueue.objects.create(
        name="Own Metadata Queue",
        organization=fx["org"],
        workspace=fx["workspace"],
        created_by=fx["user"],
    )

    add_resp = fx["client"].post(
        f"/model-hub/annotation-queues/{queue.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(fx["row"].id),
                    "metadata": metadata,
                }
            ]
        },
        format="json",
    )

    assert add_resp.status_code == status.HTTP_200_OK, add_resp.data
    qitem = QueueItem.objects.get(
        queue=queue, dataset_row_id=fx["row"].id, deleted=False
    )
    assert qitem.metadata == metadata
    assert "experiment_result" not in resolve_source_preview(qitem)
    assert "experiment_result" not in resolve_source_content(qitem)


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


def _make_second_workspace_in_org(org, prefix: str):
    user_b = User.objects.create_user(
        email=f"{prefix.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Admin",
        organization=org,
    )
    ws_b = Workspace.objects.create(
        name=f"{prefix} Workspace",
        organization=org,
        is_default=False,
        created_by=user_b,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user_b,
        organization=org,
        defaults={"level": Level.MEMBER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user_b,
        workspace=ws_b,
        defaults={"level": Level.WORKSPACE_ADMIN, "is_active": True},
    )
    return ws_b, user_b


@pytest.mark.django_db
def test_cross_workspace_example_id_does_not_leak_output():
    """Workspace A cannot exfiltrate Workspace B experiment output/scores via metadata.example_id."""
    a = _make_scored_experiment_fixture("WsA")
    ws_b, user_b = _make_second_workspace_in_org(a["org"], "WsB")
    secret_output = {"secret": "workspace-B-output"}
    b = _make_scored_experiment_fixture(
        "WsB",
        org=a["org"],
        workspace=ws_b,
        user=user_b,
        output=secret_output,
        score_refs=[
            {
                "metric_id": "secret_metric",
                "name": "secret_metric",
                "value": 0.99,
                "status": "passed",
                "reason": "Workspace B secret reason",
            }
        ],
    )

    # Switch workspace context back to Workspace A before issuing A request
    client_a = _auth_client(a["user"], a["workspace"])
    queue_a = AnnotationQueue.objects.create(
        name="WsA Queue",
        organization=a["org"],
        workspace=a["workspace"],
        created_by=a["user"],
    )

    resp = client_a.post(
        f"/model-hub/annotation-queues/{queue_a.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(a["row"].id),
                    "metadata": {"example_id": str(b["example_id"])},
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qi = QueueItem.objects.get(queue=queue_a, dataset_row_id=a["row"].id, deleted=False)
    assert qi.metadata.get("output") != secret_output
    assert (qi.source_preview or {}).get("output") != secret_output
    assert qi.metadata.get("example_id") != str(b["example_id"])
    assert qi.metadata.get("kind") != "experiment_result"
    assert "secret_metric" not in json.dumps(qi.metadata)
    assert "workspace-B-output" not in json.dumps(qi.source_preview or {})


@pytest.mark.django_db
def test_cross_org_example_id_does_not_leak():
    """Org A cannot exfiltrate Org B experiment output or run_id via metadata.example_id."""
    a = _make_scored_experiment_fixture("OrgA")
    secret_output = {"secret": "org-B-output"}
    b = _make_scored_experiment_fixture(
        "OrgB",
        output=secret_output,
        score_refs=[
            {
                "metric_id": "org_b_metric",
                "name": "org_b_metric",
                "value": 0.88,
                "status": "passed",
            }
        ],
    )

    client_a = _auth_client(a["user"], a["workspace"])
    queue_a = AnnotationQueue.objects.create(
        name="OrgA Queue",
        organization=a["org"],
        workspace=a["workspace"],
        created_by=a["user"],
    )

    resp = client_a.post(
        f"/model-hub/annotation-queues/{queue_a.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(a["row"].id),
                    "metadata": {"example_id": str(b["example_id"])},
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qi = QueueItem.objects.get(queue=queue_a, dataset_row_id=a["row"].id, deleted=False)
    assert qi.metadata.get("output") != secret_output
    assert (qi.source_preview or {}).get("output") != secret_output
    assert qi.metadata.get("run_id") != str(b["run"].id)
    assert qi.metadata.get("example_id") != str(b["example_id"])
    assert qi.metadata.get("kind") != "experiment_result"


@pytest.mark.django_db
def test_server_output_and_scores_override_client_forged_values():
    """Authoritative server output, input, and scores override client-forged metadata values."""
    a = _make_scored_experiment_fixture(
        "ForgeGuard",
        output={"answer": "authoritative-4"},
        score_refs=[
            {
                "metric_id": "accuracy",
                "name": "accuracy",
                "value": 1.0,
                "status": "passed",
                "reason": "Verified server score",
            }
        ],
    )
    client_a = a["client"]
    queue_a = AnnotationQueue.objects.create(
        name="Forge Guard Queue",
        organization=a["org"],
        workspace=a["workspace"],
        created_by=a["user"],
    )

    resp = client_a.post(
        f"/model-hub/annotation-queues/{queue_a.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(a["row"].id),
                    "metadata": {
                        "example_id": str(a["example_id"]),
                        "run_id": str(a["run"].id),
                        "input": {"question": "FORGED"},
                        "output": "FORGED",
                        "scores": {"accuracy": {"value": 0.0, "status": "failed"}},
                    },
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qi = QueueItem.objects.get(queue=queue_a, dataset_row_id=a["row"].id, deleted=False)
    assert qi.metadata.get("kind") == "experiment_result"
    assert qi.metadata["output"] == a["run_item"].output
    assert qi.metadata["output"] != "FORGED"
    assert qi.metadata["input"] == a["run_item"].input
    assert qi.metadata["scores"] == {
        "accuracy": {
            "value": 1.0,
            "status": "passed",
            "reason": "Verified server score",
        }
    }
    assert qi.source_preview is not None
    assert qi.source_preview["output"] == a["run_item"].output
    assert qi.source_preview["input"] == a["run_item"].input
    assert qi.source_preview["scores"]["accuracy"]["value"] == 1.0


@pytest.mark.django_db
def test_cross_workspace_run_id_does_not_leak_output():
    """Supplying a valid Workspace A example_id with a foreign Workspace B run_id does not leak Workspace B run data."""
    a = _make_scored_experiment_fixture("RunWsA", output={"answer": "ws-a-answer"})
    ws_b, user_b = _make_second_workspace_in_org(a["org"], "RunWsB")
    secret_output = {"secret": "workspace-B-run-output"}
    b = _make_scored_experiment_fixture(
        "RunWsB",
        org=a["org"],
        workspace=ws_b,
        user=user_b,
        output=secret_output,
    )

    client_a = _auth_client(a["user"], a["workspace"])
    queue_a = AnnotationQueue.objects.create(
        name="RunWsA Queue",
        organization=a["org"],
        workspace=a["workspace"],
        created_by=a["user"],
    )

    resp = client_a.post(
        f"/model-hub/annotation-queues/{queue_a.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(a["row"].id),
                    "metadata": {
                        "example_id": str(a["example_id"]),
                        "run_id": str(b["run"].id),
                    },
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qi = QueueItem.objects.get(queue=queue_a, dataset_row_id=a["row"].id, deleted=False)
    assert qi.metadata.get("run_id") != str(b["run"].id)
    assert qi.metadata.get("output") != secret_output
    assert (qi.source_preview or {}).get("output") != secret_output
    assert qi.metadata.get("kind") != "experiment_result"


@pytest.mark.django_db
def test_opaque_caller_binding_metadata_is_preserved_on_plain_dataset_row():
    """Caller-supplied opaque experiment_id/run_id bindings are preserved when no run exists."""
    org, workspace, user = _make_tenant("OpaqueBind")
    client = _auth_client(user, workspace)
    dataset = Dataset.objects.create(
        name="OpaqueBind Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    row = Row.objects.create(dataset=dataset, order=0)
    queue = AnnotationQueue.objects.create(
        name="OpaqueBind Queue",
        organization=org,
        workspace=workspace,
        created_by=user,
    )
    binding = {"experiment_id": str(uuid.uuid4()), "run_id": "run-xyz"}
    resp = client.post(
        f"/model-hub/annotation-queues/{queue.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(row.id),
                    "metadata": binding,
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qi = QueueItem.objects.get(queue=queue, dataset_row_id=row.id, deleted=False)
    assert qi.metadata == binding
    assert qi.metadata.get("kind") != "experiment_result"


@pytest.mark.django_db
def test_cross_workspace_bare_run_id_is_stripped_without_leaking():
    """A foreign workspace ExperimentRun UUID passed alone as metadata.run_id is stripped."""
    a = _make_scored_experiment_fixture("BareRunWsA", output={"answer": "ws-a-answer"})
    ws_b, user_b = _make_second_workspace_in_org(a["org"], "BareRunWsB")
    secret_output = {"secret": "workspace-B-bare-run-output"}
    b = _make_scored_experiment_fixture(
        "BareRunWsB",
        org=a["org"],
        workspace=ws_b,
        user=user_b,
        output=secret_output,
    )

    client_a = _auth_client(a["user"], a["workspace"])
    queue_a = AnnotationQueue.objects.create(
        name="BareRunWsA Queue",
        organization=a["org"],
        workspace=a["workspace"],
        created_by=a["user"],
    )
    resp = client_a.post(
        f"/model-hub/annotation-queues/{queue_a.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(a["row"].id),
                    "metadata": {"run_id": str(b["run"].id), "note": "keep"},
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qi = QueueItem.objects.get(queue=queue_a, dataset_row_id=a["row"].id, deleted=False)
    assert qi.metadata == {"note": "keep"}
    assert (qi.source_preview or {}).get("output") != secret_output


@pytest.mark.django_db
def test_unverified_experiment_result_payload_strips_reserved_keys_keeps_custom():
    """Unverified kind=experiment_result payloads strip reserved keys while keeping custom fields."""
    org, workspace, user = _make_tenant("UnverifiedExp")
    client = _auth_client(user, workspace)
    dataset = Dataset.objects.create(
        name="UnverifiedExp Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    row = Row.objects.create(dataset=dataset, order=0)
    queue = AnnotationQueue.objects.create(
        name="UnverifiedExp Queue",
        organization=org,
        workspace=workspace,
        created_by=user,
    )
    resp = client.post(
        f"/model-hub/annotation-queues/{queue.id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(row.id),
                    "metadata": {
                        "kind": "experiment_result",
                        "output": "FORGED",
                        "scores": {"acc": {"value": 1.0}},
                        "custom_note": "keep-me",
                    },
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    qi = QueueItem.objects.get(queue=queue, dataset_row_id=row.id, deleted=False)
    assert qi.metadata == {"custom_note": "keep-me"}
