"""Sessions import through the imports route, inside the caller's tenant only."""

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from model_hub.models.ai_model import AIModel
from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_imports import DatasetImportJob
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.tests.test_dataset_imports import URL
from model_hub.tests.test_dataset_imports import actors as actors
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

TURNS = {
    "chat-1": [
        {"input": "Where is my order?", "output": "It ships today."},
        {"input": "Thanks", "output": "Anytime."},
    ],
    "chat-2": [{"input": "Cancel my plan", "output": "Done."}],
}


def project_of(actor):
    from tracer.models.project import Project

    clear_workspace_context()
    return Project.no_workspace_objects.create(
        name=f"Sessions {uuid.uuid4()}",
        organization=actor["org"],
        workspace=actor["workspace"],
        model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
        trace_type="observe",
    )


@pytest.fixture
def session_reader(monkeypatch):
    from tracer.views import dataset

    reader = Mock(
        side_effect=lambda request, data: [
            {
                "session_id": session_id,
                "user_id": None,
                "metrics": {},
                "turns": TURNS[session_id],
            }
            for session_id in data["session_ids"]
        ]
    )
    monkeypatch.setattr(dataset, "_session_rows_for_request", reader)
    return reader


def sessions_body(actor, project, session_ids, **extra):
    return {
        "op": "preview",
        "source": {
            "kind": "sessions",
            "project_id": str(project.id),
            "session_ids": session_ids,
        },
        "target": {"dataset_id": str(actor["dataset"].id)},
        "shape": "row",
        "mapping": [],
        "expected": "empty",
        "dedupe": "none",
        **extra,
    }


def assert_nothing_written(actor):
    assert DatasetImportJob.objects.count() == 0
    assert Row.no_workspace_objects.filter(dataset=actor["dataset"]).count() == 0


def test_sessions_of_own_project_preview_commit_and_write_rows(actors, session_reader):
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    Column.no_workspace_objects.create(
        dataset=a["dataset"],
        name="conversation",
        data_type="json",
        source=SourceChoices.OTHERS.value,
    )
    project = project_of(a)
    body = sessions_body(a, project, ["chat-1", "chat-2"])
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert [item["cells"] for item in result["items"]] == [
        {"question": "Where is my order?", "conversation": {"turns": TURNS["chat-1"]}},
        {"question": "Cancel my plan", "conversation": {"turns": TURNS["chat-2"]}},
    ]
    # The existing session export reads the turns, for this project only.
    data = session_reader.call_args.args[1]
    assert str(data["project"]) == str(project.id)
    assert data["session_ids"] == ["chat-1", "chat-2"]
    assert "turns" in [item["span_field"] for item in data["mapping_config"]]
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 0

    response = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": ["0", "1"],
        },
        format="json",
    )
    assert response.status_code == 202, response.content
    job_id = response.json()["result"]["job_id"]
    execute_import_job(job_id)
    question = a["column"]
    assert list(
        Cell.no_workspace_objects.filter(dataset=a["dataset"], column=question)
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == ["Where is my order?", "Cancel my plan"]
    conversations = Cell.no_workspace_objects.filter(
        dataset=a["dataset"], column__name="conversation"
    ).order_by("row__order")
    assert [json.loads(cell.value) for cell in conversations] == [
        {"turns": TURNS["chat-1"]},
        {"turns": TURNS["chat-2"]},
    ]
    read = client.get(f"{URL}jobs/{job_id}/")
    assert read.json()["result"]["result"] == {
        "dataset_id": str(a["dataset"].id),
        "rows_created": 2,
        "added": 2,
    }
    assert session_reader.call_count == 1


@pytest.mark.parametrize("column_type", ["json", "text"])
def test_session_metrics_with_native_values_preview_and_import(
    actors, session_reader, column_type
):
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    column = Column.no_workspace_objects.create(
        dataset=a["dataset"],
        name="metrics",
        data_type=column_type,
        source=SourceChoices.OTHERS.value,
    )
    project = project_of(a)
    run_id = uuid.uuid4()
    session_reader.side_effect = None
    session_reader.return_value = [
        {
            "session_id": "chat-1",
            "user_id": None,
            "metrics": {
                "span_count": 2,
                "start_time": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
                "end_time": datetime(2026, 1, 2, 3, 5, 0, tzinfo=UTC),
                "day": date(2026, 1, 2),
                "score": Decimal("0.125"),
                "run_id": run_id,
            },
            "turns": TURNS["chat-1"],
        }
    ]
    expected = {
        "span_count": 2,
        "start_time": "2026-01-02T03:04:05Z",
        "end_time": "2026-01-02T03:05:00Z",
        "day": "2026-01-02",
        "score": "0.125",
        "run_id": str(run_id),
    }
    body = sessions_body(a, project, ["chat-1"])
    client.raise_request_exception = False
    response = client.post(URL, body, format="json")
    assert response.status_code == 200
    result = response.json()["result"]
    item = result["items"][0]
    value = item["cells"]["metrics"]
    assert (json.loads(value) if column_type == "text" else value) == expected
    assert DatasetImportJob.objects.get(pk=result["preview_id"]).items == [item]

    response = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": [item["temp_id"]],
        },
        format="json",
    )
    assert response.status_code == 202, response.content
    job_id = response.json()["result"]["job_id"]
    execute_import_job(job_id)
    assert DatasetImportJob.objects.get(pk=job_id).state == "done"
    assert json.loads(Cell.no_workspace_objects.get(column=column).value) == expected


def test_sessions_of_another_org_are_not_found_and_write_nothing(
    actors, session_reader
):
    a, b, client, _, _ = actors
    foreign = project_of(b)
    response = client.post(URL, sessions_body(a, foreign, ["chat-1"]), format="json")
    assert response.status_code == 404, response.content
    session_reader.assert_not_called()
    assert_nothing_written(a)


def test_more_than_200_session_ids_are_refused_and_write_nothing(
    actors, session_reader
):
    a, _, client, _, _ = actors
    project = project_of(a)
    ids = [f"chat-{index}" for index in range(201)]
    response = client.post(URL, sessions_body(a, project, ids), format="json")
    assert response.status_code == 400, response.content
    details = response.json()["details"]
    assert any("no more than 200" in message for message in details["source"])
    session_reader.assert_not_called()
    assert_nothing_written(a)


def test_one_batch_reads_at_most_100_sessions(actors, session_reader):
    # The serializer takes a whole Observe selection (200), but one preview
    # is one commit batch, and a commit names at most 100 temp ids.
    a, _, client, _, _ = actors
    project = project_of(a)
    ids = [f"chat-{index}" for index in range(101)]
    response = client.post(URL, sessions_body(a, project, ids), format="json")
    assert response.status_code == 400, response.content
    assert "at most 100 sessions" in response.content.decode()
    session_reader.assert_not_called()
    assert_nothing_written(a)
