import uuid
from types import SimpleNamespace

import pytest

from simulate.models import HostedHarnessJob
from simulate.services import harness_build_retry
from simulate.services.harness_build_retry import _require_retryable_job, retryable
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _fetched_ref_kind


def _failed_build(failure, *, source=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        environment_id=None,
        schema_version="futureagi.harness-job.v1",
        state=HostedHarnessJob.State.FAILED,
        deleted=False,
        cancel_requested_at=None,
        cancel_reason=None,
        current_attempt_number=1,
        failure=failure,
        payload={"source": source or {}, "metadata": {}},
    )


@pytest.mark.parametrize(
    "code",
    ["github_repository_invalid", "github_ref_invalid", "github_commit_mismatch"],
)
def test_frozen_source_codes_are_not_retryable(monkeypatch, code):
    monkeypatch.setattr(
        harness_build_retry, "parked_build_attempt_stopping", lambda _job: False
    )
    job = _failed_build(
        {"code": code, "retryable": False},
        source={"kind": "github", "repository": "acme/agent", "ref": "main"},
    )
    assert retryable(job) is False
    with pytest.raises(HostedHarnessError) as exc_info:
        _require_retryable_job(job)
    assert exc_info.value.code == "build_retry_not_retryable"
    assert exc_info.value.status_code == 409


def test_oversized_archive_on_unpinned_branch_stays_retryable(monkeypatch):
    monkeypatch.setattr(
        harness_build_retry, "parked_build_attempt_stopping", lambda _job: False
    )
    job = _failed_build(
        {
            "code": "source_archive_too_large",
            "retryable": False,
            "source_ref_kind": "branch",
        },
        source={"kind": "github", "repository": "acme/agent", "ref": "main"},
    )
    assert retryable(job) is True
    _require_retryable_job(job)


def test_oversized_archive_on_pinned_commit_tag_or_upload_is_refused():
    pinned = _failed_build(
        {"code": "source_archive_too_large", "retryable": False},
        source={
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "commit_sha": "a" * 40,
        },
    )
    tag = _failed_build(
        {
            "code": "source_archive_too_large",
            "retryable": False,
            "source_ref_kind": "tag",
        },
        source={"kind": "github", "repository": "acme/agent", "ref": "v1.0.0"},
    )
    upload = _failed_build(
        {"code": "source_archive_too_large", "retryable": False},
        source={"kind": "archive", "archive_artifact_id": "art-1"},
    )
    assert retryable(pinned) is False
    assert retryable(tag) is False
    assert retryable(upload) is False


def test_non_dict_failure_does_not_break_retryable():
    job = _failed_build("unexpected string failure")
    assert retryable(job) is True


def test_fetched_ref_kind_reads_fetch_head(tmp_path):
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "FETCH_HEAD").write_bytes(
        b"1111111111111111111111111111111111111111\t\tbranch 'release' of https://github.com/acme/repo\n"
    )
    assert _fetched_ref_kind(tmp_path, "release", "") == "branch"

    (git_dir / "FETCH_HEAD").write_bytes(
        b"1111111111111111111111111111111111111111\t\ttag 'v1.2' of https://github.com/acme/repo\n"
    )
    assert _fetched_ref_kind(tmp_path, "v1.2", "") == "tag"
    assert _fetched_ref_kind(tmp_path, "v1.2", "a" * 40) == "commit"
    assert _fetched_ref_kind(tmp_path, "HEAD", "") == "branch"
