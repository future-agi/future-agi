"""The scan log's fetch line names an upload in words, not by its stored id."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.utils import timezone

from simulate.models import AgentScan
from simulate.services.sandbox_logs import build_scan_sandbox_logs

UPLOAD_ID = "5b0c7a1e-3f52-4d0e-9a64-2c8f1d7e6b90"


def _fetch_step(source: dict[str, Any], *, fetching: bool = False) -> dict[str, Any]:
    """The "Fetch source" step for a finished scan, or one still fetching."""
    started_at = timezone.now() - timedelta(minutes=5)
    sandbox_started_at = started_at + timedelta(seconds=12)
    finished_at = sandbox_started_at + timedelta(seconds=9)
    report: dict[str, Any] = {}
    if not fetching:
        report = {
            "agents": [{"name": "SupportAgent"}],
            "_diagnostics": {
                "sandbox_id": "sbx-scan-1",
                "started_at": sandbox_started_at.isoformat(),
                "finished_at": finished_at.isoformat(),
                "exit_code": 0,
            },
        }
    status = AgentScan.Status.RUNNING if fetching else AgentScan.Status.FOUND
    scan: Any = SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        source=source,
        report=report,
        failure={},
        created_at=started_at,
        started_at=started_at,
        finished_at=None if fetching else finished_at,
    )

    payload = build_scan_sandbox_logs(scan)
    steps = {step["id"]: step for step in payload["steps"]}
    return steps["fetch-source"]


def _messages(step: dict[str, Any]) -> list[str]:
    return [entry["message"] for entry in step["entries"]]


def test_finished_scan_of_an_upload_says_your_upload():
    step = _fetch_step({"kind": "archive", "archive_artifact_id": UPLOAD_ID})

    assert step["status"] == "done"
    assert _messages(step) == ["Fetched your upload"]
    assert UPLOAD_ID not in str(step)


def test_running_scan_of_an_upload_says_your_upload():
    step = _fetch_step(
        {"kind": "archive", "archive_artifact_id": UPLOAD_ID}, fetching=True
    )

    assert step["status"] == "running"
    assert _messages(step) == ["Fetching your upload"]
    assert UPLOAD_ID not in str(step)


@pytest.mark.parametrize(
    "extra",
    [
        {"repository": "", "commit_sha": "", "ref": ""},
        {"repository": None, "commit_sha": None, "ref": None},
        {"subfolder": "agents/support", "entry": "main.py"},
        {"visibility": "public"},
    ],
)
@pytest.mark.parametrize(
    ("fetching", "expected"),
    [(False, "Fetched your upload"), (True, "Fetching your upload")],
)
def test_other_source_fields_do_not_change_an_uploads_name(extra, fetching, expected):
    source = {"kind": "archive", "archive_artifact_id": UPLOAD_ID, **extra}
    step = _fetch_step(source, fetching=fetching)

    assert _messages(step) == [expected]
    assert UPLOAD_ID not in str(step)


@pytest.mark.parametrize(
    "source",
    [
        {"archive_artifact_id": UPLOAD_ID},
        {"kind": "archive"},
        {"kind": " Archive "},
    ],
    ids=["id-without-kind", "kind-without-id", "kind-with-spaces-and-capital"],
)
def test_either_upload_field_is_enough_to_name_an_upload(source):
    assert _messages(_fetch_step(source)) == ["Fetched your upload"]


@pytest.mark.parametrize(
    "source",
    [
        {"archive_artifact_id": UPLOAD_ID, "repository": "   "},
        {"archive_artifact_id": UPLOAD_ID, "repository": "acme/support"},
        {"kind": "archive", "repository": "acme/support"},
        {
            "kind": "github",
            "archive_artifact_id": UPLOAD_ID,
            "repository": "acme/support",
        },
    ],
    ids=["blank-repository", "id-and-repository", "kind-and-repository", "github-kind"],
)
@pytest.mark.parametrize(
    ("fetching", "expected"),
    [(False, "Fetched your upload"), (True, "Fetching your upload")],
)
def test_an_upload_wins_over_a_repository_and_shows_no_commit(
    source, fetching, expected
):
    step = _fetch_step({**source, "commit_sha": "abc123456789def0"}, fetching=fetching)

    assert _messages(step) == [expected]
    assert UPLOAD_ID not in str(step)


@pytest.mark.parametrize(
    ("commit", "fetching", "expected"),
    [
        ("abc123456789def0", False, "Fetched acme/support (abc123456789)"),
        ("", False, "Fetched acme/support"),
        ("   ", False, "Fetched acme/support"),
        ("abc123456789def0", True, "Fetching acme/support"),
    ],
)
def test_repository_scan_still_names_the_repository(commit, fetching, expected):
    source = {"kind": "github", "repository": "acme/support", "commit_sha": commit}

    assert _messages(_fetch_step(source, fetching=fetching)) == [expected]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ({"kind": "github"}, "Fetched github"),
        ({"ref": "main"}, "Fetched source"),
        ({"kind": "github", "repository": "   "}, "Fetched github"),
        ({"repository": "   "}, "Fetched source"),
        ({"kind": "   ", "repository": "   "}, "Fetched source"),
    ],
    ids=[
        "kind-only",
        "no-name-at-all",
        "blank-repository-with-kind",
        "blank-repository-alone",
        "blank-repository-and-kind",
    ],
)
def test_source_without_a_repository_or_upload_keeps_its_wording(source, expected):
    assert _messages(_fetch_step(source)) == [expected]


def test_blank_upload_id_does_not_hide_the_repository():
    source = {
        "kind": "github",
        "archive_artifact_id": "   ",
        "repository": " acme/support ",
    }

    assert _messages(_fetch_step(source)) == ["Fetched acme/support"]
