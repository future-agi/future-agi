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
    from model_hub.services import dataset_imports

    reader = Mock(
        side_effect=lambda project, session_ids: [
            {
                "session_id": session_id,
                "user_id": None,
                "metrics": {},
                "turns": TURNS[session_id],
            }
            for session_id in session_ids
        ]
    )
    monkeypatch.setattr(dataset_imports, "_session_export", reader)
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
    read_project, read_ids = session_reader.call_args.args
    assert read_project.pk == project.pk
    assert read_ids == ["chat-1", "chat-2"]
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


TASK_COLUMNS = ("title", "instruction", "customer_goal", "checks")


def _task_suite(actor):
    """The actor's dataset with the text columns a new task suite starts with."""
    Column.no_workspace_objects.filter(dataset=actor["dataset"]).delete()
    for name in TASK_COLUMNS:
        Column.no_workspace_objects.create(
            dataset=actor["dataset"],
            name=name,
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )


def test_each_session_becomes_one_task_and_a_second_import_adds_none(
    actors, session_reader
):
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    _task_suite(a)
    opening = "My blender arrived  broken.\n" + "Please refund it. " * 8
    session_reader.side_effect = None
    session_reader.return_value = [
        {
            "session_id": "chat-1",
            "user_id": None,
            "metrics": {},
            "turns": [
                {
                    "input": {
                        "messages": [
                            {"role": "system", "content": "You are support."},
                            {"role": "user", "content": opening},
                        ]
                    },
                    "output": "Sorry to hear that.",
                },
                {"input": "Thanks", "output": "Anytime."},
            ],
        },
        {
            "session_id": "chat-2",
            "user_id": None,
            "metrics": {},
            "turns": [{"input": {"image": "x"}, "output": "Seen."}],
        },
    ]
    project = project_of(a)
    body = sessions_body(a, project, ["chat-1", "chat-2"], dedupe="source_session_id")

    def run():
        result = client.post(URL, body, format="json").json()["result"]
        committed = client.post(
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
        assert committed.status_code == 202, committed.content
        job = execute_import_job(committed.json()["result"]["job_id"])
        return result, job

    result, job = run()
    first, second = [item["cells"] for item in result["items"]]
    assert first["instruction"] == opening.strip()
    assert first["title"].startswith("My blender arrived broken. Please refund it.")
    assert len(first["title"]) <= 80 and first["title"].endswith("…")
    # Nothing is made up: what the session does not say stays empty.
    assert first["customer_goal"] is None and first["checks"] is None
    # An opening that is no message is kept whole, without a title.
    assert second["title"] is None
    assert json.loads(second["instruction"]) == {"image": "x"}
    assert job["added"] == 2
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 2

    result, job = run()
    assert result["items"] == []
    assert result["summary"]["skip_duplicates"] == 2
    assert job["added"] == 0
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 2


@pytest.mark.parametrize("source", ["run_prompt", "evaluation"])
def test_a_prompt_or_evaluation_column_takes_no_production_value(
    actors, session_reader, source
):
    """A reply shown there would pass for the prompt's or evaluation's result."""
    a, _, client, _, _ = actors
    for name, kind in (("output", source), ("response", SourceChoices.OTHERS.value)):
        Column.no_workspace_objects.create(
            dataset=a["dataset"], name=name, data_type="text", source=kind
        )
    body = sessions_body(a, project_of(a), ["chat-2"])

    result = client.post(URL, body, format="json").json()["result"]

    assert [item["cells"] for item in result["items"]] == [
        {"question": "Cancel my plan", "output": None, "response": "Done."}
    ]


def test_a_failed_import_sent_again_reads_as_queued(
    actors, session_reader, monkeypatch
):
    """A reader that polls after the retry never sees the earlier failure."""
    from model_hub.services import dataset_imports

    a, _, client, _, _ = actors
    project = project_of(a)
    body = sessions_body(a, project, ["chat-1"], dedupe="source_session_id")
    result = client.post(URL, body, format="json").json()["result"]
    commit_body = {
        **body,
        "op": "commit",
        "preview_id": result["preview_id"],
        "idempotency_key": str(uuid.uuid4()),
    }
    job_id = client.post(URL, commit_body, format="json").json()["result"]["job_id"]
    with monkeypatch.context() as broken:
        broken.setattr(
            dataset_imports, "write_rows", Mock(side_effect=RuntimeError("db"))
        )
        with pytest.raises(RuntimeError):
            dataset_imports.execute_import_job(job_id)
    assert client.get(f"{URL}jobs/{job_id}/").json()["result"]["state"] == "failed"

    again = client.post(URL, commit_body, format="json").json()["result"]

    assert (again["job_id"], again["state"], again["error"]) == (job_id, "queued", None)
    assert client.get(f"{URL}jobs/{job_id}/").json()["result"]["state"] == "queued"
    assert dataset_imports.execute_import_job(job_id)["added"] == 1
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1


@pytest.mark.parametrize("step", ["preview", "commit"])
def test_saved_view_access_refuses_the_import(
    actors, session_reader, step, monkeypatch
):
    """The refusal names the access and no row or job is written."""
    from model_hub.models.dataset_share import DatasetAccessRecord
    from tfc.constants.levels import Level

    a, _, client, _, _ = actors
    project = project_of(a)
    body = sessions_body(a, project, ["chat-1"])
    result = client.post(URL, body, format="json").json()["result"]
    # A workspace member who did not create the dataset, with a saved View grant.
    monkeypatch.setattr(
        "model_hub.services.dataset_share.get_effective_workspace_level",
        lambda *args: Level.MEMBER,
    )
    a["dataset"].user = None
    a["dataset"].save(update_fields=["user"])
    DatasetAccessRecord.objects.create(dataset=a["dataset"], workspace_level="view")
    jobs = DatasetImportJob.objects.count()
    if step == "commit":
        body = {
            **body,
            "op": "commit",
            "preview_id": result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
        }

    response = client.post(URL, body, format="json")

    assert response.status_code == 403, response.content
    assert "You need edit access to this dataset." in response.json()["result"]
    assert DatasetImportJob.objects.count() == jobs
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 0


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
