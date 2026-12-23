"""Tests for refusing direct CustomEvalConfig writes when linked to a live task."""

import pytest
from rest_framework import status

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.views.custom_eval_config import (
    LINKED_EVAL_CONFIG_EDIT_ERROR,
    live_linked_task_ids,
)


def _create_task(project, config, *, name, task_status=EvalTaskStatus.PAUSED):
    task = EvalTask.objects.create(
        name=name,
        project=project,
        run_type=RunType.CONTINUOUS,
        sampling_rate=100,
        status=task_status,
        filters={},
    )
    task.evals.add(config)
    return task


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigLinkedGuard:
    def test_patch_linked_paused_task_config_is_refused(
        self, auth_client, project, custom_eval_config
    ):
        original_mapping = dict(custom_eval_config.mapping or {})
        _create_task(
            project,
            custom_eval_config,
            name="Paused Task",
            task_status=EvalTaskStatus.PAUSED,
        )

        response = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"mapping": {"input": "output.value"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert LINKED_EVAL_CONFIG_EDIT_ERROR in response.content.decode()
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping

    def test_put_linked_paused_task_config_is_refused(
        self, auth_client, project, custom_eval_config
    ):
        original_name = custom_eval_config.name
        _create_task(
            project,
            custom_eval_config,
            name="Paused Task PUT",
            task_status=EvalTaskStatus.PAUSED,
        )

        response = auth_client.put(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {
                "project": str(project.id),
                "eval_template": str(custom_eval_config.eval_template_id),
                "name": "Mutated Via PUT",
                "mapping": {"input": "output.value"},
                "config": {},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert LINKED_EVAL_CONFIG_EDIT_ERROR in response.content.decode()
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.name == original_name

    def test_patch_linked_running_task_config_is_refused(
        self, auth_client, project, custom_eval_config
    ):
        _create_task(
            project,
            custom_eval_config,
            name="Running Task",
            task_status=EvalTaskStatus.RUNNING,
        )

        response = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"name": "Should Not Change"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert LINKED_EVAL_CONFIG_EDIT_ERROR in response.content.decode()

    def test_patch_shared_config_across_two_tasks_is_refused(
        self, auth_client, project, custom_eval_config
    ):
        original_mapping = dict(custom_eval_config.mapping or {})
        _create_task(
            project,
            custom_eval_config,
            name="Task A",
            task_status=EvalTaskStatus.RUNNING,
        )
        _create_task(
            project,
            custom_eval_config,
            name="Task B",
            task_status=EvalTaskStatus.PAUSED,
        )

        response = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"mapping": {"input": "output.value"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping

    def test_patch_and_put_unlinked_config_still_succeed(
        self, auth_client, project, eval_template
    ):
        unlinked = CustomEvalConfig.objects.create(
            project=project,
            eval_template=eval_template,
            name="Unlinked Draft Eval",
            mapping={"input": "input.value"},
            config={},
        )

        patch_resp = auth_client.patch(
            f"/tracer/custom-eval-config/{unlinked.id}/",
            {"name": "Unlinked Patched"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK

        put_resp = auth_client.put(
            f"/tracer/custom-eval-config/{unlinked.id}/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": "Unlinked Put",
                "mapping": {"input": "input.value"},
                "config": {},
            },
            format="json",
        )
        assert put_resp.status_code == status.HTTP_200_OK

    def test_live_linked_task_ids_excludes_deleted_and_specified_task(
        self, project, custom_eval_config
    ):
        live_task = _create_task(
            project,
            custom_eval_config,
            name="Live Task",
            task_status=EvalTaskStatus.PAUSED,
        )
        deleted_task = _create_task(
            project,
            custom_eval_config,
            name="Deleted Task",
            task_status=EvalTaskStatus.DELETED,
        )

        all_ids = set(live_linked_task_ids(custom_eval_config.id))
        assert live_task.id in all_ids
        assert deleted_task.id not in all_ids
        assert (
            not live_linked_task_ids(
                custom_eval_config.id, exclude_task_id=live_task.id
            ).exists()
        )
