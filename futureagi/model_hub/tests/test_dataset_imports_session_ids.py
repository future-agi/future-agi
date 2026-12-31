"""A Sessions import keeps the session.id the trace sent, never the internal id."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_imports import DatasetImportJob
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.tests.test_dataset_imports import URL
from model_hub.tests.test_dataset_imports import actors as actors
from model_hub.tests.test_dataset_imports_sessions import project_of, sessions_body

pytestmark = pytest.mark.django_db

SENT = "walk-session-033"


@pytest.fixture
def observe(actors):
    """The Observe reads behind the real session export, with ClickHouse mocked.

    The span reader returns ``trace_session_id`` as a ``uuid.UUID``, as
    clickhouse-connect does for a UUID column. The first session carries the
    session.id the trace sent; the second was stored without one.
    """
    a = actors[0]
    project = project_of(a)
    named, unnamed = uuid.uuid4(), uuid.uuid4()
    run_id = uuid.uuid4()
    start = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    roots = [
        SimpleNamespace(
            id=f"root-{index}",
            trace_id=str(uuid.uuid4()),
            trace_session_id=sid,
            project_id=project.id,
            end_user_id=None,
            start_time=start,
            payload_bytes=10,
        )
        for index, sid in enumerate((named, unnamed))
    ]
    reader = MagicMock()
    reader.roots_by_session_ids.side_effect = lambda selected, **kwargs: [
        root for root in roots if str(root.trace_session_id) in selected
    ]
    reader.aggregate_by_session_ids.side_effect = lambda selected, **kwargs: {
        sid: {"traces_count": 1, "run_id": run_id} for sid in selected
    }
    reader.export_fields_by_ids.side_effect = lambda selected, *args, **kwargs: {
        root.id: {"id": root.id, "input": "Hello", "output": "Hi"}
        for root in roots
        if root.id in selected
    }
    # No session here is merged: each is stored under its own id alone.
    reader.resolve_ids.side_effect = lambda table, ids: (
        {sid: [sid] for sid in ids},
        {sid: sid for sid in ids},
    )
    # The preview's discovery read: id, trace_id, trace_session_id, name, start.
    reader._client.query.return_value.result_rows = [
        (root.id, root.trace_id, root.trace_session_id, "root", start) for root in roots
    ]

    def session_fields(ids, **kwargs):
        assert kwargs.get("project_id") == str(project.id)
        return {
            sid: {"external_session_id": SENT if sid == str(named) else None}
            for sid in map(str, ids)
        }

    with (
        patch("tracer.services.clickhouse.v2.get_reader") as export_reader,
        patch("tracer.services.dataset_sources.get_reader") as source_reader,
        patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
            side_effect=session_fields,
        ),
    ):
        export_reader.return_value.__enter__.return_value = reader
        source_reader.return_value.__enter__.return_value = reader
        yield SimpleNamespace(
            project=project,
            named=named,
            unnamed=unnamed,
            run_id=run_id,
            reader=reader,
        )


@pytest.mark.parametrize("pinned", [True, False], ids=["session-ids", "discovery"])
def test_session_import_keeps_the_sent_session_id(actors, observe, pinned):
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    for name, data_type in (("session_id", "text"), ("metrics", "json")):
        Column.no_workspace_objects.create(
            dataset=a["dataset"],
            name=name,
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
        )
    ids = [str(observe.named), str(observe.unnamed)]
    body = sessions_body(a, observe.project, ids)
    if not pinned:
        # The sheet's default: every session of the project, found by the preview.
        del body["source"]["session_ids"]
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    cells = [item["cells"] for item in result["items"]]
    # The sent session.id, as a string; a session sent without one keeps its id.
    assert [cell["session_id"] for cell in cells] == [SENT, str(observe.unnamed)]
    assert [cell["metrics"]["run_id"] for cell in cells] == [str(observe.run_id)] * 2
    json.dumps(result)
    stored = DatasetImportJob.objects.get(pk=result["preview_id"]).items
    assert [item["cells"]["session_id"] for item in stored] == [
        SENT,
        str(observe.unnamed),
    ]

    response = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": [item["temp_id"] for item in result["items"]],
        },
        format="json",
    )
    assert response.status_code == 202, response.content
    job_id = response.json()["result"]["job_id"]
    execute_import_job(job_id)
    assert DatasetImportJob.objects.get(pk=job_id).state == "done"
    values = list(
        Cell.no_workspace_objects.filter(
            dataset=a["dataset"], column__name="session_id"
        )
        .order_by("row__order")
        .values_list("value", flat=True)
    )
    assert values == [SENT, str(observe.unnamed)]
    metrics = Cell.no_workspace_objects.filter(
        dataset=a["dataset"], column__name="metrics"
    ).order_by("row__order")
    assert [json.loads(cell.value)["run_id"] for cell in metrics] == [
        str(observe.run_id)
    ] * 2
    json.dumps(client.get(f"{URL}jobs/{job_id}/").json())


def test_session_value_of_uuid_type_is_stored_as_its_string():
    from model_hub.services.dataset_imports import map_rows

    session = uuid.uuid4()
    column = SimpleNamespace(name="session_id", data_type="text")
    rows = map_rows(
        [{"session_id": session, "user_id": None, "metrics": {}, "turns": []}],
        [column],
        {"source": {"kind": "sessions"}, "expected": "empty", "mapping": []},
    )
    assert rows == [{"session_id": str(session)}]
    json.dumps(rows)


# ---- One deduplication rule, whichever import added the session ---------------


def _preview(actors, observe, **extra):
    a, _, client, _, _ = actors
    if not Column.no_workspace_objects.filter(
        dataset=a["dataset"], name="session_id"
    ).exists():
        Column.no_workspace_objects.create(
            dataset=a["dataset"],
            name="session_id",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
    body = {
        **sessions_body(a, observe.project, [str(observe.named), str(observe.unnamed)]),
        "dedupe": "source_session_id",
        **extra,
    }
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    return body, response.json()["result"]


def _hold(actor, *session_ids, traces=1):
    """Rows the dataset already holds, ``traces`` per session id."""
    start = Row.no_workspace_objects.filter(dataset=actor["dataset"]).count()
    for index, session_id in enumerate(
        sid for sid in session_ids for _ in range(traces)
    ):
        Row.no_workspace_objects.create(
            dataset=actor["dataset"],
            order=start + index,
            metadata={
                "source_trace_id": str(uuid.uuid4()),
                "source_session_id": str(session_id),
            },
        )


def _live_rows(actor):
    return Row.no_workspace_objects.filter(dataset=actor["dataset"], deleted=False)


def test_sessions_a_new_dataset_from_observe_holds_are_skipped(actors, observe):
    a = actors[0]
    # A new dataset from Observe sessions: one row per trace, each naming the
    # session by its own id, never the id the trace sent.
    _hold(a, observe.named, observe.unnamed, traces=2)

    _, result = _preview(actors, observe)
    assert result["summary"]["add"] == 0
    assert result["summary"]["skip_duplicates"] == 2
    assert result["items"] == []
    assert result["skipped"] == [
        {"temp_id": "0", "session_id": SENT},
        {"temp_id": "1", "session_id": str(observe.unnamed)},
    ]
    assert _live_rows(a).count() == 4

    # Deduplication turned off still adds them.
    _, result = _preview(actors, observe, dedupe="none")
    assert result["summary"]["add"] == 2
    assert result["summary"]["skip_duplicates"] == 0
    assert "skipped" not in result


def test_sessions_added_twice_are_skipped_the_second_time(actors, observe):
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    body, result = _preview(actors, observe)
    assert result["summary"]["add"] == 2
    assert result["summary"]["skip_duplicates"] == 0
    # A second preview taken before the first is committed.
    _, stale = _preview(actors, observe)
    response = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": [item["temp_id"] for item in result["items"]],
        },
        format="json",
    )
    assert response.status_code == 202, response.content
    execute_import_job(response.json()["result"]["job_id"])

    rows = list(_live_rows(a).order_by("order"))
    # The row records the session's own id; the cell keeps the id that was sent.
    assert [row.metadata["source_session_id"] for row in rows] == [
        str(observe.named),
        str(observe.unnamed),
    ]
    assert list(
        Cell.no_workspace_objects.filter(
            dataset=a["dataset"], column__name="session_id"
        )
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == [SENT, str(observe.unnamed)]

    _, again = _preview(actors, observe)
    assert again["summary"]["add"] == 0
    assert again["summary"]["skip_duplicates"] == 2

    # The commit checks again: the stale preview adds nothing either.
    response = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": stale["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": [item["temp_id"] for item in stale["items"]],
        },
        format="json",
    )
    assert response.status_code == 202, response.content
    job_id = response.json()["result"]["job_id"]
    assert execute_import_job(job_id)["skipped_duplicates"] == 2
    assert _live_rows(a).count() == 2


@pytest.mark.parametrize("form", ["sent", "own"])
def test_a_row_written_under_either_id_of_a_session_is_matched(actors, observe, form):
    a = actors[0]
    # Rows from before both imports recorded the same id: Add rows wrote the id
    # the trace sent, a new dataset from Observe wrote the session's own id.
    _hold(a, SENT if form == "sent" else observe.named)

    _, result = _preview(actors, observe)
    assert result["skipped"] == [{"temp_id": "0", "session_id": SENT}]
    # The session sent without an id is not in the dataset yet.
    assert [item["session_id"] for item in result["items"]] == [str(observe.unnamed)]
    assert result["summary"]["add"] == 1
    assert result["summary"]["skip_duplicates"] == 1


def test_a_session_sent_without_an_id_is_matched_by_its_own_id(actors, observe):
    a = actors[0]
    _hold(a, observe.unnamed)

    _, result = _preview(actors, observe)
    assert result["skipped"] == [{"temp_id": "1", "session_id": str(observe.unnamed)}]
    assert [item["session_id"] for item in result["items"]] == [SENT]


def test_a_merged_session_is_matched_by_an_id_its_older_spans_carry(actors, observe):
    a = actors[0]
    older = str(uuid.uuid4())
    named = str(observe.named)
    observe.reader.resolve_ids.side_effect = lambda table, ids: (
        {sid: [sid] for sid in ids},
        {**{sid: sid for sid in ids}, older: named},
    )
    _hold(a, older)

    _, result = _preview(actors, observe)
    assert result["skipped"] == [{"temp_id": "0", "session_id": SENT}]
    assert result["summary"]["add"] == 1
