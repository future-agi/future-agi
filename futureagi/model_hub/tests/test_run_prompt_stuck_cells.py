"""Run-prompt cells must not stay "running" once their prompt has failed."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.run_prompt import RunPrompter


@pytest.fixture
def stuck_env(db):
    org = Organization.objects.create(name="Stuck Cells Org")
    user = User.objects.create_user(
        email="stuck-cells@example.com",
        password="testpassword123",
        name="Stuck Cells User",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="Default Workspace", organization=org, is_default=True, created_by=user
    )
    ds = Dataset.objects.create(
        name="Stuck Cells Dataset",
        organization=org,
        workspace=ws,
        source=DatasetSourceChoices.BUILD.value,
    )
    return org, ws, ds


def _prompter(env, name, status=StatusType.RUNNING.value):
    org, ws, ds = env
    return RunPrompter.objects.create(
        name=name,
        dataset=ds,
        organization=org,
        workspace=ws,
        status=status,
        model="gpt-4",
        messages=[{"role": "user", "content": "hi"}],
        run_prompt_config={},
    )


def _column(env, prompter):
    return Column.objects.create(
        name=f"col {prompter.name}",
        dataset=env[2],
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(prompter.id),
    )


def _cell(env, column, order, status, value="v"):
    row = Row.objects.create(dataset=env[2], order=order)
    return Cell.objects.create(
        dataset=env[2], column=column, row=row, status=status, value=value
    )


def test_recovery_errors_running_cells(stuck_env):
    from model_hub.tasks.run_prompt import recover_stuck_run_prompts

    a = _prompter(stuck_env, "A")
    b = _prompter(stuck_env, "B")
    RunPrompter.objects.filter(id=a.id).update(
        updated_at=timezone.now() - timedelta(hours=2)
    )
    col_a = _column(stuck_env, a)
    col_b = _column(stuck_env, b)
    done = _cell(stuck_env, col_a, 0, CellStatus.PASS.value, "ok")
    run1 = _cell(stuck_env, col_a, 1, CellStatus.RUNNING.value)
    run2 = _cell(stuck_env, col_a, 2, CellStatus.RUNNING.value)
    other = _cell(stuck_env, col_b, 3, CellStatus.RUNNING.value)

    with patch("model_hub.tasks.run_prompt.run_prompt_tracker"), patch(
        "model_hub.tasks.run_prompt.close_old_connections"
    ), patch("tfc.temporal.drop_in.decorator.close_old_connections"):
        recover_stuck_run_prompts()

    a.refresh_from_db()
    assert a.status == StatusType.FAILED.value
    for cell in (run1, run2):
        cell.refresh_from_db()
        assert cell.status == CellStatus.ERROR.value
        assert json.loads(cell.value_infos)["reason"]
    done.refresh_from_db()
    assert done.status == CellStatus.PASS.value
    assert done.value == "ok"
    other.refresh_from_db()
    assert other.status == CellStatus.RUNNING.value


def test_run_prompt_exception_errors_running_cells(stuck_env):
    from model_hub.views.run_prompt import RunPrompts

    p = _prompter(stuck_env, "C")
    col = _column(stuck_env, p)
    cells = [
        _cell(stuck_env, col, i, CellStatus.RUNNING.value) for i in range(2)
    ]

    runner = RunPrompts(p.id)
    with patch.object(RunPrompts, "process_row", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            runner.run_prompt(edit_mode=True)

    p.refresh_from_db()
    assert p.status == StatusType.FAILED.value
    for cell in cells:
        cell.refresh_from_db()
        assert cell.status == CellStatus.ERROR.value
