"""New dataset and Add rows import Observe sessions and traces the same way (TH-16381).

One route, one row per session or trace, and one deduplication rule: a session
or trace the dataset already holds is skipped, whichever import added it.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.develop_dataset import Row
from model_hub.tests.test_dataset_imports import URL
from model_hub.tests.test_dataset_imports import actors as actors
from model_hub.tests.test_dataset_imports_sessions import project_of

pytestmark = pytest.mark.django_db

SESSIONS = 3
TRACES_EACH = 2


@pytest.fixture
def production(actors):
    """Three sessions of two traces each, with ClickHouse mocked."""
    a = actors[0]
    project = project_of(a)
    start = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
    sessions = [uuid.uuid4() for _ in range(SESSIONS)]
    roots = [
        SimpleNamespace(
            id=f"root-{s}-{t}",
            trace_id=str(uuid.uuid4()),
            trace_session_id=session,
            project_id=project.id,
            end_user_id=None,
            start_time=start + timedelta(minutes=10 * s + t),
            payload_bytes=10,
            turn=(f"question {s}.{t}", f"answer {s}.{t}"),
        )
        for s, session in enumerate(sessions)
        for t in range(TRACES_EACH)
    ]
    reader = MagicMock()
    reader.roots_by_session_ids.side_effect = lambda selected, **kwargs: [
        root for root in roots if str(root.trace_session_id) in selected
    ]
    reader.aggregate_by_session_ids.side_effect = lambda selected, **kwargs: {}
    reader.export_fields_by_ids.side_effect = lambda selected, *args, **kwargs: {
        root.id: {
            "id": root.id,
            "input": root.turn[0],
            "output": root.turn[1],
            "trace_id": root.trace_id,
            "trace_session_id": root.trace_session_id,
        }
        for root in roots
        if root.id in selected
    }
    reader.resolve_ids.side_effect = lambda table, ids: (
        {sid: [sid] for sid in ids},
        {sid: sid for sid in ids},
    )
    # The discovery read: id, trace_id, trace_session_id, name, start.
    reader._client.query.return_value.result_rows = [
        (root.id, root.trace_id, root.trace_session_id, "root", root.start_time)
        for root in roots
    ]

    def root_ids(request, trace_ids, project_id=None, **kwargs):
        wanted = {str(value) for value in trace_ids}
        return [root.id for root in roots if root.trace_id in wanted]

    with (
        patch("tracer.services.trajectdb.span_reader.get_reader") as export_reader,
        patch("tracer.services.dataset_sources.get_reader") as source_reader,
        patch(
            "tracer.services.trajectdb.trace_session_dict_reader.resolve_session_fields",
            side_effect=lambda ids, **kwargs: {
                sid: {"external_session_id": f"sent-{sid[:8]}"} for sid in map(str, ids)
            },
        ),
        patch(
            "tracer.views.dataset._root_span_ids_for_trace_ids", side_effect=root_ids
        ),
    ):
        export_reader.return_value.__enter__.return_value = reader
        source_reader.return_value.__enter__.return_value = reader
        yield SimpleNamespace(
            project=project,
            sessions=[str(session) for session in sessions],
            traces={
                str(session): [
                    root.trace_id for root in roots if root.trace_session_id == session
                ]
                for session in sessions
            },
            reader=reader,
        )


def _body(production, kind, target, **source):
    return {
        "op": "preview",
        "source": {"kind": kind, "project_id": str(production.project.id), **source},
        "target": target,
        "shape": "per_trace" if kind == "traces" else "row",
        **({"granularity": "per_trace"} if kind == "traces" else {}),
        "mapping": [],
        "expected": "empty",
        "dedupe": "source_trace_id" if kind == "traces" else "source_session_id",
    }


def _preview(client, body):
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _commit(client, body, result, **changed):
    return client.post(
        URL,
        {
            **body,
            **changed,
            "op": "commit",
            "preview_id": result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": [item["temp_id"] for item in result["items"]],
        },
        format="json",
    )


def _add_rows(client, production, kind, dataset, **source):
    """Add rows into ``dataset``: (preview, rows written)."""
    from model_hub.services.dataset_imports import execute_import_job

    body = _body(production, kind, {"dataset_id": str(dataset.id)}, **source)
    result = _preview(client, body)
    if not result["items"]:
        return result, 0
    response = _commit(client, body, result)
    assert response.status_code == 202, response.content
    return result, execute_import_job(response.json()["result"]["job_id"])["added"]


def _live(dataset):
    return Row.no_workspace_objects.filter(dataset=dataset, deleted=False)


def _counts(result):
    return result["summary"]["add"], result["summary"]["skip_duplicates"]


def test_the_imports_route_and_the_source_preview_name_the_same_windows():
    from model_hub.serializers.dataset_imports import SOURCE_WINDOW_CHOICES
    from tracer.services.dataset_sources import (
        DEFAULT_SOURCE_WINDOW,
        SOURCE_WINDOWS,
        DatasetSourcePreviewSerializer,
    )

    assert list(SOURCE_WINDOWS) == SOURCE_WINDOW_CHOICES
    assert SOURCE_WINDOWS[DEFAULT_SOURCE_WINDOW] == timedelta(days=7)

    project = str(uuid.uuid4())
    unpinned = {"project": project, "source_kind": "sessions", "window": "30d"}
    assert DatasetSourcePreviewSerializer(data=unpinned).is_valid()
    pinned = DatasetSourcePreviewSerializer(data={**unpinned, "session_ids": ["s-1"]})
    assert not pinned.is_valid()
    assert "window" in pinned.errors
