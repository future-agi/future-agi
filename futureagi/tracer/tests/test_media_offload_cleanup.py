"""Media offload: the stored object goes after the soft delete commits, on every
path that deletes rows; media is not served for any PII-redacting project; a
bucket whose policy this process enforced is not re-checked on every upload."""

import base64
from unittest.mock import Mock, patch

import pytest

from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.services.project_deletion import soft_delete_projects
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    offload_media,
    parse_media_ref,
    put_media_object,
)

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
DELETE = "tracer.utils.media_offload.delete_media_object"
SIGN = "tracer.views.observe_media.presign_media_url"
BIG = b"\x89PNG" + b"a" * (DEFAULT_MIN_BYTES + 100)


def _uri(payload=BIG):
    return f"data:image/png;base64,{base64.b64encode(payload).decode()}"


@pytest.fixture(autouse=True)
def fresh_policy_cache(monkeypatch):
    from tracer.services import export_destination

    monkeypatch.setattr(
        export_destination.StorageExportDestination,
        "_policy_enforced_buckets",
        set(),
        raising=False,
    )


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name="Offloading",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={"media_offload_enabled": True},
    )


def _media(project, payload=BIG):
    with patch(PUT):
        ref = parse_media_ref(offload_media(_uri(payload), project))
    return ObserveMedia.no_workspace_objects.get(id=ref["id"])


# ---- soft delete ---------------------------------------------------------


def test_soft_delete_marks_the_row_first_and_removes_the_object_after_commit(
    project, django_capture_on_commit_callbacks
):
    media = _media(project)
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            media.delete()
        # Nothing is removed while the soft delete can still roll back.
        delete.assert_not_called()
        assert ObserveMedia.all_objects.get(pk=media.pk).deleted is True
        for callback in callbacks:
            callback()
    delete.assert_called_once_with(media.storage_key)


def test_a_rolled_back_soft_delete_keeps_the_object(project):
    from django.db import transaction

    media = _media(project)
    with patch(DELETE) as delete:
        try:
            with transaction.atomic():
                media.delete()
                raise RuntimeError("rolled back")
        except RuntimeError:
            pass
    delete.assert_not_called()


def test_deleting_a_projects_media_through_a_queryset_removes_the_objects(
    project, django_capture_on_commit_callbacks
):
    first, second = _media(project), _media(project, BIG + b"b")
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=True):
            ObserveMedia.all_objects.filter(project=project).delete()
    removed = sorted(call.args[0] for call in delete.call_args_list)
    assert removed == sorted([first.storage_key, second.storage_key])


def test_deleting_a_project_removes_its_media_objects(
    project, django_capture_on_commit_callbacks
):
    media = _media(project)
    other = _media(project, BIG + b"c")
    with (
        patch(DELETE) as delete,
        patch("tracer.services.project_deletion.publish_project_invalidation"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            soft_delete_projects(Project.objects.filter(pk=project.pk), "observe")
    removed = sorted(call.args[0] for call in delete.call_args_list)
    assert removed == sorted([media.storage_key, other.storage_key])
    assert not ObserveMedia.no_workspace_objects.filter(project=project).exists()


def test_a_failed_object_removal_never_breaks_a_project_deletion(
    project, django_capture_on_commit_callbacks
):
    _media(project)
    with (
        patch(DELETE, side_effect=RuntimeError("storage down")),
        patch("tracer.services.project_deletion.publish_project_invalidation"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            soft_delete_projects(Project.objects.filter(pk=project.pk), "observe")
    assert Project.all_objects.get(pk=project.pk).deleted is True


# ---- serving -------------------------------------------------------------


@pytest.mark.parametrize("mode", ["mask", "hide_io", None])
def test_media_is_not_served_for_any_pii_redacting_project(auth_client, project, mode):
    media = _media(project)
    metadata = {"media_offload_enabled": True, "pii_redaction_enabled": True}
    if mode:
        metadata["pii_redaction_mode"] = mode
    project.metadata = metadata
    project.save()
    with patch(SIGN) as sign:
        response = auth_client.get(f"/tracer/observe-media/{media.id}/url/")
    assert response.status_code == 404
    sign.assert_not_called()


def test_media_is_served_when_pii_redaction_is_off(auth_client, project):
    media = _media(project)
    project.metadata = {"media_offload_enabled": True, "pii_redaction_enabled": False}
    project.save()
    with patch(SIGN, return_value="https://storage.example/u"):
        response = auth_client.get(f"/tracer/observe-media/{media.id}/url/")
    assert response.status_code == 200


# ---- bucket policy round trips -------------------------------------------


def test_a_bucket_whose_policy_was_enforced_is_not_checked_again(settings):
    settings.STORAGE_BACKEND = "minio"
    settings.UPLOAD_BUCKET_NAME = "content"
    client = Mock()
    client.bucket_exists.return_value = False
    with patch("tfc.utils.storage_client.get_storage_client", return_value=client):
        put_media_object("observe-media/o/p/a.png", BIG, "image/png")
        round_trips = [c[0] for c in client.mock_calls]
        put_media_object("observe-media/o/p/b.png", BIG, "image/png")
    later = [c[0] for c in client.mock_calls][len(round_trips) :]
    assert round_trips.count("set_bucket_policy") == 1
    assert later == ["put_object"]


def test_a_bucket_that_could_not_be_enforced_is_checked_again(settings):
    settings.STORAGE_BACKEND = "minio"
    client = Mock()
    client.bucket_exists.return_value = False
    client.set_bucket_policy.side_effect = RuntimeError("policy unavailable")
    with patch("tfc.utils.storage_client.get_storage_client", return_value=client):
        for name in ("a", "b"):
            with pytest.raises(ValueError):
                put_media_object(f"observe-media/o/p/{name}.png", BIG, "image/png")
    assert client.set_bucket_policy.call_count == 2
    client.put_object.assert_not_called()


# ---- a key reused by a re-ingest -------------------------------------------


def test_a_hard_delete_of_an_already_soft_deleted_row_removes_its_key_again(
    project, django_capture_on_commit_callbacks
):
    media = _media(project)
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=True):
            media.delete()
        assert delete.call_count == 1
        with django_capture_on_commit_callbacks(execute=True):
            ObserveMedia.all_objects.filter(pk=media.pk).delete()
    # The soft delete's removal is best effort: the hard delete removes the
    # key again (a no-op for an object already gone).
    assert [call.args[0] for call in delete.call_args_list] == [media.storage_key] * 2


def test_an_object_a_live_row_uses_again_is_kept(
    project, django_capture_on_commit_callbacks
):
    old = _media(project)
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            old.delete()
            # The same content is ingested again before the removal runs: a new
            # row, the same key.
            fresh = _media(project)
        assert fresh.pk != old.pk and fresh.storage_key == old.storage_key
        for callback in callbacks:
            callback()
    delete.assert_not_called()


def test_a_hard_delete_of_an_old_row_keeps_the_object_of_the_live_one(
    project, django_capture_on_commit_callbacks
):
    old = _media(project)
    ObserveMedia.all_objects.filter(pk=old.pk).update(deleted=True)
    fresh = _media(project)
    assert fresh.storage_key == old.storage_key
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=True):
            ObserveMedia.all_objects.filter(pk=old.pk).delete()
    delete.assert_not_called()


def test_the_object_is_removed_when_no_live_row_uses_its_key(
    project, django_capture_on_commit_callbacks
):
    old = _media(project)
    with patch(DELETE) as delete:
        with django_capture_on_commit_callbacks(execute=True):
            old.delete()
    delete.assert_called_once_with(old.storage_key)


@pytest.fixture(autouse=True)
def object_storage_backend(settings):
    """Offload needs S3 or MinIO storage."""
    settings.STORAGE_BACKEND = "minio"
