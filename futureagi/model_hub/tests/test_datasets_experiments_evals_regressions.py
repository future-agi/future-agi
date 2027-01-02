"""Regression tests for datasets, experiments, and evaluations reliability fixes."""

from __future__ import annotations

import csv
import io
import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from rest_framework import status

from accounts.models.workspace import Workspace, WorkspaceMembership
from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_evals.function.wrapper import CustomCodeEval
from evaluations.engine.formatting import format_eval_value
from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.serializers.contracts import (
    DatasetEvalStatsItemSerializer,
    DatasetEvalStatsResponseSerializer,
)
from model_hub.serializers.dataset_transfer import (
    TRANSFER_MODES,
    DatasetTransferRequestSerializer,
)
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_ingestion import (
    ExternalRunResultInput,
    ingest_external_run_results,
)
from model_hub.services.experiment_run_writes import RunWriteError, pin_run_plan
from tfc.utils.functions import get_eval_stats, get_pass_fail_stats


def _make_dataset(organization, workspace, user, name):
    return Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


# ---------------------------------------------------------------------------
# 1. External run upload: numbered / external_id / UUID row identities
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_external_run_upload_accepts_numbered_ten_row_batch_atomically(
    organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"Numbered Upload {uuid.uuid4()}"
    )
    version = DatasetVersion.objects.create(dataset=dataset)
    items = [
        DatasetVersionItem.objects.create(
            dataset_version=version,
            input={"prompt": f"question-{i}"},
        )
        for i in range(1, 11)
    ]

    run = ExperimentRun.no_workspace_objects.create(
        id=uuid.uuid4(),
        dataset_version=version,
        task_kind="external",
        status=ExperimentRun.Status.DRAFT,
    )
    pin_run_plan(
        run_id=run.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
        expected_items=[(str(i), 1) for i in range(1, 11)],
    )

    batch = [
        ExternalRunResultInput(
            example_id=str(i),
            trial_number=1,
            receipt_key=f"receipt-{i}",
            status="completed",
            output={"answer": f"answer-{i}"},
        )
        for i in range(1, 11)
    ]
    ingested = ingest_external_run_results(
        run_id=run.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
        results=batch,
    )

    assert len(ingested.items) == 10
    assert ingested.run.status == ExperimentRun.Status.COMPLETED
    recorded_ids = {
        str(item.example_id)
        for item in ExperimentRunItem.no_workspace_objects.filter(
            run_id=run.id, deleted=False
        )
    }
    assert recorded_ids == {str(item.example_id) for item in items}


@pytest.mark.django_db
def test_external_run_upload_rejects_out_of_range_numbered_id_atomically(
    organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"Numbered Reject {uuid.uuid4()}"
    )
    version = DatasetVersion.objects.create(dataset=dataset)
    items = [
        DatasetVersionItem.objects.create(
            dataset_version=version, input={"prompt": f"q-{i}"}
        )
        for i in range(1, 4)
    ]
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        expected_items=[(item.example_id, 1) for item in items],
    )

    bad_batch = [
        ExternalRunResultInput(
            example_id="1",
            trial_number=1,
            receipt_key="r-1",
            status="completed",
            output={"ok": True},
        ),
        ExternalRunResultInput(
            example_id="99",
            trial_number=1,
            receipt_key="r-99",
            status="completed",
            output={"ok": True},
        ),
    ]
    with pytest.raises(RunWriteError):
        ingest_external_run_results(
            run_id=run.id,
            organization_id=organization.id,
            workspace_id=workspace.id,
            results=bad_batch,
        )

    assert (
        ExperimentRunItem.no_workspace_objects.filter(
            run_id=run.id, deleted=False
        ).count()
        == 0
    )


# ---------------------------------------------------------------------------
# 2. Dataset summary pass/fail stats: error and unknown counts/rates
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_pass_fail_stats_includes_error_and_unknown_counts_and_rates(
    organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"Summary Stats {uuid.uuid4()}"
    )
    template = EvalTemplate.objects.create(
        name=f"pf-template-{uuid.uuid4().hex[:8]}",
        description="Pass fail test",
        organization=organization,
        config={"output": "Pass/Fail"},
    )
    metric = UserEvalMetric.objects.create(
        name="Accuracy Gate",
        organization=organization,
        dataset=dataset,
        template=template,
        config={"mapping": {}},
        user=user,
        workspace=workspace,
    )
    col = Column.objects.create(
        name="Accuracy Gate",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        dataset=dataset,
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(1, 5)]
    Cell.objects.create(
        dataset=dataset,
        row=rows[0],
        column=col,
        value="Passed",
        status=CellStatus.PASS.value,
    )
    Cell.objects.create(
        dataset=dataset,
        row=rows[1],
        column=col,
        value="Failed",
        status=CellStatus.PASS.value,
    )
    Cell.objects.create(
        dataset=dataset,
        row=rows[2],
        column=col,
        value="",
        status=CellStatus.ERROR.value,
    )
    Cell.objects.create(
        dataset=dataset,
        row=rows[3],
        column=col,
        value="N/A",
        status=CellStatus.PASS.value,
    )

    stats = get_pass_fail_stats(
        template,
        str(dataset.id),
        organization_id=organization.id,
    )

    assert len(stats["result"]) == 1
    entry = stats["result"][0]
    assert entry["total_cells"] == 4
    output = entry["output"]
    assert output["pass_count"] == 1
    assert output["fail_count"] == 1
    assert output["error_count"] == 1
    assert output["unknown_count"] == 1
    # Pass and fail are shares of the two scored cells, as in v1.68.0; error and
    # unknown are shares of all four.
    assert float(output["pass"]) == 50.0
    assert float(output["fail"]) == 50.0
    assert float(output["error"]) == 25.0
    assert float(output["unknown"]) == 25.0
    assert float(stats["total_pass_rate"]) == 50.0
    assert float(stats["total_fail_rate"]) == 50.0
    assert float(stats["total_error_rate"]) == 25.0
    assert stats["total_error_count"] == 1
    assert stats["total_unknown_count"] == 1
    assert stats["status"] == "error"

    # With no scored cell there is no pass rate, rather than 0%.
    Cell.objects.filter(column=col).update(value="", status=CellStatus.ERROR.value)
    stats = get_pass_fail_stats(
        template,
        str(dataset.id),
        organization_id=organization.id,
    )
    assert stats["total_pass_rate"] is None
    assert stats["total_fail_rate"] is None
    assert stats["result"][0]["output"]["pass"] is None
    assert float(stats["total_error_rate"]) == 100.0
    assert stats["total_error_count"] == 4


@pytest.mark.django_db
def test_pass_fail_stats_empty_data_reports_explicit_unknown_state(
    organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"Summary Empty {uuid.uuid4()}"
    )
    template = EvalTemplate.objects.create(
        name=f"pf-empty-{uuid.uuid4().hex[:8]}",
        description="Pass fail empty",
        organization=organization,
        config={"output": "Pass/Fail"},
    )
    UserEvalMetric.objects.create(
        name="Empty Gate",
        organization=organization,
        dataset=dataset,
        template=template,
        config={"mapping": {}},
        user=user,
        workspace=workspace,
    )

    stats = get_pass_fail_stats(
        template,
        str(dataset.id),
        organization_id=organization.id,
    )

    assert stats["result"] == []
    assert stats["total_pass_rate"] is None
    assert stats["status"] == "unknown"


@pytest.mark.django_db(transaction=True)
def test_dataset_eval_stats_view_empty_metric_exposes_explicit_unknown_summary(
    auth_client, organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"Eval Stats API Empty {uuid.uuid4()}"
    )
    template = EvalTemplate.objects.create(
        name=f"pf-api-empty-{uuid.uuid4().hex[:8]}",
        description="Pass fail API empty",
        organization=organization,
        config={"output": "Pass/Fail"},
    )
    UserEvalMetric.objects.create(
        name="Empty Gate",
        organization=organization,
        dataset=dataset,
        template=template,
        config={"mapping": {}},
        user=user,
        workspace=workspace,
    )

    direct = get_eval_stats(
        template,
        str(dataset.id),
        organization_id=organization.id,
    )
    assert direct["status"] == "unknown"
    assert direct["total_pass_rate"] is None
    assert direct["total_fail_rate"] is None
    assert direct["total_error_rate"] is None
    assert direct["total_unknown_rate"] is None
    assert direct["total_error_count"] == 0
    assert direct["total_unknown_count"] == 0
    assert direct["result"] == []

    response = auth_client.get(f"/model-hub/dataset/{dataset.id}/eval-stats/")
    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["status"] is True
    assert len(payload["result"]) == 1

    item = payload["result"][0]
    assert item["id"] == str(template.id)
    assert item["name"] == template.name
    assert item["output_type"] == "Pass/Fail"
    assert item["result"] == []
    assert item["total_pass_rate"] is None
    assert item["total_fail_rate"] is None
    assert item["total_error_rate"] is None
    assert item["total_unknown_rate"] is None
    assert item["total_error_count"] == 0
    assert item["total_unknown_count"] == 0
    assert item["status"] == "unknown"

    response_serializer = DatasetEvalStatsResponseSerializer(data=payload)
    assert response_serializer.is_valid(), response_serializer.errors
    item_serializer = DatasetEvalStatsItemSerializer(data=item)
    assert item_serializer.is_valid(), item_serializer.errors
    assert item_serializer.validated_data["status"] == "unknown"
    assert item_serializer.validated_data["total_fail_rate"] is None
    assert item_serializer.validated_data["total_error_rate"] is None
    assert item_serializer.validated_data["total_unknown_rate"] is None
    assert item_serializer.validated_data["total_error_count"] == 0
    assert item_serializer.validated_data["total_unknown_count"] == 0


@pytest.mark.django_db(transaction=True)
def test_dataset_eval_stats_view_incomplete_error_and_unknown_exposes_summary_fields(
    auth_client, organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"Eval Stats API Incomplete {uuid.uuid4()}"
    )
    error_template = EvalTemplate.objects.create(
        name=f"pf-api-error-{uuid.uuid4().hex[:8]}",
        description="Pass fail API error+unknown",
        organization=organization,
        config={"output": "Pass/Fail"},
    )
    error_metric = UserEvalMetric.objects.create(
        name="Error Gate",
        organization=organization,
        dataset=dataset,
        template=error_template,
        config={"mapping": {}},
        user=user,
        workspace=workspace,
    )
    error_col = Column.objects.create(
        name="Error Gate",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(error_metric.id),
        dataset=dataset,
    )

    unknown_template = EvalTemplate.objects.create(
        name=f"pf-api-unknown-{uuid.uuid4().hex[:8]}",
        description="Pass fail API unknown-only",
        organization=organization,
        config={"output": "Pass/Fail"},
    )
    unknown_metric = UserEvalMetric.objects.create(
        name="Unknown Gate",
        organization=organization,
        dataset=dataset,
        template=unknown_template,
        config={"mapping": {}},
        user=user,
        workspace=workspace,
    )
    unknown_col = Column.objects.create(
        name="Unknown Gate",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(unknown_metric.id),
        dataset=dataset,
    )

    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(1, 5)]
    Cell.objects.create(
        dataset=dataset,
        row=rows[0],
        column=error_col,
        value="Passed",
        status=CellStatus.PASS.value,
    )
    Cell.objects.create(
        dataset=dataset,
        row=rows[1],
        column=error_col,
        value="Failed",
        status=CellStatus.PASS.value,
    )
    Cell.objects.create(
        dataset=dataset,
        row=rows[2],
        column=error_col,
        value="",
        status=CellStatus.ERROR.value,
    )
    Cell.objects.create(
        dataset=dataset,
        row=rows[3],
        column=error_col,
        value="N/A",
        status=CellStatus.PASS.value,
    )

    Cell.objects.create(
        dataset=dataset,
        row=rows[0],
        column=unknown_col,
        value="Passed",
        status=CellStatus.PASS.value,
    )
    Cell.objects.create(
        dataset=dataset,
        row=rows[1],
        column=unknown_col,
        value="N/A",
        status=CellStatus.PASS.value,
    )

    response = auth_client.get(f"/model-hub/dataset/{dataset.id}/eval-stats/")
    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["status"] is True

    by_id = {entry["id"]: entry for entry in payload["result"]}
    assert str(error_template.id) in by_id
    assert str(unknown_template.id) in by_id

    error_item = by_id[str(error_template.id)]
    assert error_item["status"] == "error"
    assert float(error_item["total_pass_rate"]) == 50.0
    assert float(error_item["total_fail_rate"]) == 50.0
    assert float(error_item["total_error_rate"]) == 25.0
    assert float(error_item["total_unknown_rate"]) == 25.0
    assert error_item["total_error_count"] == 1
    assert error_item["total_unknown_count"] == 1
    assert len(error_item["result"]) == 1
    assert error_item["result"][0]["output"]["status"] == "error"
    assert error_item["result"][0]["output"]["error_count"] == 1
    assert error_item["result"][0]["output"]["unknown_count"] == 1
    assert float(error_item["result"][0]["output"]["error"]) == 25.0
    assert float(error_item["result"][0]["output"]["unknown"]) == 25.0

    unknown_item = by_id[str(unknown_template.id)]
    assert unknown_item["status"] == "unknown"
    assert float(unknown_item["total_pass_rate"]) == 100.0
    assert float(unknown_item["total_fail_rate"]) == 0.0
    assert float(unknown_item["total_error_rate"]) == 0.0
    assert float(unknown_item["total_unknown_rate"]) == 50.0
    assert unknown_item["total_error_count"] == 0
    assert unknown_item["total_unknown_count"] == 1
    assert len(unknown_item["result"]) == 1
    assert unknown_item["result"][0]["output"]["status"] == "unknown"
    assert unknown_item["result"][0]["output"]["error_count"] == 0
    assert unknown_item["result"][0]["output"]["unknown_count"] == 1
    assert float(unknown_item["result"][0]["output"]["unknown"]) == 50.0

    response_serializer = DatasetEvalStatsResponseSerializer(data=payload)
    assert response_serializer.is_valid(), response_serializer.errors

    error_serializer = DatasetEvalStatsItemSerializer(data=error_item)
    assert error_serializer.is_valid(), error_serializer.errors
    assert error_serializer.validated_data["status"] == "error"
    assert error_serializer.validated_data["total_fail_rate"] == 50.0
    assert error_serializer.validated_data["total_error_rate"] == 25.0
    assert error_serializer.validated_data["total_unknown_rate"] == 25.0
    assert error_serializer.validated_data["total_error_count"] == 1
    assert error_serializer.validated_data["total_unknown_count"] == 1

    unknown_serializer = DatasetEvalStatsItemSerializer(data=unknown_item)
    assert unknown_serializer.is_valid(), unknown_serializer.errors
    assert unknown_serializer.validated_data["status"] == "unknown"
    assert unknown_serializer.validated_data["total_fail_rate"] == 0.0
    assert unknown_serializer.validated_data["total_error_rate"] == 0.0
    assert unknown_serializer.validated_data["total_unknown_rate"] == 50.0
    assert unknown_serializer.validated_data["total_error_count"] == 0
    assert unknown_serializer.validated_data["total_unknown_count"] == 1


@pytest.mark.unit
def test_dataset_eval_stats_item_swagger_schema_documents_pass_fail_summary_fields():
    swagger_path = (
        Path(__file__).resolve().parents[3]
        / "api_contracts"
        / "openapi"
        / "swagger.json"
    )
    spec = json.loads(swagger_path.read_text(encoding="utf-8"))
    item_schema = spec["definitions"]["DatasetEvalStatsItem"]
    properties = item_schema["properties"]
    required = set(item_schema.get("required", []))

    expected_types = {
        "status": "string",
        "total_fail_rate": "number",
        "total_error_rate": "number",
        "total_unknown_rate": "number",
        "total_error_count": "integer",
        "total_unknown_count": "integer",
    }
    for field_name, expected_type in expected_types.items():
        assert field_name in properties, (
            f"{field_name} missing from DatasetEvalStatsItem"
        )
        assert field_name not in required, f"{field_name} must remain optional"
        field_schema = properties[field_name]
        assert field_schema["type"] == expected_type
        assert field_schema.get("x-nullable") is True

    assert properties["status"].get("enum") == ["ok", "error", "unknown"]

    # Non-Pass/Fail items omitting all 6 optional fields remain valid.
    score_item_serializer = DatasetEvalStatsItemSerializer(
        data={
            "id": str(uuid.uuid4()),
            "name": "Score Metric",
            "output_type": "score",
            "result": [],
            "total_avg": 0.9,
        }
    )
    assert score_item_serializer.is_valid(), score_item_serializer.errors


# ---------------------------------------------------------------------------
# 3. Uploaded external run without experiment_id: CSV download works
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_uploaded_external_run_without_experiment_id_downloads_csv(
    auth_client, organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"External CSV {uuid.uuid4()}"
    )
    version = DatasetVersion.objects.create(dataset=dataset)
    item_a = DatasetVersionItem.objects.create(
        dataset_version=version,
        external_id="row-1",
        input={"question": "What is 2+2?"},
        expected="4",
    )
    item_b = DatasetVersionItem.objects.create(
        dataset_version=version,
        external_id="row-2",
        input={"question": "Capital of France?"},
        expected="Paris",
    )
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        experiment=None,
        expected_items=[(item_a.example_id, 1), (item_b.example_id, 1)],
    )
    assert run.experiment_id is None

    ingest_external_run_results(
        run_id=run.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
        results=[
            ExternalRunResultInput(
                example_id=item_a.example_id,
                trial_number=1,
                receipt_key="csv-1",
                status="completed",
                output={"answer": "4"},
                latency_ms=42.5,
            ),
            ExternalRunResultInput(
                example_id=item_b.example_id,
                trial_number=1,
                receipt_key="csv-2",
                status="completed",
                output={"answer": "Paris"},
                latency_ms=55.0,
            ),
        ],
    )

    response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/results/",
        {"runs": str(run.id), "export": "csv"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response["Content-Type"].startswith("text/csv")
    assert "attachment;" in response["Content-Disposition"]
    body = (
        b"".join(response.streaming_content).decode("utf-8")
        if getattr(response, "streaming", False)
        else response.content.decode("utf-8")
    )
    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == 2
    assert {row["row_label"] for row in rows} == {"row-1", "row-2"}


# ---------------------------------------------------------------------------
# 4. AddRunPromptColumnView returns created column_id
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_add_run_prompt_column_returns_created_column_id(
    auth_client, organization, workspace, user
):
    dataset = _make_dataset(
        organization, workspace, user, f"RunPrompt ID {uuid.uuid4()}"
    )
    Column.objects.create(
        name="prompt",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    payload = {
        "dataset_id": str(dataset.id),
        "name": "Generated Answer",
        "config": {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Answer {{prompt}}"}],
            "output_format": "string",
            "run_prompt_config": {"model_name": "gpt-4o-mini", "model_type": "llm"},
        },
    }

    with patch("model_hub.tasks.run_prompt.process_prompts_single.apply_async"):
        response = auth_client.post(
            "/model-hub/develops/add_run_prompt_column/",
            payload,
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["status"] is True
    assert isinstance(data["result"], dict)
    column = Column.objects.get(dataset=dataset, name="Generated Answer", deleted=False)
    assert data["result"]["column_id"] == str(column.id)
    assert data["result"]["run_prompt_id"]


# ---------------------------------------------------------------------------
# 5. step_count evaluator: unconfigured check is skipped/N/A, never fail
# ---------------------------------------------------------------------------


def _load_step_count_fn():
    yaml_path = (
        Path(__file__).resolve().parents[1]
        / "system_evals"
        / "function"
        / "step_count.yaml"
    )
    definition = yaml.safe_load(yaml_path.read_text())
    namespace: dict = {}
    exec(definition["config"]["code"], namespace)
    return namespace["evaluate"], definition


def test_step_count_unconfigured_is_skipped_and_does_not_fail():
    evaluate, definition = _load_step_count_fn()

    unconfigured = evaluate(
        input="",
        output=["step1", "step2"],
        expected="",
        context="",
    )
    assert unconfigured["score"] is None
    assert unconfigured["status"] == "skipped"
    assert (
        "skip" in unconfigured["reason"].lower()
        or "n/a" in unconfigured["reason"].lower()
    )

    # Partial and valid configurations retain exact validation behavior
    assert evaluate("", ["a", "b"], "", "", min_steps=2)["score"] == 1.0
    assert evaluate("", ["a"], "", "", min_steps=2)["score"] == 0.0
    assert evaluate("", ["a", "b"], "", "", max_steps=2)["score"] == 1.0
    assert evaluate("", ["a", "b", "c"], "", "", max_steps=2)["score"] == 0.0
    assert evaluate("", ["a", "b"], "", "", expected_steps=2)["score"] == 1.0
    assert evaluate("", ["a", "b"], "", "", expected_steps=3)["score"] == 0.0

    # End-to-end through custom_code_eval -> FunctionEvaluator -> format_eval_value
    with patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value={"status": "success", "data": unconfigured},
    ):
        raw = custom_code_eval(
            code=definition["config"]["code"], _input_data={"output": ["a", "b"]}
        )
    assert raw["result"] is None
    assert raw["status"] == "skipped"

    class _StubTemplate:
        config = definition["config"]
        choice_scores = None
        multi_choice = False

    evaluator = CustomCodeEval(code=definition["config"]["code"])
    with patch.object(evaluator, "_invoke_operator", return_value=raw):
        eval_result = evaluator._evaluate(output=["a", "b"])
    assert eval_result["failure"] is None
    assert eval_result["metrics"] == []
    assert eval_result["metadata"] is not None
    assert json.loads(eval_result["metadata"])["status"] == "skipped"
    formatted = format_eval_value(
        {**eval_result, "output": "Pass/Fail"},
        _StubTemplate(),
    )
    assert formatted == "N/A"


# ---------------------------------------------------------------------------
# 6. Dataset transfer: unsupported move contract removed, copy documents history
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_dataset_transfer_removes_move_and_documents_unmigrated_history(
    auth_client, organization, workspace, user
):
    assert "move" not in TRANSFER_MODES
    target = Workspace.objects.create(
        name=f"Target WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_active=True,
    )
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    org_membership = OrganizationMembership.objects.filter(
        user=user, organization=organization
    ).first()
    WorkspaceMembership.no_workspace_objects.get_or_create(
        workspace=target,
        user=user,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    dataset = _make_dataset(
        organization, workspace, user, f"Transfer Hist {uuid.uuid4()}"
    )
    version = DatasetVersion.objects.create(dataset=dataset)
    DatasetVersionItem.objects.create(dataset_version=version, input={"text": "hello"})

    # Contract rejects unsupported move mode cleanly (400)
    move_serializer = DatasetTransferRequestSerializer(
        data={"to_workspace_id": str(target.id), "mode": "move", "dry_run": True}
    )
    assert not move_serializer.is_valid()
    assert "mode" in move_serializer.errors

    # Copy explicitly documents unmigrated versions/history and preserves source versions
    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/transfer/",
        {"to_workspace_id": str(target.id), "mode": "copy", "dry_run": False},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    plan = response.json()["result"]["plan"]
    assert plan["versions_left_out"] == 1
    assert "dataset_versions" in plan["not_migrated"]
    assert "experiment_runs" in plan["not_migrated"]
    assert (
        DatasetVersion.no_workspace_objects.filter(
            dataset=dataset, deleted=False
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_external_run_csv_export_enforces_organization_isolation(
    auth_client, organization, workspace, user
):
    from accounts.models.organization import Organization

    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")
    other_ws = Workspace.objects.create(
        name=f"Other WS {uuid.uuid4().hex[:6]}",
        organization=other_org,
        is_active=True,
    )
    other_dataset = Dataset.no_workspace_objects.create(
        name=f"Foreign CSV {uuid.uuid4().hex[:6]}",
        organization=other_org,
        workspace=other_ws,
        user=user,
        column_order=[],
        column_config={},
    )
    other_version = DatasetVersion.no_workspace_objects.create(dataset=other_dataset)
    other_item = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=other_version, input={"secret": "do-not-leak"}
    )
    other_run = ExperimentRun.no_workspace_objects.create(
        dataset_version=other_version,
        task_kind="external",
    )

    # Cross-org CSV download is refused
    resp = auth_client.get(
        f"/model-hub/datasets/{other_dataset.id}/results/",
        {"runs": str(other_run.id), "export": "csv"},
    )
    assert resp.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    # Cross-org numbered ingestion is refused
    with pytest.raises(RunWriteError, match="not found in this tenant"):
        ingest_external_run_results(
            run_id=other_run.id,
            organization_id=organization.id,
            workspace_id=workspace.id,
            results=[
                ExternalRunResultInput(
                    example_id="1",
                    trial_number=1,
                    receipt_key="cross-tenant-1",
                    status="completed",
                    output={"hack": True},
                )
            ],
        )
    assert other_item.example_id is not None
