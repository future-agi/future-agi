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


def _create_observe_task(project, eval_config, *, status, name="Live Observe Task"):
    from django.utils import timezone

    from tracer.models.eval_task import EvalTask, RowType, RunType

    task = EvalTask.objects.create(
        project=project,
        name=name,
        filters={"project_id": str(project.id)},
        run_type=RunType.CONTINUOUS,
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


# --- Editing and re-running a dataset task (update_eval_task, detail PATCH) ---

_MAPPING = {"input": "prompt"}


def _create_dataset_task(auth_client, project, eval_config, dataset, *, name):
    from model_hub.models.develop_dataset import Row
    from tracer.models.eval_task import EvalTask

    row_ids = [
        str(row_id)
        for row_id in Row.objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("id", flat=True)[:2]
    ]
    response = auth_client.post(
        "/tracer/eval-task/dataset-source/",
        {
            "name": name,
            "project": str(project.id),
            "evals": [str(eval_config.id)],
            "dataset_id": str(dataset.id),
            "row_ids": row_ids,
            "column_mapping": _MAPPING,
            "run_immediately": False,
        },
        format="json",
    )
    assert response.status_code == 200, response.json()
    return EvalTask.objects.get(id=response.json()["result"]["id"]), row_ids


def _dataset_source_of(task):
    return {
        key: task.filters.get(key)
        for key in (
            "source_type",
            "dataset_id",
            "dataset_name",
            "row_ids",
            "column_mapping",
        )
    }


@pytest.fixture
def run_spies(monkeypatch):
    """Record trace workflow starts and dataset scoring calls made by an edit."""
    from tracer.views import eval_task as eval_task_view

    calls = SimpleNamespace(trace_runs=[], dataset_runs=[])
    real_score = eval_task_view.score_dataset_for_task

    def start(task, **kwargs):
        calls.trace_runs.append(str(task.id))
        return f"eval-task-{task.id}"

    def score(task, **kwargs):
        calls.dataset_runs.append((str(task.id), kwargs["force_rescore"]))
        return real_score(task, **kwargs)

    monkeypatch.setattr(eval_task_view, "start_eval_task_workflow_sync", start)
    monkeypatch.setattr(eval_task_view, "score_dataset_for_task", score)
    return calls


@pytest.mark.django_db
def test_edit_keeps_dataset_source_and_reruns_on_dataset(
    auth_client,
    organization,
    workspace,
    project,
    custom_eval_config,
    run_spies,
    django_capture_on_commit_callbacks,
):
    dataset = _seed_dataset_with_rows(organization, workspace, row_count=3)
    task, row_ids = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Task"
    )
    source_before = _dataset_source_of(task)

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "name": "Dataset Task (edited)",
                "filters": {
                    "project_id": str(project.id),
                    "observation_type": ["llm"],
                },
                "edit_type": "edit_rerun",
            },
            format="json",
        )

    assert response.status_code == 200, response.json()
    task.refresh_from_db()
    assert task.name == "Dataset Task (edited)"
    assert _dataset_source_of(task) == source_before
    assert source_before["row_ids"] == row_ids
    assert source_before["column_mapping"] == _MAPPING
    assert task.filters["observation_type"] == ["llm"]
    assert run_spies.trace_runs == []
    assert run_spies.dataset_runs == [(str(task.id), False)]

    progress = auth_client.get(f"/tracer/eval-task/{task.id}/dataset-progress/")
    assert progress.status_code == 200, progress.json()
    assert progress.json()["result"]["total_rows"] == 2


@pytest.mark.django_db
def test_rerun_without_filters_does_not_start_a_trace_run(
    auth_client,
    organization,
    workspace,
    project,
    custom_eval_config,
    run_spies,
    django_capture_on_commit_callbacks,
):
    dataset = _seed_dataset_with_rows(organization, workspace)
    task, _ = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Rerun"
    )
    filters_before = dict(task.filters)

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {"eval_task_id": str(task.id), "edit_type": "edit_rerun"},
            format="json",
        )

    assert response.status_code == 200, response.json()
    task.refresh_from_db()
    assert task.filters == filters_before
    assert run_spies.trace_runs == []
    assert run_spies.dataset_runs == [(str(task.id), False)]


@pytest.mark.django_db
def test_delete_and_rerun_clears_progress_and_rescores_dataset(
    auth_client,
    organization,
    workspace,
    project,
    custom_eval_config,
    run_spies,
    django_capture_on_commit_callbacks,
):
    from tracer.models.eval_task import EvalTask, EvalTaskStatus

    dataset = _seed_dataset_with_rows(organization, workspace)
    task, row_ids = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Fresh Run"
    )
    source_before = _dataset_source_of(task)
    EvalTask.objects.filter(id=task.id).update(
        status=EvalTaskStatus.COMPLETED,
        filters={
            **task.filters,
            "dataset_progress": {
                "scored_row_ids": row_ids,
                "failed_row_ids": [],
                "row_results": {},
                "total_rows": len(row_ids),
                "last_run_at": "2026-12-29T00:00:00+00:00",
            },
        },
    )

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "filters": {"project_id": str(project.id)},
                "edit_type": "fresh_run",
            },
            format="json",
        )

    assert response.status_code == 200, response.json()
    task.refresh_from_db()
    assert _dataset_source_of(task) == source_before
    assert "dataset_progress" not in task.filters
    assert run_spies.trace_runs == []
    assert run_spies.dataset_runs == [(str(task.id), True)]

    progress = auth_client.get(f"/tracer/eval-task/{task.id}/dataset-progress/")
    assert progress.json()["result"]["scored_rows"] == 0


@pytest.mark.django_db
def test_changing_evals_with_unchanged_filters_is_not_a_row_change(
    auth_client, organization, workspace, project, custom_eval_config, run_spies
):
    from tracer.models.custom_eval_config import CustomEvalConfig

    dataset = _seed_dataset_with_rows(organization, workspace)
    task, _ = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Evals"
    )
    second_eval = CustomEvalConfig.objects.create(
        name="Second Custom Eval",
        project=project,
        eval_template=custom_eval_config.eval_template,
        config={},
        mapping={"input": "input"},
        filters={},
    )

    # The stored filters also hold the dataset keys the edit cannot send. They
    # must not read as changed rows, which Edit & rerun refuses with new evals.
    response = auth_client.patch(
        "/tracer/eval-task/update_eval_task/",
        {
            "eval_task_id": str(task.id),
            "evals": [str(custom_eval_config.id), str(second_eval.id)],
            "filters": {"project_id": str(project.id)},
            "edit_type": "edit_rerun",
        },
        format="json",
    )

    assert response.status_code == 200, response.json()
    task.refresh_from_db()
    assert task.filters["source_type"] == SOURCE_TYPE_DATASET
    assert set(task.evals.values_list("id", flat=True)) == {
        custom_eval_config.id,
        second_eval.id,
    }
    assert run_spies.trace_runs == []


@pytest.mark.django_db
def test_detail_patch_keeps_dataset_source(
    auth_client, organization, workspace, project, custom_eval_config
):
    dataset = _seed_dataset_with_rows(organization, workspace)
    task, _ = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Patch"
    )
    source_before = _dataset_source_of(task)

    response = auth_client.patch(
        f"/tracer/eval-task/{task.id}/",
        {"filters": {"project_id": str(project.id), "observation_type": ["llm"]}},
        format="json",
    )

    assert response.status_code == 200, response.json()
    task.refresh_from_db()
    assert _dataset_source_of(task) == source_before
    assert task.filters["observation_type"] == ["llm"]


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["update_eval_task", "detail"])
def test_dataset_task_cannot_become_continuous(
    route, auth_client, organization, workspace, project, custom_eval_config, run_spies
):
    from tracer.models.eval_task import RunType

    dataset = _seed_dataset_with_rows(organization, workspace)
    task, _ = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Continuous"
    )
    filters_before = dict(task.filters)

    if route == "detail":
        response = auth_client.patch(
            f"/tracer/eval-task/{task.id}/",
            {"run_type": "continuous"},
            format="json",
        )
    else:
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "run_type": "continuous",
                "edit_type": "edit_rerun",
            },
            format="json",
        )

    assert response.status_code == 400
    task.refresh_from_db()
    assert task.run_type == RunType.HISTORICAL
    assert task.filters == filters_before
    assert run_spies.trace_runs == []
    assert run_spies.dataset_runs == []


@pytest.mark.django_db
def test_edit_is_refused_and_rolled_back_when_dataset_is_gone(
    auth_client, organization, workspace, project, custom_eval_config, run_spies
):
    from model_hub.models.develop_dataset import Dataset
    from tracer.models.eval_task import EvalTaskStatus

    dataset = _seed_dataset_with_rows(organization, workspace)
    task, _ = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Gone"
    )
    filters_before = dict(task.filters)
    Dataset.no_workspace_objects.filter(id=dataset.id).update(deleted=True)

    response = auth_client.patch(
        "/tracer/eval-task/update_eval_task/",
        {
            "eval_task_id": str(task.id),
            "name": "Renamed",
            "filters": {"project_id": str(project.id)},
            "edit_type": "edit_rerun",
        },
        format="json",
    )

    assert response.status_code == 400
    task.refresh_from_db()
    assert task.name == "Dataset Gone"
    assert task.filters == filters_before
    assert task.status == EvalTaskStatus.PENDING
    assert run_spies.trace_runs == []


@pytest.mark.django_db
def test_trace_task_edit_still_starts_the_trace_run(
    auth_client,
    project,
    custom_eval_config,
    run_spies,
    django_capture_on_commit_callbacks,
):
    from django.utils import timezone

    from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType

    task = EvalTask.objects.create(
        project=project,
        name="Trace Task",
        filters={"project_id": str(project.id)},
        run_type=RunType.HISTORICAL,
        row_type=RowType.SPANS,
        status=EvalTaskStatus.COMPLETED,
        spans_limit=100,
        last_run=timezone.now(),
    )
    task.evals.set([custom_eval_config])

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "filters": {
                    "project_id": str(project.id),
                    "observation_type": ["llm"],
                },
                "edit_type": "edit_rerun",
            },
            format="json",
        )

    assert response.status_code == 200, response.json()
    task.refresh_from_db()
    assert task.filters == {
        "project_id": str(project.id),
        "observation_type": ["llm"],
    }
    assert run_spies.trace_runs == [str(task.id)]
    assert run_spies.dataset_runs == []


@pytest.mark.django_db
def test_continuous_task_with_old_dataset_keys_is_edited_as_a_trace_task(
    auth_client,
    organization,
    workspace,
    project,
    custom_eval_config,
    run_spies,
    django_capture_on_commit_callbacks,
):
    from tracer.models.eval_task import EvalTask, EvalTaskStatus

    task = _create_observe_task(
        project, custom_eval_config, status=EvalTaskStatus.PAUSED
    )
    dataset = _seed_dataset_with_rows(organization, workspace)
    EvalTask.objects.filter(id=task.id).update(
        filters={
            "project_id": str(project.id),
            "source_type": SOURCE_TYPE_DATASET,
            "dataset_id": str(dataset.id),
        }
    )

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "filters": {"project_id": str(project.id)},
                "edit_type": "edit_rerun",
            },
            format="json",
        )

    assert response.status_code == 200, response.json()
    task.refresh_from_db()
    assert task.filters == {"project_id": str(project.id)}
    assert run_spies.trace_runs == [str(task.id)]
    assert run_spies.dataset_runs == []


@pytest.mark.django_db
def test_details_response_declares_the_dataset_source(
    auth_client, organization, workspace, project, custom_eval_config
):
    from tracer.serializers.eval_task import EvalTaskDetailsResultSerializer

    dataset = _seed_dataset_with_rows(organization, workspace)
    task, row_ids = _create_dataset_task(
        auth_client, project, custom_eval_config, dataset, name="Dataset Details"
    )

    response = auth_client.get(
        "/tracer/eval-task/get_eval_details/", {"eval_id": str(task.id)}
    )

    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert result["filters_applied"]["row_ids"] == row_ids
    serializer = EvalTaskDetailsResultSerializer(data=result)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["filters_applied"] == result["filters_applied"]


@pytest.mark.unit
def test_stored_filters_schema_declares_every_dataset_key_and_requests_stay_strict():
    from rest_framework import serializers

    from tracer.serializers.filters import (
        EVAL_TASK_DATASET_SOURCE_PROPERTIES,
        EVAL_TASK_FILTERS_SCHEMA,
        EVAL_TASK_STORED_FILTERS_SCHEMA,
        eval_task_filters_field,
        eval_task_stored_filters_field,
    )
    from tracer.services.eval_tasks.dataset_source import DATASET_FILTER_KEYS

    assert set(EVAL_TASK_DATASET_SOURCE_PROPERTIES) == DATASET_FILTER_KEYS
    assert DATASET_FILTER_KEYS <= set(EVAL_TASK_STORED_FILTERS_SCHEMA["properties"])
    assert not DATASET_FILTER_KEYS & set(EVAL_TASK_FILTERS_SCHEMA["properties"])
    assert EVAL_TASK_STORED_FILTERS_SCHEMA["additionalProperties"] is False

    stored = {
        "project_id": str(uuid.uuid4()),
        "source_type": SOURCE_TYPE_DATASET,
        "dataset_id": str(uuid.uuid4()),
        "row_ids": ["r1"],
        "column_mapping": {"input": "prompt"},
        "dataset_progress": {"scored_row_ids": ["r1"], "total_rows": 1},
    }
    assert eval_task_stored_filters_field().run_validation(stored) == stored
    with pytest.raises(serializers.ValidationError):
        eval_task_stored_filters_field().run_validation({**stored, "unknown": 1})
    with pytest.raises(serializers.ValidationError):
        eval_task_filters_field().run_validation(stored)
