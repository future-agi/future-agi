"""A deployment setting must never reinterpret saved populations."""

from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest

from tracer.models.eval_sampling import EvalSamplingCohort, EvalSamplingMember
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.services.eval_tasks.sampling.policy import (
    ATTRIBUTE_SEMANTICS,
    OVERFLOW_V1,
    InvalidSamplingPolicy,
    validate_policy,
)
from tracer.services.eval_tasks.sampling.semantics import resolve_attribute_semantics
from tracer.services.eval_tasks.sampling.service import task_policy

P = {
    "version": 1,
    "sampling_unit": "session",
    "mode": "closed",
    "window": {"start": "2025-01-01T00:00:00Z", "end": "2025-01-02T00:00:00Z"},
    "group_by": [{"key": "input.value"}],
    "default": {"rate": 50},
}
MARK = {ATTRIBUTE_SEMANTICS: OVERFLOW_V1}


@pytest.mark.parametrize("flag", [1, 2])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("existing", [None, "legacy", OVERFLOW_V1])
@pytest.mark.parametrize("change", [None, "filters", "policy", "row_type", "project"])
def test_resolution_truth_table(settings, flag, explicit, existing, change):
    settings.EVAL_SAMPLING_ATTRIBUTE_SEMANTICS = flag
    project = Project(id=uuid4(), trace_type="observe")
    old = validate_policy({**P, **(MARK if existing == OVERFLOW_V1 else {})})
    task = (
        EvalTask(project=project, row_type="spans", filters={}, sampling_policy=old)
        if existing
        else None
    )
    incoming = {**P, **(MARK if explicit else {})}
    if change == "policy":
        incoming["default"] = {"rate": 75}
    if change == "project":
        project = Project(id=uuid4(), trace_type="observe")
    context = {
        "stored": task,
        "project": project,
        "row_type": "traces" if change == "row_type" else "spans",
        "filters": {"observation_type": "llm"} if change == "filters" else {},
    }
    # Even an injected out-of-band setting cannot activate this binary.
    if (explicit and existing != OVERFLOW_V1) or (existing == OVERFLOW_V1 and change):
        with pytest.raises(InvalidSamplingPolicy):
            resolve_attribute_semantics(incoming, **context)
    else:
        resolved = resolve_attribute_semantics(incoming, **context)
        assert (resolved.get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1) == (
            existing == OVERFLOW_V1
        )
        assert resolve_attribute_semantics(resolved, **context) == resolved


def test_experiment_project_is_never_opted_in(settings):
    settings.EVAL_SAMPLING_ATTRIBUTE_SEMANTICS = 2
    context = {
        "stored": None,
        "project": Project(trace_type="experiment"),
        "row_type": "spans",
        "filters": {},
    }
    assert ATTRIBUTE_SEMANTICS not in resolve_attribute_semantics(P, **context)
    with pytest.raises(InvalidSamplingPolicy):
        resolve_attribute_semantics({**P, **MARK}, **context)


def test_unversionable_marked_population_refuses_a_new_pin():
    project = Project(id=uuid4(), trace_type="observe")
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={"date_preset": "yesterday"},
        sampling_policy={**P, **MARK},
    )
    with pytest.raises(InvalidSamplingPolicy):
        resolve_attribute_semantics(
            P, stored=task, project=project, row_type="spans", filters={}
        )


ROOT = "/tracer/eval-task/"


def restriction(key, text):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": text,
        },
    }


@pytest.mark.django_db
@pytest.mark.parametrize("mixed", [False, True])
def test_editor_preview_and_named_save_share_population(
    auth_client, project, custom_eval_config, mixed
):
    project.trace_type = "observe"
    project.save(update_fields=["trace_type"])
    filters = {"span_attributes_filters": [restriction("tier", "gold")]}
    if mixed:
        filters["filters"] = [restriction("country", "US")]
    create = {
        "name": "sampling",
        "project": str(project.pk),
        "row_type": "spans",
        "run_type": "historical",
        "sampling_rate": 100,
        "evals": [str(custom_eval_config.pk)],
        "sampling_policy": P,
        "filters": filters,
    }
    result = auth_client.post(ROOT, create, format="json")
    assert result.status_code == 200, result.data
    task = EvalTask.objects.get(pk=result.data["result"]["id"])
    now = datetime.now(UTC)
    version = task_policy(task, now=now)[1]
    details = auth_client.get(ROOT + "get_eval_details/", {"eval_id": str(task.pk)})
    assert details.status_code == 200, details.data
    detail = details.data["result"]
    assert detail["filters_applied"] == {**filters, "project_id": str(project.id)}
    editor = {
        "task": str(task.pk),
        "project": str(project.pk),
        "row_type": "spans",
        "evals": create["evals"],
        "filters": detail["filters_applied"],
        "sampling_policy": detail["sampling_policy"],
    }

    def preview(payload):
        with (
            patch("tracer.views.eval_sampling.preview_slot"),
            patch(
                "tracer.services.eval_tasks.sampling.service.sampling_clock",
                return_value=now,
            ),
            patch(
                "tracer.services.eval_tasks.sampling.service.stream_query",
                return_value=[],
            ),
        ):
            return auth_client.post(ROOT + "sampling_preview/", payload, format="json")

    def edit(payload, action):
        return auth_client.patch(
            ROOT + "update_eval_task/",
            {
                "eval_task_id": str(task.pk),
                "edit_type": action,
                "evals": payload["evals"],
                "filters": payload["filters"],
                "sampling_policy": payload["sampling_policy"],
            },
            format="json",
        )

    before = deepcopy(task.sampling_policy)
    assert preview(editor).data["result"]["policy_version"] == version
    assert edit(editor, "edit_rerun").status_code == 200
    task.refresh_from_db()
    assert task_policy(task, now=now)[1] == version
    assert task.filters == detail["filters_applied"] and task.sampling_policy == before
    # Omitted rate/target defaults to JSON integer 100 in both paths. A
    # second wire parse *after* resolution changes this to JSON float 100.0.
    editor["sampling_policy"] = {
        **P,
        "strata": [{"name": "new", "filters": [{"key": "tier", "op": "exists"}]}],
    }
    new = preview(editor)
    assert new.status_code == 200, new.data
    assert edit(editor, "edit_rerun").status_code == 400
    assert edit(editor, "fresh_run").status_code == 200
    task.refresh_from_db()
    assert type(task.sampling_policy["strata"][0]["rate"]) is int
    assert (
        version != task_policy(task, now=now)[1] == new.data["result"]["policy_version"]
    )
    assert task.filters == detail["filters_applied"]
    assert preview({**editor, "task": str(uuid4())}).status_code == 400
    assert preview({**editor, "sampling_policy": {**P, **MARK}}).status_code == 400
    assert (
        auth_client.post(
            ROOT, {**create, "sampling_policy": {**P, **MARK}}, format="json"
        ).status_code
        == 400
    )
    assert (
        auth_client.patch(
            f"{ROOT}{task.pk}/", {"sampling_policy": {**P, **MARK}}, format="json"
        ).status_code
        == 400
    )
    assert (
        edit({**editor, "sampling_policy": {**P, **MARK}}, "fresh_run").status_code
        == 400
    )


@pytest.mark.django_db
def test_untouched_named_edit_uses_exact_server_filters(
    auth_client, user, project, custom_eval_config
):
    project.trace_type = "observe"
    project.save(update_fields=["trace_type"])
    filters = {
        "span_attributes_filters": [
            {
                "column_id": "items",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "array",
                    "filter_op": "contains",
                    "filter_value": [9007199254740993],
                },
            }
        ],
        "filters": [
            {
                "column_id": "my_annotations",
                "filter_config": {
                    "col_type": "ANNOTATION",
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": True,
                    "user_id": str(user.pk),
                },
            }
        ],
    }
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type="historical",
        status="paused",
        sampling_rate=100,
        sampling_policy=P,
        filters=filters,
    )
    task.evals.add(custom_eval_config)
    version = task_policy(task, now=datetime.now(UTC))[1]
    payload = {
        "task": str(task.pk),
        "project": str(project.pk),
        "row_type": "spans",
        "sampling_policy": P,
    }
    with (
        patch(
            "tracer.views.eval_sampling.preview_policy", return_value={"strata": []}
        ) as calc,
        patch("tracer.views.eval_sampling.preview_slot"),
    ):
        response = auth_client.post(ROOT + "sampling_preview/", payload, format="json")
        assert response.status_code == 200, response.data
        assert calc.call_args.args[0].filters == filters
        # Explicit {} is not omission. Clearing restrictions produces the
        # empty envelope rather than reusing the saved clauses.
        response = auth_client.post(
            ROOT + "sampling_preview/", {**payload, "filters": {}}, format="json"
        )
        assert response.status_code == 200, response.data
        assert not calc.call_args.args[0].filters.get("span_attributes_filters")
    response = auth_client.patch(
        ROOT + "update_eval_task/",
        {
            "eval_task_id": str(task.pk),
            "edit_type": "edit_rerun",
            "sampling_policy": P,
            "evals": [str(custom_eval_config.pk)],
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    task.refresh_from_db()
    assert (
        task.filters == filters
        and task_policy(task, now=datetime.now(UTC))[1] == version
    )
    # A scoped task is not permission to preview another user's private binding.
    other_filters = deepcopy(filters)
    other_filters["filters"][0]["filter_config"]["user_id"] = str(uuid4())
    EvalTask.objects.filter(pk=task.pk).update(filters=other_filters)
    with patch("tracer.views.eval_sampling.preview_policy") as calc:
        assert (
            auth_client.post(
                ROOT + "sampling_preview/", payload, format="json"
            ).status_code
            == 400
        )
        calc.assert_not_called()
    # Save mirrors preview: omitting filters cannot rerun another user's binding.
    response = auth_client.patch(
        ROOT + "update_eval_task/",
        {
            "eval_task_id": str(task.pk),
            "edit_type": "edit_rerun",
            "sampling_policy": P,
            "evals": [str(custom_eval_config.pk)],
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    task.refresh_from_db()
    assert task.filters == other_filters


@pytest.mark.django_db
def test_ordinary_edit_binds_my_annotations_to_the_requester(
    auth_client, user, project, custom_eval_config
):
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type="historical",
        status="paused",
        sampling_rate=100,
        spans_limit=10,
        filters={},
    )
    task.evals.add(custom_eval_config)
    annotation = {
        "column_id": "my_annotations",
        "filter_config": {
            "col_type": "ANNOTATION",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    }
    response = auth_client.patch(
        ROOT + "update_eval_task/",
        {
            "eval_task_id": str(task.pk),
            "edit_type": "fresh_run",
            "filters": {"filters": [annotation]},
            "evals": [str(custom_eval_config.pk)],
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    task.refresh_from_db()
    assert task.filters["filters"][0]["filter_config"]["user_id"] == str(user.pk)
    # A client-chosen principal is rejected by the wire contract.
    forged = deepcopy(annotation)
    forged["filter_config"]["user_id"] = str(uuid4())
    response = auth_client.patch(
        ROOT + "update_eval_task/",
        {
            "eval_task_id": str(task.pk),
            "edit_type": "fresh_run",
            "filters": {"filters": [forged]},
            "evals": [str(custom_eval_config.pk)],
        },
        format="json",
    )
    assert response.status_code == 400
    task.refresh_from_db()
    assert task.filters["filters"][0]["filter_config"]["user_id"] == str(user.pk)


@pytest.mark.django_db
@pytest.mark.parametrize("marker", ["future-format", OVERFLOW_V1])
@pytest.mark.parametrize("task_carries_marker", [False, True])
def test_compat_boundary_checks_persisted_bytes_before_delete_or_named_audit(
    auth_client, project, custom_eval_config, task_carries_marker, marker
):
    # Test a known pin AND an unsupported future pin. A named
    # historical cohort need not share the current task's policy version.
    pinned = {**P, ATTRIBUTE_SEMANTICS: marker}
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type="historical",
        status="paused",
        sampling_rate=100,
        sampling_policy=pinned if task_carries_marker else P,
    )
    task.evals.add(custom_eval_config)
    cohort = EvalSamplingCohort.objects.create(
        task=task,
        policy=P if task_carries_marker else pinned,
        policy_version="a" * 64,
        complete=True,
        frozen_at=datetime.now(UTC),
    )
    EvalSamplingMember.objects.create(
        cohort=cohort,
        unit_key="b" * 64,
        unit_id="session:fixture",
        stratum="fixture",
        selected=True,
        inclusion_probability=1,
        population_size=1,
    )
    EvalLogger.objects.create(
        eval_task_id=str(task.id),
        custom_eval_config=custom_eval_config,
        trace_id=uuid4(),
        observation_span_id="pending-row",
        status="pending",
    )

    def snapshot():
        return [
            list(q.order_by("pk").values())
            for q in (
                EvalTask.objects.filter(pk=task.pk),
                EvalSamplingCohort.objects.filter(task=task),
                EvalSamplingMember.objects.filter(cohort=cohort),
                EvalLogger.objects.filter(eval_task_id=str(task.id)),
            )
        ]

    before = snapshot()
    with (
        patch("tracer.views.eval_sampling.preview_slot"),
        patch("tracer.services.eval_tasks.sampling.query.stream_query") as read,
    ):
        resp = auth_client.get(
            ROOT + "sampling_audit/",
            {"eval_task_id": str(task.pk), "cohort_id": str(cohort.pk)},
        )
        if marker != OVERFLOW_V1:
            assert resp.status_code == 400, resp.data
            read.assert_not_called()
        else:
            assert resp.status_code == 200, resp.data
            read.assert_called_once()
            compiled = read.call_args.args[1].policy
            assert compiled.get(ATTRIBUTE_SEMANTICS) == (
                None if task_carries_marker else marker
            )
    resp = auth_client.patch(
        ROOT + "update_eval_task/",
        {"eval_task_id": str(task.pk), "edit_type": "fresh_run"},
        format="json",
    )
    assert resp.status_code == 400, resp.data
    assert (
        "attribute_semantics"
        if task_carries_marker and marker != OVERFLOW_V1
        else "marked sampling history"
    ) in str(resp.data)
    assert snapshot() == before


@pytest.mark.django_db
def test_dark_image_preserves_existing_marked_pin_but_cannot_adopt_or_downgrade(
    auth_client, project, custom_eval_config
):
    project.trace_type = "observe"
    project.save(update_fields=["trace_type"])
    stored = validate_policy({**P, **MARK, "coordination": "project", "prn_start": 25})
    task = EvalTask.objects.create(
        project=project,
        sampling_policy=stored,
        filters={},
        row_type="spans",
        run_type="historical",
        status="paused",
        spans_limit=100,
    )
    task.evals.add(custom_eval_config)
    now = datetime.now(UTC)
    version = task_policy(task, now=now)[1]
    legacy_client = {k: v for k, v in stored.items() if k != ATTRIBUTE_SEMANTICS}
    with (
        patch("tracer.views.eval_sampling.preview_slot"),
        patch(
            "tracer.services.eval_tasks.sampling.service.sampling_clock",
            return_value=now,
        ),
        patch(
            "tracer.services.eval_tasks.sampling.service.stream_query", return_value=[]
        ),
    ):
        resp = auth_client.post(
            ROOT + "sampling_preview/",
            {
                "task": str(task.pk),
                "project": str(project.pk),
                "sampling_policy": legacy_client,
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        assert resp.data["result"]["attribute_semantics"] == OVERFLOW_V1
        assert resp.data["result"]["policy_version"] == version
    endpoint = f"{ROOT}{task.pk}/"
    assert (
        auth_client.patch(
            endpoint, {"sampling_policy": legacy_client}, format="json"
        ).status_code
        == 200
    )
    assert (
        auth_client.patch(
            endpoint, {"sampling_policy": None}, format="json"
        ).status_code
        == 400
    )
    assert (
        auth_client.patch(
            endpoint, {"filters": {"observation_type": ["llm"]}}, format="json"
        ).status_code
        == 400
    )
    task.refresh_from_db()
    assert task_policy(task, now=now)[1] == version and task.sampling_policy == stored
