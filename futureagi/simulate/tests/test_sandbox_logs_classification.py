"""Unit tests for sandbox log readiness-check and PostgreSQL log classification.

Covers:
- Readiness check statuses ``pass`` and ``warn`` / ``warning`` from
  ``finding_to_preflight_check`` do not falsely fail with ``error_count: 1``.
- The routine shutdown of PostgreSQL's logical replication launcher classifies
  as ``info``; every other ``LOG:``/``DETAIL:``/``HINT:``/``NOTICE:`` line is
  still read for failures.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import HarnessAgentVersionRuntime
from simulate.services.harness_source_inspection import (
    SourceFinding,
    finding_to_preflight_check,
)
from simulate.services.sandbox_logs import (
    _normalize_level,
    _parse_log_line,
    _parse_process_log_sections,
    _readiness_check_line,
    build_version_preflight_sandbox_logs,
    finalize_steps,
)


def _preflight_logs_for_checks(monkeypatch, checks, *, preflight_status=None):
    started = timezone.now() - timedelta(seconds=12)
    finished = timezone.now()
    status = (
        preflight_status
        if preflight_status is not None
        else HarnessAgentVersionRuntime.PreflightStatus.PASSED
    )
    definition = SimpleNamespace(
        id=uuid4(),
        agent_name="demo-agent",
        organization_id=uuid4(),
        workspace_id=uuid4(),
    )
    runtime = SimpleNamespace(
        id=uuid4(),
        agent_version_id=uuid4(),
        agent_definition=definition,
        agent_definition_id=definition.id,
        organization_id=definition.organization_id,
        workspace_id=definition.workspace_id,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"kind": "github", "repository": "acme/demo-agent"},
        agent_payload={},
        preflight_status=status,
        check_started_at=started,
        preflighted_at=finished,
        preflight_report={
            "checks": checks,
            "reading": {"status": "stored", "message": "Agent contract stored"},
            "_diagnostics": {
                "sandbox_id": "sbx-read-1",
                "started_at": started.isoformat(),
                "finished_at": finished.isoformat(),
                "exit_code": 0
                if status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
                else 1,
                "command_status": "finished",
            },
        },
    )

    class _FakeRuntimeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def select_related(self, *_args, **_kwargs):
            return self

        def defer(self, *_args, **_kwargs):
            return self

        def first(self):
            return runtime

    monkeypatch.setattr(
        HarnessAgentVersionRuntime, "no_workspace_objects", _FakeRuntimeQuery()
    )
    version_stub = SimpleNamespace(
        id=runtime.agent_version_id,
        version_number=1,
        version_name="v1",
        created_at=started,
        agent_definition=definition,
    )
    return build_version_preflight_sandbox_logs(version_stub)


class TestReadinessCheckLineClassification:
    def test_finding_to_preflight_check_pass_maps_to_info(self):
        finding = SourceFinding(
            id="source.entrypoints",
            status="pass",
            reason_code=None,
            attribution=None,
            evidence=(),
            fields={"options": ["agent.py"]},
        )
        check = finding_to_preflight_check(finding)
        stored_check = {
            "id": check["id"],
            "label": check["label"],
            "status": check["status"],
            "missing": check["missing"],
        }

        msg, level = _readiness_check_line(stored_check, {"checks": [stored_check]})

        assert level == "info"
        assert msg == "Check passed: Agent entrypoint"

    @pytest.mark.parametrize("status_token", ["warn", "warning", "WARN"])
    def test_readiness_check_warn_statuses_map_to_warn(self, status_token):
        check = {
            "id": "source.entrypoints",
            "label": "Agent entrypoint",
            "status": status_token,
            "reason_code": "entrypoint_ambiguous",
            "missing": [],
        }

        msg, level = _readiness_check_line(check, {"checks": [check]})

        assert level == "warn"
        assert msg == "Check warning: Agent entrypoint (entrypoint ambiguous)"

    def test_readiness_check_warn_uses_detail_or_legacy_message(self):
        with_detail = {
            "id": "source.entrypoints",
            "label": "Agent entrypoint",
            "status": "warn",
            "detail": "We found more than one way to start your agent: a.py, b.py.",
        }
        msg_detail, level_detail = _readiness_check_line(with_detail, {})
        assert level_detail == "warn"
        assert (
            msg_detail
            == "Check warning: Agent entrypoint. We found more than one way to start your agent: a.py, b.py."
        )

        with_legacy = {
            "id": "custom",
            "status": "warn",
            "message": "Multiple entrypoints found",
        }
        msg_legacy, level_legacy = _readiness_check_line(with_legacy, {})
        assert level_legacy == "warn"
        assert msg_legacy == "Multiple entrypoints found"

    @pytest.mark.parametrize("status_token", ["failed", "fail", "block"])
    def test_readiness_check_real_failures_map_to_error(self, status_token):
        check = {
            "id": "source.secret_in_repo",
            "label": "No committed secrets",
            "status": status_token,
            "missing": [],
        }

        msg, level = _readiness_check_line(check, {"checks": [check]})

        assert level == "error"
        assert msg.startswith("Check failed: No committed secrets.")

    def test_preflight_logs_pass_entrypoint_check_has_zero_errors(self, monkeypatch):
        payload = _preflight_logs_for_checks(
            monkeypatch,
            [
                {
                    "id": "source.entrypoints",
                    "label": "Agent entrypoint",
                    "status": "pass",
                    "missing": [],
                },
                {
                    "id": "source",
                    "label": "Source reachable",
                    "status": "passed",
                    "missing": [],
                },
                {
                    "id": "credentials_valid",
                    "label": "Credentials accepted by provider",
                    "status": "passed",
                    "missing": [],
                },
            ],
        )

        assert payload["outcome"] == "passed"
        assert payload["exit_code"] == 0
        assert payload["error_count"] == 0
        assert payload["warning_count"] == 0
        readiness = next(s for s in payload["steps"] if s["id"] == "readiness-check")
        assert readiness["error_count"] == 0
        entrypoint = next(e for e in readiness["entries"] if e["id"] == "pf-check-1")
        assert entrypoint["level"] == "info"
        assert entrypoint["message"] == "Check passed: Agent entrypoint"

    def test_preflight_logs_warn_entrypoint_check_has_zero_errors(self, monkeypatch):
        payload = _preflight_logs_for_checks(
            monkeypatch,
            [
                {
                    "id": "source.entrypoints",
                    "label": "Agent entrypoint",
                    "status": "warn",
                    "reason_code": "entrypoint_ambiguous",
                    "missing": [],
                },
                {
                    "id": "source",
                    "label": "Source reachable",
                    "status": "passed",
                    "missing": [],
                },
            ],
        )

        assert payload["error_count"] == 0
        assert payload["warning_count"] == 1
        readiness = next(s for s in payload["steps"] if s["id"] == "readiness-check")
        entrypoint = next(e for e in readiness["entries"] if e["id"] == "pf-check-1")
        assert entrypoint["level"] == "warn"
        assert "Agent entrypoint" in entrypoint["message"]

    def test_preflight_logs_failed_check_still_increments_error_count(
        self, monkeypatch
    ):
        payload = _preflight_logs_for_checks(
            monkeypatch,
            [
                {
                    "id": "source.entrypoints",
                    "label": "Agent entrypoint",
                    "status": "pass",
                    "missing": [],
                },
                {
                    "id": "credentials_valid",
                    "label": "Credentials accepted by provider",
                    "status": "failed",
                    "reason_code": "auth_rejected",
                    "missing": [],
                },
            ],
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
        )

        assert payload["error_count"] == 1
        readiness = next(s for s in payload["steps"] if s["id"] == "readiness-check")
        assert readiness["error_count"] == 1
        check_rows = {
            e["id"]: e["level"]
            for e in readiness["entries"]
            if e["id"].startswith("pf-check-")
        }
        assert check_rows == {"pf-check-1": "info", "pf-check-2": "error"}


class TestPostgresLogClassification:
    @pytest.mark.parametrize(
        "line",
        [
            '2026-12-29 10:15:32.123 UTC [16155] LOG:  background worker "logical replication launcher" (PID 16161) exited with exit code 1',
            'UTC [16155] LOG: background worker "logical replication launcher" (PID 16161) exited with exit code 1',
            '[16155] LOG:  background worker "logical replication launcher" (PID 16161) exited with exit code 1',
            'LOG:  background worker "logical replication launcher" (PID 16161) exited with exit code 1',
            "2026-12-29 10:15:32.123 UTC [16155] postgres@world LOG:  checkpoint complete",
            "2026-12-29 10:15:32.123 UTC [16155] NOTICE:  table already exists, skipping",
            "2026-12-29 10:15:32.123 UTC [16155] DETAIL:  Key (id)=(1) already exists.",
            "2026-12-29 10:15:32.123 UTC [16155] HINT:  See server log for details.",
        ],
    )
    def test_postgres_routine_log_tokens_classify_as_info(self, line):
        parsed = _parse_log_line(line, index=1, origin=None)
        assert parsed["level"] == "info"
        assert _normalize_level(None, line) == "info"

    @pytest.mark.parametrize(
        "line",
        [
            "UTC [1] LOG:  server process (PID 81) exited with exit code 1",
            "2026-12-29 10:15:32.123 UTC [1] LOG:  server process (PID 81) exited with exit code 1",
            "LOG: unhandled exception in worker, exited with exit code 2",
            "DETAIL: Traceback (most recent call last): ValueError",
            "HINT: payment call returned 500 Internal Server Error",
            "NOTICE: unhandled exception in trigger",
            'LOG:  background worker "logical replication launcher" (PID 16161) exited with exit code 2',
            'LOG:  background worker "parallel worker" (PID 16161) exited with exit code 1',
            'LOG:  background worker "logical replication launcher" (PID 16161) exited with exit code 1 after an unhandled exception',
        ],
    )
    def test_postgres_failures_under_neutral_tokens_stay_errors(self, line):
        parsed = _parse_log_line(line, index=1, origin=None)
        assert parsed["level"] == "error"
        assert _normalize_level(None, line) == "error"

    def test_managed_world_db_crash_counts_as_an_error(self):
        process_logs = "\n".join(
            [
                "===== build: /work/authoring/managed-world-db-w1.log =====",
                "2026-12-29 10:15:30.000 UTC [1] LOG:  database system is ready to accept connections",
                "2026-12-29 10:15:31.000 UTC [1] LOG:  server process (PID 81) exited with exit code 1",
            ]
        )

        steps = _parse_process_log_sections(process_logs, origin=None)
        finalized = finalize_steps(steps, started_at=None, finished_at=None)

        assert finalized["error_count"] == 1

    @pytest.mark.parametrize(
        ("line", "expected_level"),
        [
            (
                "2026-12-29 10:15:32.123 UTC [16155] WARNING:  there is no transaction in progress",
                "warn",
            ),
            (
                "2026-12-29 10:15:32.123 UTC [16155] DEBUG1:  reaping dead processes",
                "debug",
            ),
            (
                '2026-12-29 10:15:32.123 UTC [16155] ERROR:  relation "missing" does not exist',
                "error",
            ),
            (
                '2026-12-29 10:15:32.123 UTC [16155] FATAL:  database "missing" does not exist',
                "error",
            ),
            (
                "2026-12-29 10:15:32.123 UTC [16155] PANIC:  could not locate a valid checkpoint record",
                "error",
            ),
            ("UTC [16155] FATAL:  password authentication failed", "error"),
            ("ERROR:  duplicate key value violates unique constraint", "error"),
            ("FATAL:  the database system is starting up", "error"),
            ("PANIC:  could not flush dirty data", "error"),
        ],
    )
    def test_postgres_severity_tokens_preserve_warn_debug_and_error(
        self, line, expected_level
    ):
        parsed = _parse_log_line(line, index=1, origin=None)
        assert parsed["level"] == expected_level
        assert _normalize_level(None, line) == expected_level

    @pytest.mark.parametrize(
        "line",
        [
            "worker exited with exit code 1",
            "Process exited with code 137",
            "2026-12-29T10:15:32Z subprocess exited with code 2",
            "Log processor exited with code 1",
            "BUILD LOG: command exited with code 1",
        ],
    )
    def test_real_non_log_exit_code_errors_remain_error(self, line):
        parsed = _parse_log_line(line, index=1, origin=None)
        assert parsed["level"] == "error"
        assert _normalize_level(None, line) == "error"

    def test_managed_world_db_shutdown_section_yields_zero_errors(self):
        process_logs = "\n".join(
            [
                "===== build: /work/authoring/managed-world-db-w1.log =====",
                "2026-12-29 10:15:30.000 UTC [16155] LOG:  database system is ready to accept connections",
                "2026-12-29 10:15:32.000 UTC [16155] LOG:  received fast shutdown request",
                '2026-12-29 10:15:32.123 UTC [16155] LOG:  background worker "logical replication launcher" (PID 16161) exited with exit code 1',
                "2026-12-29 10:15:32.200 UTC [16155] LOG:  database system is shut down",
            ]
        )

        steps = _parse_process_log_sections(process_logs, origin=None)
        finalized = finalize_steps(steps, started_at=None, finished_at=None)

        assert finalized["error_count"] == 0
        assert finalized["warning_count"] == 0
        assert len(finalized["steps"]) == 1
        assert finalized["steps"][0]["status"] == "done"
        assert all(
            entry["level"] == "info" for entry in finalized["steps"][0]["entries"]
        )

    def test_managed_world_db_real_postgres_error_still_counts_as_error(self):
        process_logs = "\n".join(
            [
                "===== build: /work/authoring/managed-world-db-w1.log =====",
                "2026-12-29 10:15:30.000 UTC [16155] LOG:  database system is ready to accept connections",
                '2026-12-29 10:15:31.000 UTC [16155] ERROR:  relation "orders" does not exist',
                '2026-12-29 10:15:32.123 UTC [16155] LOG:  background worker "logical replication launcher" (PID 16161) exited with exit code 1',
            ]
        )

        steps = _parse_process_log_sections(process_logs, origin=None)
        finalized = finalize_steps(steps, started_at=None, finished_at=None)

        assert finalized["error_count"] == 1
        assert [e["level"] for e in finalized["steps"][0]["entries"]] == [
            "info",
            "error",
            "info",
        ]
