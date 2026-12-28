"""``retention_report --recording-files``: files that hidden recordings left behind.

While the deletion is off, a call past its days is hidden and its files stay. No job
takes them later. The report shows how many there are and their size, and deletes nothing.
"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from minio.error import S3Error

from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.services import data_retention_enforcement as dre
from ee.usage.tests.test_data_retention_enforcement_db import (
    _make_org_context,
    _make_sim_call_and_snapshot,
)
from ee.usage.tests.test_retention_counts_before_it_deletes import _report
from ee.usage.tests.test_retention_needs_a_known_plan import (
    billing,  # noqa: F401 - a fixture
)
from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

GB = 1_000_000_000


@pytest.fixture(autouse=True)
def _saved_days_hold(billing):  # noqa: F811
    with patch.object(dre, "_days_of_the_cloud_job", return_value={}):
        yield


@pytest.fixture
def storage():
    """Every file has 1.5 GB, unless ``sizes`` holds another answer for its key."""
    client = MagicMock()
    client.sizes = {}

    def stat(_bucket, key):
        answer = client.sizes.get(key.rsplit("/", 1)[-1], 3 * GB // 2)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(size=answer)

    client.stat_object.side_effect = stat
    with (
        patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-uploads"),
        patch("tfc.utils.storage_client.build_storage_client", return_value=client),
    ):
        yield client
    client.remove_object.assert_not_called()
    client.remove_objects.assert_not_called()


def _url(org, call, name: str) -> str:
    return (
        "https://storage.googleapis.com/fi-uploads/alk-sim/recordings/"
        f"{org.pk}/{call.pk}/combined/{name}"
    )


def _company(name: str):
    org, workspace, user = _make_org_context(name)
    OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type="simulation_recordings",
        retention_days=30,
        days_saved_at=timezone.now(),
    )

    def call(age: int, *names: str, hidden: bool = True):
        row, snapshot = _make_sim_call_and_snapshot(
            org, workspace, user, created_at=timezone.now() - timedelta(days=age)
        )
        CallExecutionSnapshot._base_manager.filter(pk=snapshot.pk).delete()
        urls = [_url(org, row, name) for name in names] + [None, None]
        CallExecution._base_manager.filter(pk=row.pk).update(
            recording_url=urls[0], stereo_recording_url=urls[1], deleted=hidden
        )
        return row

    return org, call


def _files(org) -> dict:
    found = [
        line
        for line in map(json.loads, _report("--json", "--recording-files").splitlines())
        if line.get("data") == "hidden_recording_files"
        and line["organization_id"] == str(org.pk)
    ]
    assert len(found) <= 1
    return found[0] if found else {}


def _is(**numbers) -> dict:
    return {
        "data": "hidden_recording_files",
        "days": 30,
        "files": 0,
        "size_bytes": 0,
        "unread": 0,
        "still_used": 0,
        "unproven": 0,
        "not_ours": 0,
        **numbers,
    }


def _without_org(line: dict) -> dict:
    return {key: value for key, value in line.items() if key != "organization_id"}


def _missing(code: str) -> S3Error:
    return S3Error(MagicMock(), code, code, "r", "r", "h")


@pytest.mark.parametrize("switch", [None, True])
def test_it_counts_the_files_of_hidden_recordings_past_the_days(
    storage, settings, switch
):
    settings.RETENTION_DELETES_DATA = switch
    org, call = _company("files")
    call(400, "a.wav", "a-stereo.wav")
    call(40, "b.wav")
    call(10, "young.wav")
    call(400, "shown.wav", hidden=False)
    before = list(CallExecution._base_manager.order_by("pk").values())

    assert _without_org(_files(org)) == _is(files=3, size_bytes=9 * GB // 2)

    text = _report("--recording-files")
    assert "3 files, 4.500 GB." in text and "AT LEAST 3 files" not in text
    assert list(CallExecution._base_manager.order_by("pk").values()) == before


def test_each_organization_has_its_own_line(storage):
    first, call = _company("first")
    call(400, "a.wav")
    second, call = _company("second")
    call(400, "b.wav", "c.wav")
    third, call = _company("nothing hidden")
    call(400, "d.wav", hidden=False)

    assert _files(first)["files"] == 1
    assert _files(second)["files"] == 2
    assert _files(third) == {}


@pytest.mark.parametrize("by", ["call", "snapshot"])
def test_a_file_that_a_shown_record_uses_is_not_among_them(storage, by):
    org, call = _company("shared")
    hidden = call(400, "a.wav", "b.wav")
    other = call(5, "own.wav", hidden=False)
    shared = _url(org, hidden, "a.wav")
    if by == "call":
        CallExecution._base_manager.filter(pk=other.pk).update(
            stereo_recording_url=shared
        )
    else:
        CallExecutionSnapshot.objects.create(
            call_execution_id=other.pk, rerun_type="eval_only", recording_url=shared
        )

    assert _without_org(_files(org)) == _is(
        files=1, size_bytes=3 * GB // 2, still_used=1
    )


def test_a_file_counts_once_and_a_hidden_snapshot_counts_too(storage):
    org, call = _company("twice")
    row = call(400, "a.wav", "a.wav")
    for name in ("a.wav", "older.wav"):
        snapshot = CallExecutionSnapshot.objects.create(
            call_execution_id=row.pk,
            rerun_type="eval_only",
            recording_url=_url(org, row, name),
        )
        CallExecutionSnapshot._base_manager.filter(pk=snapshot.pk).update(
            created_at=timezone.now() - timedelta(days=300), deleted=True
        )

    assert _files(org)["files"] == 2


def test_what_is_not_ours_is_not_asked_for(storage):
    org, call = _company("elsewhere")
    row = call(400, "a.wav")
    CallExecution._base_manager.filter(pk=row.pk).update(
        recording_url="https://provider.example/recording.wav",
        stereo_recording_url=_url(_make_org_context("other")[0], row, "a.wav"),
    )

    assert _without_org(_files(org)) == _is(unproven=1, not_ours=1)
    storage.stat_object.assert_not_called()


def _with_four_tracks(org, call_id) -> dict:
    """What is saved about a call whose recording came in four files."""
    urls = {
        kind: _url(org, SimpleNamespace(pk=call_id), f"{kind}.wav")
        for kind in ("combined", "stereo", "assistant", "customer")
    }
    return {
        "recording_url": urls["combined"],
        "stereo_recording_url": urls["stereo"],
        "call_metadata": {
            "alk_recording_artifacts": {
                kind: {
                    "object_key": url.split("/fi-uploads/", 1)[1],
                    "recording_url": url,
                }
                for kind, url in urls.items()
            }
        },
    }


def _with_provider_tracks(org, call_id) -> dict:
    saved = _with_four_tracks(org, call_id)
    recording = {
        kind: entry["recording_url"]
        for kind, entry in saved.pop("call_metadata")["alk_recording_artifacts"].items()
    }
    return {**saved, "provider_call_data": {"vapi": {"recording": recording}}}


def _with_nested_provider_tracks(org, call_id) -> dict:
    """The shape in which Vapi sends them."""
    saved = _with_provider_tracks(org, call_id)
    recording = saved["provider_call_data"]["vapi"]["recording"]
    artifact = {
        "recording": {
            "stereoUrl": recording["stereo"],
            "mono": {
                "combinedUrl": recording["combined"],
                "customerUrl": recording["customer"],
                "assistantUrl": recording["assistant"],
                "seconds": 12,
            },
            "note": "no address",
        }
    }
    return {**saved, "provider_call_data": {"vapi": {"artifact": artifact}}}


def _with_nested_tracks_beside(org, call_id) -> dict:
    saved = _with_nested_provider_tracks(org, call_id)
    vapi = saved["provider_call_data"]["vapi"]
    return {
        **saved,
        "provider_call_data": {"vapi": {"id": "x", **vapi["artifact"]}},
    }


def _with_hosted_tracks(org, _call_id) -> dict:
    """A run that we host keeps its files under the organization and the job."""
    artifacts = {
        f"recording_{kind}": {
            "sha256": "0",
            "object_key": f"alk-harness/{org.pk}/job/{kind}.wav",
            "content_type": "audio/wav",
        }
        for kind in ("combined", "stereo", "assistant", "customer")
    }
    urls = {
        kind: f"https://storage.googleapis.com/fi-uploads/{artifact['object_key']}"
        for kind, artifact in artifacts.items()
    }
    artifacts["transcript"] = {"object_key": f"alk-harness/{org.pk}/job/transcript"}
    return {
        "recording_url": urls["recording_combined"],
        "stereo_recording_url": urls["recording_stereo"],
        "call_metadata": {"hosted_harness_artifacts": artifacts},
    }


@pytest.mark.parametrize(
    "saved",
    [
        _with_four_tracks,
        _with_provider_tracks,
        _with_nested_provider_tracks,
        _with_nested_tracks_beside,
        _with_hosted_tracks,
    ],
)
def test_the_separate_tracks_of_a_call_count_too(storage, saved):
    org, call = _company("tracks")
    row = call(400)
    calls = CallExecution._base_manager
    calls.filter(pk=row.pk).update(**saved(org, row.pk))

    assert _without_org(_files(org)) == _is(files=4, size_bytes=6 * GB)

    # A job took the two that the call shows, and emptied their addresses.
    calls.filter(pk=row.pk).update(recording_url="", stereo_recording_url="")
    storage.sizes = {
        "combined.wav": _missing("NoSuchKey"),
        "stereo.wav": _missing("NoSuchKey"),
    }
    assert _without_org(_files(org)) == _is(files=2, size_bytes=3 * GB)

    # A call that is shown has the same files.
    other = call(5, hidden=False)
    calls.filter(pk=other.pk).update(**saved(org, row.pk))
    assert _without_org(_files(org)) == _is(still_used=4)


@pytest.mark.parametrize(
    "stored",
    [
        {"provider_call_data": ["odd"], "call_metadata": ["odd"]},
        {"provider_call_data": {"vapi": {"recording": {"mono": None, "urls": [{}]}}}},
        {"provider_call_data": {"vapi": "x"}, "call_metadata": {}},
        {"call_metadata": {"hosted_harness_artifacts": ["odd"]}},
        {"call_metadata": {"hosted_harness_artifacts": {"recording_stereo": "odd"}}},
        {
            "call_metadata": {
                "hosted_harness_artifacts": {"recording_stereo": {"object_key": {}}}
            }
        },
    ],
)
@pytest.mark.parametrize("hidden", [True, False])
def test_odd_data_of_one_call_does_not_stop_the_count(storage, stored, hidden):
    org, call = _company("odd")
    call(400, "a.wav")
    CallExecution._base_manager.filter(pk=call(400, hidden=hidden).pk).update(**stored)

    assert _without_org(_files(org)) == _is(files=1, size_bytes=3 * GB // 2)


@pytest.mark.parametrize(
    ("key", "is_counted"),
    [
        ("call-recordings/{project}/vapi/{call}/stereo.mp3", True),
        ("call-recordings/{call}/0b0f.mp3", True),
        ("call-recordings/{org}/{call}/0b0f.mp3", True),
        ("call-recordings/unknown-project/vapi/{call}/stereo.mp3", False),
        ("call-recordings/{project}/vapi/another-call/stereo.mp3", False),
        ("call-recordings/{project_of_another}/vapi/{call}/stereo.mp3", False),
    ],
)
def test_a_file_in_our_storage_is_counted_or_said(storage, key, is_counted):
    org, call = _company("names")
    row = call(400)

    def project(owner):
        return Project.objects.create(
            name="Calls",
            organization=owner,
            model_type="GenerativeLLM",
            trace_type="observe",
        ).pk

    key = key.format(
        org=org.pk,
        call=row.pk,
        project=project(org),
        project_of_another=project(_make_org_context("another")[0]),
    )
    CallExecution._base_manager.filter(pk=row.pk).update(
        recording_url=f"https://storage.googleapis.com/fi-uploads/{key}"
    )

    text = _report("--recording-files")
    if is_counted:
        assert _without_org(_files(org)) == _is(files=1, size_bytes=3 * GB // 2)
        assert "AT LEAST" not in text.splitlines()[-1]
    else:
        assert _without_org(_files(org)) == _is(unproven=1)
        assert "AT LEAST 0 files, 0.000 GB. The names of 1 more" in text


def test_a_file_that_is_gone_is_none_and_one_without_an_answer_is_said(storage):
    org, call = _company("answers")
    call(400, "a.wav", "gone.wav")
    call(400, "refused.wav")
    storage.sizes = {
        "gone.wav": _missing("NoSuchKey"),
        "refused.wav": _missing("AccessDenied"),
    }

    assert _without_org(_files(org)) == _is(files=1, size_bytes=3 * GB // 2, unread=1)
    text = _report("--recording-files")
    assert "AT LEAST 1 files, 1.500 GB. The storage did not answer for 1 more." in text


def test_a_storage_that_is_away_is_not_asked_for_every_file(storage):
    org, call = _company("away")
    for number in range(4):
        call(400, f"{number}.wav", f"{number}-stereo.wav")
    storage.stat_object.side_effect = ConnectionError

    assert _without_org(_files(org)) == _is(unread=8)
    assert storage.stat_object.call_count == 3


def test_without_the_option_the_storage_is_not_asked(storage):
    _org, call = _company("plain")
    call(400, "a.wav")

    assert "hidden_recording_files" not in _report("--json")
    storage.stat_object.assert_not_called()
