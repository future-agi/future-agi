"""Public, API-key dataset items from a project's traces or spans.

``POST /tracer/public/v1/projects/<project_id>/datasets/<dataset_id>/items/``
adds one row per trace (its root span) or per span, once per dataset: a retry
reports the ids ``unchanged`` and adds no second row. Scoped, write-gated and
audited like the public trace bulk delete. ClickHouse is replaced by an
in-memory span store; rows, cells, receipts and audit rows are real.
"""

import json
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import structlog
from django.db import OperationalError, connection, connections, transaction
from django.db.models import Q
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.models.project import Project
from tracer.tasks.dataset import SpansUnavailableForExport
from tracer.tests.test_public_api_viewer_write import _mint, _person

BASE = "/tracer/public/v1/projects"
AUDIT_ACTION = "dataset.items_added_from_traces"
AUDIT_KEYS = {
    "source",
    "project_id",
    "dataset_id",
    "workspace_id",
    "api_key_id",
    "count",
    "added_ids",
}
# What the route and its service log when a call fails.
FAILURE_EVENTS = {
    "public_dataset_items_chunk_failed",
    "public_dataset_items_failed",
    "public_dataset_items_audit_failed",
    "public_query_failed",
}

pytestmark = pytest.mark.django_db


def _new_key(organization, user, scope=None):
    secret = f"secret_{uuid.uuid4().hex}"
    fields = {} if scope is None else {"scope": scope}
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"di_{uuid.uuid4().hex}",
        secret_key=secret,
        name="Dataset Items Key",
        enabled=True,
        type="user",
        **fields,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return SimpleNamespace(client=client, key=key)


@pytest.fixture
def writer(organization, user):
    return _new_key(organization, user)


def _project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _dataset(organization, workspace, user, columns=("input",)):
    dataset = Dataset.no_workspace_objects.create(
        name=f"Regression {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    for name in columns:
        Column.objects.create(
            dataset=dataset,
            name=name,
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
    return dataset


@pytest.fixture
def world(organization, workspace, user):
    project = _project(organization, workspace, "Items")
    sibling = _project(organization, workspace, "Items Sibling")
    traces = [str(uuid.uuid4()) for _ in range(3)]
    sibling_trace = str(uuid.uuid4())
    # span id -> (trace id, project id): one root span per trace.
    store = {f"root{i}": (trace, project.id) for i, trace in enumerate(traces)}
    store["rootsib"] = (sibling_trace, sibling.id)
    return SimpleNamespace(
        project=project,
        sibling=sibling,
        dataset=_dataset(organization, workspace, user),
        traces=traces,
        sibling_trace=sibling_trace,
        store=store,
    )


@pytest.fixture
def spans(world):
    """The span store behind every ClickHouse read of these tests."""
    reader = MagicMock()
    reader.__enter__.return_value = reader

    def read(match, scope):
        return [
            SimpleNamespace(id=span_id, trace_id=trace_id, project_id=project_id)
            for span_id, (trace_id, project_id) in world.store.items()
            if match(span_id, trace_id)
            and str(project_id) == str(scope.get("project_id"))
        ]

    reader.roots_by_trace_ids.side_effect = lambda ids, **scope: read(
        lambda span_id, trace_id: trace_id in ids, scope
    )
    reader.list_by_ids.side_effect = lambda ids, **scope: read(
        lambda span_id, trace_id: span_id in ids, scope
    )

    def export(reader, ids, fields, project_id=None, org_id=None):
        return {
            span_id: {
                "id": span_id,
                "project_id": str(world.store[span_id][1]),
                "trace_id": world.store[span_id][0],
                "input": f"input of {span_id}",
                "output": f"output of {span_id}",
            }
            for span_id in ids
            if span_id in world.store
        }

    with (
        patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
        patch("tracer.services.dataset_bulk.get_reader", return_value=reader),
        patch("tracer.tasks.dataset._export_span_rows", side_effect=export),
    ):
        yield reader


def _url(project, dataset):
    return f"{BASE}/{project.id}/datasets/{dataset.id}/items/"


def _post(client, project, dataset, body):
    return client.post(_url(project, dataset), body, format="json")


def _rows(dataset):
    return Row.objects.filter(dataset=dataset).count()


def _audits():
    return AuditLog.objects.filter(action=AUDIT_ACTION)


def _foreign_world():
    other_org = Organization.objects.create(name="Other Items Org")
    other_user = User.objects.create_user(
        email=f"di-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    return SimpleNamespace(
        project=_project(other_org, other_workspace, "Foreign"),
        dataset=_dataset(other_org, other_workspace, other_user),
    )


# ---------------------------------------------------------------------------
# adding, once
# ---------------------------------------------------------------------------


class TestAdd:
    def test_write_key_adds_rows_and_a_repeat_is_unchanged(
        self,
        writer,
        world,
        spans,
    ):
        body = {"trace_ids": world.traces[:2]}

        first = _post(writer.client, world.project, world.dataset, body)

        assert first.status_code == status.HTTP_200_OK, first.content
        assert first.json() == {
            "added": world.traces[:2],
            "unchanged": [],
            "not_found": [],
        }
        assert _rows(world.dataset) == 2
        assert set(
            Cell.objects.filter(dataset=world.dataset).values_list("value", flat=True)
        ) == {"input of root0", "input of root1"}

        again = _post(writer.client, world.project, world.dataset, body)

        assert again.status_code == status.HTTP_200_OK, again.content
        assert again.json() == {
            "added": [],
            "unchanged": world.traces[:2],
            "not_found": [],
        }
        assert _rows(world.dataset) == 2
        assert DatasetImportReceipt.objects.filter(dataset=world.dataset).count() == 2

    def test_span_ids_add_once_and_their_trace_is_then_unchanged(
        self,
        writer,
        world,
        spans,
    ):
        first = _post(
            writer.client, world.project, world.dataset, {"span_ids": ["root0"]}
        )
        again = _post(
            writer.client, world.project, world.dataset, {"span_ids": ["root0"]}
        )
        by_trace = _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": [world.traces[0]]},
        )

        assert first.status_code == status.HTTP_200_OK, first.content
        assert first.json()["added"] == ["root0"]
        assert again.json() == {"added": [], "unchanged": ["root0"], "not_found": []}
        assert by_trace.json() == {
            "added": [],
            "unchanged": [world.traces[0]],
            "not_found": [],
        }
        assert _rows(world.dataset) == 1

    def test_mixed_request_reports_every_id_once(self, writer, world, spans):
        _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": [world.traces[0]]},
        )

        response = _post(
            writer.client,
            world.project,
            world.dataset,
            {
                "trace_ids": [
                    world.traces[0],
                    world.traces[1],
                    world.sibling_trace,
                    "not-a-trace-id",
                    world.traces[1],
                ]
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "added": [world.traces[1]],
            "unchanged": [world.traces[0]],
            "not_found": [world.sibling_trace, "not-a-trace-id"],
        }
        assert _rows(world.dataset) == 2

    def test_trace_of_another_project_is_not_found_and_adds_nothing(
        self,
        writer,
        world,
        spans,
    ):
        response = _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": [world.sibling_trace]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "added": [],
            "unchanged": [],
            "not_found": [world.sibling_trace],
        }
        assert _rows(world.dataset) == 0
        assert not _audits().exists()

    def test_mapping_fills_the_named_columns_only(
        self,
        writer,
        world,
        spans,
        organization,
        workspace,
        user,
    ):
        dataset = _dataset(organization, workspace, user, columns=("input", "answer"))

        response = _post(
            writer.client,
            world.project,
            dataset,
            {
                "span_ids": ["root0"],
                "mapping": [{"col_name": "answer", "span_field": "output"}],
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        answer = Column.objects.get(dataset=dataset, name="answer")
        assert list(
            Cell.objects.filter(dataset=dataset, column=answer).values_list(
                "value", flat=True
            )
        ) == ["output of root0"]
        assert "input of root0" not in set(
            Cell.objects.filter(dataset=dataset).values_list("value", flat=True)
        )

    def test_mapping_to_a_missing_column_is_400_and_adds_nothing(
        self,
        writer,
        world,
        spans,
    ):
        response = _post(
            writer.client,
            world.project,
            world.dataset,
            {
                "span_ids": ["root0"],
                "mapping": [{"col_name": "no such column", "span_field": "output"}],
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _rows(world.dataset) == 0
        assert not _audits().exists()


# ---------------------------------------------------------------------------
# who may add
# ---------------------------------------------------------------------------


class TestAccess:
    def test_read_only_key_is_refused(self, organization, user, world, spans):
        reader_key = _new_key(organization, user, scope="observe:read")

        response = _post(
            reader_key.client,
            world.project,
            world.dataset,
            {"trace_ids": [world.traces[0]]},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _rows(world.dataset) == 0

    def test_workspace_viewer_key_is_refused(
        self,
        organization,
        workspace,
        user,
        world,
        spans,
    ):
        viewer = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)
        key = _mint(viewer, organization, workspace)

        response = _post(
            key.client, world.project, world.dataset, {"trace_ids": [world.traces[0]]}
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _rows(world.dataset) == 0

    def test_org_viewer_with_a_workspace_member_grant_may_add(
        self,
        organization,
        workspace,
        user,
        world,
        spans,
    ):
        person = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_MEMBER)
        key = _mint(person, organization, workspace)

        response = _post(
            key.client, world.project, world.dataset, {"trace_ids": [world.traces[0]]}
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["added"] == [world.traces[0]]
        assert _rows(world.dataset) == 1


# ---------------------------------------------------------------------------
# scope: 404 before the body is read
# ---------------------------------------------------------------------------


BAD_BODY = {"not_a_field": True}


class TestScope:
    def test_project_of_another_organization_is_404_before_the_body(
        self,
        writer,
        world,
        spans,
    ):
        foreign = _foreign_world()

        response = _post(writer.client, foreign.project, foreign.dataset, BAD_BODY)
        in_scope = _post(writer.client, world.project, world.dataset, BAD_BODY)

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert response.json()["code"] == "not_found"
        assert in_scope.status_code == status.HTTP_400_BAD_REQUEST, in_scope.content

    def test_dataset_of_another_organization_is_404_before_the_body(
        self,
        writer,
        world,
        spans,
    ):
        foreign = _foreign_world()

        response = _post(writer.client, world.project, foreign.dataset, BAD_BODY)
        valid = _post(
            writer.client,
            world.project,
            foreign.dataset,
            {"trace_ids": [world.traces[0]]},
        )

        in_scope = _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": [world.traces[0]]},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert response.json()["code"] == "not_found"
        assert valid.status_code == status.HTTP_404_NOT_FOUND, valid.content
        assert _rows(foreign.dataset) == 0
        assert in_scope.status_code == status.HTTP_200_OK, in_scope.content

    def test_dataset_of_another_workspace_is_404(
        self,
        writer,
        world,
        spans,
        organization,
        user,
    ):
        other_workspace = Workspace.objects.create(
            name="Other Items Workspace",
            organization=organization,
            created_by=user,
        )
        dataset = _dataset(organization, other_workspace, user)

        response = _post(
            writer.client, world.project, dataset, {"trace_ids": [world.traces[0]]}
        )
        bad_body = _post(writer.client, world.project, dataset, BAD_BODY)
        in_scope = _post(writer.client, world.project, world.dataset, BAD_BODY)

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert response.json()["code"] == "not_found"
        assert bad_body.status_code == status.HTTP_404_NOT_FOUND, bad_body.content
        assert _rows(dataset) == 0
        assert in_scope.status_code == status.HTTP_400_BAD_REQUEST, in_scope.content

    def test_dataset_outside_the_projects_workspace_is_404(
        self,
        writer,
        world,
        spans,
        organization,
        user,
    ):
        # A key with no workspace restriction, the project in W1 (the default
        # workspace) and the dataset in W2, chosen with the workspace header.
        other_workspace = Workspace.objects.create(
            name="Items W2",
            organization=organization,
            created_by=user,
        )
        dataset = _dataset(organization, other_workspace, user)
        body = {"trace_ids": [world.traces[0]]}

        by_default = _post(writer.client, world.project, dataset, body)
        by_header = writer.client.post(
            _url(world.project, dataset),
            body,
            format="json",
            HTTP_X_WORKSPACE_ID=str(other_workspace.id),
        )

        for response in (by_default, by_header):
            assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
            assert response.json()["code"] == "not_found"
        assert _rows(dataset) == 0

    def test_dataset_lookup_refuses_a_workspace_other_than_the_projects(
        self,
        world,
        organization,
        user,
    ):
        # Even when the caller's scope admits both workspaces, the dataset must
        # be in the project's own workspace.
        from tracer.views.public_dataset_items import _dataset as lookup

        other_workspace = Workspace.objects.create(
            name="Items W2 direct",
            organization=organization,
            created_by=user,
        )
        elsewhere = _dataset(organization, other_workspace, user)
        request = SimpleNamespace(workspace=None)

        with patch(
            "tracer.views.public_dataset_items._workspace_scope_q",
            return_value=Q(),
        ):
            assert lookup(request, world.project, elsewhere.id) is None
            assert lookup(request, world.project, world.dataset.id) == world.dataset


# ---------------------------------------------------------------------------
# the body
# ---------------------------------------------------------------------------


class TestBody:
    @pytest.mark.parametrize(
        "body",
        [
            {"trace_ids": ["t"], "span_ids": ["s"]},
            {},
            {"mapping": [{"col_name": "input"}]},
        ],
        ids=["both", "neither", "mapping_only"],
    )
    def test_trace_ids_and_span_ids_both_or_neither_is_400(
        self,
        writer,
        world,
        spans,
        body,
    ):
        response = _post(writer.client, world.project, world.dataset, body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _rows(world.dataset) == 0

    @pytest.mark.parametrize(
        "extra",
        [
            {"source_trace_id": "x"},
            {"mapping": [{"col_name": "input", "data_type": "text"}]},
        ],
        ids=["top_level", "in_mapping"],
    )
    def test_unknown_field_is_400(self, writer, world, spans, extra):
        response = _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": [world.traces[0]], **extra},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _rows(world.dataset) == 0

    @pytest.mark.parametrize("field", ["trace_ids", "span_ids"])
    def test_more_than_1000_ids_is_413(self, writer, world, spans, field):
        ids = [str(uuid.uuid4()) for _ in range(1001)]

        response = _post(writer.client, world.project, world.dataset, {field: ids})

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, (
            response.content
        )
        assert response.json()["code"] == "payload_too_large"
        spans.roots_by_trace_ids.assert_not_called()
        spans.list_by_ids.assert_not_called()
        assert _rows(world.dataset) == 0

    def test_exactly_1000_ids_are_accepted(self, writer, world, spans):
        ids = [str(uuid.uuid4()) for _ in range(999)] + [world.traces[0]]

        response = _post(
            writer.client, world.project, world.dataset, {"trace_ids": ids}
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["added"] == [world.traces[0]]
        assert len(response.json()["not_found"]) == 999


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


class TestAudit:
    def test_audit_row_names_the_call_and_holds_no_content(
        self,
        writer,
        world,
        spans,
        user,
        workspace,
    ):
        _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": world.traces[:2]},
        )

        entry = _audits().get()
        assert set(entry.metadata) == AUDIT_KEYS
        assert entry.metadata == {
            "source": "public_api",
            "project_id": str(world.project.id),
            "dataset_id": str(world.dataset.id),
            "workspace_id": str(workspace.id),
            "api_key_id": str(writer.key.pk),
            "count": 2,
            "added_ids": world.traces[:2],
        }
        assert entry.actor_id == user.id
        assert entry.target_id == world.dataset.id
        assert entry.organization_id == world.project.organization_id
        assert "input of" not in json.dumps(entry.metadata)

    def test_a_call_that_adds_nothing_writes_no_audit_row(self, writer, world, spans):
        body = {"trace_ids": [world.traces[0]]}
        _post(writer.client, world.project, world.dataset, body)
        assert _audits().count() == 1

        repeat = _post(writer.client, world.project, world.dataset, body)
        missing = _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": [world.sibling_trace]},
        )

        assert repeat.json()["unchanged"] == [world.traces[0]]
        assert missing.json()["not_found"] == [world.sibling_trace]
        assert _audits().count() == 1


# ---------------------------------------------------------------------------
# chunks: one transaction each, a partial result is a 207
# ---------------------------------------------------------------------------


def _many_traces(world, count):
    traces = [str(uuid.uuid4()) for _ in range(count)]
    for index, trace in enumerate(traces):
        world.store[f"bulk{index}"] = (trace, world.project.id)
    return traces


def _lock_statements(queries):
    return [q for q in queries.captured_queries if "lock_timeout" in q["sql"]]


class TestChunks:
    def test_route_owns_its_transactions_even_with_atomic_requests(self, world):
        match = resolve(_url(world.project, world.dataset))

        assert "default" in getattr(match.func, "_non_atomic_requests", set())

    def test_more_than_200_spans_commit_in_one_transaction_per_chunk(
        self,
        writer,
        world,
        spans,
    ):
        traces = _many_traces(world, 250)

        with CaptureQueriesContext(connection) as queries:
            response = _post(
                writer.client, world.project, world.dataset, {"trace_ids": traces}
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {"added": traces, "unchanged": [], "not_found": []}
        assert _rows(world.dataset) == 250
        assert DatasetImportReceipt.objects.filter(dataset=world.dataset).count() == 250
        assert _audits().count() == 1
        assert _audits().get().metadata["added_ids"] == traces
        assert len(_lock_statements(queries)) == 2
        assert all(
            "5s" in q["sql"] and "SET LOCAL" in q["sql"].upper()
            for q in _lock_statements(queries)
        )

    def test_traces_with_more_than_1000_root_spans_are_413(
        self,
        writer,
        world,
        spans,
    ):
        crowded = str(uuid.uuid4())
        for index in range(1001):
            world.store[f"crowd{index}"] = (crowded, world.project.id)

        response = _post(
            writer.client, world.project, world.dataset, {"trace_ids": [crowded]}
        )

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, (
            response.content
        )
        assert response.json()["code"] == "payload_too_large"
        assert _rows(world.dataset) == 0
        assert not _audits().exists()

    @pytest.mark.parametrize(
        "failure",
        [
            RuntimeError("Some requested spans are no longer available for export."),
            OperationalError("canceling statement due to lock timeout"),
        ],
        ids=["clickhouse_lag", "lock_timeout"],
    )
    def test_a_later_chunk_failing_keeps_the_committed_one_and_answers_207(
        self,
        writer,
        world,
        spans,
        failure,
    ):
        from tracer.services import public_dataset_items

        traces = _many_traces(world, 250)
        real = public_dataset_items.import_spans_bulk_added_ids
        calls = []

        def second_chunk_fails(**kwargs):
            calls.append(kwargs["span_ids"])
            if len(calls) == 2:
                raise failure
            return real(**kwargs)

        with patch.object(
            public_dataset_items,
            "import_spans_bulk_added_ids",
            side_effect=second_chunk_fails,
        ):
            response = _post(
                writer.client, world.project, world.dataset, {"trace_ids": traces}
            )

        assert response.status_code == status.HTTP_207_MULTI_STATUS, response.content
        assert response.json() == {
            "added": traces[:200],
            "unchanged": [],
            "not_found": [],
            "failed": traces[200:],
        }
        assert _rows(world.dataset) == 200
        assert DatasetImportReceipt.objects.filter(dataset=world.dataset).count() == 200
        entry = _audits().get()
        assert entry.metadata["count"] == 200
        assert entry.metadata["added_ids"] == traces[:200]

        retry = _post(
            writer.client, world.project, world.dataset, {"trace_ids": traces[200:]}
        )
        assert retry.json()["added"] == traces[200:]
        assert _rows(world.dataset) == 250

    def test_a_trace_split_across_chunks_with_a_failed_part_is_failed_not_added(
        self,
        writer,
        world,
        spans,
    ):
        # One trace with 250 root spans fills a whole chunk and part of the
        # next; that next chunk fails, so the trace is not done.
        from tracer.services import public_dataset_items

        split = str(uuid.uuid4())
        for index in range(250):
            world.store[f"split{index}"] = (split, world.project.id)
        real = public_dataset_items.import_spans_bulk_added_ids
        calls = []

        def third_chunk_fails(**kwargs):
            calls.append(kwargs["span_ids"])
            if len(calls) == 3:
                raise OperationalError("canceling statement due to lock timeout")
            return real(**kwargs)

        with patch.object(
            public_dataset_items,
            "import_spans_bulk_added_ids",
            side_effect=third_chunk_fails,
        ):
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": [world.traces[0], split]},
            )

        assert [len(chunk) for chunk in calls] == [1, 200, 50]
        assert response.status_code == status.HTTP_207_MULTI_STATUS, response.content
        assert response.json() == {
            "added": [world.traces[0]],
            "unchanged": [],
            "not_found": [],
            "failed": [split],
        }
        assert _rows(world.dataset) == 201

        retry = _post(
            writer.client, world.project, world.dataset, {"trace_ids": [split]}
        )
        assert retry.status_code == status.HTTP_200_OK, retry.content
        assert retry.json()["added"] == [split]
        assert _rows(world.dataset) == 251


# ---------------------------------------------------------------------------
# failures: never a 500 for ClickHouse lag or a busy dataset
# ---------------------------------------------------------------------------


class TestFailures:
    def test_lock_timeout_with_nothing_added_is_503(self, writer, world, spans):
        with patch(
            "tracer.services.public_dataset_items.import_spans_bulk_added_ids",
            side_effect=OperationalError("canceling statement due to lock timeout"),
        ):
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.content
        )
        assert response.json()["code"] == "service_unavailable"
        assert _rows(world.dataset) == 0
        assert not _audits().exists()

    def test_clickhouse_runtime_error_with_nothing_added_is_503(
        self,
        writer,
        world,
        spans,
    ):
        # ClickHouse lags behind the reads: the export finds none of the spans,
        # so the writer raises at its own lag check.
        with patch("tracer.tasks.dataset._export_span_rows", return_value={}):
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.content
        )
        assert response.json()["code"] == "service_unavailable"
        assert _rows(world.dataset) == 0
        assert not _audits().exists()

    def test_an_unrelated_runtime_error_with_nothing_added_is_not_a_503(
        self,
        writer,
        world,
        spans,
    ):
        with patch(
            "tracer.services.dataset_bulk.write_spans_to_dataset",
            side_effect=RuntimeError("an unrelated bug"),
        ):
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR, (
            response.content
        )
        assert response.json()["code"] == "server_error"
        assert "unrelated bug" not in response.content.decode()
        assert _rows(world.dataset) == 0
        assert not _audits().exists()

    def test_a_failing_audit_write_keeps_the_200(self, writer, world, spans):
        with patch(
            "tracer.services.public_dataset_items._audit",
            side_effect=RuntimeError("audit store down"),
        ):
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["added"] == world.traces[:2]
        assert _rows(world.dataset) == 2

    @pytest.mark.parametrize(
        ("failure", "answer"),
        [
            (
                OperationalError("canceling statement due to lock timeout"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
            (
                SpansUnavailableForExport(
                    "Some requested spans are no longer available for export."
                ),
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
            (
                ValueError("Dataset unavailable in this workspace"),
                status.HTTP_400_BAD_REQUEST,
            ),
        ],
        ids=["lock_timeout", "clickhouse_lag", "validation"],
    )
    def test_busy_lagging_and_refused_calls_log_no_traceback(
        self,
        writer,
        world,
        spans,
        failure,
        answer,
    ):
        with (
            patch(
                "tracer.services.public_dataset_items.import_spans_bulk_added_ids",
                side_effect=failure,
            ),
            structlog.testing.capture_logs() as logs,
        ):
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )

        assert response.status_code == answer, response.content
        events = [e for e in logs if e.get("event") in FAILURE_EVENTS]
        assert [e["event"] for e in events] == ["public_dataset_items_chunk_failed"]
        assert not any(e.get("exc_info") for e in events), events

    def test_a_refusal_names_its_fixed_reason_in_the_log(self, writer, world, spans):
        with (
            patch(
                "tracer.services.public_dataset_items.import_spans_bulk_added_ids",
                side_effect=ValueError("Dataset unavailable in this workspace"),
            ),
            structlog.testing.capture_logs() as logs,
        ):
            _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )

        [event] = [e for e in logs if e.get("event") in FAILURE_EVENTS]
        assert event["reason"] == "Dataset unavailable in this workspace"

    def test_an_unexpected_error_keeps_its_traceback(self, writer, world, spans):
        with (
            patch(
                "tracer.services.public_dataset_items.import_spans_bulk_added_ids",
                side_effect=RuntimeError("an unrelated bug"),
            ),
            structlog.testing.capture_logs() as logs,
        ):
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR, (
            response.content
        )
        events = {
            e["event"]: e
            for e in logs
            if str(e.get("event", "")).startswith("public_dataset_items")
        }
        assert events["public_dataset_items_chunk_failed"].get("exc_info")
        assert events["public_dataset_items_failed"].get("exc_info")

    def test_span_deleted_between_the_reads_is_not_found(self, writer, world, spans):
        roots = spans.roots_by_trace_ids.side_effect

        def roots_then_delete(ids, **scope):
            found = roots(ids, **scope)
            del world.store["root1"]
            return found

        spans.roots_by_trace_ids.side_effect = roots_then_delete

        response = _post(
            writer.client,
            world.project,
            world.dataset,
            {"trace_ids": world.traces[:2]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "added": [world.traces[0]],
            "unchanged": [],
            "not_found": [world.traces[1]],
        }
        assert _rows(world.dataset) == 1


# ---------------------------------------------------------------------------
# what "once" covers: receipts, not rows
# ---------------------------------------------------------------------------


class TestReceipts:
    def test_a_row_added_by_the_background_path_has_no_receipt_and_is_added_again(
        self,
        writer,
        world,
        spans,
    ):
        from tracer.tasks.dataset import write_spans_to_dataset

        column = Column.objects.get(dataset=world.dataset, name="input")
        write_spans_to_dataset(
            ["root0"],
            str(world.dataset.id),
            [
                {
                    "column_id": str(column.id),
                    "column_name": "input",
                    "span_field": "input",
                }
            ],
            project_id=str(world.project.id),
            org_id=str(world.project.organization_id),
        )
        assert _rows(world.dataset) == 1

        response = _post(
            writer.client, world.project, world.dataset, {"span_ids": ["root0"]}
        )

        assert response.json()["added"] == ["root0"]
        assert _rows(world.dataset) == 2

    def test_a_deleted_row_keeps_its_receipt_and_a_re_add_is_unchanged(
        self,
        writer,
        world,
        spans,
    ):
        body = {"span_ids": ["root0"]}
        _post(writer.client, world.project, world.dataset, body)
        Row.objects.filter(dataset=world.dataset).update(deleted=True)

        response = _post(writer.client, world.project, world.dataset, body)

        assert response.json() == {"added": [], "unchanged": ["root0"], "not_found": []}
        assert _rows(world.dataset) == 0


# ---------------------------------------------------------------------------
# real commits, seen from a second database connection
# ---------------------------------------------------------------------------


def _hold_open(work):
    """Run ``work`` on a second database connection and keep its transaction
    open until ``release`` is set. Returns (thread, ready, release, result)."""
    ready, release, result = threading.Event(), threading.Event(), {}

    def run():
        clear_workspace_context()
        try:
            with transaction.atomic():
                result["value"] = work()
                ready.set()
                if not release.wait(30):
                    raise TimeoutError("the open transaction was never released")
        except Exception as exc:  # noqa: BLE001 - asserted by the test
            result["error"] = repr(exc)
        finally:
            ready.set()
            connections.close_all()
            clear_workspace_context()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, ready, release, result


def _on_another_connection(work):
    """``work()``, run on a second database connection."""
    thread, _ready, release, result = _hold_open(work)
    release.set()
    thread.join(30)
    assert not thread.is_alive(), result
    assert "error" not in result, result
    return result["value"]


def _lock_dataset_row(dataset_id):
    table = connection.ops.quote_name(Dataset._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT id FROM {table} WHERE id = %s FOR UPDATE", [dataset_id])
        return cursor.fetchone() is not None


class TestRealCommits:
    @pytest.mark.django_db(transaction=True)
    def test_a_dataset_locked_by_another_connection_answers_503_within_the_timeout(
        self,
        writer,
        world,
        spans,
    ):
        if connection.vendor != "postgresql":
            pytest.skip("two PostgreSQL connections are required")
        thread, locked, release, held = _hold_open(
            lambda: _lock_dataset_row(world.dataset.id)
        )
        try:
            assert locked.wait(10), held
            assert held.get("value") is True, held
            started = time.monotonic()
            response = _post(
                writer.client,
                world.project,
                world.dataset,
                {"trace_ids": world.traces[:2]},
            )
            elapsed = time.monotonic() - started
        finally:
            release.set()
            thread.join(30)

        assert not thread.is_alive(), held
        assert "error" not in held, held
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.content
        )
        assert response.json()["code"] == "service_unavailable"
        # It waited for the row lock and gave up at the 5 s lock timeout.
        assert 4.5 <= elapsed < 10, elapsed
        assert _rows(world.dataset) == 0
        assert not _audits().exists()

    @pytest.mark.django_db(transaction=True)
    def test_a_committed_chunk_is_seen_by_another_connection_after_a_later_one_fails(
        self,
        writer,
        world,
        spans,
    ):
        if connection.vendor != "postgresql":
            pytest.skip("two PostgreSQL connections are required")
        from tracer.services import public_dataset_items

        traces = _many_traces(world, 250)
        real = public_dataset_items.import_spans_bulk_added_ids
        calls = []

        def second_chunk_fails(**kwargs):
            calls.append(kwargs["span_ids"])
            if len(calls) == 2:
                raise OperationalError("canceling statement due to lock timeout")
            return real(**kwargs)

        with (
            patch.object(
                public_dataset_items,
                "import_spans_bulk_added_ids",
                side_effect=second_chunk_fails,
            ),
            # The usage event runs on commit here; keep it out of this test.
            patch("tracer.tasks.dataset._emit_dataset_storage_usage"),
        ):
            response = _post(
                writer.client, world.project, world.dataset, {"trace_ids": traces}
            )

        assert response.status_code == status.HTTP_207_MULTI_STATUS, response.content
        assert response.json()["added"] == traces[:200]
        assert response.json()["failed"] == traces[200:]
        dataset_id = world.dataset.id
        seen = _on_another_connection(
            lambda: (
                Row.no_workspace_objects.filter(
                    dataset_id=dataset_id, deleted=False
                ).count(),
                DatasetImportReceipt.objects.filter(dataset_id=dataset_id).count(),
                AuditLog.objects.filter(action=AUDIT_ACTION).count(),
            )
        )
        assert seen == (200, 200, 1)
