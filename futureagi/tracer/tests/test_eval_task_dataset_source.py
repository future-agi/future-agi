"""Unit tests for dataset-sourced EvalTask column mapping and nested path resolution."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from tracer.services.eval_tasks.dataset_source import (
    SOURCE_TYPE_DATASET,
    _resolve_dataset_column_value,
    map_dataset_row_inputs,
    score_dataset_for_task,
    validate_dataset_source_config,
)


@pytest.mark.unit
def test_flat_column_name_resolution():
    row = {"prompt_text": "What is the capital of France?", "expected": "Paris"}

    mapped = map_dataset_row_inputs(
        row,
        {"prompt": "prompt_text", "reference": "expected"},
    )

    assert mapped == {
        "prompt": "What is the capital of France?",
        "reference": "Paris",
    }


@pytest.mark.unit
def test_literal_column_name_with_dot_and_precedence():
    row = {
        "a.b": "literal-dotted-column",
        "a": {"b": "nested-value"},
        "metrics[0]": "literal-bracket-column",
    }

    mapped = map_dataset_row_inputs(
        row,
        {
            "dotted": "a.b",
            "bracketed": "metrics[0]",
        },
    )

    assert mapped == {
        "dotted": "literal-dotted-column",
        "bracketed": "literal-bracket-column",
    }


@pytest.mark.unit
def test_dotted_column_name_with_nested_path():
    row = {
        "meta.v1": {"user": {"prompt": "hello from dotted root"}},
        "chat.v2": [{"content": "first turn"}],
    }

    mapped = map_dataset_row_inputs(
        row,
        {
            "prompt": "meta.v1.user.prompt",
            "first": "chat.v2[0].content",
        },
    )

    assert mapped == {
        "prompt": "hello from dotted root",
        "first": "first turn",
    }


@pytest.mark.unit
def test_nested_dict_path_resolution():
    row = {
        "payload": {
            "user": {"prompt": "Summarize this"},
            "flags": {"active": False, "count": 0, "empty": ""},
        }
    }

    mapped = map_dataset_row_inputs(
        row,
        {
            "prompt": "payload.user.prompt",
            "active": "payload.flags.active",
            "count": "payload.flags.count",
            "empty": "payload.flags.empty",
        },
    )

    assert mapped == {
        "prompt": "Summarize this",
        "active": False,
        "count": 0,
        "empty": "",
    }


@pytest.mark.unit
def test_nested_list_index_paths():
    row = {
        "messages": [
            {"role": "user", "content": "Hi there"},
            {"role": "assistant", "content": "Hello!"},
        ],
        "items": ["alpha", "beta", "gamma"],
        "matrix": [[10, 20], [30, 40]],
        "payload": {"items": [{"text": "nested-item"}]},
    }

    mapped = map_dataset_row_inputs(
        row,
        {
            "first_msg": "messages[0].content",
            "second_item": "items[1]",
            "cell": "matrix[0][1]",
            "nested_item": "payload.items[0].text",
        },
    )

    assert mapped == {
        "first_msg": "Hi there",
        "second_item": "beta",
        "cell": 20,
        "nested_item": "nested-item",
    }


@pytest.mark.unit
def test_json_string_encoded_dict_and_list_cells():
    row = {
        "payload": json.dumps({"user": {"prompt": "hi"}}),
        "messages": json.dumps([{"content": "from json list"}]),
        "items": json.dumps(["zero", "one"]),
    }

    mapped = map_dataset_row_inputs(
        row,
        {
            "prompt": "payload.user.prompt",
            "raw_payload": "payload",
            "first_message": "messages[0].content",
            "second_item": "items[1]",
        },
    )

    assert mapped == {
        "prompt": "hi",
        "raw_payload": row["payload"],
        "first_message": "from json list",
        "second_item": "one",
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("row", "path"),
    [
        ({"payload": {"user": {}}}, "payload.user.prompt"),
        ({"payload": {"user": {"prompt": "hi"}}}, "missing.user.prompt"),
        ({"items": ["only-one"]}, "items[1]"),
        ({"items": ["a", "b"]}, "items[-1]"),
        ({"messages": [{"content": "hi"}]}, "messages[5].content"),
        ({"text": "hello"}, "text[0]"),
        ({"text": "hello"}, "text.length"),
        ({"count": 42}, "count.value"),
        ({"payload": None}, "payload.user.prompt"),
        ({"payload": "not valid json"}, "payload.user.prompt"),
        ({"payload": '"a json string scalar"'}, "payload[0]"),
        ({"payload": {"user": {"prompt": "hi"}}}, "payload."),
        ({"payload": {"user": {"prompt": "hi"}}}, "payload..user"),
        ({"items": ["a"]}, "items[]"),
        ({"items": ["a"]}, "items[abc]"),
        ({"items": ["a"]}, "items[0"),
        ({"items": ["a"]}, "items[0]extra"),
        ({"payload": {"0": "dict-val"}}, "payload[0]"),
    ],
)
def test_missing_oob_and_invalid_paths_return_none_safely(row, path):
    assert _resolve_dataset_column_value(row, path) is None


@pytest.mark.unit
def test_validate_dataset_source_config_accepts_nested_column_paths():
    dataset_id = str(uuid.uuid4())
    config = validate_dataset_source_config(
        {
            "source_type": SOURCE_TYPE_DATASET,
            "dataset_id": dataset_id,
            "column_mapping": {
                "prompt": "payload.user.prompt",
                "first_message": "messages[0].content",
                "second_item": "items[1]",
                "dotted": "a.b",
            },
        }
    )

    assert config.dataset_id == dataset_id
    assert config.column_mapping == {
        "prompt": "payload.user.prompt",
        "first_message": "messages[0].content",
        "second_item": "items[1]",
        "dotted": "a.b",
    }


@pytest.mark.unit
def test_score_dataset_for_task_resolves_nested_mappings_for_promoted_runs():
    dataset_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())

    dataset = SimpleNamespace(
        id=dataset_id,
        name="Nested Eval Dataset",
        organization_id=org_id,
        workspace_id=ws_id,
        deleted=False,
    )
    task = SimpleNamespace(
        filters={
            "source_type": SOURCE_TYPE_DATASET,
            "dataset_id": dataset_id,
            "column_mapping": {
                "prompt": "payload.user.prompt",
                "first_message": "messages[0].content",
                "second_item": "items[1]",
                "literal_dot": "a.b",
                "missing_field": "payload.nonexistent",
            },
        },
        status="pending",
        last_run=None,
    )
    rows = [
        {
            "id": "row-1",
            "values": {
                "payload": json.dumps({"user": {"prompt": "hi"}}),
                "messages": json.dumps([{"content": "hello"}]),
                "items": ["first", "second"],
                "a.b": "literal-dot-val",
            },
        }
    ]

    captured_inputs: list[dict[str, object]] = []

    def fake_scorer(*, task, dataset, row_id, inputs, raw_row):
        captured_inputs.append(inputs)
        return {"score": 1.0, "row_id": row_id}

    persisted: list[object] = []

    result = score_dataset_for_task(
        task,
        organization_id=org_id,
        workspace_id=ws_id,
        scorer=fake_scorer,
        dataset_lookup=lambda _ds_id: dataset,
        row_loader=lambda _ds, **_kw: rows,
        persist_task=persisted.append,
    )

    assert result["status"] == "completed"
    assert result["newly_scored_rows"] == 1
    assert len(persisted) == 1
    assert captured_inputs == [
        {
            "prompt": "hi",
            "first_message": "hello",
            "second_item": "second",
            "literal_dot": "literal-dot-val",
            "missing_field": None,
        }
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("row", "path"),
    [
        ({"items": ["x"]}, f"items[{'9' * 5000}]"),
        ({"items": [{"name": "x"}]}, f"items[{'9' * 5000}].name"),
        ({"items": ["x"]}, f"items.{'9' * 5000}"),
        ({"items": [{"name": "x"}]}, f"items.{'9' * 5000}.name"),
        ({"items": json.dumps(["x"])}, f"items[{'9' * 5000}]"),
        ({"items": ["x"]}, f"items[{'9' * 19}]"),
    ],
)
def test_huge_nested_index_paths_return_none_without_raising(row, path):
    assert _resolve_dataset_column_value(row, path) is None


@pytest.mark.unit
def test_score_dataset_for_task_handles_5000_digit_nested_index_safely():
    dataset_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())
    huge_bracket_path = f"items[{'9' * 5000}].name"
    huge_dot_path = f"items.{'9' * 5000}.name"

    dataset = SimpleNamespace(
        id=dataset_id,
        name="Huge Index Dataset",
        organization_id=org_id,
        workspace_id=ws_id,
        deleted=False,
    )
    task = SimpleNamespace(
        filters={
            "source_type": SOURCE_TYPE_DATASET,
            "dataset_id": dataset_id,
            "column_mapping": {
                "from_bracket": huge_bracket_path,
                "from_dot": huge_dot_path,
                "valid_first": "items[0].name",
            },
        },
        status="pending",
        last_run=None,
    )
    rows = [{"id": "row-1", "values": {"items": [{"name": "ok"}]}}]
    captured_inputs: list[dict[str, object]] = []

    def fake_scorer(*, task, dataset, row_id, inputs, raw_row):
        captured_inputs.append(inputs)
        return {"score": 1.0, "row_id": row_id}

    result = score_dataset_for_task(
        task,
        organization_id=org_id,
        workspace_id=ws_id,
        scorer=fake_scorer,
        dataset_lookup=lambda _ds_id: dataset,
        row_loader=lambda _ds, **_kw: rows,
        persist_task=lambda _t: None,
    )

    assert result["status"] == "completed"
    assert result["newly_scored_rows"] == 1
    assert result["failed_rows"] == 0
    assert captured_inputs == [
        {
            "from_bracket": None,
            "from_dot": None,
            "valid_first": "ok",
        }
    ]


def _seed_dataset_with_rows(organization, workspace, *, name="Dataset", row_count=2):
    from model_hub.models.choices import StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

    dataset = Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    column = Column.objects.create(
        id=uuid.uuid4(),
        name="prompt",
        data_type="text",
        source="OTHERS",
        status=StatusType.RUNNING.value,
        dataset=dataset,
    )
    for idx in range(row_count):
        row = Row.objects.create(dataset=dataset, order=idx)
        Cell.objects.create(
            dataset=dataset,
            column=column,
            row=row,
            value=f"sample-{idx}",
        )
    return dataset


def _create_observe_task(
    project, eval_config, *, status, run_type="continuous", name="Live Observe Task"
):
    from django.utils import timezone

    from tracer.models.eval_task import EvalTask, RowType

    task = EvalTask.objects.create(
        project=project,
        name=name,
        filters={"project_id": str(project.id)},
        run_type=run_type,
        row_type=RowType.SPANS,
        status=status,
        last_run=timezone.now(),
    )
    task.evals.set([eval_config])
    return task


@pytest.mark.django_db
def test_attach_refuses_observe_task(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.models.eval_task import EvalTaskStatus

    task = _create_observe_task(
        project, custom_eval_config, status=EvalTaskStatus.RUNNING
    )
    original_filters = dict(task.filters)
    original_last_run = task.last_run
    dataset = _seed_dataset_with_rows(organization, workspace)

    response = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "task_id": str(task.id),
            "dataset_id": str(dataset.id),
            "run_immediately": True,
        },
        format="json",
    )

    assert response.status_code == 400
    task.refresh_from_db()
    assert task.filters == original_filters
    assert "source_type" not in task.filters
    assert "dataset_id" not in task.filters
    assert "dataset_progress" not in task.filters
    assert task.status == EvalTaskStatus.RUNNING
    assert task.last_run == original_last_run


@pytest.mark.django_db
def test_attach_refuses_paused_observe_task(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.models.eval_task import EvalTaskStatus

    task = _create_observe_task(
        project,
        custom_eval_config,
        status=EvalTaskStatus.PAUSED,
        name="Paused Observe Task",
    )
    dataset = _seed_dataset_with_rows(organization, workspace)

    response = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "task_id": str(task.id),
            "dataset_id": str(dataset.id),
            "run_immediately": True,
        },
        format="json",
    )

    assert response.status_code == 400
    task.refresh_from_db()
    assert task.status == EvalTaskStatus.PAUSED
    assert "dataset_progress" not in task.filters


@pytest.mark.django_db
def test_dataset_run_refuses_continuous_task_with_dataset_filters(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.models.eval_task import EvalTask, EvalTaskStatus

    task = _create_observe_task(
        project,
        custom_eval_config,
        status=EvalTaskStatus.RUNNING,
        name="Legacy Attached Continuous Task",
    )
    dataset = _seed_dataset_with_rows(organization, workspace)
    EvalTask.objects.filter(id=task.id).update(
        filters={
            "project_id": str(project.id),
            "source_type": SOURCE_TYPE_DATASET,
            "dataset_id": str(dataset.id),
        }
    )

    response = auth_client.post(
        f"/tracer/eval-task/{task.id}/dataset-run/",
        {},
        format="json",
    )

    assert response.status_code == 400
    task.refresh_from_db()
    assert task.status == EvalTaskStatus.RUNNING
    assert "dataset_progress" not in task.filters


@pytest.mark.django_db
def test_dataset_run_without_scorer_reports_no_scores(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.models.eval_task import EvalTask, EvalTaskStatus

    dataset = _seed_dataset_with_rows(organization, workspace, row_count=3)

    response = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "name": "Dataset Pending Task",
            "project": str(project.id),
            "evals": [str(custom_eval_config.id)],
            "dataset_id": str(dataset.id),
            "run_immediately": True,
        },
        format="json",
    )

    assert response.status_code == 200, response.json()
    payload = response.json()["result"]
    progress = payload["progress"]
    assert progress["status"] == "pending"
    assert progress["scored_rows"] == 0
    assert progress["dispatched_rows"] == 0

    task = EvalTask.objects.get(id=payload["id"])
    assert task.status == EvalTaskStatus.PENDING
    assert "dataset_progress" not in (task.filters or {})


@pytest.mark.django_db
def test_patch_refuses_dataset_filter_keys(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.models.eval_task import EvalTaskStatus

    task = _create_observe_task(
        project, custom_eval_config, status=EvalTaskStatus.RUNNING
    )
    original_filters = dict(task.filters)
    dataset = _seed_dataset_with_rows(organization, workspace)

    response = auth_client.patch(
        f"/tracer/eval-task/{task.id}/",
        {
            "filters": {
                "project_id": str(project.id),
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": str(dataset.id),
            }
        },
        format="json",
    )

    assert response.status_code == 400
    task.refresh_from_db()
    assert task.filters == original_filters


@pytest.mark.django_db
def test_attach_to_existing_dataset_task_still_works(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.models.eval_task import EvalTask

    first_dataset = _seed_dataset_with_rows(organization, workspace, name="Dataset One")
    second_dataset = _seed_dataset_with_rows(
        organization, workspace, name="Dataset Two"
    )

    create_resp = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "name": "Reusable Dataset Task",
            "project": str(project.id),
            "evals": [str(custom_eval_config.id)],
            "dataset_id": str(first_dataset.id),
            "run_immediately": False,
        },
        format="json",
    )
    assert create_resp.status_code == 200, create_resp.json()
    task_id = create_resp.json()["result"]["id"]

    reattach_resp = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "task_id": task_id,
            "dataset_id": str(second_dataset.id),
            "run_immediately": True,
        },
        format="json",
    )

    assert reattach_resp.status_code == 200, reattach_resp.json()
    result = reattach_resp.json()["result"]
    assert "progress" in result
    task = EvalTask.objects.get(id=task_id)
    assert task.filters["dataset_id"] == str(second_dataset.id)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("run_type", "status"),
    [
        ("continuous", "running"),
        ("continuous", "paused"),
        ("historical", "pending"),
    ],
)
def test_attach_refuses_a_task_without_a_dataset_source(
    auth_client,
    organization,
    workspace,
    project,
    custom_eval_config,
    run_type,
    status,
):
    task = _create_observe_task(
        project, custom_eval_config, status=status, run_type=run_type
    )
    original_filters = dict(task.filters)
    original_last_run = task.last_run
    dataset = _seed_dataset_with_rows(organization, workspace)

    response = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "task_id": str(task.id),
            "dataset_id": str(dataset.id),
            "run_immediately": True,
        },
        format="json",
    )

    assert response.status_code == 400
    assert b"Only a dataset eval task can be attached" in response.content
    task.refresh_from_db()
    assert task.filters == original_filters
    assert task.status == status
    assert task.last_run == original_last_run


@pytest.mark.django_db
def test_attach_refuses_a_live_task_that_already_has_dataset_filters(
    auth_client, organization, workspace, project, custom_eval_config
):
    task = _create_observe_task(project, custom_eval_config, status="running")
    dataset = _seed_dataset_with_rows(organization, workspace)
    task.filters = {
        **task.filters,
        "source_type": SOURCE_TYPE_DATASET,
        "dataset_id": str(dataset.id),
    }
    task.save(update_fields=["filters"])

    response = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {"task_id": str(task.id), "dataset_id": str(dataset.id)},
        format="json",
    )

    assert response.status_code == 400
    task.refresh_from_db()
    assert task.status == "running"
    assert "dataset_progress" not in task.filters


@pytest.mark.django_db
def test_attach_to_an_existing_dataset_task_still_works(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.models.eval_task import EvalTask

    first = _seed_dataset_with_rows(organization, workspace, name="Dataset One")
    second = _seed_dataset_with_rows(organization, workspace, name="Dataset Two")

    created = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "name": "Reusable Dataset Task",
            "project": str(project.id),
            "evals": [str(custom_eval_config.id)],
            "dataset_id": str(first.id),
            "run_immediately": False,
        },
        format="json",
    )
    assert created.status_code == 200, created.json()
    task_id = created.json()["result"]["id"]

    reattached = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "task_id": task_id,
            "dataset_id": str(second.id),
            "run_immediately": False,
        },
        format="json",
    )

    assert reattached.status_code == 200, reattached.json()
    task = EvalTask.objects.get(id=task_id)
    assert task.filters["dataset_id"] == str(second.id)
