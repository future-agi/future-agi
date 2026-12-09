"""Media offload lifecycle: turning on PII redaction (any mode, hide_io included)
purges the project's stored media objects; a project hard delete removes its
objects, including those of rows a soft delete marked but could not remove. The
purge is idempotent and resumable, logs counts only, and never touches another
project's objects."""

import base64
from unittest.mock import patch

import pytest

from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.services.project_deletion import soft_delete_projects
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    offload_media,
    parse_media_ref,
    purge_project_media,
)

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
DELETE = "tracer.utils.media_offload.delete_media_object"
ENQUEUE = "tracer.tasks.media_purge.purge_observe_media.delay"
BIG = b"\x89PNG" + b"a" * (DEFAULT_MIN_BYTES + 100)


def _uri(payload=BIG):
    return f"data:image/png;base64,{base64.b64encode(payload).decode()}"


def _project(organization, workspace, name="Offloading"):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={"media_offload_enabled": True},
    )


@pytest.fixture
def project(organization, workspace):
    return _project(organization, workspace)


@pytest.fixture
def other(organization, workspace):
    return _project(organization, workspace, "Neighbour")


def _media(project, payload=BIG):
    with patch(PUT):
        ref = parse_media_ref(offload_media(_uri(payload), project))
    return ObserveMedia.no_workspace_objects.get(id=ref["id"])


def _live(project):
    return ObserveMedia.no_workspace_objects.filter(project=project, deleted=False)


def _run_purges_inline():
    """The enqueue runs the purge at once, as the worker would."""
    return patch(
        ENQUEUE, side_effect=lambda project_id: purge_project_media(project_id)
    )


# ---- turning on PII redaction ---------------------------------------------


@pytest.mark.parametrize("mode", ["hide_io", "mask_pii"])
def test_turning_on_pii_redaction_purges_the_projects_objects(
    auth_client, project, other, mode, django_capture_on_commit_callbacks
):
    first, second = _media(project), _media(project, BIG + b"b")
    neighbour = _media(other, BIG + b"n")
    with patch(DELETE) as delete, _run_purges_inline():
        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(
                "/tracer/project/update_project_name/",
                {
                    "project_id": str(project.id),
                    "name": project.name,
                    "pii_redaction_enabled": True,
                    "pii_redaction_mode": mode,
                },
                format="json",
            )
    assert response.status_code == 200, response.data
    removed = sorted(call.args[0] for call in delete.call_args_list)
    assert removed == sorted([first.storage_key, second.storage_key])
    assert not _live(project).exists()
    # Another project's objects are untouched.
    assert neighbour.storage_key not in removed
    assert _live(other).count() == 1


def test_a_metadata_save_that_turns_on_pii_redaction_enqueues_the_purge(
    project, django_capture_on_commit_callbacks
):
    _media(project)
    with patch(ENQUEUE) as enqueue:
        with django_capture_on_commit_callbacks(execute=True):
            project.metadata = {
                **project.metadata,
                "pii_redaction_enabled": True,
                "pii_redaction_mode": "hide_io",
            }
            project.save()
    enqueue.assert_called_once_with(str(project.id))


def test_no_purge_is_enqueued_without_redaction_or_without_media(
    project, other, django_capture_on_commit_callbacks
):
    _media(project)
    with patch(ENQUEUE) as enqueue:
        with django_capture_on_commit_callbacks(execute=True):
            project.name = "Renamed"
            project.save()
            # Redacting, but nothing stored.
            other.metadata = {"pii_redaction_enabled": True}
            other.save()
    enqueue.assert_not_called()


def test_a_failed_enqueue_never_breaks_the_settings_update(
    project, django_capture_on_commit_callbacks
):
    _media(project)
    with patch(ENQUEUE, side_effect=RuntimeError("temporal down")):
        with django_capture_on_commit_callbacks(execute=True):
            project.metadata = {"pii_redaction_enabled": True}
            project.save()
    project.refresh_from_db()
    assert project.metadata == {"pii_redaction_enabled": True}


# ---- the purge itself -------------------------------------------------------


def test_a_rerun_of_the_purge_is_a_no_op(project):
    _media(project)
    project.metadata = {"pii_redaction_enabled": True, "pii_redaction_mode": "hide_io"}
    Project.objects.filter(pk=project.pk).update(metadata=project.metadata)
    with patch(DELETE) as delete:
        first = purge_project_media(str(project.id))
        again = purge_project_media(str(project.id))
    assert first == {"purged": 1, "failed": 0}
    assert again == {"purged": 0, "failed": 0}
    assert delete.call_count == 1


def test_the_purge_is_chunked_and_resumes_after_a_storage_failure(project):
    medias = [_media(project, BIG + bytes([65 + i])) for i in range(5)]
    Project.objects.filter(pk=project.pk).update(
        metadata={"pii_redaction_enabled": True}
    )
    failing = medias[2].storage_key

    def flaky(key):
        if key == failing:
            raise RuntimeError("storage down")

    with patch(DELETE, side_effect=flaky):
        result = purge_project_media(str(project.id), batch_size=2)
    assert result == {"purged": 4, "failed": 1}
    # The row whose object could not be removed stays for the retry.
    assert list(_live(project).values_list("storage_key", flat=True)) == [failing]
    with patch(DELETE) as delete:
        assert purge_project_media(str(project.id), batch_size=2) == {
            "purged": 1,
            "failed": 0,
        }
    delete.assert_called_once_with(failing)
    assert not _live(project).exists()


def test_the_purge_does_nothing_once_redaction_is_off_again(project):
    _media(project)
    with patch(DELETE) as delete:
        assert purge_project_media(str(project.id)) == {"purged": 0, "failed": 0}
    delete.assert_not_called()
    assert _live(project).count() == 1


def test_the_purge_activity_raises_on_a_failure_so_it_is_retried(project):
    from tracer.tasks.media_purge import purge_observe_media

    _media(project)
    Project.objects.filter(pk=project.pk).update(
        metadata={"pii_redaction_enabled": True}
    )
    with patch(DELETE, side_effect=RuntimeError("storage down")):
        with pytest.raises(RuntimeError):
            purge_observe_media._original_func(str(project.id))
    with patch(DELETE):
        assert purge_observe_media._original_func(str(project.id)) == {
            "purged": 1,
            "failed": 0,
        }


def test_the_purge_logs_counts_only(project):
    media = _media(project)
    Project.objects.filter(pk=project.pk).update(
        metadata={"pii_redaction_enabled": True}
    )
    with (
        patch(DELETE),
        patch("tracer.utils.media_offload.logger") as log,
    ):
        purge_project_media(str(project.id))
    logged = repr(log.mock_calls)
    assert "observe_media_purged" in logged
    assert media.storage_key not in logged
    assert media.sha256 not in logged
    assert "data:" not in logged


# ---- project hard delete ----------------------------------------------------


def test_a_project_hard_delete_removes_its_objects_only(
    project, other, django_capture_on_commit_callbacks
):
    media = _media(project)
    neighbour = _media(other, BIG + b"n")
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=True):
            Project.all_objects.filter(pk=project.pk).delete()
    removed = [call.args[0] for call in delete.call_args_list]
    assert removed == [media.storage_key]
    assert neighbour.storage_key not in removed
    assert not ObserveMedia.all_objects.filter(project_id=project.pk).exists()
    assert _live(other).count() == 1


def test_a_hard_delete_after_a_failed_soft_delete_removal_removes_the_objects(
    project, django_capture_on_commit_callbacks
):
    media = _media(project)
    with (
        patch(DELETE, side_effect=RuntimeError("storage down")),
        patch("tracer.services.project_deletion.publish_project_invalidation"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            soft_delete_projects(Project.objects.filter(pk=project.pk), "observe")
    # The soft delete marked the row, but its object is still stored.
    assert ObserveMedia.all_objects.get(pk=media.pk).deleted is True
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=True):
            Project.all_objects.filter(pk=project.pk).delete()
    delete.assert_called_once_with(media.storage_key)


# ---- review follow-ups ------------------------------------------------------


def test_an_ingest_holding_a_stale_project_stores_nothing_once_redaction_is_on(
    project,
):
    # The ingest loaded the project before redaction was turned on.
    Project.objects.filter(pk=project.pk).update(
        metadata={"media_offload_enabled": True, "pii_redaction_enabled": True}
    )
    uri = _uri()
    with patch(PUT) as put:
        assert offload_media(uri, project) == uri
    put.assert_not_called()
    assert not ObserveMedia.all_objects.filter(project=project).exists()


def test_a_whole_failing_batch_stops_the_purge_for_the_retry(project):
    for i in range(5):
        _media(project, BIG + bytes([65 + i]))
    Project.objects.filter(pk=project.pk).update(
        metadata={"pii_redaction_enabled": True}
    )
    with patch(DELETE, side_effect=RuntimeError("storage down")) as delete:
        assert purge_project_media(str(project.id), batch_size=2) == {
            "purged": 0,
            "failed": 2,
        }
    assert delete.call_count == 2
    assert _live(project).count() == 5
