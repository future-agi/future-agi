"""New dataset and Add rows import Observe sessions and traces the same way (TH-16381).

One route, one row per session or trace, and one deduplication rule: a session
or trace the dataset already holds is skipped, whichever import added it.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from model_hub.models.develop_dataset import Cell, Dataset, Row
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
        patch("tracer.services.clickhouse.v2.get_reader") as export_reader,
        patch("tracer.services.dataset_sources.get_reader") as source_reader,
        patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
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


def test_a_new_dataset_from_sessions_is_one_row_per_session_and_add_rows_adds_nothing(
    actors, production
):
    _, _, client, _, _ = actors
    name = f"From sessions {uuid.uuid4()}"
    body = _body(
        production, "sessions", {"new": {"name": name, "kind": "conversations"}}
    )
    result = _preview(client, body)

    # The preview promises one row per session, and shows what was said.
    assert _counts(result) == (SESSIONS, 0)
    assert result["v1"]["rows"] == SESSIONS
    assert [column["name"] for column in result["columns"]] == [
        "input",
        "output",
        "session_id",
        "conversation",
    ]
    first = result["items"][0]["cells"]
    assert first["input"] == "question 0.0"
    assert first["output"] == "answer 0.1"
    assert first["conversation"] == {
        "turns": [
            {"input": "question 0.0", "output": "answer 0.0"},
            {"input": "question 0.1", "output": "answer 0.1"},
        ]
    }

    response = _commit(client, body, result)
    assert response.status_code == 202, response.content
    job = response.json()["result"]
    assert job["state"] == "done"
    assert job["result"]["added"] == SESSIONS
    created = Dataset.no_workspace_objects.get(name=name)
    assert str(created.id) == job["result"]["dataset_id"]

    # The dataset holds what the preview listed: three rows, not six.
    rows = list(_live(created).order_by("order"))
    assert len(rows) == SESSIONS
    assert [row.metadata["source_session_id"] for row in rows] == production.sessions
    assert [row.metadata["source_trace_ids"] for row in rows] == [
        production.traces[session] for session in production.sessions
    ]
    # The cell keeps the id the trace sent.
    assert list(
        Cell.no_workspace_objects.filter(dataset=created, column__name="session_id")
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == [f"sent-{session[:8]}" for session in production.sessions]

    # Add rows from the same project: every session is already there.
    again, added = _add_rows(client, production, "sessions", created)
    assert _counts(again) == (0, SESSIONS)
    assert added == 0
    # And so is every trace of those sessions.
    traces, added = _add_rows(client, production, "traces", created)
    assert _counts(traces) == (0, SESSIONS * TRACES_EACH)
    assert added == 0
    assert _live(created).count() == SESSIONS


def test_sessions_then_traces_into_one_dataset_adds_nothing_twice(actors, production):
    a, _, client, _, _ = actors
    first, added = _add_rows(client, production, "sessions", a["dataset"])
    assert _counts(first) == (SESSIONS, 0)
    assert added == SESSIONS

    traces, added = _add_rows(client, production, "traces", a["dataset"])
    assert _counts(traces) == (0, SESSIONS * TRACES_EACH)
    assert added == 0
    assert len(traces["skipped"]) == SESSIONS * TRACES_EACH
    assert _live(a["dataset"]).count() == SESSIONS

    # Turned off, the duplicate check lets them in again.
    body = _body(production, "traces", {"dataset_id": str(a["dataset"].id)})
    assert _counts(_preview(client, {**body, "dedupe": "none"})) == (
        SESSIONS * TRACES_EACH,
        0,
    )


def test_traces_then_sessions_into_one_dataset_adds_only_what_is_new(
    actors, production
):
    a, _, client, _, _ = actors
    held = production.sessions[0]
    first, added = _add_rows(
        client, production, "traces", a["dataset"], trace_ids=production.traces[held]
    )
    assert _counts(first) == (TRACES_EACH, 0)
    assert added == TRACES_EACH

    # The session those traces belong to is already in the dataset.
    sessions, added = _add_rows(client, production, "sessions", a["dataset"])
    assert _counts(sessions) == (SESSIONS - 1, 1)
    assert sessions["skipped"] == [{"temp_id": "0", "session_id": f"sent-{held[:8]}"}]
    assert added == SESSIONS - 1

    # Every trace is now held, by its own row or by its session's row.
    traces, added = _add_rows(client, production, "traces", a["dataset"])
    assert _counts(traces) == (0, SESSIONS * TRACES_EACH)
    assert added == 0
    assert _live(a["dataset"]).count() == TRACES_EACH + SESSIONS - 1


def test_a_session_row_from_before_trace_ids_were_recorded_holds_its_traces(
    actors, production
):
    a, _, client, _, _ = actors
    held = production.sessions[1]
    Row.no_workspace_objects.create(
        dataset=a["dataset"],
        order=0,
        metadata={"source_session_id": held, "metadata": {}},
    )

    traces, added = _add_rows(client, production, "traces", a["dataset"])

    assert _counts(traces) == ((SESSIONS - 1) * TRACES_EACH, TRACES_EACH)
    assert {item["trace_id"] for item in traces["skipped"]} == set(
        production.traces[held]
    )
    assert added == (SESSIONS - 1) * TRACES_EACH


def test_a_trace_is_held_by_the_session_row_that_lists_it_under_any_session_id(
    actors, production
):
    a, _, client, _, _ = actors
    held = production.sessions[1]
    # A merged session: the row recorded another of its ids than the one
    # these traces carry.
    Row.no_workspace_objects.create(
        dataset=a["dataset"],
        order=0,
        metadata={
            "source_session_id": str(uuid.uuid4()),
            "source_trace_ids": production.traces[held],
            "metadata": {},
        },
    )

    traces, added = _add_rows(client, production, "traces", a["dataset"])

    assert _counts(traces) == ((SESSIONS - 1) * TRACES_EACH, TRACES_EACH)
    assert {item["trace_id"] for item in traces["skipped"]} == set(
        production.traces[held]
    )
    assert added == (SESSIONS - 1) * TRACES_EACH


@pytest.mark.parametrize("kind", ["sessions", "traces"])
def test_a_new_dataset_keeps_the_production_output_as_the_expected_value(
    actors, production, kind
):
    _, _, client, _, _ = actors
    name = f"Expected {uuid.uuid4()}"
    target = {"new": {"name": name, "kind": "rows"}}
    body = {**_body(production, kind, target), "expected": "production_output"}
    result = _preview(client, body)

    assert [column["name"] for column in result["columns"]][-1] == "expected_output"
    outputs = [item["cells"]["output"] for item in result["items"]]
    assert all(outputs)
    assert [item["cells"]["expected_output"] for item in result["items"]] == outputs

    response = _commit(client, body, result)
    assert response.status_code == 202, response.content
    created = Dataset.no_workspace_objects.get(name=name)
    assert (
        list(
            Cell.no_workspace_objects.filter(
                dataset=created, column__name="expected_output"
            )
            .order_by("row__order")
            .values_list("value", flat=True)
        )
        == outputs
    )

    # Left empty, the new dataset gets no expected column at all.
    other = {"new": {"name": f"Empty {uuid.uuid4()}", "kind": "rows"}}
    empty = _preview(client, _body(production, kind, other))
    assert "expected_output" not in [column["name"] for column in empty["columns"]]


def test_a_new_dataset_is_created_under_the_name_typed_after_the_preview(
    actors, production
):
    _, _, client, _, _ = actors
    previewed, typed = f"Previewed {uuid.uuid4()}", f"Typed {uuid.uuid4()}"
    body = _body(production, "traces", {"new": {"name": previewed, "kind": "rows"}})
    result = _preview(client, body)
    assert _counts(result) == (SESSIONS * TRACES_EACH, 0)

    # Anything else that changed since the preview is still a conflict.
    changed = {**body["source"], "trace_ids": production.traces[production.sessions[0]]}
    assert _commit(client, body, result, source=changed).status_code == 409
    assert not Dataset.no_workspace_objects.filter(name__in=[previewed, typed]).exists()

    response = _commit(
        client, body, result, target={"new": {"name": typed, "kind": "rows"}}
    )
    assert response.status_code == 202, response.content
    assert response.json()["result"]["state"] == "done"
    created = Dataset.no_workspace_objects.get(name=typed)
    assert _live(created).count() == SESSIONS * TRACES_EACH
    assert not Dataset.no_workspace_objects.filter(name=previewed).exists()


@pytest.mark.parametrize("kind", ["sessions", "traces"])
@pytest.mark.parametrize(
    "window,days", [(None, 7), ("24h", 1), ("7d", 7), ("14d", 14), ("30d", 30)]
)
def test_an_unpinned_source_reads_the_window_it_names(
    actors, production, kind, window, days
):
    a, _, client, _, _ = actors
    source = {"window": window} if window else {}
    body = _body(production, kind, {"dataset_id": str(a["dataset"].id)}, **source)

    before = timezone.now()
    _preview(client, body)

    discovery = production.reader._client.query.call_args
    assert "start_time >= %(since)s" in discovery.args[0]
    since = discovery.kwargs["parameters"]["since"]
    assert abs((before - timedelta(days=days)) - since) < timedelta(minutes=1)


@pytest.mark.parametrize(
    "kind,pinned", [("sessions", "session_ids"), ("traces", "trace_ids")]
)
def test_a_window_is_refused_with_pinned_ids_or_an_unknown_value(
    actors, production, kind, pinned
):
    a, _, client, _, _ = actors
    target = {"dataset_id": str(a["dataset"].id)}
    ids = (
        production.sessions[:1]
        if kind == "sessions"
        else production.traces[production.sessions[0]][:1]
    )

    response = client.post(
        URL,
        _body(production, kind, target, window="30d", **{pinned: ids}),
        format="json",
    )
    assert response.status_code == 400, response.content
    assert "window" in str(response.json()["details"])

    response = client.post(
        URL, _body(production, kind, target, window="90d"), format="json"
    )
    assert response.status_code == 400, response.content
    assert "window" in str(response.json()["details"])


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
