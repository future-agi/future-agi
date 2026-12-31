"""Tests for production trace dataset import, bulk_sync, JSON/text cells, and session_id."""

import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.utils.dataset_limit import DatasetLimitCheck, DatasetLimitOutcome
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.models.project import Project
from tracer.models.trace_session import TraceSession
from tracer.services.dataset_bulk import import_spans_bulk
from tracer.tests.test_dataset import ch_only_span_row, get_result


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
class TestProductionTraceDatasetImport:
    """Verify preview_sources, bulk_sync creation/appends, session_id export, and JSON cells."""

    def test_preview_sources_endpoint_returns_items_with_session_id_and_scopes_project(
        self,
        auth_client,
        organization,
        user,
        observe_project,
        store_spans,
    ):
        trace_id = str(uuid.uuid4())
        session = TraceSession.no_workspace_objects.create(
            project=observe_project,
            name="sess-ext-1",
        )
        root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        row = ch_only_span_row(observe_project, trace_id, root_id)
        row["trace_session_id"] = str(session.id)
        store_spans([row])

        response = auth_client.post(
            "/tracer/dataset/preview_sources/",
            {
                "project": str(observe_project.id),
                "source_kind": "traces",
                "failures_only": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        result = get_result(response)
        assert len(result["items"]) == 1
        assert result["items"][0]["span_id"] == root_id
        assert result["items"][0]["trace_id"] == trace_id
        assert result["items"][0]["session_id"] == str(session.id)

        other_ws = Workspace.objects.create(
            name=f"Other WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_proj = Project.no_workspace_objects.create(
            name=f"Other Proj {uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=other_ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        forbidden = auth_client.post(
            "/tracer/dataset/preview_sources/",
            {
                "project": str(other_proj.id),
                "source_kind": "traces",
                "failures_only": False,
            },
            format="json",
        )
        assert forbidden.status_code == status.HTTP_400_BAD_REQUEST

    def test_preview_sources_rejects_anonymous(self, api_client, observe_project):
        response = api_client.post(
            "/tracer/dataset/preview_sources/",
            {
                "project": str(observe_project.id),
                "source_kind": "traces",
                "failures_only": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_add_to_new_dataset_bulk_sync_creates_rows_and_exports_session_id(
        self,
        mock_check_allowed,
        auth_client,
        observe_project,
        store_spans,
    ):
        mock_check_allowed.return_value = DatasetLimitCheck(DatasetLimitOutcome.ALLOWED)
        trace_id_with_session = str(uuid.uuid4())
        trace_id_no_session = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        span_with_session = f"ch_s1_{uuid.uuid4().hex[:12]}"
        span_no_session = f"ch_s2_{uuid.uuid4().hex[:12]}"

        row1 = ch_only_span_row(
            observe_project, trace_id_with_session, span_with_session
        )
        row1["trace_session_id"] = session_id
        row1["input"] = '"plain scalar json prompt"'
        row1["output"] = {"answer": "forty-two"}

        row2 = ch_only_span_row(observe_project, trace_id_no_session, span_no_session)
        row2["trace_session_id"] = None
        row2["input"] = {"messages": [{"role": "user", "content": "hi"}]}
        row2["output"] = "raw text reply"
        store_spans([row1, row2])

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": f"Bulk Trace DS {uuid.uuid4().hex[:8]}",
                "project": str(observe_project.id),
                "bulk_sync": True,
                "source_kind": "trace",
                "span_ids": [span_with_session, span_no_session],
                "mapping_config": [
                    {
                        "col_name": "input_json",
                        "span_field": "input",
                        "data_type": "json",
                    },
                    {
                        "col_name": "input_text",
                        "span_field": "input",
                        "data_type": "text",
                    },
                    {
                        "col_name": "output_json",
                        "span_field": "output",
                        "data_type": "json",
                    },
                    {
                        "col_name": "session_id",
                        "span_field": "session_id",
                        "data_type": "text",
                    },
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = get_result(response)
        assert result["status"] == "completed"
        assert result["added"] == 2
        assert result["skipped"] == 0
        assert result["rows_created"] == 2

        dataset = Dataset.objects.get(id=result["dataset_id"])
        assert DatasetImportReceipt.objects.filter(dataset=dataset).count() == 2
        rows = list(Row.objects.filter(dataset=dataset).order_by("order"))
        assert len(rows) == 2

        cols = {
            c.name: c for c in Column.objects.filter(dataset=dataset, deleted=False)
        }
        cells_row0 = {
            c.column_id: c.value
            for c in Cell.objects.filter(dataset=dataset, row=rows[0])
        }
        cells_row1 = {
            c.column_id: c.value
            for c in Cell.objects.filter(dataset=dataset, row=rows[1])
        }

        assert (
            json.loads(cells_row0[cols["input_json"].id]) == "plain scalar json prompt"
        )
        assert cells_row0[cols["input_text"].id] == "plain scalar json prompt"
        assert json.loads(cells_row0[cols["output_json"].id]) == {"answer": "forty-two"}
        assert cells_row0[cols["session_id"].id] == session_id

        assert json.loads(cells_row1[cols["input_json"].id]) == {
            "messages": [{"role": "user", "content": "hi"}]
        }
        assert json.loads(cells_row1[cols["output_json"].id]) == "raw text reply"
        assert cells_row1[cols["session_id"].id] is None

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_add_to_new_dataset_bulk_sync_rolls_back_on_missing_span_or_bad_mapping(
        self,
        mock_check_allowed,
        auth_client,
        organization,
        observe_project,
    ):
        mock_check_allowed.return_value = DatasetLimitCheck(DatasetLimitOutcome.ALLOWED)
        dataset_name = f"Rollback DS {uuid.uuid4().hex[:8]}"

        bad_field_resp = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": dataset_name,
                "project": str(observe_project.id),
                "bulk_sync": True,
                "span_ids": ["nonexistent-span"],
                "mapping_config": [
                    {
                        "col_name": "bad",
                        "span_field": "not_a_real_field",
                        "data_type": "text",
                    }
                ],
            },
            format="json",
        )
        assert bad_field_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert not Dataset.no_workspace_objects.filter(
            name=dataset_name, organization=organization
        ).exists()

        missing_span_resp = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": dataset_name,
                "project": str(observe_project.id),
                "bulk_sync": True,
                "span_ids": ["does-not-exist-in-ch"],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"}
                ],
            },
            format="json",
        )
        assert missing_span_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert not Dataset.no_workspace_objects.filter(
            name=dataset_name, organization=organization
        ).exists()

    def test_add_to_existing_dataset_bulk_sync_idempotency_and_unmapped_columns(
        self,
        auth_client,
        organization,
        workspace,
        user,
        observe_project,
        store_spans,
    ):
        dataset = Dataset.no_workspace_objects.create(
            id=uuid.uuid4(),
            name=f"Existing Bulk DS {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.OBSERVE.value,
            user=user,
        )
        input_col = Column.objects.create(
            id=uuid.uuid4(),
            name="input",
            data_type=DataTypeChoices.JSON.value,
            source=SourceChoices.OTHERS.value,
            dataset=dataset,
        )
        notes_col = Column.objects.create(
            id=uuid.uuid4(),
            name="unmapped_notes",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=dataset,
        )
        dataset.column_order = [str(input_col.id), str(notes_col.id)]
        dataset.save(update_fields=["column_order"])

        span_1 = f"ch_ex1_{uuid.uuid4().hex[:12]}"
        span_2 = f"ch_ex2_{uuid.uuid4().hex[:12]}"
        span_3 = f"ch_ex3_{uuid.uuid4().hex[:12]}"
        session_id = str(uuid.uuid4())
        row1 = ch_only_span_row(observe_project, str(uuid.uuid4()), span_1)
        row1["trace_session_id"] = session_id
        row2 = ch_only_span_row(observe_project, str(uuid.uuid4()), span_2)
        row2["trace_session_id"] = session_id
        row3 = ch_only_span_row(observe_project, str(uuid.uuid4()), span_3)
        row3["trace_session_id"] = session_id
        store_spans([row1, row2, row3])

        payload = {
            "dataset_id": str(dataset.id),
            "project": str(observe_project.id),
            "bulk_sync": True,
            "source_kind": "trace",
            "span_ids": [span_1],
            "mapping_config": [{"col_name": "input", "span_field": "input"}],
            "new_mapping_config": [
                {
                    "col_name": "session_id",
                    "span_field": "session_id",
                    "data_type": "text",
                }
            ],
        }
        first = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/", payload, format="json"
        )
        assert first.status_code == status.HTTP_200_OK, first.json()
        assert get_result(first)["added"] == 1
        assert get_result(first)["skipped"] == 0

        row_obj = Row.objects.get(dataset=dataset)
        notes_cell = Cell.objects.get(dataset=dataset, row=row_obj, column=notes_col)
        assert notes_cell.value is None

        second = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "bulk_sync": True,
                "source_kind": "trace",
                "span_ids": [span_1, span_2],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                    {"col_name": "session_id", "span_field": "session_id"},
                ],
            },
            format="json",
        )
        assert second.status_code == status.HTTP_200_OK, second.json()
        res2 = get_result(second)
        assert res2["status"] == "completed"
        assert res2["added"] == 1
        assert res2["skipped"] == 1
        assert Row.objects.filter(dataset=dataset, deleted=False).count() == 2

        session_col = Column.objects.get(dataset=dataset, name="session_id")
        bulk_res = import_spans_bulk(
            dataset_id=dataset.id,
            project_id=observe_project.id,
            organization=organization,
            workspace=workspace,
            span_ids=[span_2, span_3],
            column_span_mapping=[
                {
                    "column_id": str(input_col.id),
                    "column_name": "input",
                    "span_field": "input",
                },
                {
                    "column_id": str(notes_col.id),
                    "column_name": "unmapped_notes",
                    "span_field": None,
                },
                {
                    "column_id": str(session_col.id),
                    "column_name": "session_id",
                    "span_field": "session_id",
                },
            ],
            source_context={"kind": "span", "project_id": str(observe_project.id)},
        )
        assert bulk_res == {"added": 1, "skipped": 1, "rows_created": 1}
        assert Row.objects.filter(dataset=dataset, deleted=False).count() == 3

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_add_to_new_dataset_resolves_session_ids_without_explicit_span_ids(
        self,
        mock_check_allowed,
        auth_client,
        observe_project,
        store_spans,
    ):
        mock_check_allowed.return_value = DatasetLimitCheck(DatasetLimitOutcome.ALLOWED)
        session = TraceSession.no_workspace_objects.create(
            project=observe_project,
            name="sess-import-1",
        )
        root_span = f"ch_sess_root_{uuid.uuid4().hex[:12]}"
        child_span = f"ch_sess_child_{uuid.uuid4().hex[:12]}"
        trace_id = str(uuid.uuid4())
        root_row = ch_only_span_row(observe_project, trace_id, root_span)
        root_row["trace_session_id"] = str(session.id)
        child_row = ch_only_span_row(
            observe_project, trace_id, child_span, parent_span_id=root_span
        )
        child_row["trace_session_id"] = str(session.id)
        store_spans([root_row, child_row])

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": f"Session Import {uuid.uuid4().hex[:8]}",
                "bulk_sync": True,
                "source_kind": "session",
                "session_ids": [str(session.id)],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "json"},
                    {
                        "col_name": "session_id",
                        "span_field": "session_id",
                        "data_type": "text",
                    },
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        res = get_result(response)
        assert res["status"] == "completed"
        assert res["added"] == 1

        ds = Dataset.objects.get(id=res["dataset_id"])
        session_col = Column.objects.get(dataset=ds, name="session_id")
        cell = Cell.objects.get(dataset=ds, column=session_col)
        assert cell.value == str(session.id)

    def test_get_observation_span_fields_exposes_session_id(self, auth_client):
        response = auth_client.get(
            "/tracer/observation-span/get_observation_span_fields/"
        )
        assert response.status_code == status.HTTP_200_OK
        names = {item["name"] for item in get_result(response)}
        assert "session_id" in names
        assert "child_spans" in names


@pytest.mark.api
@pytest.mark.django_db(transaction=True)
class TestBackgroundDatasetDispatchAfterCommit:
    """Verify async background exports dispatch only after dataset/column commit."""

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset._resolve_selected_span_ids")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_add_to_new_and_existing_dispatch_only_after_commit(
        self,
        mock_check_allowed,
        mock_resolve_spans,
        mock_chunk_task,
        auth_client,
        observe_project,
    ):
        from django.db import connections

        mock_check_allowed.return_value = DatasetLimitCheck(DatasetLimitOutcome.ALLOWED)
        mock_resolve_spans.return_value = [f"span_{uuid.uuid4().hex[:8]}"]
        seen_on_separate_conn = []

        def _check_committed(batch, dataset_id, *_args, **_kwargs):
            del batch
            conn2 = connections.create_connection("default")
            try:
                with conn2.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM model_hub_dataset WHERE id = %s AND deleted = false",
                        [dataset_id],
                    )
                    ds_count = cursor.fetchone()[0]
                    cursor.execute(
                        "SELECT count(*) FROM model_hub_column WHERE dataset_id = %s AND deleted = false",
                        [dataset_id],
                    )
                    col_count = cursor.fetchone()[0]
                seen_on_separate_conn.append((dataset_id, ds_count, col_count))
            finally:
                conn2.close()

        mock_chunk_task.delay.side_effect = _check_committed

        resp_new = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": f"Async Post Commit {uuid.uuid4().hex[:8]}",
                "project": str(observe_project.id),
                "bulk_sync": False,
                "span_ids": ["span-1"],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"}
                ],
            },
            format="json",
        )
        assert resp_new.status_code == status.HTTP_200_OK, resp_new.json()
        res_new = get_result(resp_new)
        assert res_new["status"] == "processing"
        dataset_id = res_new["dataset_id"]
        assert seen_on_separate_conn == [(dataset_id, 1, 1)]

        seen_on_separate_conn.clear()
        resp_existing = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": dataset_id,
                "project": str(observe_project.id),
                "bulk_sync": False,
                "span_ids": ["span-2"],
                "new_mapping_config": [
                    {"col_name": "output", "span_field": "output", "data_type": "text"}
                ],
            },
            format="json",
        )
        assert resp_existing.status_code == status.HTTP_200_OK, resp_existing.json()
        assert seen_on_separate_conn == [(dataset_id, 1, 2)]
