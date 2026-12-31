"""Each part of a checker result is at most `MAX_PART` bytes, as a file or as text."""

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from omega_hub.api import checker_views
from omega_hub.body_limit import CHECKER_RESULT_LIMIT
from omega_hub.models import CheckJob, Submission
from omega_hub.services import checks, storage
from omega_hub.tests.helpers import (
    build_report,
    checker_client,
    entry_files,
    submit,
    token_client,
)

pytestmark = pytest.mark.django_db

JOB = "7d5f1f0e-2a51-4d3a-9d6f-1f0e2a514d3a"
PARTS = ("report", "bundle", "log", "cast")
# Stands in for the 8 MiB cap, with room for the report of a fixture entry.
CAP = 16 * 1024


@pytest.fixture
def small_cap(monkeypatch):
    monkeypatch.setattr(checker_views, "MAX_PART", CAP)


@pytest.fixture
def received(monkeypatch):
    """The parts of each result that got past the view."""
    calls = []

    def result(job_id, checker_id, **parts):
        calls.append(parts)
        return {"status": "passed"}

    monkeypatch.setattr(checks, "result", result)
    return calls


def send(parts, body_format="multipart", job=JOB):
    return checker_client().post(
        f"/omega-hub/internal/checker/jobs/{job}/result", parts, format=body_format
    )


def assert_too_large(response, name):
    assert response.status_code == 400, response.content
    assert response.json() == {
        "error": {
            "code": "OMEGA_HUB_REPORT_INVALID",
            "message": f"{name} is too large",
            "fix": "Send an omega-hub-check-report/v1 document.",
        }
    }


def test_the_cap_is_8_mib_and_four_full_parts_fit_the_route():
    assert checker_views.MAX_PART == 8 * 1024 * 1024
    assert len(PARTS) * checker_views.MAX_PART < CHECKER_RESULT_LIMIT


@pytest.mark.parametrize("body_format", ["multipart", "json"])
@pytest.mark.parametrize("name", PARTS)
def test_text_one_byte_over_the_cap_is_refused(small_cap, received, name, body_format):
    # As a report this is not JSON either: the answer shows its size was checked first.
    response = send({"report": "{}", name: "x" * (CAP + 1)}, body_format)
    assert_too_large(response, name)
    assert received == []


@pytest.mark.parametrize("body_format", ["multipart", "json"])
@pytest.mark.parametrize("name", PARTS)
def test_the_cap_counts_bytes_and_not_characters(
    small_cap, received, name, body_format
):
    text = "é" * (CAP // 2 + 1)
    assert len(text) <= CAP < len(text.encode("utf-8"))
    assert_too_large(send({"report": "{}", name: text}, body_format), name)
    assert received == []


@pytest.mark.parametrize("name", PARTS)
def test_a_file_one_byte_over_the_cap_gets_the_same_answer(small_cap, received, name):
    upload = SimpleUploadedFile(name, b"x" * (CAP + 1))
    assert_too_large(send({"report": "{}", name: upload}), name)
    assert received == []


@pytest.mark.parametrize("sent_as", ["multipart", "json", "files"])
def test_four_parts_of_exactly_the_cap_are_accepted(small_cap, received, sent_as):
    texts = {
        "report": '{"outcome": "in_review"}'.ljust(CAP),
        "bundle": "b" * CAP,
        "log": "l" * CAP,
        "cast": "é" * (CAP // 2),
    }
    raw = {name: text.encode("utf-8") for name, text in texts.items()}
    assert {len(data) for data in raw.values()} == {CAP}
    if sent_as == "files":
        response = send({name: SimpleUploadedFile(name, raw[name]) for name in PARTS})
    else:
        response = send(texts, sent_as)
    assert response.status_code == 200, response.content
    assert received == [{**raw, "report": {"outcome": "in_review"}}]


def test_parts_that_are_absent_or_not_text_stay_none(small_cap, received):
    response = send({"report": "{}", "bundle": None, "log": 7}, "json")
    assert response.status_code == 200, response.content
    assert received == [{"report": {}, "bundle": None, "log": None, "cast": None}]


def test_one_part_over_8_mib_is_refused_in_a_body_the_route_accepts(settings, received):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = CHECKER_RESULT_LIMIT
    log = "x" * (checker_views.MAX_PART + 1)
    response = send({"report": "{}", "bundle": "b", "log": log, "cast": "c"})
    sent = int(response.wsgi_request.META["CONTENT_LENGTH"])
    assert checker_views.MAX_PART < sent < CHECKER_RESULT_LIMIT
    assert_too_large(response, "log")
    assert received == []


def test_a_job_whose_result_was_too_large_can_still_report(world, small_cap):
    files = entry_files("first-agent")
    created = submit(token_client(world.token_a), "future-agi", files)
    assert created.status_code == 201, created.content
    claimed = checker_client().post("/omega-hub/internal/checker/claim").json()
    report, _ = build_report(claimed, files, blocks=[("U1-1", "U1")])
    text = json.dumps(report).ljust(CAP)
    assert len(text) == CAP

    assert_too_large(send({"report": text + " "}, job=claimed["job"]), "report")
    job = CheckJob.objects.get(pk=claimed["job"])
    assert (job.status, job.log_key, job.cast_key) == ("running", "", "")
    assert Submission.objects.get().status == "checking"

    parts = {"report": text, "log": "l" * CAP, "cast": "c" * CAP}
    response = send(parts, job=claimed["job"])
    assert response.status_code == 200, response.content
    job.refresh_from_db()
    assert job.status == "failed"
    assert storage.read_bytes(job.log_key) == b"l" * CAP
    assert storage.read_bytes(job.cast_key) == b"c" * CAP
    assert Submission.objects.get().status == "checks_failed"
