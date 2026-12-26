"""DB-pagination contract tests for eval-task list endpoints."""

import json
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType


def _result(response):
    payload = response.json()
    return payload.get("result", payload)


def _tasks(project, eval_config, rows):
    tasks = EvalTask.objects.bulk_create(
        [
            EvalTask(
                project=project,
                name=row["name"],
                filters=row.get("filters", {}),
                sampling_rate=row.get("sampling_rate", 100),
                last_run=row.get("last_run"),
                run_type=row.get("run_type", RunType.CONTINUOUS),
                row_type=row.get("row_type", RowType.SPANS),
                status=row.get("status", EvalTaskStatus.COMPLETED),
            )
            for row in rows
        ]
    )
    through = EvalTask.evals.through
    through.objects.bulk_create(
        [
            through(
                evaltask_id=task.id,
                customevalconfig_id=eval_config.id,
            )
            for task in tasks
        ]
    )
    return tasks


def _list_params(path, project, **overrides):
    params = dict(overrides)
    if path.endswith("/list_eval_tasks/"):
        params["project_id"] = str(project.id)
    return params


def _assert_bounded_compatibility_task_reads(captured):
    """Prove compatibility filtering preflights JSON before row hydration."""

    task_reads = [
        query["sql"]
        for query in captured.captured_queries
        if 'FROM "tracer_eval_task"' in query["sql"]
    ]
    assert len(task_reads) == 2
    assert all("COUNT(*)" not in statement for statement in task_reads)

    preflight_reads = [
        statement for statement in task_reads if "_compat_filter_chars" in statement
    ]
    assert len(preflight_reads) == 1
    assert "LIMIT" in preflight_reads[0]

    hydration_reads = [
        statement for statement in task_reads if "_compat_filter_chars" not in statement
    ]
    assert len(hydration_reads) == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path",
    [
        "/tracer/eval-task/list_eval_tasks/",
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
    ],
)
def test_deep_page_is_counted_and_sliced_before_hydration(
    auth_client, project, custom_eval_config, path
):
    _tasks(
        project,
        custom_eval_config,
        [
            {"name": f"Task {index:03d}", "sampling_rate": index + 1}
            for index in range(24)
        ],
    )
    EvalTask.objects.create(
        project=project,
        name="Task without eval",
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.COMPLETED,
    )
    deleted_config = CustomEvalConfig.objects.create(
        project=project,
        eval_template=custom_eval_config.eval_template,
        name="Deleted list config",
    )
    deleted_only_task = _tasks(
        project, deleted_config, [{"name": "Task with deleted eval"}]
    )[0]
    deleted_config.delete()

    params = _list_params(
        path,
        project,
        page_number=3,
        page_size=5,
        sort_params=json.dumps([{"column_id": "sampling_rate", "direction": "asc"}]),
    )
    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get(path, params)

    assert response.status_code == 200, response.json()
    data = _result(response)
    assert data["metadata"]["total_rows"] == 24
    assert [row["name"] for row in data["table"]] == [
        "Task 015",
        "Task 016",
        "Task 017",
        "Task 018",
        "Task 019",
    ]
    assert all(row["created_at"].endswith("Z") for row in data["table"])
    assert {row["row_type"] for row in data["table"]} == {"spans"}
    assert str(deleted_only_task.id) not in {row["id"] for row in data["table"]}

    sql = [query["sql"] for query in captured.captured_queries]
    task_reads = [
        statement for statement in sql if 'FROM "tracer_eval_task"' in statement
    ]
    assert len(task_reads) == 2
    assert sum("COUNT(*)" in statement for statement in task_reads) == 1
    page_reads = [statement for statement in task_reads if "COUNT(*)" not in statement]
    assert len(page_reads) == 1
    assert "LIMIT 5" in page_reads[0]
    assert "OFFSET 15" in page_reads[0]
    eval_prefetches = [
        statement
        for statement in sql
        if 'AS "_prefetch_related_val_evaltask_id"' in statement
        and 'FROM "tracer_custom_eval_config"' in statement
    ]
    assert len(eval_prefetches) == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path",
    [
        "/tracer/eval-task/list_eval_tasks/",
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
    ],
)
def test_numeric_filter_and_sort_are_applied_before_pagination(
    auth_client, project, custom_eval_config, path
):
    _tasks(
        project,
        custom_eval_config,
        [
            {"name": "Alpha low", "sampling_rate": 10},
            {"name": "alpha high", "sampling_rate": 80},
            {"name": "ALPHABET mid", "sampling_rate": 60},
            {"name": "Beta high", "sampling_rate": 90},
        ],
    )
    filters = [
        {
            "column_id": "sampling_rate",
            "filter_config": {
                "filter_type": "number",
                "filter_op": "greater_than",
                "filter_value": 50,
            },
        }
    ]
    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get(
            path,
            _list_params(
                path,
                project,
                page_number=0,
                page_size=1,
                filters=json.dumps(filters),
                sort_params=json.dumps(
                    [{"column_id": "sampling_rate", "direction": "desc"}]
                ),
            ),
        )

    assert response.status_code == 200, response.json()
    data = _result(response)
    assert data["metadata"]["total_rows"] == 3
    assert [row["name"] for row in data["table"]] == ["Beta high"]

    task_reads = [
        query["sql"]
        for query in captured.captured_queries
        if 'FROM "tracer_eval_task"' in query["sql"]
    ]
    assert len(task_reads) == 2
    assert sum("COUNT(*)" in statement for statement in task_reads) == 1
    page_reads = [statement for statement in task_reads if "COUNT(*)" not in statement]
    assert len(page_reads) == 1
    assert "LIMIT 1" in page_reads[0]
    assert all('"sampling_rate" >' in statement for statement in task_reads)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path",
    [
        "/tracer/eval-task/list_eval_tasks/",
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
    ],
)
@pytest.mark.parametrize("filter_type", ["text", "categorical", "thumbs", "annotator"])
def test_unicode_text_filters_keep_filter_engine_semantics(
    auth_client, project, custom_eval_config, path, filter_type
):
    composed = "\u0130stanbul"
    _tasks(
        project,
        custom_eval_config,
        [
            {"name": composed, "row_type": RowType.TRACES},
            {"name": "istanbul"},
            {"name": "Other"},
        ],
    )
    filters = [
        {
            "column_id": "name",
            "filter_config": {
                "filter_type": filter_type,
                "filter_op": "equals",
                # Python lower() retains the combining dot generated by U+0130.
                "filter_value": "i\u0307stanbul",
            },
        }
    ]

    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get(
            path,
            _list_params(
                path,
                project,
                page_number=0,
                page_size=10,
                filters=json.dumps(filters),
            ),
        )

    assert response.status_code == 200, response.json()
    data = _result(response)
    assert data["metadata"]["total_rows"] == 1
    assert [row["name"] for row in data["table"]] == [composed]
    assert data["table"][0]["row_type"] == "traces"

    _assert_bounded_compatibility_task_reads(captured)
    assert all("UPPER(" not in query["sql"] for query in captured.captured_queries)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path",
    [
        "/tracer/eval-task/list_eval_tasks/",
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
    ],
)
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_unicode_text_sort_keeps_python_ordering(
    auth_client, project, custom_eval_config, path, direction
):
    names = ["éclair", "Zebra", "alpha", "Äther"]
    _tasks(
        project,
        custom_eval_config,
        [{"name": name} for name in names],
    )

    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get(
            path,
            _list_params(
                path,
                project,
                page_number=0,
                page_size=10,
                sort_params=json.dumps([{"column_id": "name", "direction": direction}]),
            ),
        )

    assert response.status_code == 200, response.json()
    data = _result(response)
    assert data["metadata"]["total_rows"] == len(names)
    assert [row["name"] for row in data["table"]] == sorted(
        names, reverse=(direction == "desc")
    )

    task_reads = [
        query["sql"]
        for query in captured.captured_queries
        if 'FROM "tracer_eval_task"' in query["sql"]
    ]
    count_reads = [sql for sql in task_reads if "COUNT(*)" in sql]
    page_reads = [sql for sql in task_reads if "COUNT(*)" not in sql]
    assert len(count_reads) == 1
    assert len(page_reads) == 1
    assert "LIMIT" in page_reads[0]
    order_by = page_reads[0].rpartition("ORDER BY")[2]
    assert 'COLLATE "C"' in order_by


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("column_id", ["name", "status", "project_name"])
def test_text_sort_stays_paged_beyond_compatibility_cap(
    auth_client, project, custom_eval_config, monkeypatch, column_id
):
    from tracer.views import eval_task as eval_task_view

    monkeypatch.setattr(eval_task_view, "_EVAL_TASK_LIST_COMPATIBILITY_SCAN_LIMIT", 2)
    _tasks(
        project,
        custom_eval_config,
        [
            {"name": "charlie", "status": EvalTaskStatus.FAILED},
            {"name": "alpha", "status": EvalTaskStatus.COMPLETED},
            {"name": "bravo", "status": EvalTaskStatus.RUNNING},
        ],
    )
    path = "/tracer/eval-task/list_eval_tasks_with_project_name/"
    sort_json = json.dumps([{"column_id": column_id, "direction": "asc"}])

    page0 = auth_client.get(
        path, {"page_number": 0, "page_size": 2, "sort_params": sort_json}
    )
    page1 = auth_client.get(
        path, {"page_number": 1, "page_size": 2, "sort_params": sort_json}
    )
    assert page0.status_code == 200, page0.json()
    assert page1.status_code == 200, page1.json()
    d0, d1 = _result(page0), _result(page1)
    assert d0["metadata"]["total_rows"] == 3
    assert d1["metadata"]["total_rows"] == 3
    ids0 = [row["id"] for row in d0["table"]]
    ids1 = [row["id"] for row in d1["table"]]
    assert len(ids0) == 2 and len(ids1) == 1
    assert set(ids0).isdisjoint(ids1)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("asc", ["Alpha", "Beta", None]),
        ("desc", [None, "Beta", "Alpha"]),
    ],
)
def test_name_sort_nulls_match_python(
    auth_client, project, custom_eval_config, direction, expected
):
    _tasks(
        project,
        custom_eval_config,
        [{"name": None}, {"name": "Beta"}, {"name": "Alpha"}],
    )
    response = auth_client.get(
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
        {
            "page_number": 0,
            "page_size": 10,
            "sort_params": json.dumps([{"column_id": "name", "direction": direction}]),
        },
    )
    assert response.status_code == 200, response.json()
    assert [row["name"] for row in _result(response)["table"]] == expected


@pytest.mark.integration
@pytest.mark.api
def test_project_name_sort_across_projects(
    auth_client, organization, workspace, eval_template
):
    from tracer.models.project import Project

    proj_b = Project.objects.create(
        name="b-proj",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="experiment",
    )
    proj_a = Project.objects.create(
        name="A-proj",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="experiment",
    )
    cfg_b = CustomEvalConfig.objects.create(
        name="cfg-b", project=proj_b, eval_template=eval_template
    )
    cfg_a = CustomEvalConfig.objects.create(
        name="cfg-a", project=proj_a, eval_template=eval_template
    )
    _tasks(proj_b, cfg_b, [{"name": "task-b"}])
    _tasks(proj_a, cfg_a, [{"name": "task-a"}])

    response = auth_client.get(
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
        {
            "page_number": 0,
            "page_size": 10,
            "sort_params": json.dumps(
                [{"column_id": "project_name", "direction": "asc"}]
            ),
        },
    )
    assert response.status_code == 200, response.json()
    assert [row["project_name"] for row in _result(response)["table"]] == [
        "A-proj",
        "b-proj",
    ]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("asc", ["Early", "Late", "Never"]),
        ("desc", ["Never", "Late", "Early"]),
    ],
)
def test_last_run_sort_preserves_python_null_ordering(
    auth_client, project, custom_eval_config, direction, expected
):
    now = timezone.now()
    _tasks(
        project,
        custom_eval_config,
        [
            {"name": "Never", "last_run": None},
            {"name": "Late", "last_run": now},
            {"name": "Early", "last_run": now - timedelta(days=1)},
        ],
    )
    response = auth_client.get(
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
        {
            "page_number": 0,
            "page_size": 10,
            "sort_params": json.dumps(
                [{"column_id": "last_run", "direction": direction}]
            ),
        },
    )

    assert response.status_code == 200, response.json()
    assert [row["name"] for row in _result(response)["table"]] == expected


@pytest.mark.integration
@pytest.mark.api
def test_untranslatable_eval_name_filter_keeps_filter_engine_semantics(
    auth_client, project, custom_eval_config
):
    second_config = CustomEvalConfig.objects.create(
        project=project,
        eval_template=custom_eval_config.eval_template,
        name="Second Eval",
    )
    first = _tasks(project, custom_eval_config, [{"name": "First task"}])[0]
    second = _tasks(project, second_config, [{"name": "Second task"}])[0]
    filters = [
        {
            "column_id": "evals_applied",
            "filter_config": {
                "filter_type": "array",
                "filter_op": "contains",
                "filter_value": ["Second Eval"],
            },
        }
    ]

    response = auth_client.get(
        "/tracer/eval-task/list_eval_tasks/",
        {
            "project_id": str(project.id),
            "page_number": 0,
            "page_size": 10,
            "filters": json.dumps(filters),
        },
    )

    assert response.status_code == 200, response.json()
    data = _result(response)
    assert data["metadata"]["total_rows"] == 1
    assert [row["id"] for row in data["table"]] == [str(second.id)]
    assert str(first.id) not in {row["id"] for row in data["table"]}


_COUNT_POLICY = {
    "version": 1,
    "sampling_unit": "session",
    "mode": "closed",
    "window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-08T00:00:00Z"},
    "default": {"target_n": 10},
    "strata": [],
}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path",
    [
        "/tracer/eval-task/list_eval_tasks/",
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
    ],
)
@pytest.mark.parametrize("compatibility", [False, True])
def test_list_rows_carry_the_saved_sampling_policy(
    auth_client, project, custom_eval_config, path, compatibility
):
    """A cohort task keeps sampling_rate at its default; the list must expose
    the saved policy so it is not presented as "100%"."""
    cohort, legacy = _tasks(
        project,
        custom_eval_config,
        [{"name": "Cohort"}, {"name": "Legacy", "sampling_rate": 40}],
    )
    EvalTask.objects.filter(id=cohort.id).update(sampling_policy=_COUNT_POLICY)
    params = _list_params(path, project, page_number=0, page_size=10)
    if compatibility:
        # A Python-semantics text filter takes the bounded compatibility path.
        params["filters"] = json.dumps(
            [
                {
                    "column_id": "name",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "not_equals",
                        "filter_value": "i̇stanbul",
                    },
                }
            ]
        )

    response = auth_client.get(path, params)

    assert response.status_code == 200, response.json()
    rows = {row["name"]: row for row in _result(response)["table"]}
    assert rows["Cohort"]["sampling_policy"] == _COUNT_POLICY
    assert rows["Cohort"]["sampling_rate"] == 100
    assert rows["Legacy"]["sampling_policy"] is None
    assert rows["Legacy"]["sampling_rate"] == 40


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path",
    [
        "/tracer/eval-task/list_eval_tasks/",
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
    ],
)
def test_runs_of_thousands_of_rows_do_not_stop_the_list(
    auth_client, project, custom_eval_config, path
):
    """An Ask run keeps each row it was handed; the list counts them."""
    ids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(12_500)]
    topic = {"lens": "want", "topic_id": ids[0]}
    _tasks(
        project,
        custom_eval_config,
        [
            {
                "name": f"Run {n}",
                "filters": {"instant_ids": ids, "instant_topic": topic},
            }
            for n in range(3)
        ]
        + [{"name": "Plain", "filters": {"observation_type": ["llm"]}}],
    )

    response = auth_client.get(
        path, _list_params(path, project, page_number=0, page_size=10)
    )

    assert response.status_code == 200, response.json()
    rows = {row["name"]: row["filters_applied"] for row in _result(response)["table"]}
    assert rows["Run 0"] == {"instant_topic": topic, "instant_ids_count": 12_500}
    assert rows["Plain"] == {"observation_type": ["llm"]}


@pytest.mark.integration
@pytest.mark.api
def test_list_eval_tasks_source_type_dataset(auth_client, project, custom_eval_config):
    """list_eval_tasks?source_type=dataset returns only non-continuous dataset tasks."""
    _tasks(
        project,
        custom_eval_config,
        [
            {
                "name": "Span Task",
                "run_type": RunType.CONTINUOUS,
                "filters": {"project_id": str(project.id)},
            },
            {
                "name": "Continuous Dataset Filters Task",
                "run_type": RunType.CONTINUOUS,
                "filters": {
                    "project_id": str(project.id),
                    "source_type": "dataset",
                    "dataset_id": "00000000-0000-0000-0000-000000000001",
                },
            },
            {
                "name": "Historical Dataset Task",
                "run_type": RunType.HISTORICAL,
                "filters": {
                    "project_id": str(project.id),
                    "source_type": "dataset",
                    "dataset_id": "00000000-0000-0000-0000-000000000002",
                },
            },
        ],
    )

    filtered = auth_client.get(
        "/tracer/eval-task/list_eval_tasks/",
        {
            "project_id": str(project.id),
            "page_number": 0,
            "page_size": 10,
            "source_type": "dataset",
        },
    )
    assert filtered.status_code == 200, filtered.json()
    filtered_names = [row["name"] for row in _result(filtered)["table"]]
    assert filtered_names == ["Historical Dataset Task"]

    unfiltered = auth_client.get(
        "/tracer/eval-task/list_eval_tasks/",
        {
            "project_id": str(project.id),
            "page_number": 0,
            "page_size": 10,
        },
    )
    assert unfiltered.status_code == 200, unfiltered.json()
    unfiltered_names = {row["name"] for row in _result(unfiltered)["table"]}
    assert unfiltered_names == {
        "Span Task",
        "Continuous Dataset Filters Task",
        "Historical Dataset Task",
    }

    with_project_name = auth_client.get(
        "/tracer/eval-task/list_eval_tasks_with_project_name/",
        {
            "page_number": 0,
            "page_size": 10,
            "source_type": "dataset",
        },
    )
    assert with_project_name.status_code == 400
