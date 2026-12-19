"""Unit tests for agent scan log timing and source-fetch visibility."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from django.utils import timezone

from simulate.models import AgentScan
from simulate.services.sandbox_logs import build_scan_sandbox_logs


def test_scan_log_keeps_repo_download_window_and_separates_sandbox_start():
    created_at = timezone.now() - timedelta(minutes=5)
    sandbox_started_at = created_at + timedelta(seconds=31)
    finished_at = sandbox_started_at + timedelta(seconds=9)

    scan: Any = SimpleNamespace(
        id=uuid.uuid4(),
        status=AgentScan.Status.FOUND,
        source={
            "kind": "github",
            "repository": "org/large-repo",
            "commit_sha": "abc123456789",
        },
        report={
            "agents": [{"name": "SupportAgent"}],
            "_diagnostics": {
                "sandbox_id": "sbx-scan-1",
                "started_at": sandbox_started_at.isoformat(),
                "finished_at": finished_at.isoformat(),
                "exit_code": 0,
            },
        },
        failure={},
        created_at=created_at,
        started_at=created_at,
        finished_at=finished_at,
        host="e2b",
    )

    payload = build_scan_sandbox_logs(scan)
    steps_by_id = {step["id"]: step for step in payload["steps"]}

    assert payload["total_duration_ms"] == 40_000
    assert list(steps_by_id)[:2] == ["fetch-source", "start-sandbox"]
    assert steps_by_id["fetch-source"]["start_ms"] == 0
    assert steps_by_id["fetch-source"]["duration_ms"] == 31_000
    assert steps_by_id["start-sandbox"]["start_ms"] == 31_000
    assert steps_by_id["start-sandbox"]["entries"][0]["ts_ms"] == 31_000
    assert steps_by_id["read-code"]["duration_ms"] == 9_000


def test_live_scan_log_shows_fetching_source_before_sandbox_starts():
    created_at = timezone.now() - timedelta(minutes=5)
    scan: Any = SimpleNamespace(
        id=uuid.uuid4(),
        status=AgentScan.Status.RUNNING,
        source={"kind": "github", "repository": "org/large-repo"},
        report={},
        failure={},
        created_at=created_at,
        started_at=created_at,
        finished_at=None,
        host="e2b",
    )

    payload = build_scan_sandbox_logs(scan)
    steps_by_id = {step["id"]: step for step in payload["steps"]}

    assert "fetch-source" in steps_by_id
    assert steps_by_id["fetch-source"]["status"] == "running"
    assert (
        steps_by_id["fetch-source"]["entries"][0]["message"]
        == "Fetching org/large-repo"
    )
    assert "start-sandbox" not in steps_by_id
