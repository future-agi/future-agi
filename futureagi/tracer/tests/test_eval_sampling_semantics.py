"""A deployment setting must never reinterpret saved populations."""

from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest

from tracer.models.eval_task import EvalTask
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
    if explicit and flag == 1 and existing != OVERFLOW_V1:
        with pytest.raises(InvalidSamplingPolicy, match="not enabled"):
            resolve_attribute_semantics(incoming, **context)
    else:
        resolved = resolve_attribute_semantics(incoming, **context)
        expected = explicit or (
            existing == OVERFLOW_V1 if existing and not change else flag == 2
        )
        assert (resolved.get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1) == expected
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


@pytest.mark.parametrize("existing", [{}, MARK])
def test_unversionable_stored_population_remains_pinned_until_scope_changes(
    settings, existing
):
    settings.EVAL_SAMPLING_ATTRIBUTE_SEMANTICS = 2
    project = Project(id=uuid4(), trace_type="observe")
    old = validate_policy({**P, **existing})
    filters = {"date_preset": "yesterday"}  # task_policy refuses this second window
    task = EvalTask(
        project=project, row_type="spans", filters=filters, sampling_policy=old
    )
    incoming = {k: v for k, v in old.items() if k != ATTRIBUTE_SEMANTICS}
    result = resolve_attribute_semantics(
        incoming, stored=task, project=project, row_type="spans", filters=filters
    )
    assert result == old
    result = resolve_attribute_semantics(
        incoming,
        stored=task,
        project=project,
        row_type="spans",
        filters={"observation_type": "llm"},
    )
    assert result[ATTRIBUTE_SEMANTICS] == OVERFLOW_V1


@pytest.mark.django_db
@pytest.mark.parametrize("create_flag,edit_flag", [(1, 2), (2, 1)])
def test_create_edit_preview_pin_across_rollout(
    auth_client, project, custom_eval_config, settings, create_flag, edit_flag
):
    project.trace_type = "observe"
    project.save(update_fields=["trace_type"])
    settings.EVAL_SAMPLING_ATTRIBUTE_SEMANTICS = create_flag
    result = auth_client.post(
        "/tracer/eval-task/",
        {
            "name": "sampling",
            "project": str(project.pk),
            "run_type": "historical",
            "row_type": "spans",
            "evals": [str(custom_eval_config.pk)],
            "sampling_policy": P,
        },
        format="json",
    )
    assert result.status_code == 200, result.data
    task = EvalTask.objects.get(pk=result.data["result"]["id"])
    before = deepcopy(task.sampling_policy)
    assert (ATTRIBUTE_SEMANTICS in before) == (create_flag == 2)
    now = datetime.now(UTC)
    version = task_policy(task, now=now)[1]
    settings.EVAL_SAMPLING_ATTRIBUTE_SEMANTICS = edit_flag
    payload = {
        "sampling_policy": {k: v for k, v in before.items() if k != ATTRIBUTE_SEMANTICS}
    }
    for endpoint, extra in [
        (f"/tracer/eval-task/{task.pk}/", {}),
        (
            "/tracer/eval-task/update_eval_task/",
            {"eval_task_id": str(task.pk), "edit_type": "edit_rerun"},
        ),
    ]:
        result = auth_client.patch(endpoint, {**payload, **extra}, format="json")
        assert result.status_code == 200, result.data
        task.refresh_from_db()
        assert (
            task.sampling_policy == before and task_policy(task, now=now)[1] == version
        )

    def preview(**extra):
        return auth_client.post(
            "/tracer/eval-task/sampling_preview/",
            {
                "project": str(project.pk),
                "row_type": "spans",
                "filters": task.filters,
                **payload,
                **extra,
            },
            format="json",
        )

    # Exercise scoping and the real preview version resolver, not a mock version.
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
        saved = preview(task=str(task.pk))
        assert saved.status_code == 200, saved.data
        assert saved.data["result"]["policy_version"] == version
        assert saved.data["result"][ATTRIBUTE_SEMANTICS] == before.get(
            ATTRIBUTE_SEMANTICS, "legacy"
        )
        new = preview()
        assert new.data["result"][ATTRIBUTE_SEMANTICS] == (
            OVERFLOW_V1 if edit_flag == 2 else "legacy"
        )
        assert preview(task=str(uuid4())).status_code == 400
