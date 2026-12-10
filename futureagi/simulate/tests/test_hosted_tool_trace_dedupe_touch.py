import io
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.services import hosted_harness_ingestion

_DIGEST = "a" * 64


class _Chain:
    """Stands in for a queryset manager whose chained calls all return it."""

    def __init__(self, result):
        self._result = result

    def select_for_update(self):
        return self

    def select_related(self, *_):
        return self

    def get(self, **_):
        return self._result


@pytest.fixture
def stub_upload(monkeypatch):
    job = SimpleNamespace(artifact_level="traces")
    attempt = SimpleNamespace(id="attempt-id", job_id="job-id", job=job)
    monkeypatch.setattr(
        hosted_harness_ingestion.HostedHarnessAttempt.no_workspace_objects,
        "select_for_update",
        lambda: _Chain(attempt),
    )
    monkeypatch.setattr(
        hosted_harness_ingestion.HostedHarnessJob.no_workspace_objects,
        "select_for_update",
        lambda: _Chain(job),
    )
    monkeypatch.setattr(
        hosted_harness_ingestion, "_assert_current_attempt", lambda _: None
    )
    monkeypatch.setattr(
        hosted_harness_ingestion.transaction, "atomic", lambda: nullcontext()
    )
    return attempt


def _install_rows(monkeypatch, existing):
    rows = MagicMock()
    rows.first.return_value = existing
    monkeypatch.setattr(
        hosted_harness_ingestion.HostedHarnessArtifact.no_workspace_objects,
        "filter",
        MagicMock(return_value=rows),
    )
    return rows


def _upload(attempt, kind):
    return hosted_harness_ingestion.ingest_artifact(
        attempt,
        digest=_DIGEST,
        kind=kind,
        size=3,
        content_type="application/json",
        scenario_key="s",
        stream=io.BytesIO(b"abc"),
    )


def test_identical_tool_trace_reupload_bumps_updated_at(stub_upload, monkeypatch):
    existing = SimpleNamespace(id="row-1", size=3, kind="tool_trace")
    rows = _install_rows(monkeypatch, existing)

    artifact, created = _upload(stub_upload, "tool_trace")

    assert artifact is existing
    assert created is False
    rows.update.assert_called_once()
    assert "updated_at" in rows.update.call_args.kwargs


def test_identical_non_trace_reupload_is_left_untouched(stub_upload, monkeypatch):
    existing = SimpleNamespace(id="row-2", size=3, kind="transcript")
    rows = _install_rows(monkeypatch, existing)

    _, created = _upload(stub_upload, "transcript")

    assert created is False
    rows.update.assert_not_called()
