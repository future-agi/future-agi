"""Tests for production trace dataset import, bulk_sync, JSON/text cells, and session_id."""

import json
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from django.db.models import F
from django.utils import timezone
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
from tfc.tests.published_contract import assert_documented
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.models.project import Project
from tracer.models.trace_session import TraceSession
from tracer.services import dataset_sources
from tracer.services.clickhouse.application_read_policy import (
    _application_read_execution_cap_ms,
)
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
        ch_seed,
    ):
        trace_id = str(uuid.uuid4())
        session = TraceSession.no_workspace_objects.create(
            project=observe_project,
            name="sess-ext-1",
        )
        root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        row = ch_only_span_row(observe_project, trace_id, root_id)
        row["trace_session_id"] = str(session.id)
        ch_seed([row])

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

    def test_preview_sources_reads_the_project_of_picked_rows(
        self, auth_client, observe_project, ch_seed
    ):
        trace_id = str(uuid.uuid4())
        root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, root_id)])
        body = {"source_kind": "traces", "failures_only": False}

        response = auth_client.post(
            "/tracer/dataset/preview_sources/",
            {**body, "trace_ids": [trace_id]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        result = get_result(response)
        assert result["project_id"] == str(observe_project.id)
        assert [item["span_id"] for item in result["items"]] == [root_id]

        # Without picked rows there is nothing to read the project from.
        for extra in ({}, {"trace_ids": []}):
            refused = auth_client.post(
                "/tracer/dataset/preview_sources/", {**body, **extra}, format="json"
            )
            assert refused.status_code == status.HTTP_400_BAD_REQUEST
        unknown = auth_client.post(
            "/tracer/dataset/preview_sources/",
            {**body, "trace_ids": [str(uuid.uuid4())]},
            format="json",
        )
        assert unknown.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_long_preview_is_listed_and_counted_under_the_wall(
        self, auth_client, observe_project, ch_seed, monkeypatch, settings
    ):
        """Every read of the preview on a real ClickHouse: the list, the list of
        failing sources and the count, each sent with the server's time limit."""
        settings.INTERACTIVE_READ_DEFAULT_WALL_MS = 30_000
        spans, caps = [], []
        for index in range(201):
            span = ch_only_span_row(
                observe_project, str(uuid.uuid4()), f"ch_root_{uuid.uuid4().hex[:12]}"
            )
            span["trace_session_id"] = str(uuid.uuid5(uuid.NAMESPACE_OID, str(index)))
            spans.append(span)
        ch_seed(spans)
        capped = dataset_sources.reader_with_server_cap

        def noted(cap_ms, factory):
            caps.append(cap_ms)
            return capped(cap_ms, factory)

        monkeypatch.setattr(dataset_sources, "reader_with_server_cap", noted)

        def preview(**fields):
            response = auth_client.post(
                "/tracer/dataset/preview_sources/",
                {"project": str(observe_project.id), **fields},
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
            return get_result(response)

        for kind in ("traces", "spans", "sessions"):
            result = preview(source_kind=kind, failures_only=False)
            assert (len(result["items"]), result["limited"]) == (200, True)
            assert result["matching"] == 201
        assert len(caps) == 6 and all(0 < cap <= 30_000 for cap in caps)

        failing = {span["trace_id"] for span in spans}
        monkeypatch.setattr(
            dataset_sources, "_failing_sources", lambda project, since: (failing, set())
        )
        for kind in ("traces", "sessions"):
            result = preview(source_kind=kind, failures_only=True)
            assert (result["limited"], result["matching"]) == (True, 201)
        assert len(caps) == 12

    @pytest.mark.parametrize("read_before", [0, 1], ids=["list", "count"])
    def test_a_preview_stopped_at_the_wall_answers_in_words(
        self, auth_client, observe_project, read_before, settings
    ):
        """A list that can't be read names a way out; one that can is shown
        without its count. The second read gets the time that is left."""
        settings.INTERACTIVE_READ_DEFAULT_WALL_MS = 30_000
        caps = []
        listed = [
            (f"span-{index}", str(uuid.uuid4()), None, "root", timezone.now())
            for index in range(201)
        ]

        def query(*_args, **_kwargs):
            caps.append(_application_read_execution_cap_ms.get())
            if len(caps) > read_before:
                raise DatabaseError(
                    "Received ClickHouse exception, code: 159, server response: private"
                )
            time.sleep(0.05)
            return SimpleNamespace(result_rows=listed)

        reader = MagicMock()
        reader.__enter__.return_value._client.query.side_effect = query
        with patch.object(dataset_sources, "get_reader", return_value=reader):
            response = auth_client.post(
                "/tracer/dataset/preview_sources/",
                {
                    "project": str(observe_project.id),
                    "source_kind": "traces",
                    "failures_only": False,
                },
                format="json",
            )
        assert "private" not in str(response.json())
        assert 0 < caps[0] <= 30_000
        if read_before:
            assert response.status_code == status.HTTP_200_OK, response.json()
            result = get_result(response)
            assert len(result["items"]) == 200
            assert (result["limited"], result["matching"]) == (True, None)
            assert caps[1] <= 30_000 - 50
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "took too long to read" in str(response.json())
            assert "shorter date range" in str(response.json())

    def test_another_read_error_of_a_preview_is_not_called_slow(self, observe_project):
        reader = MagicMock()
        reader.__enter__.return_value._client.query.side_effect = DatabaseError(
            "Received ClickHouse exception, code: 47, server response: private"
        )
        with (
            patch.object(dataset_sources, "get_reader", return_value=reader),
            pytest.raises(DatabaseError),
        ):
            dataset_sources.preview_sources(
                observe_project, {"source_kind": "traces", "failures_only": False}
            )

    def test_add_to_existing_dataset_refuses_a_saved_view_grant(
        self,
        auth_client,
        organization,
        workspace,
        observe_project,
        ch_seed,
        monkeypatch,
    ):
        from model_hub.models.dataset_share import DatasetAccessRecord
        from tfc.constants.levels import Level

        dataset = Dataset.no_workspace_objects.create(
            name=f"Shared to view {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.BUILD.value,
        )
        span_id = f"ch_view_{uuid.uuid4().hex[:12]}"
        ch_seed([ch_only_span_row(observe_project, str(uuid.uuid4()), span_id)])
        payload = {
            "dataset_id": str(dataset.id),
            "project": str(observe_project.id),
            "bulk_sync": True,
            "span_ids": [span_id],
            "new_mapping_config": [
                {"col_name": "input", "span_field": "input", "data_type": "json"}
            ],
        }
        monkeypatch.setattr(
            "model_hub.services.dataset_share.get_effective_workspace_level",
            lambda *args: Level.MEMBER,
        )
        record = DatasetAccessRecord.objects.create(
            dataset=dataset, workspace_level="view"
        )

        refused = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/", payload, format="json"
        )

        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
        assert "You need edit access" in refused.json()["result"]
        assert not Row.no_workspace_objects.filter(dataset=dataset).exists()
        assert not Column.no_workspace_objects.filter(dataset=dataset).exists()

        record.workspace_level = "edit"
        record.save(update_fields=["workspace_level"])
        added = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/", payload, format="json"
        )
        assert added.status_code == status.HTTP_200_OK, added.json()
        assert get_result(added)["added"] == 1

    def test_the_sheet_reads_the_columns_of_an_empty_and_a_filled_dataset(
        self, auth_client, organization, workspace
    ):
        """The sheet asks with for_scenario, and an error there blocks the import."""
        dataset = Dataset.no_workspace_objects.create(
            name=f"Empty {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.BUILD.value,
            column_order=[],
        )
        url = f"/model-hub/dataset/columns/{dataset.id}/?for_scenario=true"

        empty = auth_client.get(url)

        assert empty.status_code == status.HTTP_200_OK, empty.json()
        assert get_result(empty)["columns"] == []

        made = [
            Column.no_workspace_objects.create(
                dataset=dataset, name=name, data_type="text", source=source.value
            )
            for name, source in (
                ("output", SourceChoices.RUN_PROMPT),
                ("input", SourceChoices.OTHERS),
            )
        ]
        dataset.column_order = [str(column.id) for column in reversed(made)]
        dataset.save(update_fields=["column_order"])
        assert [
            (column["name"], column["source"])
            for column in get_result(auth_client.get(url))["columns"]
        ] == [("input", "OTHERS"), ("output", "run_prompt")]

    @pytest.mark.parametrize("bulk_sync", [True, False])
    @pytest.mark.parametrize(
        "source", [SourceChoices.RUN_PROMPT, SourceChoices.EVALUATION]
    )
    def test_a_new_column_cannot_take_the_name_of_a_result_column(
        self,
        auth_client,
        organization,
        workspace,
        observe_project,
        ch_seed,
        source,
        bulk_sync,
    ):
        """The screens don't list such a column, so they call its name new."""
        dataset = Dataset.no_workspace_objects.create(
            name=f"With results {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.BUILD.value,
        )
        Column.no_workspace_objects.create(
            dataset=dataset, name="output", data_type="text", source=source.value
        )
        span_id = f"ch_name_{uuid.uuid4().hex[:12]}"
        ch_seed([ch_only_span_row(observe_project, str(uuid.uuid4()), span_id)])
        payload = {
            "dataset_id": str(dataset.id),
            "project": str(observe_project.id),
            "bulk_sync": bulk_sync,
            "span_ids": [span_id],
            "new_mapping_config": [
                {"col_name": name, "span_field": name, "data_type": "json"}
                for name in ("input", "output")
            ],
        }

        refused = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/", payload, format="json"
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert '"output" already holds the results' in refused.json()["result"]
        assert not Row.no_workspace_objects.filter(dataset=dataset).exists()
        assert Column.no_workspace_objects.filter(dataset=dataset).count() == 1

    def test_session_rows_are_added_once_with_their_counts(
        self, auth_client, organization, workspace, user, observe_project, ch_seed
    ):
        """What the sheet sends for a session picked in full: its root spans."""
        session = TraceSession.no_workspace_objects.create(
            project=observe_project, name="sess-sheet-1"
        )
        roots = [f"ch_sheet_{uuid.uuid4().hex[:12]}" for _ in range(2)]
        rows = [
            ch_only_span_row(observe_project, str(uuid.uuid4()), root) for root in roots
        ]
        for row in rows:
            row["trace_session_id"] = str(session.id)
        ch_seed(rows)
        dataset = Dataset.no_workspace_objects.create(
            name=f"Session sheet {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.BUILD.value,
            user=user,
        )
        payload = {
            "dataset_id": str(dataset.id),
            "project": str(observe_project.id),
            "bulk_sync": True,
            "source_kind": "session",
            "span_ids": roots,
            "session_ids": [str(session.id)],
            "mapping_config": [],
            "new_mapping_config": [
                {"col_name": "input", "span_field": "input", "data_type": "json"}
            ],
        }

        first = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/", payload, format="json"
        )
        again = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                **payload,
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
                "new_mapping_config": [],
            },
            format="json",
        )

        assert first.status_code == status.HTTP_200_OK, first.json()
        assert (get_result(first)["added"], get_result(first)["skipped"]) == (2, 0)
        assert again.status_code == status.HTTP_200_OK, again.json()
        assert (get_result(again)["added"], get_result(again)["skipped"]) == (0, 2)
        assert_documented("post", "/tracer/dataset/add_to_existing_dataset/", first)
        stored = Row.objects.filter(dataset=dataset, deleted=False)
        assert stored.count() == 2
        assert {row.metadata["source_context"]["kind"] for row in stored} == {"session"}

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
        ch_seed,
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
        ch_seed([row1, row2])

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

        # Text is stored without quotation marks in a json column too.
        assert cells_row0[cols["input_json"].id] == "plain scalar json prompt"
        assert cells_row0[cols["input_text"].id] == "plain scalar json prompt"
        assert json.loads(cells_row0[cols["output_json"].id]) == {"answer": "forty-two"}
        assert cells_row0[cols["session_id"].id] == session_id

        assert json.loads(cells_row1[cols["input_json"].id]) == {
            "messages": [{"role": "user", "content": "hi"}]
        }
        assert cells_row1[cols["output_json"].id] == "raw text reply"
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
        ch_seed,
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
        ch_seed([row1, row2, row3])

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
        stored = Dataset.no_workspace_objects.filter(pk=dataset.pk)
        long_ago = timezone.now() - timedelta(days=2)
        stored.update(updated_at=long_ago)
        first = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/", payload, format="json"
        )
        assert first.status_code == status.HTTP_200_OK, first.json()
        assert get_result(first)["added"] == 1
        assert get_result(first)["skipped"] == 0
        # The dataset list shows when rows were added...
        assert stored.get().updated_at > long_ago + timedelta(days=1)

        # ...and nothing when every row was already there.
        stored.update(updated_at=long_ago)
        payload.pop("new_mapping_config")
        again = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/", payload, format="json"
        )
        assert again.status_code == status.HTTP_200_OK, again.json()
        assert get_result(again)["added"] == 0
        assert stored.get().updated_at == long_ago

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

        def orders():
            return sorted(
                Row.objects.filter(dataset=dataset).values_list("order", flat=True)
            )

        assert orders() == [0, 1]
        # As a dataset exported from an annotation queue is stored: from order 1.
        Row.objects.filter(dataset=dataset).update(order=F("order") + 1)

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
        assert orders() == [1, 2, 3]

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_add_to_new_dataset_resolves_session_ids_without_explicit_span_ids(
        self,
        mock_check_allowed,
        auth_client,
        observe_project,
        ch_seed,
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
        ch_seed([root_row, child_row])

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
        stored = Dataset.no_workspace_objects.filter(pk=dataset_id)
        long_ago = timezone.now() - timedelta(days=2)
        stored.update(updated_at=long_ago)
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
        assert stored.get().updated_at > long_ago + timedelta(days=1)
