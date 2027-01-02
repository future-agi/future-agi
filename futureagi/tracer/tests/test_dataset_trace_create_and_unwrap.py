"""Tests for single-key text envelope unwrapping and scoped bulk_sync session dataset creation."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_imports import map_rows
from tracer.models.project import Project
from tracer.serializers.dataset import AddToNewDatasetObserveSerializer
from tracer.tasks.dataset import _serialize_cell_value


@pytest.mark.parametrize("key", ["input", "question", "prompt", "text", "content"])
def test_serialize_cell_value_unwraps_single_key_text_envelope(key: str) -> None:
    """Single-key text envelopes unwrap to their string for text columns."""
    assert _serialize_cell_value({key: "Reset my password"}, data_type="text") == (
        "Reset my password"
    )
    assert _serialize_cell_value({key: "Reset my password"}) == "Reset my password"


def test_serialize_cell_value_preserves_multi_key_and_non_string_and_json() -> None:
    """Multi-key dicts, non-string single-key dicts, non-envelope keys, and JSON columns stay structured."""
    multi_key = {"question": "Reset password", "context": "Billing FAQ"}
    assert json.loads(_serialize_cell_value(multi_key, data_type="text")) == multi_key

    nested = {"input": {"messages": [{"role": "user", "content": "hi"}]}}
    assert json.loads(_serialize_cell_value(nested, data_type="text")) == nested

    non_string_list = {"text": ["a", "b"]}
    assert (
        json.loads(_serialize_cell_value(non_string_list, data_type="text"))
        == non_string_list
    )

    non_string_int = {"content": 42}
    assert (
        json.loads(_serialize_cell_value(non_string_int, data_type="text"))
        == non_string_int
    )

    non_envelope = {"answer": "42"}
    assert (
        json.loads(_serialize_cell_value(non_envelope, data_type="text"))
        == non_envelope
    )

    # JSON columns keep even single-key text envelopes as JSON objects.
    single = {"question": "Keep JSON"}
    assert json.loads(_serialize_cell_value(single, data_type="json")) == single


@pytest.mark.parametrize(
    ("value", "stored", "as_json"),
    [
        ("Hello\nWorld é 你好", "Hello\nWorld é 你好", '"Hello\\nWorld é 你好"'),
        ('Say "hi"', 'Say "hi"', '"Say \\"hi\\""'),
        ("", "", None),
        # A span's text such as true or 42 is read as a JSON value.
        (True, "True", "true"),
        (42, "42", "42"),
        ("half \ud83d", "half \ud83d", '"half \\ud83d"'),
        ({"a": [1]}, '{"a": [1]}', '{"a": [1]}'),
    ],
)
def test_json_column_keeps_text_unless_its_cells_must_parse(
    value, stored, as_json
) -> None:
    def cell(**kwargs):
        return _serialize_cell_value(
            value, data_type="json", field_name="input", **kwargs
        )

    assert cell() == stored
    assert cell(json_text=True) == as_json


def test_map_rows_unwraps_single_key_text_envelopes_for_traces_and_sessions() -> None:
    """model_hub map_rows unwraps single-key text envelopes on text columns and keeps structured dicts."""
    columns = [
        SimpleNamespace(name="input", data_type="text"),
        SimpleNamespace(name="output", data_type="text"),
        SimpleNamespace(name="raw_json", data_type="json"),
    ]
    trace_data = {
        "source": {"kind": "traces"},
        "expected": "empty",
        "mapping": [
            {"target": "raw_json", "from": {"field": "input"}},
        ],
    }
    mapped = map_rows(
        [
            {
                "input": {"prompt": "Summarize ticket"},
                "output": {"text": "Done", "score": 0.9},
            },
            {
                "input": {"content": "Hello"},
                "output": {"input": {"nested": True}},
            },
        ],
        columns,
        trace_data,
    )
    assert mapped[0]["input"] == "Summarize ticket"
    assert json.loads(mapped[0]["output"]) == {"text": "Done", "score": 0.9}
    assert mapped[0]["raw_json"] == {"prompt": "Summarize ticket"}
    assert mapped[1]["input"] == "Hello"
    assert json.loads(mapped[1]["output"]) == {"input": {"nested": True}}

    session_data = {"source": {"kind": "sessions"}, "expected": "empty", "mapping": []}
    session_mapped = map_rows(
        [
            {
                "session_id": "sess-1",
                "user_id": None,
                "metrics": {},
                "turns": [
                    {
                        "input": {"question": "Where is my order?"},
                        "output": {"content": "Delivered yesterday."},
                    }
                ],
            }
        ],
        [
            SimpleNamespace(name="input", data_type="text"),
            SimpleNamespace(name="output", data_type="text"),
        ],
        session_data,
    )
    assert session_mapped == [
        {"input": "Where is my order?", "output": "Delivered yesterday."}
    ]


def test_add_to_new_dataset_serializer_accepts_bulk_sync_and_session_ids() -> None:
    serializer = AddToNewDatasetObserveSerializer(
        data={
            "project": str(uuid.uuid4()),
            "new_dataset_name": "Support sessions",
            "bulk_sync": True,
            "source_kind": "session",
            "session_ids": ["sess-a", "sess-b"],
            "mapping_config": [
                {"col_name": "input", "span_field": "input", "data_type": "text"},
                {"col_name": "output", "span_field": "output", "data_type": "text"},
            ],
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["bulk_sync"] is True
    assert serializer.validated_data["session_ids"] == ["sess-a", "sess-b"]


@pytest.mark.django_db
class TestAddToNewDatasetBulkSyncSessions:
    def _make_tenant(self, suffix: str):
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        org = Organization.objects.create(name=f"Org {suffix}")
        user = User.objects.create_user(
            email=f"user-{suffix}-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name=f"User {suffix}",
            organization=org,
            organization_role=OrganizationRoles.OWNER,
        )
        membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
            user=user,
            organization=org,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
            },
        )
        ws = Workspace.objects.create(
            name=f"WS {suffix}",
            organization=org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=ws,
            defaults={
                "role": "workspace_admin",
                "level": Level.OWNER,
                "is_active": True,
                "organization_membership": membership,
            },
        )
        project = Project.no_workspace_objects.create(
            name=f"Project {suffix}",
            organization=org,
            workspace=ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
            trace_type="observe",
        )
        return org, ws, user, project

    def _client_for(self, user, org, ws) -> APIClient:
        client = APIClient(HTTP_HOST="localhost")
        login = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == 200, login.content
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
            HTTP_X_ORGANIZATION_ID=str(org.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )
        return client

    def test_bulk_sync_with_session_ids_creates_dataset_and_unwraps_text_envelopes(
        self,
    ) -> None:
        org, ws, user, project = self._make_tenant("ok")
        span_id = str(uuid.uuid4())
        trace_id = str(uuid.uuid4())
        session_id = "sess-bulk-001"
        fake_span = SimpleNamespace(
            id=span_id,
            trace_id=trace_id,
            project_id=str(project.id),
            trace_session_id=session_id,
        )
        export_row = {
            "id": span_id,
            "trace_id": trace_id,
            "project_id": str(project.id),
            "trace_session_id": session_id,
            "input": json.dumps({"question": "How do I upgrade?"}),
            "output": json.dumps({"text": "Go to Plans", "meta": {"v": 2}}),
        }

        class FakeReader:
            def roots_by_session_ids(self, ids, project_id=None):
                assert ids == [session_id]
                assert project_id == str(project.id)
                return [fake_span]

            # The session resolver reads root ids only, then checks that each
            # span id names a single trace.
            def root_ids_by_session_ids(
                self, ids, *, project_id, limit=None, deadline=None
            ):
                assert list(ids) == [session_id]
                assert project_id == str(project.id)
                return [fake_span]

            def span_ids_in_several_traces(
                self, span_ids, *, project_id, deadline=None
            ):
                assert project_id == str(project.id)
                return set()

            def list_by_ids(self, ids, project_id=None, org_id=None):
                assert ids == [span_id]
                assert project_id == str(project.id)
                assert org_id == str(org.id)
                return [fake_span]

            def export_fields_by_ids(self, ids, fields, project_id=None, org_id=None):
                assert ids == [span_id]
                assert project_id == str(project.id)
                assert org_id == str(org.id)
                return {span_id: export_row}

        @contextmanager
        def fake_get_reader(*_args, **_kwargs):
            yield FakeReader()

        client = self._client_for(user, org, ws)
        url = reverse("dataset-add-to-new-dataset")
        with (
            patch("tracer.views.dataset.get_reader", fake_get_reader),
            patch("tracer.services.dataset_bulk.get_reader", fake_get_reader),
            patch(
                "tracer.services.dataset_bulk.reader_with_server_cap",
                lambda _cap, _factory: fake_get_reader(),
            ),
            patch("tracer.services.clickhouse.v2.get_reader", fake_get_reader),
            patch("tracer.views.dataset.check_if_dataset_creation_is_allowed", None),
        ):
            resp = client.post(
                url,
                {
                    "project": str(project.id),
                    "new_dataset_name": "Sessions bulk dataset",
                    "bulk_sync": True,
                    "source_kind": "session",
                    "session_ids": [session_id],
                    "mapping_config": [
                        {
                            "col_name": "input",
                            "span_field": "input",
                            "data_type": "text",
                        },
                        {
                            "col_name": "output",
                            "span_field": "output",
                            "data_type": "text",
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

        assert resp.status_code == 200, resp.content
        result = resp.data["result"]
        assert result["status"] == "completed"
        assert result["added"] == 1
        assert result["skipped"] == 0
        dataset = Dataset.no_workspace_objects.get(id=result["dataset_id"])
        assert dataset.organization_id == org.id
        assert dataset.workspace_id == ws.id
        rows = list(Row.objects.filter(dataset=dataset, deleted=False))
        assert len(rows) == 1
        cols = {
            c.name: c.id for c in Column.no_workspace_objects.filter(dataset=dataset)
        }
        cells = {
            c.column_id: c.value
            for c in Cell.objects.filter(row=rows[0], deleted=False)
        }
        assert cells[cols["input"]] == "How do I upgrade?"
        output_cell = cells[cols["output"]]
        assert output_cell is not None
        assert json.loads(output_cell) == {
            "text": "Go to Plans",
            "meta": {"v": 2},
        }
        assert cells[cols["session_id"]] == session_id

    def test_bulk_sync_refuses_cross_org_cross_workspace_and_deleted_project(
        self,
    ) -> None:
        org_a, ws_a, user_a, project_a = self._make_tenant("a")
        _org_b, _ws_b, _user_b, project_b = self._make_tenant("b")
        ws_a2 = Workspace.objects.create(name="WS a2", organization=org_a)
        project_ws2 = Project.no_workspace_objects.create(
            name="Project ws2",
            organization=org_a,
            workspace=ws_a2,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
            trace_type="observe",
        )
        project_deleted = Project.no_workspace_objects.create(
            name="Deleted project",
            organization=org_a,
            workspace=ws_a,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
            trace_type="observe",
            deleted=True,
        )
        client = self._client_for(user_a, org_a, ws_a)
        url = reverse("dataset-add-to-new-dataset")
        before_count = Dataset.no_workspace_objects.count()

        for forbidden_project in (project_b, project_ws2, project_deleted):
            with patch(
                "tracer.views.dataset.check_if_dataset_creation_is_allowed", None
            ):
                resp = client.post(
                    url,
                    {
                        "project": str(forbidden_project.id),
                        "new_dataset_name": f"Denied {forbidden_project.name}",
                        "bulk_sync": True,
                        "source_kind": "session",
                        "session_ids": ["sess-denied"],
                        "mapping_config": [
                            {
                                "col_name": "input",
                                "span_field": "input",
                                "data_type": "text",
                            }
                        ],
                    },
                    format="json",
                )
            assert resp.status_code == 400, (forbidden_project.name, resp.status_code)

        assert Dataset.no_workspace_objects.count() == before_count
        assert project_a.deleted is False
