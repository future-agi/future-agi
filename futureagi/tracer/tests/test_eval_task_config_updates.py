"""Tests for deferred eval_config_updates inside PATCH update_eval_task."""

from datetime import UTC, datetime

import pytest
from rest_framework import status

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType


def _make_continuous_task(project, config, *, name, task_status=EvalTaskStatus.PAUSED):
    task = EvalTask.objects.create(
        name=name,
        project=project,
        run_type=RunType.CONTINUOUS,
        sampling_rate=100,
        status=task_status,
        filters={},
        continuous_cursor=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )
    task.evals.add(config)
    return task


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskConfigUpdates:
    def test_running_task_refuses_eval_config_updates(
        self, auth_client, project, custom_eval_config
    ):
        original_mapping = dict(custom_eval_config.mapping or {})
        task = _make_continuous_task(
            project,
            custom_eval_config,
            name="Running Task",
            task_status=EvalTaskStatus.RUNNING,
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "mapping": {"input": "output.value"},
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "pause it first" in response.content.decode().lower()
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping

    def test_paused_continuous_task_updates_config_and_resets_cursor(
        self, auth_client, project, custom_eval_config
    ):
        task = _make_continuous_task(
            project,
            custom_eval_config,
            name="Paused Continuous",
            task_status=EvalTaskStatus.PAUSED,
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "mapping": {"input": "output.value"},
                        "config": {"mapping": {"input": "output.value"}},
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.mapping == {"input": "output.value"}
        assert task.continuous_cursor is None
        assert task.start_time == task.last_run

    def test_shared_config_change_is_refused_with_no_partial_write(
        self, auth_client, project, custom_eval_config
    ):
        original_mapping = dict(custom_eval_config.mapping or {})
        task_a = _make_continuous_task(
            project,
            custom_eval_config,
            name="Task A",
            task_status=EvalTaskStatus.PAUSED,
        )
        _make_continuous_task(
            project,
            custom_eval_config,
            name="Task B",
            task_status=EvalTaskStatus.PAUSED,
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task_a.id),
                "name": "Task A Renamed",
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "mapping": {"input": "output.value"},
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "different name" in response.content.decode()
        custom_eval_config.refresh_from_db()
        task_a.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping
        assert task_a.name == "Task A"

    def test_unchanged_resend_on_shared_config_succeeds(
        self, auth_client, project, custom_eval_config
    ):
        task_a = _make_continuous_task(
            project,
            custom_eval_config,
            name="Task A Unchanged",
            task_status=EvalTaskStatus.PAUSED,
        )
        _make_continuous_task(
            project,
            custom_eval_config,
            name="Task B Unchanged",
            task_status=EvalTaskStatus.PAUSED,
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task_a.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "name": custom_eval_config.name,
                        "mapping": dict(custom_eval_config.mapping or {}),
                        "config": dict(custom_eval_config.config or {}),
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

    def test_rename_only_persists_without_counting_as_eval_change(
        self, auth_client, project, custom_eval_config
    ):
        task = _make_continuous_task(
            project,
            custom_eval_config,
            name="Rename Only Task",
            task_status=EvalTaskStatus.PAUSED,
        )
        original_cursor = task.continuous_cursor

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "name": "Renamed Eval Config",
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.name == "Renamed Eval Config"
        assert task.continuous_cursor == original_cursor

    def test_update_id_not_in_evals_is_rejected(
        self, auth_client, project, eval_template, custom_eval_config
    ):
        other_cfg = CustomEvalConfig.objects.create(
            project=project,
            eval_template=eval_template,
            name="Other Unlinked Eval",
            mapping={"input": "input.value"},
            config={},
        )
        task = _make_continuous_task(
            project,
            custom_eval_config,
            name="Mismatch Task",
            task_status=EvalTaskStatus.PAUSED,
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(other_cfg.id),
                        "name": "Should Fail",
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rename_to_existing_project_config_name_is_rejected(
        self, auth_client, project, eval_template, custom_eval_config
    ):
        CustomEvalConfig.objects.create(
            project=project,
            eval_template=eval_template,
            name="Taken Eval Name",
            mapping={"input": "input.value"},
            config={},
        )
        task = _make_continuous_task(
            project,
            custom_eval_config,
            name="Duplicate Name Task",
            task_status=EvalTaskStatus.PAUSED,
        )
        original_name = custom_eval_config.name

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "name": "Should Roll Back",
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "name": "Taken Eval Name",
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" in response.content.decode()
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.name == original_name
        assert task.name == "Duplicate Name Task"
