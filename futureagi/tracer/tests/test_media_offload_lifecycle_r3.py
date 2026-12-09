# ruff: noqa: F811 -- pytest fixtures come from test_media_offload_lifecycle_r2
"""Media offload lifecycle, round 3: the prefix sweep never deletes an object
whose row may be about to commit, and pages its listing and its row lookups."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.models.project import Project
from tracer.tests.test_media_offload_lifecycle_r2 import (  # noqa: F401
    BIG,
    _media,
    _project,
    project,
)
from tracer.utils.media_offload import sweep_media_prefix

pytestmark = pytest.mark.django_db

STORAGE = "tfc.utils.storage_client.get_storage_client"
BUCKET = "tracer.utils.media_offload._media_bucket"


def _obj(name, age=None):
    modified = None if age is None else datetime.now(UTC) - age
    return SimpleNamespace(object_name=name, last_modified=modified)


def _client(objects):
    client = MagicMock()
    client.list_objects.return_value = iter(objects)
    client.remove_objects.side_effect = lambda bucket, items: iter(())
    return client


def _removed(client):
    return [
        d.name if hasattr(d, "name") else d
        for call in client.remove_objects.call_args_list
        for d in call.args[1]
    ]


def _sweep(client, prefix):
    with patch(STORAGE, return_value=client), patch(BUCKET, return_value="b"):
        return sweep_media_prefix(prefix)


def _prefix(project):
    return _media(project).storage_key.rsplit("/", 1)[0] + "/"


def test_an_object_uploaded_during_the_sweep_survives_for_a_live_project(project):
    prefix = _prefix(project)
    in_flight = prefix + "a" * 64 + ".png"  # put, its row not yet committed
    old_orphan = prefix + "b" * 64 + ".png"
    client = _client(
        [_obj(in_flight, timedelta(seconds=2)), _obj(old_orphan, timedelta(hours=2))]
    )

    result = _sweep(client, prefix)

    assert _removed(client) == [old_orphan]
    assert result["skipped"] == 1 and result["removed"] == 1


def test_a_recent_object_is_swept_once_the_project_is_gone(project):
    prefix = _prefix(project)
    recent = prefix + "c" * 64 + ".png"
    Project.all_objects.filter(pk=project.pk).delete()
    client = _client([_obj(recent, timedelta(seconds=2))])

    result = _sweep(client, prefix)

    assert _removed(client) == [recent]
    assert result["skipped"] == 0


def test_a_row_committed_during_the_sweep_keeps_its_object(project):
    kept = _media(project)
    prefix = kept.storage_key.rsplit("/", 1)[0] + "/"
    client = _client([_obj(kept.storage_key, timedelta(hours=3))])

    result = _sweep(client, prefix)

    assert _removed(client) == []
    assert result["kept"] == 1


def test_the_listing_and_the_removals_are_paged(project):
    prefix = _prefix(project)
    names = [prefix + f"{i:064x}.png" for i in range(2500)]
    client = _client([_obj(n, timedelta(hours=2)) for n in names])

    result = _sweep(client, prefix)

    batches = [len(call.args[1]) for call in client.remove_objects.call_args_list]
    assert batches and max(batches) <= 1000
    assert sorted(_removed(client)) == sorted(names)
    assert result["removed"] == 2500


def test_the_row_lookup_is_chunked(project):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    prefix = _prefix(project)
    names = [prefix + f"{i:064x}.png" for i in range(2200)]
    client = _client([_obj(n, timedelta(hours=2)) for n in names])
    with CaptureQueriesContext(connection) as queries:
        _sweep(client, prefix)
    lookups = [
        q
        for q in queries.captured_queries
        if "observe_media" in q["sql"].lower()
        and "storage_key" in q["sql"]
        and " IN " in q["sql"]
    ]
    assert len(lookups) >= 3
    assert all(q["sql"].count("observe-media/") <= 1000 * 2 for q in lookups)


def test_the_sweep_task_retries_while_objects_are_still_in_the_grace_period(project):
    from tracer.tasks.media_purge import sweep_observe_media_prefix

    with patch(
        "tracer.utils.media_offload.sweep_media_prefix",
        return_value={"removed": 0, "failed": 0, "kept": 0, "skipped": 1},
    ):
        with pytest.raises(RuntimeError):
            sweep_observe_media_prefix(
                "observe-media/" + "a" * 36 + "/" + "b" * 36 + "/"
            )
