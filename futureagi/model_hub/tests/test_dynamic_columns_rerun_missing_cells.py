"""Regression tests for dynamic column reruns creating missing cells with values and error status."""

import json
import uuid
from unittest.mock import patch

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.dynamic_columns import (
    classify_column_async,
    conditional_column_async,
    execute_python_code_async,
    extract_async,
    extract_json_async,
)


@pytest.fixture
def dataset_with_stale_and_new_row(transactional_db):
    org = Organization.objects.create(name=f"Rerun Org {uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
    dataset = Dataset.no_workspace_objects.create(
        name=f"rerun-ds-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
    )
    src_col = Column.objects.create(
        name="input",
        dataset=dataset,
        data_type="text",
        source="OTHERS",
    )
    target_col = Column.objects.create(
        name="output",
        dataset=dataset,
        data_type="text",
        source="OTHERS",
    )
    row_existing = Row.objects.create(dataset=dataset, order=0)
    row_missing = Row.objects.create(dataset=dataset, order=1)

    Cell.objects.create(
        dataset=dataset,
        column=src_col,
        row=row_existing,
        value='{"k": "v1"}',
        status=CellStatus.PASS.value,
    )
    Cell.objects.create(
        dataset=dataset,
        column=src_col,
        row=row_missing,
        value='{"k": "v2"}',
        status=CellStatus.PASS.value,
    )
    # Only row_existing has a stale target cell; row_missing has no cell in target_col yet.
    Cell.objects.create(
        dataset=dataset,
        column=target_col,
        row=row_existing,
        value="stale",
        status=CellStatus.PASS.value,
    )
    return {
        "org": org,
        "dataset": dataset,
        "src_col": src_col,
        "target_col": target_col,
        "row_existing": row_existing,
        "row_missing": row_missing,
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fail_new_row", [False, True])
def test_classify_column_async_rerun_writes_missing_cell(
    dataset_with_stale_and_new_row, fail_new_row
):
    fx = dataset_with_stale_and_new_row

    def fake_classify(self, cell, labels, model):
        if cell.row_id == fx["row_missing"].id:
            if fail_new_row:
                return None, {"reason": "classification failed"}
            return "positive", {"score": 0.9}
        return "neutral", {"score": 0.5}

    with patch(
        "model_hub.views.dynamic_columns.ClassifyColumnView._classify_cell",
        new=fake_classify,
    ):
        classify_column_async(
            column_id=str(fx["src_col"].id),
            labels=["positive", "neutral"],
            model="gpt-4o-mini",
            concurrency=1,
            dataset_id=str(fx["dataset"].id),
            new_column_id=str(fx["target_col"].id),
            is_rerun=True,
        )

    existing_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_existing"], deleted=False
    )
    new_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_missing"], deleted=False
    )
    assert existing_cell.value == "neutral"
    assert existing_cell.status == CellStatus.PASS.value
    if fail_new_row:
        assert new_cell.value is None
        assert new_cell.status == CellStatus.ERROR.value
        assert json.loads(new_cell.value_infos)["reason"] == "classification failed"
    else:
        assert new_cell.value == "positive"
        assert new_cell.status == CellStatus.PASS.value


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fail_new_row", [False, True])
def test_extract_async_rerun_writes_missing_cell(
    dataset_with_stale_and_new_row, fail_new_row
):
    fx = dataset_with_stale_and_new_row

    def fake_extract(self, cell, instruction, model):
        if cell.row_id == fx["row_missing"].id:
            if fail_new_row:
                return None, {"reason": "extraction failed"}
            return "Acme Corp", {"confidence": 0.95}
        return "Beta Inc", {"confidence": 0.8}

    with patch(
        "model_hub.views.dynamic_columns.ExtractEntitiesView._extract_entities",
        new=fake_extract,
    ):
        extract_async(
            source_column_id=str(fx["src_col"].id),
            instruction="Extract company names",
            model="gpt-4o-mini",
            concurrency=1,
            dataset_id=str(fx["dataset"].id),
            new_column_id=str(fx["target_col"].id),
            is_rerun=True,
        )

    existing_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_existing"], deleted=False
    )
    new_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_missing"], deleted=False
    )
    assert existing_cell.value == "Beta Inc"
    assert existing_cell.status == CellStatus.PASS.value
    if fail_new_row:
        assert new_cell.value is None
        assert new_cell.status == CellStatus.ERROR.value
        assert json.loads(new_cell.value_infos)["reason"] == "extraction failed"
    else:
        assert new_cell.value == "Acme Corp"
        assert new_cell.status == CellStatus.PASS.value


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fail_new_row", [False, True])
def test_extract_json_async_rerun_writes_missing_cell(
    dataset_with_stale_and_new_row, fail_new_row
):
    fx = dataset_with_stale_and_new_row

    def fake_process_cell(self, cell, json_key):
        if cell.row_id == fx["row_missing"].id:
            if fail_new_row:
                raise ValueError("invalid json payload")
            return "v2"
        return "v1"

    with patch(
        "model_hub.views.dynamic_columns.ExtractJsonColumnView._process_cell",
        new=fake_process_cell,
    ):
        extract_json_async(
            column_id=str(fx["src_col"].id),
            json_key="k",
            concurrency=1,
            dataset_id=str(fx["dataset"].id),
            new_column_id=str(fx["target_col"].id),
            is_rerun=True,
        )

    existing_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_existing"], deleted=False
    )
    new_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_missing"], deleted=False
    )
    assert existing_cell.value == "v1"
    assert existing_cell.status == CellStatus.PASS.value
    if fail_new_row:
        assert new_cell.value is None
        assert new_cell.status == CellStatus.ERROR.value
        assert "invalid json payload" in json.loads(new_cell.value_infos)["reason"]
    else:
        assert new_cell.value == "v2"
        assert new_cell.status == CellStatus.PASS.value


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("is_rerun", [False, True])
@pytest.mark.parametrize(
    ("job", "patched", "result", "source_arg", "job_args"),
    [
        (
            classify_column_async,
            "ClassifyColumnView._classify_cell",
            ("positive", {}),
            "column_id",
            {"labels": ["positive"], "model": "gpt-4o-mini"},
        ),
        (
            extract_async,
            "ExtractEntitiesView._extract_entities",
            ("Acme Corp", {}),
            "source_column_id",
            {"instruction": "Extract company names", "model": "gpt-4o-mini"},
        ),
        (
            extract_json_async,
            "ExtractJsonColumnView._process_cell",
            "v1",
            "column_id",
            {"json_key": "k"},
        ),
    ],
)
def test_column_jobs_skip_live_cells_of_deleted_rows(
    dataset_with_stale_and_new_row,
    job,
    patched,
    result,
    source_arg,
    job_args,
    is_rerun,
):
    """Save version deletes a row and leaves its cells live."""
    fx = dataset_with_stale_and_new_row
    fx["row_missing"].delete()
    source_cell = Cell.objects.get(column=fx["src_col"], row=fx["row_missing"])
    assert source_cell.deleted is False
    if not is_rerun:
        Cell.objects.filter(column=fx["target_col"]).delete()
    processed = []

    def fake_process(self, cell, *args):
        processed.append(cell.row_id)
        return result

    with patch(f"model_hub.views.dynamic_columns.{patched}", new=fake_process):
        job(
            **{source_arg: str(fx["src_col"].id)},
            **job_args,
            concurrency=1,
            dataset_id=str(fx["dataset"].id),
            new_column_id=str(fx["target_col"].id),
            is_rerun=is_rerun,
        )

    assert processed == [fx["row_existing"].id]
    assert not Cell.objects.filter(
        column=fx["target_col"], row=fx["row_missing"], deleted=False
    ).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fail_new_row", [False, True])
def test_execute_python_code_async_rerun_writes_missing_cell(
    dataset_with_stale_and_new_row, fail_new_row
):
    fx = dataset_with_stale_and_new_row

    def fake_process_row(self, row, *args, **kwargs):
        if row.id == fx["row_missing"].id:
            if fail_new_row:
                return None, {"reason": "runtime error"}
            return "computed_new", {"ms": 5}
        return "computed_old", {"ms": 3}

    with (
        override_settings(
            CUSTOM_CODE_COLUMNS_ENABLED=True,
            CUSTOM_CODE_EVALS_PAUSED=False,
        ),
        patch(
            "agentic_eval.core_evals.fi_utils.sandbox._call_executor_service",
            return_value={"status": "success", "data": {"result": "stubbed"}},
        ),
        patch(
            "model_hub.views.dynamic_columns.ExecutePythonCodeView._execute_python_code",
            new=fake_process_row,
        ),
    ):
        execute_python_code_async(
            code="def main(**kwargs): return 1",
            dataset_id=str(fx["dataset"].id),
            concurrency=1,
            new_column_id=str(fx["target_col"].id),
            is_rerun=True,
        )

    existing_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_existing"], deleted=False
    )
    new_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_missing"], deleted=False
    )
    assert existing_cell.value == "computed_old"
    assert existing_cell.status == CellStatus.PASS.value
    if fail_new_row:
        assert new_cell.value is None
        assert new_cell.status == CellStatus.ERROR.value
        assert json.loads(new_cell.value_infos)["reason"] == "runtime error"
    else:
        assert new_cell.value == "computed_new"
        assert new_cell.status == CellStatus.PASS.value


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fail_new_row", [False, True])
def test_conditional_column_async_rerun_writes_missing_cell(
    dataset_with_stale_and_new_row, fail_new_row
):
    fx = dataset_with_stale_and_new_row

    def fake_process_row(self, row, *args, **kwargs):
        if row.id == fx["row_missing"].id:
            if fail_new_row:
                return None, {"reason": "condition failed"}
            return "matched_new", {}
        return "matched_old", {}

    with patch(
        "model_hub.views.dynamic_columns.ConditionalColumnView._process_row",
        new=fake_process_row,
    ):
        conditional_column_async(
            config=[{"type": "else", "value": "x"}],
            dataset_id=str(fx["dataset"].id),
            concurrency=1,
            new_column_id=str(fx["target_col"].id),
            is_rerun=True,
        )

    existing_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_existing"], deleted=False
    )
    new_cell = Cell.objects.get(
        column=fx["target_col"], row=fx["row_missing"], deleted=False
    )
    assert existing_cell.value == "matched_old"
    assert existing_cell.status == CellStatus.PASS.value
    if fail_new_row:
        assert new_cell.value is None
        assert new_cell.status == CellStatus.ERROR.value
        assert json.loads(new_cell.value_infos)["reason"] == "condition failed"
    else:
        assert new_cell.value == "matched_new"
        assert new_cell.status == CellStatus.PASS.value
