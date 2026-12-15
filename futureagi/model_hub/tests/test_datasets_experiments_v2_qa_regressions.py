"""End-to-end PG16 regression tests for Datasets & Experiments V2."""

import base64
import dataclasses
import io
import json
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from django.conf import settings
from django.core.management import CommandError, call_command
from django.test import override_settings
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.dataset_version_save import (
    save_version,
    saved_rows,
    snapshot_size_warning,
)
from model_hub.services.key_at_rest import KEY_FIX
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


@pytest.mark.django_db
def test_large_dataset_version_save_read_and_restore_over_10k_rows():
    """Datasets with >10,000 rows save, read, and restore without silent truncation."""
    org, workspace, user = _make_tenant("LargeVersion")
    set_workspace_context(workspace=workspace, organization=org)

    dataset = Dataset.objects.create(
        name="Large 10500 Row Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="prompt",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])

    total = 10_500
    rows = [Row(dataset=dataset, order=i) for i in range(total)]
    Row.objects.bulk_create(rows, batch_size=2000)
    cells = [
        Cell(dataset=dataset, column=col, row=row, value=f"row-{idx}")
        for idx, row in enumerate(rows)
    ]
    Cell.objects.bulk_create(cells, batch_size=2000)

    class _Req:
        def __init__(self, u, o, w):
            self.user = u
            self.organization = o
            self.workspace = w

    req = _Req(user, org, workspace)

    # Save version 1 with 10,500 rows (must not truncate at 10,000)
    v1_version, _ = save_version(
        req,
        dataset.id,
        {
            "base_version_id": None,
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(rows[0].id),
                    "column_id": str(col.id),
                    "value": "row-0-v1",
                }
            ],
        },
    )
    v1 = DatasetVersion.objects.get(id=v1_version.id)
    assert (
        DatasetVersionItem.objects.filter(dataset_version=v1, deleted=False).count()
        == total
    )
    loaded_v1 = saved_rows(v1)
    assert len(loaded_v1) == total

    # Mutate a cell and soft-delete 50 rows; saved v1 snapshot stays intact
    first_cell = Cell.objects.filter(dataset=dataset, row=rows[0], column=col).first()
    first_cell.value = "mutated-value"
    first_cell.save(update_fields=["value"])
    delete_ids = [r.id for r in rows[10:60]]
    Row.objects.filter(id__in=delete_ids).update(deleted=True)
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == total - 50
    assert len(saved_rows(v1)) == total

    # Restore v1 cleanly (with unlimited plan row quota in test)
    from unittest.mock import patch

    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    ):
        v2_version, _ = save_version(
            req,
            dataset.id,
            {"base_version_id": v1.id, "restore_from": str(v1.id), "operations": []},
        )
    v2 = DatasetVersion.objects.get(id=v2_version.id)
    assert (
        DatasetVersionItem.objects.filter(dataset_version=v2, deleted=False).count()
        == total
    )
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == total
    assert len(saved_rows(v2)) == total

    # Verify snapshot size warning helper reports thresholds cleanly
    small_warn = snapshot_size_warning(row_count=100)
    assert small_warn["exceeds_rows"] is False
    assert not small_warn["warning"]
    huge_warn = snapshot_size_warning(row_count=10_000_000)
    assert huge_warn["exceeds_rows"] is True
    assert bool(huge_warn["warning"])


@pytest.mark.django_db
def test_experiment_results_to_annotation_queue_e2e():
    """Experiment results expose row_id/legacy_row_id and round-trip into annotation queues."""
    org, workspace, user = _make_tenant("ResultsQueue")
    client = _auth_client(user, workspace)
    try:
        dataset = Dataset.objects.create(
            name="Results Queue Dataset",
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
        from model_hub.services.experiment_run_creation import create_experiment_run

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
        ExperimentRunItem.objects.create(
            run=run,
            example_id=ex_id,
            trial_number=1,
            status=ExperimentRunItem.Status.COMPLETED,
            input={"question": "What is 2+2?"},
            expected={"answer": "4"},
            output={"answer": "4"},
        )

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
            "kind": "experiment_result",
            "run_id": str(run.id),
            "input": {"question": "What is 2+2?"},
            "output": "4",
            "scores": [{"name": "accuracy", "value": 1.0}],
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
        assert qitem.metadata.get("scores") == [{"name": "accuracy", "value": 1.0}]

        list_resp = client.get(f"/model-hub/annotation-queues/{queue.id}/items/")
        assert list_resp.status_code == status.HTTP_200_OK
        list_text = json.dumps(list_resp.json())
        assert "What is 2+2?" in list_text
        assert "accuracy" in list_text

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

        # AC4: Non-existent source reports structured per-item error (dev SDK parity)
        fail_resp = client.post(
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
        assert fail_resp.status_code == status.HTTP_200_OK
        fail_block = fail_resp.json().get("result", fail_resp.json())
        assert fail_block.get("added") == 0
        assert len(fail_block.get("errors", [])) == 1
        assert fail_block["errors"][0]["code"] == "not_found"
    finally:
        client.stop_workspace_injection()


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_experiment_run_traces_and_paths_without_otel():
    """Run traces and paths endpoints succeed with distinct traces when OTEL_ENABLED=False."""
    org, workspace, user = _make_tenant("RunTraces")
    client = _auth_client(user, workspace)
    try:
        dataset = Dataset.objects.create(
            name="Trace Dataset",
            organization=org,
            workspace=workspace,
            user=user,
            source=DatasetSourceChoices.BUILD.value,
            column_order=[],
            column_config={},
        )
        version = DatasetVersion.objects.create(
            dataset=dataset,
            organization=org,
            workspace=workspace,
            created_by=user,
            content_hash=uuid.uuid4().hex,
        )
        run = ExperimentRun.objects.create(
            dataset_version=version,
            status=ExperimentRun.Status.COMPLETED,
            task_kind=ExperimentRun.TaskKind.PROMPT,
            ordinal=1,
            metadata={"name": "No-OTEL Prompt Run"},
        )

        # Verify experiment_runner does NOT gate trace persistence on span.is_recording()
        runner_src = (
            Path(__file__).resolve().parents[1] / "views" / "experiment_runner.py"
        ).read_text(encoding="utf-8")
        assert "if span.is_recording():" not in runner_src
        assert '"recorded_trace"' in runner_src

        # Persist 2 trials with distinct 32-hex trace_id, 16-hex root_span_id, and recorded_trace
        trace_ids = [uuid.uuid4().hex, uuid.uuid4().hex]
        for idx, tid in enumerate(trace_ids):
            root_span_id = uuid.uuid4().hex[:16]
            llm_span_id = uuid.uuid4().hex[:16]
            ex_id = uuid.uuid4()
            DatasetVersionItem.objects.create(
                dataset_version=version,
                example_id=ex_id,
                input={"prompt": f"hello {idx}"},
            )
            ExperimentRunItem.objects.create(
                run=run,
                example_id=ex_id,
                trial_number=1,
                status=ExperimentRunItem.Status.COMPLETED,
                input={"prompt": f"hello {idx}"},
                output={"text": f"reply {idx}"},
                trace_id=tid,
                root_span_id=root_span_id,
                latency_ms=42.0,
                metadata={
                    "recorded_trace": {
                        "run_id": str(run.id),
                        "example_id": str(ex_id),
                        "trial_number": 1,
                        "trace_id": tid,
                        "root_span_id": root_span_id,
                        "root_span_name": "native.prompt.trial",
                        "start_time": "2026-12-13T00:00:00+00:00",
                        "span_count": 2,
                        "spans": [
                            {
                                "id": root_span_id,
                                "parent_span_id": None,
                                "name": "native.prompt.trial",
                                "span_kind": "CHAIN",
                                "start_time": "2026-12-13T00:00:00+00:00",
                                "duration_ms": 42.0,
                                "status_code": "OK",
                                "span_attributes": {
                                    "fi.experiment.run_id": str(run.id)
                                },
                            },
                            {
                                "id": llm_span_id,
                                "parent_span_id": root_span_id,
                                "name": "gpt-4o-mini",
                                "span_kind": "LLM",
                                "start_time": "2026-12-13T00:00:00+00:00",
                                "duration_ms": 40.0,
                                "total_tokens": 25,
                                "cost": 0.0001,
                                "status_code": "OK",
                                "span_attributes": {
                                    "fi.experiment.run_id": str(run.id),
                                    "llm.model_name": "gpt-4o-mini",
                                },
                            },
                        ],
                    }
                },
            )

        traces_resp = client.get(f"/model-hub/experiment-runs/{run.id}/traces/")
        assert traces_resp.status_code == status.HTTP_200_OK, traces_resp.data
        tbody_raw = traces_resp.json()
        tbody = tbody_raw.get("result", tbody_raw)
        assert tbody["items_with_trace"] == 2
        returned_tids = {t["trace_id"].replace("-", "") for t in tbody["traces"]}
        assert returned_tids == set(trace_ids)

        paths_resp = client.get(f"/model-hub/r4/runs/{run.id}/paths/")
        assert paths_resp.status_code == status.HTTP_200_OK, paths_resp.data
        pbody_raw = paths_resp.json()
        pbody = pbody_raw.get("result", pbody_raw)
        assert len(pbody.get("paths", [])) >= 1
    finally:
        client.stop_workspace_injection()


@pytest.mark.django_db
def test_provider_keys_at_rest_command_and_rolling_deploy_parity():
    """Verify salted-base64 legacy parity, wrapped-token repair, encrypt/revert, and KEY_FIX."""
    assert "--encrypt" not in KEY_FIX

    fernet_key = Fernet.generate_key().decode("ascii")
    org, workspace, user = _make_tenant("KeysAtRest")

    with override_settings(INTEGRATION_ENCRYPTION_KEY=fernet_key):
        api_key = ApiKey.objects.create(
            organization=org,
            provider="openai",
            key="sk-legacy-plain-1234",
            config_json={
                "api_base": "https://api.example.com",
                "token": "cfg-secret",
            },
        )
        custom_model = CustomAIModel.objects.create(
            user_model_id="custom/key-parity-model",
            provider="openai",
            organization=org,
            workspace=workspace,
            user=user,
            key_config={"key": "sk-custom-plain-5678"},
            input_token_cost=1.0,
            output_token_cost=2.0,
        )

        # Default save keeps legacy 16-byte salted base64 for rolling deploy compatibility
        api_key.refresh_from_db()
        custom_model.refresh_from_db()
        assert not str(api_key.key).startswith("enc::")
        assert api_key.actual_key == "sk-legacy-plain-1234"
        assert api_key.decrypt_json() == {
            "api_base": "https://api.example.com",
            "token": "cfg-secret",
        }
        assert custom_model.actual_json == {"key": "sk-custom-plain-5678"}

        # --check succeeds on legacy salted rows
        out = io.StringIO()
        call_command("model_hub_keys_at_rest", "--check", stdout=out)
        assert "0 unreadable" in out.getvalue()

        # --encrypt --confirm encrypts to enc:: and reads cleanly
        out = io.StringIO()
        call_command("model_hub_keys_at_rest", "--encrypt", "--confirm", stdout=out)
        api_key.refresh_from_db()
        custom_model.refresh_from_db()
        assert str(api_key.key).startswith("enc::")
        assert all(str(v).startswith("enc::") for v in api_key.config_json.values())
        assert all(str(v).startswith("enc::") for v in custom_model.key_config.values())
        assert api_key.actual_key == "sk-legacy-plain-1234"
        assert api_key.decrypt_json() == {
            "api_base": "https://api.example.com",
            "token": "cfg-secret",
        }
        assert custom_model.actual_json == {"key": "sk-custom-plain-5678"}

        # Simulate old-pod double-wrap: base64(SECRET_KEY[:16] + enc::...)
        salt = settings.SECRET_KEY[:16].encode("utf-8")
        wrapped_val = base64.b64encode(salt + str(api_key.key).encode("utf-8")).decode(
            "utf-8"
        )
        ApiKey.objects.filter(pk=api_key.pk).update(key=wrapped_val)

        out = io.StringIO()
        with pytest.raises(CommandError, match="1 wrapped"):
            call_command("model_hub_keys_at_rest", "--check", stdout=out)
        assert "1 wrapped" in out.getvalue()

        # --repair-wrapped --confirm unwraps cleanly
        out = io.StringIO()
        call_command(
            "model_hub_keys_at_rest", "--repair-wrapped", "--confirm", stdout=out
        )
        api_key.refresh_from_db()
        assert str(api_key.key).startswith("enc::")
        assert api_key.actual_key == "sk-legacy-plain-1234"

        # --to-legacy --confirm restores salted legacy base64 preserving exact plaintext
        out = io.StringIO()
        call_command("model_hub_keys_at_rest", "--to-legacy", "--confirm", stdout=out)
        api_key.refresh_from_db()
        custom_model.refresh_from_db()
        assert not str(api_key.key).startswith("enc::")
        assert all(not str(v).startswith("enc::") for v in api_key.config_json.values())
        assert all(
            not str(v).startswith("enc::") for v in custom_model.key_config.values()
        )
        assert api_key.actual_key == "sk-legacy-plain-1234"
        assert api_key.decrypt_json() == {
            "api_base": "https://api.example.com",
            "token": "cfg-secret",
        }
        assert custom_model.actual_json == {"key": "sk-custom-plain-5678"}


def test_temporal_experiment_run_control_and_registry_wiring():
    """Verify run_control, run_policy, native_context, and Temporal workflow registry wiring."""
    from tfc.temporal.agent_playground.types import ExecuteGraphInput
    from tfc.temporal.agent_playground.workflows import GraphExecutionWorkflow
    from tfc.temporal.common.registry import (
        get_all_activities as get_activities,
    )
    from tfc.temporal.common.registry import (
        get_all_workflows as get_workflows,
    )
    from tfc.temporal.experiments import run_policy
    from tfc.temporal.experiments.run_control import ControlledRun as ControlFromModule
    from tfc.temporal.experiments.workflows import (
        ControlledRun as ControlFromWorkflows,
    )

    assert ControlFromModule is ControlFromWorkflows
    assert len(dir(run_policy)) > 0

    field_names = {f.name for f in dataclasses.fields(ExecuteGraphInput)}
    assert "native_context" in field_names
    assert hasattr(GraphExecutionWorkflow, "run")

    workflow_names = {w.__name__ for w in get_workflows()}
    activity_names = {a.__name__ for a in get_activities()}
    assert "RunExperimentV2Workflow" in workflow_names
    assert "ProcessAgentWorkflow" in workflow_names
    assert "bind_experiment_run_activity" in activity_names
    assert "persist_experiment_run_state_activity" in activity_names
    assert "execute_native_graph_activity" in activity_names
