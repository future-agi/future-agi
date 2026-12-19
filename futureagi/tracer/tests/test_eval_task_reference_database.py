"""The eval_task reference seed programs against this checkout's models (dev).

Runs PREPARE, every CHUNK, one replayed CHUNK and VERIFY at the driver's
minimum scale, with the arguments seed_eval_task_reference passes.
"""

import json
import runpy
import sys
import time
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.project import Project

ROOT = Path(__file__).resolve().parents[3]
ROWS = 100000


def _load_programs():
    # The script imports scripts.update_rehearsal_inventory from the repo root.
    sys.path.insert(0, str(ROOT))
    try:
        return runpy.run_path(
            str(ROOT / "scripts" / "update_rehearsal_eval_task_reference.py")
        )
    finally:
        sys.path.remove(str(ROOT))


def _exec_program(programs, name, args):
    # The driver prepends DJANGO_PREFIX, which supplies `json` and `a`.
    with redirect_stdout(StringIO()) as result:
        exec(programs[name], {"a": json.loads(json.dumps(args)), "json": json})
    return json.loads(result.getvalue())


@pytest.mark.django_db(transaction=True)
def test_eval_task_reference_programs_on_current_models(workspace, user):
    programs = _load_programs()
    plan = programs["eval_task_reference_plan"](1)
    chunk = programs["CHUNK_TASKS"]
    arguments = {
        "namespace": "eval-task-reference-test",
        "email": user.email,
        "organization_id": str(workspace.organization_id),
        "workspace_id": str(workspace.pk),
        "rows": ROWS,
    }

    # Dev's models are the last reviewed shape of every source-read model.
    inventory = programs["EVAL_TASK_REFERENCE_INVENTORY"]
    for model in (EvalTask, Project, CustomEvalConfig):
        assert {f.name for f in model._meta.concrete_fields} == set(
            list(inventory[model.__name__].values())[-1]
        )

    began = time.monotonic()
    prepared = _exec_program(programs, "PREPARE", arguments)
    assert prepared["seeded_counts"] == {"tracer_eval_task": 0}
    context = prepared["context"]
    assert _exec_program(programs, "PREPARE", arguments)["context"] == context

    for start in range(0, plan["counts"]["tracer_eval_task"], chunk):
        result = _exec_program(
            programs,
            "CHUNK",
            dict(arguments, context=context, start=start, stop=start + chunk, scale=1),
        )
        assert result == {"skipped": False}, start
    replay = dict(arguments, context=context, start=0, stop=chunk, scale=1)
    assert _exec_program(programs, "CHUNK", replay) == {"skipped": True}

    verified = _exec_program(
        programs, "VERIFY", dict(arguments, context=context, scale=1)
    )
    assert verified["seeded_counts"] == plan["counts"]
    assert verified["cohorts"] == plan["cohorts"]
    assert verified["memberships"] == plan["memberships"]
    assert verified["counts"]["tracer_eval_task"] >= plan["counts"]["tracer_eval_task"]
    print(f"eval_task reference seed: {time.monotonic() - began:.1f}s")

    # Fields the seed leaves to the model keep their defaults.
    task = EvalTask.all_objects.filter(
        project__in=Project.all_objects.filter(
            metadata__qualification_eval_task_reference=1
        )
    ).first()
    assert task.webhook_url == "" and task.sampling_policy is None
    assert task.run_condition is None and task.weekly_spend_limit_usd is None
    assert not CustomEvalConfig.all_objects.filter(
        project=task.project, pinned_version__isnull=False
    ).exists()
