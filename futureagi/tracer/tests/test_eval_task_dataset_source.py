"""Unit tests for dataset-sourced evaluation tasks (E729-5)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest

from tracer.services.eval_tasks.dataset_source import (
    DATASET_PROGRESS_KEY,
    SOURCE_TYPE_DATASET,
    SOURCE_TYPE_TRACE,
    DatasetAccessDeniedError,
    DatasetSourceError,
    attach_dataset_source_to_filters,
    dataset_task_progress,
    enumerate_dataset_rows,
    extract_dataset_source,
    is_dataset_sourced_task,
    map_dataset_row_inputs,
    resolve_tenant_scoped_dataset,
    score_dataset_for_task,
    validate_dataset_source_config,
)


@dataclass
class FakeDataset:
    id: str
    name: str
    organization_id: Any
    workspace_id: Any = None
    deleted: bool = False


@dataclass
class FakeEvalTask:
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    name: str = "Dataset QA task"
    filters: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    last_run: Any = None


def _make_rows(count: int = 3) -> list[dict[str, Any]]:
    return [
        {
            "id": str(uuid.uuid4()),
            "order": index,
            "values": {
                "prompt": f"question-{index}",
                "response": f"answer-{index}",
                "reference": f"expected-{index}",
            },
        }
        for index in range(count)
    ]


class TestDatasetSourceValidation:
    def test_validates_full_dataset_source_config(self):
        dataset_id = str(uuid.uuid4())
        version_id = str(uuid.uuid4())
        row_a = str(uuid.uuid4())
        row_b = str(uuid.uuid4())

        config = validate_dataset_source_config(
            {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": dataset_id,
                "dataset_name": "Support golden set",
                "dataset_version_id": version_id,
                "row_ids": [row_a, row_b, row_a],
                "column_mapping": {"input": "prompt", "output": "response"},
            }
        )

        assert config.source_type == SOURCE_TYPE_DATASET
        assert config.dataset_id == dataset_id
        assert config.dataset_name == "Support golden set"
        assert config.dataset_version_id == version_id
        assert config.row_ids == [row_a, row_b]
        assert config.column_mapping == {"input": "prompt", "output": "response"}

    def test_rejects_missing_or_invalid_dataset_id(self):
        with pytest.raises(DatasetSourceError, match="dataset_id"):
            validate_dataset_source_config({"source_type": SOURCE_TYPE_DATASET})

        with pytest.raises(DatasetSourceError, match="UUID"):
            validate_dataset_source_config(
                {"source_type": SOURCE_TYPE_DATASET, "dataset_id": "not-a-uuid"}
            )

    def test_rejects_invalid_version_row_ids_and_mapping(self):
        dataset_id = str(uuid.uuid4())

        with pytest.raises(DatasetSourceError, match="dataset_version_id"):
            validate_dataset_source_config(
                {
                    "source_type": SOURCE_TYPE_DATASET,
                    "dataset_id": dataset_id,
                    "dataset_version_id": "bad-version",
                }
            )

        with pytest.raises(DatasetSourceError, match="row_ids"):
            validate_dataset_source_config(
                {
                    "source_type": SOURCE_TYPE_DATASET,
                    "dataset_id": dataset_id,
                    "row_ids": "row-1",
                }
            )

        with pytest.raises(DatasetSourceError, match="column_mapping"):
            validate_dataset_source_config(
                {
                    "source_type": SOURCE_TYPE_DATASET,
                    "dataset_id": dataset_id,
                    "column_mapping": {"input": "   "},
                }
            )

    def test_filters_round_trip_preserves_zero_migration_metadata(self):
        dataset_id = str(uuid.uuid4())
        config = validate_dataset_source_config(
            {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": dataset_id,
                "dataset_name": "Checkout evals",
                "column_mapping": {"query": "prompt"},
            }
        )
        filters = attach_dataset_source_to_filters({"project_id": "proj-1"}, config)
        task = FakeEvalTask(filters=filters)

        assert is_dataset_sourced_task(task) is True
        extracted = extract_dataset_source(task)
        assert extracted is not None
        assert extracted.dataset_id == dataset_id
        assert extracted.dataset_name == "Checkout evals"
        assert extracted.column_mapping == {"query": "prompt"}
        assert task.filters["project_id"] == "proj-1"

        trace_task = FakeEvalTask(filters={"project_id": "proj-1"})
        assert is_dataset_sourced_task(trace_task) is False
        assert extract_dataset_source(trace_task) is None
        assert SOURCE_TYPE_TRACE == "trace"


class TestTenantIsolation:
    def test_allows_dataset_in_same_organization_and_workspace(self):
        ds = FakeDataset(
            id=str(uuid.uuid4()),
            name="Tenant A set",
            organization_id=101,
            workspace_id="ws-alpha",
        )
        resolved = resolve_tenant_scoped_dataset(
            ds.id,
            organization_id=101,
            workspace_id="ws-alpha",
            dataset_lookup=lambda did: ds if did == ds.id else None,
        )
        assert resolved is ds

    def test_refuses_foreign_organization_dataset(self):
        ds = FakeDataset(
            id=str(uuid.uuid4()),
            name="Tenant B set",
            organization_id=202,
            workspace_id="ws-alpha",
        )
        with pytest.raises(DatasetAccessDeniedError):
            resolve_tenant_scoped_dataset(
                ds.id,
                organization_id=101,
                workspace_id="ws-alpha",
                dataset_lookup=lambda did: ds if did == ds.id else None,
            )

    def test_refuses_foreign_workspace_and_deleted_dataset(self):
        ds_other_ws = FakeDataset(
            id=str(uuid.uuid4()),
            name="Other workspace",
            organization_id=101,
            workspace_id="ws-beta",
        )
        with pytest.raises(DatasetAccessDeniedError):
            resolve_tenant_scoped_dataset(
                ds_other_ws.id,
                organization_id=101,
                workspace_id="ws-alpha",
                dataset_lookup=lambda did: (
                    ds_other_ws if did == ds_other_ws.id else None
                ),
            )

        ds_deleted = FakeDataset(
            id=str(uuid.uuid4()),
            name="Deleted set",
            organization_id=101,
            workspace_id="ws-alpha",
            deleted=True,
        )
        with pytest.raises(DatasetAccessDeniedError):
            resolve_tenant_scoped_dataset(
                ds_deleted.id,
                organization_id=101,
                workspace_id="ws-alpha",
                dataset_lookup=lambda did: ds_deleted if did == ds_deleted.id else None,
            )


class TestColumnMappingAndScoring:
    def test_maps_columns_and_falls_back_to_passthrough(self):
        raw_values = {"prompt": "Hi", "response": "Hello", "extra": 42}

        mapped = map_dataset_row_inputs(
            raw_values,
            {"input": "prompt", "output": "response", "missing_var": "absent_col"},
        )
        assert mapped == {"input": "Hi", "output": "Hello", "missing_var": None}

        passthrough = map_dataset_row_inputs(raw_values, None)
        assert passthrough == raw_values

    def test_scores_full_dataset_and_computes_progress(self):
        ds = FakeDataset(
            id=str(uuid.uuid4()),
            name="Regression suite",
            organization_id=7,
            workspace_id="ws-1",
        )
        rows = _make_rows(4)
        config = validate_dataset_source_config(
            {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": ds.id,
                "dataset_name": ds.name,
                "column_mapping": {"input": "prompt", "output": "response"},
            }
        )
        task = FakeEvalTask(filters=attach_dataset_source_to_filters({}, config))

        # Before running, all 4 rows are pending.
        initial = dataset_task_progress(task, rows=rows)
        assert initial["total_rows"] == 4
        assert initial["scored_rows"] == 0
        assert initial["failed_rows"] == 0
        assert initial["pending_rows"] == 4
        assert initial["percent_complete"] == 0.0
        assert initial["status"] == "pending"

        seen_inputs: list[dict[str, Any]] = []
        persisted = {"count": 0}

        def fake_scorer(*, task, dataset, row_id, inputs, raw_row):
            seen_inputs.append(inputs)
            return {"score": 1.0, "passed": True}

        def fake_persist(updated_task):
            persisted["count"] += 1

        outcome = score_dataset_for_task(
            task,
            organization_id=7,
            workspace_id="ws-1",
            scorer=fake_scorer,
            dataset_lookup=lambda did: ds if did == ds.id else None,
            row_loader=lambda dataset, **kwargs: rows,
            persist_task=fake_persist,
        )

        assert outcome["total_rows"] == 4
        assert outcome["scored_rows"] == 4
        assert outcome["failed_rows"] == 0
        assert outcome["pending_rows"] == 0
        assert outcome["percent_complete"] == 100.0
        assert outcome["status"] == "completed"
        assert outcome["newly_scored_rows"] == 4
        assert outcome["skipped_existing_rows"] == 0
        assert persisted["count"] == 1
        assert seen_inputs[0] == {"input": "question-0", "output": "answer-0"}
        assert task.status == "completed"
        assert DATASET_PROGRESS_KEY in task.filters

    def test_idempotent_rerun_skips_scored_rows_and_retries_failed_rows(self):
        ds = FakeDataset(
            id=str(uuid.uuid4()),
            name="Flaky rows suite",
            organization_id=9,
            workspace_id="ws-main",
        )
        rows = _make_rows(3)
        flaky_row_id = rows[1]["id"]
        config = validate_dataset_source_config(
            {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": ds.id,
                "dataset_name": ds.name,
            }
        )
        task = FakeEvalTask(filters=attach_dataset_source_to_filters({}, config))

        attempts: list[str] = []
        should_fail = {"flag": True}

        def flaky_scorer(*, task, dataset, row_id, inputs, raw_row):
            attempts.append(row_id)
            if row_id == flaky_row_id and should_fail["flag"]:
                raise RuntimeError("transient model timeout")
            return {"score": 0.9, "passed": True}

        first_run = score_dataset_for_task(
            task,
            organization_id=9,
            workspace_id="ws-main",
            scorer=flaky_scorer,
            dataset_lookup=lambda did: ds if did == ds.id else None,
            row_loader=lambda dataset, **kwargs: rows,
            persist_task=lambda _: None,
        )
        assert first_run["scored_rows"] == 2
        assert first_run["failed_rows"] == 1
        assert first_run["pending_rows"] == 0
        assert first_run["status"] == "completed_with_errors"
        assert len(attempts) == 3

        # Re-run after transient error clears: only the failed row runs, the 2 scored rows are skipped!
        should_fail["flag"] = False
        second_run = score_dataset_for_task(
            task,
            organization_id=9,
            workspace_id="ws-main",
            scorer=flaky_scorer,
            dataset_lookup=lambda did: ds if did == ds.id else None,
            row_loader=lambda dataset, **kwargs: rows,
            persist_task=lambda _: None,
        )
        assert second_run["scored_rows"] == 3
        assert second_run["failed_rows"] == 0
        assert second_run["pending_rows"] == 0
        assert second_run["percent_complete"] == 100.0
        assert second_run["status"] == "completed"
        assert second_run["newly_scored_rows"] == 1
        assert second_run["skipped_existing_rows"] == 2
        assert attempts == [rows[0]["id"], rows[1]["id"], rows[2]["id"], flaky_row_id]

        # A third idempotent run does zero work and skips all 3 rows.
        third_run = score_dataset_for_task(
            task,
            organization_id=9,
            workspace_id="ws-main",
            scorer=flaky_scorer,
            dataset_lookup=lambda did: ds if did == ds.id else None,
            row_loader=lambda dataset, **kwargs: rows,
            persist_task=lambda _: None,
        )
        assert third_run["newly_scored_rows"] == 0
        assert third_run["skipped_existing_rows"] == 3
        assert len(attempts) == 4

        # force_rescore re-evaluates every row.
        forced = score_dataset_for_task(
            task,
            organization_id=9,
            workspace_id="ws-main",
            force_rescore=True,
            scorer=flaky_scorer,
            dataset_lookup=lambda did: ds if did == ds.id else None,
            row_loader=lambda dataset, **kwargs: rows,
            persist_task=lambda _: None,
        )
        assert forced["newly_scored_rows"] == 3
        assert forced["skipped_existing_rows"] == 0
        assert len(attempts) == 7

    def test_row_ids_subset_enumeration_and_tenant_refusal_during_score(self):
        ds = FakeDataset(
            id=str(uuid.uuid4()),
            name="Subset dataset",
            organization_id=12,
            workspace_id="ws-12",
        )
        rows = _make_rows(5)
        subset_ids = [rows[0]["id"], rows[3]["id"]]

        scoped_rows = enumerate_dataset_rows(
            ds,
            row_ids=subset_ids,
            row_loader=lambda dataset, **kwargs: rows,
        )
        assert [row["id"] for row in scoped_rows] == subset_ids

        config = validate_dataset_source_config(
            {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": ds.id,
                "row_ids": subset_ids,
            }
        )
        task = FakeEvalTask(filters=attach_dataset_source_to_filters({}, config))

        # Foreign caller is blocked before scoring runs.
        called = {"count": 0}

        def guarded_scorer(**kwargs):
            called["count"] += 1
            return {"passed": True}

        with pytest.raises(DatasetAccessDeniedError):
            score_dataset_for_task(
                task,
                organization_id=999,
                workspace_id="ws-12",
                scorer=guarded_scorer,
                dataset_lookup=lambda did: ds if did == ds.id else None,
                row_loader=lambda dataset, **kwargs: rows,
            )
        assert called["count"] == 0

        # Authorized caller scores only the 2 subset rows.
        res = score_dataset_for_task(
            task,
            organization_id=12,
            workspace_id="ws-12",
            scorer=guarded_scorer,
            dataset_lookup=lambda did: ds if did == ds.id else None,
            row_loader=lambda dataset, **kwargs: rows,
            persist_task=lambda _: None,
        )
        assert res["total_rows"] == 2
        assert res["scored_rows"] == 2
        assert res["percent_complete"] == 100.0
        assert called["count"] == 2


class TestSerializerAndViewContracts:
    def test_eval_task_filters_field_accepts_and_validates_dataset_source(self):
        from rest_framework import serializers as drf_serializers

        from tracer.serializers.filters import EvalTaskFiltersField

        dataset_id = str(uuid.uuid4())
        field = EvalTaskFiltersField()

        parsed = field.run_validation(
            {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": dataset_id,
                "dataset_name": "Eval dataset",
                "column_mapping": {"input": "question", "output": "answer"},
            }
        )
        assert parsed["source_type"] == SOURCE_TYPE_DATASET
        assert parsed["dataset_id"] == dataset_id
        assert parsed["column_mapping"] == {"input": "question", "output": "answer"}

        with pytest.raises(drf_serializers.ValidationError):
            field.run_validation(
                {
                    "source_type": SOURCE_TYPE_DATASET,
                    "dataset_id": "invalid-id",
                }
            )

    def test_progress_and_run_views_enforce_tenant_scope_and_return_progress(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from rest_framework.test import APIRequestFactory, force_authenticate

        from tracer.views.eval_task_dataset_source import (
            EvalTaskDatasetProgressView,
            EvalTaskDatasetRunView,
        )

        factory = APIRequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=1)
        org = SimpleNamespace(id=55)
        workspace = SimpleNamespace(id="ws-55", is_default=False)

        ds = FakeDataset(
            id=str(uuid.uuid4()),
            name="Scoped dataset",
            organization_id=55,
            workspace_id="ws-55",
        )
        rows = _make_rows(2)
        cfg = validate_dataset_source_config(
            {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": ds.id,
                "dataset_name": ds.name,
                "column_mapping": {"input": "prompt"},
            }
        )
        task = FakeEvalTask(filters=attach_dataset_source_to_filters({}, cfg))

        # Foreign caller sees 404 when task is out of scope.
        req_missing = factory.get(f"/tracer/eval-task/{task.id}/dataset-progress/")
        force_authenticate(req_missing, user=user)
        with patch(
            "tracer.views.eval_task_dataset_source._resolve_task_in_scope",
            return_value=None,
        ):
            resp_missing = EvalTaskDatasetProgressView.as_view()(
                req_missing, task_id=task.id
            )
        assert resp_missing.status_code == 404

        # Authorized caller reads pending progress.
        req_get = factory.get(f"/tracer/eval-task/{task.id}/dataset-progress/")
        force_authenticate(req_get, user=user)
        with (
            patch(
                "tracer.views.eval_task_dataset_source._resolve_task_in_scope",
                return_value=task,
            ),
            patch(
                "tracer.views.eval_task_dataset_source._caller_scope",
                return_value=(org, org.id, workspace, workspace.id, False),
            ),
            patch(
                "tracer.views.eval_task_dataset_source.dataset_task_progress",
                return_value=dataset_task_progress(task, rows=rows),
            ),
        ):
            resp_get = EvalTaskDatasetProgressView.as_view()(req_get, task_id=task.id)
        assert resp_get.status_code == 200
        assert resp_get.data["result"]["total_rows"] == 2
        assert resp_get.data["result"]["pending_rows"] == 2

        # Authorized caller triggers dataset run.
        req_run = factory.post(
            f"/tracer/eval-task/{task.id}/run-dataset/",
            {"force_rescore": False},
            format="json",
        )
        force_authenticate(req_run, user=user)
        run_outcome = score_dataset_for_task(
            task,
            organization_id=55,
            workspace_id="ws-55",
            dataset_lookup=lambda did: ds if did == ds.id else None,
            row_loader=lambda dataset, **kwargs: rows,
            persist_task=lambda _: None,
        )
        with (
            patch(
                "tracer.views.eval_task_dataset_source._resolve_task_in_scope",
                return_value=task,
            ),
            patch(
                "tracer.views.eval_task_dataset_source._caller_scope",
                return_value=(org, org.id, workspace, workspace.id, False),
            ),
            patch(
                "tracer.views.eval_task_dataset_source.score_dataset_for_task",
                return_value=run_outcome,
            ),
        ):
            resp_run = EvalTaskDatasetRunView.as_view()(req_run, task_id=task.id)
        assert resp_run.status_code == 200
        assert resp_run.data["result"]["scored_rows"] == 2
        assert resp_run.data["result"]["percent_complete"] == 100.0
