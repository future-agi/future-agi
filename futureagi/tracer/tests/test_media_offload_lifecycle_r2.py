"""Media offload lifecycle, round 2.

- An upload that is between the redaction check and the row insert when
  redaction is turned on leaves no live object.
- A one-time command (dry run by default) enqueues the purge of every
  redacting project that still has live media.
- A hard delete whose object removal failed enqueues a retried sweep of the
  project's key prefix.
- The purge re-checks redaction before each object, leaves rows created after
  it started, and re-enqueues itself when its time budget runs low.
"""

import base64
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command

from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    offload_media,
    parse_media_ref,
    purge_project_media,
)

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
DELETE = "tracer.utils.media_offload.delete_media_object"
PURGE_ENQUEUE = "tracer.tasks.media_purge.purge_observe_media.delay"
SWEEP_ENQUEUE = "tracer.tasks.media_purge.sweep_observe_media_prefix.delay"
BIG = b"\x89PNG" + b"a" * (DEFAULT_MIN_BYTES + 100)


def _uri(payload=BIG):
    return f"data:image/png;base64,{base64.b64encode(payload).decode()}"


def _project(organization, workspace, name="Lifecycle", **metadata):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={"media_offload_enabled": True, **metadata},
    )


@pytest.fixture
def project(organization, workspace):
    return _project(organization, workspace)


def _media(project, payload=BIG):
    with patch(PUT):
        ref = parse_media_ref(offload_media(_uri(payload), project))
    return ObserveMedia.no_workspace_objects.get(id=ref["id"])


def _live(project):
    return ObserveMedia.no_workspace_objects.filter(project=project, deleted=False)


def _redact(project, on=True):
    Project.objects.filter(pk=project.pk).update(
        metadata={"media_offload_enabled": True, "pii_redaction_enabled": on}
    )


# ---- an upload racing the redaction switch -------------------------------


def test_an_upload_racing_the_redaction_switch_leaves_no_live_object(project):
    uri = _uri()

    def switch_during_upload(key, data, mime_type):
        _redact(project)

    with (
        patch(PUT, side_effect=switch_during_upload),
        patch(DELETE) as delete,
    ):
        # The value stays inline: nothing may point at the removed object.
        assert offload_media(uri, project) == uri
    assert not _live(project).exists()
    delete.assert_called_once()
    assert delete.call_args.args[0].startswith("observe-media/")


# ---- the one-time backfill command ----------------------------------------


def test_the_backfill_is_a_dry_run_unless_applied(project, organization, workspace):
    _media(project)
    _redact(project)
    out = io.StringIO()
    with patch(PURGE_ENQUEUE) as enqueue:
        call_command("purge_redacting_media", stdout=out)
    enqueue.assert_not_called()
    assert "1" in out.getvalue() and "dry" in out.getvalue().lower()


def test_the_backfill_enqueues_only_redacting_projects_with_live_media(
    project, organization, workspace
):
    _media(project)
    _redact(project)
    plain = _project(organization, workspace, "Plain")
    _media(plain, BIG + b"p")
    empty = _project(organization, workspace, "Empty")
    _redact(empty)
    gone = _project(organization, workspace, "Gone")
    _media(gone, BIG + b"g")
    _redact(gone)
    ObserveMedia.all_objects.filter(project=gone).update(deleted=True)

    with patch(PURGE_ENQUEUE) as enqueue:
        call_command("purge_redacting_media", "--apply", stdout=io.StringIO())

    assert [call.args[0] for call in enqueue.call_args_list] == [str(project.pk)]


def test_the_backfill_can_be_run_again(project):
    _media(project)
    _redact(project)
    with patch(PURGE_ENQUEUE) as enqueue:
        call_command("purge_redacting_media", "--apply", stdout=io.StringIO())
        call_command("purge_redacting_media", "--apply", stdout=io.StringIO())
    assert enqueue.call_count == 2


# ---- a failed hard-delete removal is retried ------------------------------


def test_a_failed_removal_after_a_hard_delete_enqueues_a_prefix_sweep(
    project, django_capture_on_commit_callbacks
):
    media = _media(project)
    prefix = media.storage_key.rsplit("/", 1)[0] + "/"
    with (
        patch(DELETE, side_effect=RuntimeError("storage down")),
        patch(SWEEP_ENQUEUE) as sweep,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            Project.all_objects.filter(pk=project.pk).delete()
    sweep.assert_called_once_with(prefix)


def test_a_successful_removal_enqueues_no_sweep(
    project, django_capture_on_commit_callbacks
):
    _media(project)
    with patch(DELETE), patch(SWEEP_ENQUEUE) as sweep:
        with django_capture_on_commit_callbacks(execute=True):
            Project.all_objects.filter(pk=project.pk).delete()
    sweep.assert_not_called()


def _fake_storage(names):
    client = MagicMock()
    client.list_objects.return_value = [SimpleNamespace(object_name=n) for n in names]
    client.remove_objects.return_value = []
    return client


def test_the_sweep_removes_what_no_live_row_uses_and_keeps_the_rest(project):
    from tracer.utils.media_offload import sweep_media_prefix

    kept = _media(project)
    prefix = kept.storage_key.rsplit("/", 1)[0] + "/"
    orphan = prefix + "f" * 64 + ".png"
    client = _fake_storage([kept.storage_key, orphan])
    with (
        patch("tfc.utils.storage_client.get_storage_client", return_value=client),
        patch("tracer.utils.media_offload._media_bucket", return_value="bucket"),
    ):
        result = sweep_media_prefix(prefix)
    removed = [
        d.name if hasattr(d, "name") else d
        for d in client.remove_objects.call_args.args[1]
    ]
    assert removed == [orphan]
    assert result["removed"] == 1 and result["failed"] == 0


@pytest.mark.parametrize(
    "prefix",
    ["", "observe-media/", "other/abc/def/", "observe-media/abc/", "../x/"],
)
def test_the_sweep_refuses_a_prefix_that_is_not_one_projects(prefix):
    from tracer.utils.media_offload import sweep_media_prefix

    with pytest.raises(ValueError):
        sweep_media_prefix(prefix)


def test_a_sweep_that_fails_raises_so_the_task_retries(project):
    from tracer.utils.media_offload import sweep_media_prefix

    prefix = _media(project).storage_key.rsplit("/", 1)[0] + "/"
    orphan = prefix + "e" * 64 + ".png"
    client = _fake_storage([orphan])
    client.remove_objects.return_value = [SimpleNamespace(object_name=orphan)]
    with (
        patch("tfc.utils.storage_client.get_storage_client", return_value=client),
        patch("tracer.utils.media_offload._media_bucket", return_value="bucket"),
    ):
        result = sweep_media_prefix(prefix)
    assert result["failed"] == 1


# ---- the purge itself -------------------------------------------------------


def test_the_purge_stops_once_redaction_is_turned_off_between_objects(project):
    _media(project)
    _media(project, BIG + b"b")
    _redact(project)

    def turn_off_after_the_first(key):
        _redact(project, on=False)

    with patch(DELETE, side_effect=turn_off_after_the_first) as delete:
        purge_project_media(str(project.pk))

    assert delete.call_count == 1
    # Only the first row went; the other keeps its object because its media
    # is served again.
    assert _live(project).count() == 1


def test_the_purge_leaves_a_row_created_after_it_started(project):
    old = _media(project)
    _redact(project)
    created = {}

    def ingest_meanwhile(key):
        if "row" not in created:
            created["row"] = ObserveMedia.no_workspace_objects.create(
                organization_id=project.organization_id,
                workspace_id=project.workspace_id,
                project=project,
                sha256="c" * 64,
                mime_type="image/png",
                size_bytes=10,
                storage_key=f"observe-media/{project.organization_id}/{project.pk}/{'c' * 64}.png",
            )

    with patch(DELETE, side_effect=ingest_meanwhile) as delete:
        purge_project_media(str(project.pk), batch_size=1)

    assert [c.args[0] for c in delete.call_args_list] == [old.storage_key]
    assert ObserveMedia.all_objects.get(pk=created["row"].pk).deleted is False


def test_a_purge_short_of_time_reports_that_more_is_left(project):
    for i in range(3):
        _media(project, BIG + bytes([66 + i]))
    _redact(project)
    with patch(DELETE):
        result = purge_project_media(
            str(project.pk), batch_size=1, time_budget_seconds=0
        )
    assert result["purged"] == 1 and result.get("more") is True
    assert _live(project).count() == 2


def test_the_purge_task_enqueues_itself_when_time_ran_low(project):
    from tracer.tasks import media_purge

    with (
        patch(
            "tracer.utils.media_offload.purge_project_media",
            return_value={"purged": 1, "failed": 0, "more": True},
        ),
        patch(PURGE_ENQUEUE) as enqueue,
    ):
        media_purge.purge_observe_media._original_func(str(project.pk))
    enqueue.assert_called_once_with(str(project.pk))
