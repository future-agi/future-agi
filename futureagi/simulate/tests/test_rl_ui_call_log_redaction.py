"""Unit tests for log redaction on RL hosted attempt CallLogEntry rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from simulate.services import rl_ui
from simulate.services.hosted_harness_diagnostics import redact_log_text


class _FakeQuerySet:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def order_by(self, *args: object, **kwargs: object) -> _FakeQuerySet:
        return self

    def only(self, *args: object, **kwargs: object) -> _FakeQuerySet:
        return self

    def __iter__(self):
        return iter(self._rows)


def test_hosted_attempt_log_lines_redacts_call_log_entry_bodies(monkeypatch) -> None:
    token = "-".join(["sk", "ant", "api03", "A" * 40])
    bearer = ".".join(
        [
            "eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0",
            "sig12345",
        ]
    )
    raw_body = f"Authorization: Bearer {bearer} api_key={token}"
    expected_redacted = redact_log_text(raw_body)
    assert token not in expected_redacted
    assert bearer not in expected_redacted

    logged_at = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    rows = [
        SimpleNamespace(logged_at=logged_at, severity_text="ERROR", body=raw_body),
        SimpleNamespace(logged_at=None, severity_text=None, body="plain status line"),
        SimpleNamespace(logged_at=None, severity_text="WARN", body=None),
    ]
    filter_mock = MagicMock(return_value=_FakeQuerySet(rows))
    monkeypatch.setattr(rl_ui.CallLogEntry.objects, "filter", filter_mock)

    execution: Any = SimpleNamespace(call_execution_id=uuid.uuid4())
    lines, truncated = rl_ui._hosted_attempt_log_lines(execution)

    assert truncated is False
    assert lines == [
        {
            "at": logged_at.isoformat(),
            "level": "error",
            "text": expected_redacted,
        },
        {
            "at": None,
            "level": "info",
            "text": "plain status line",
        },
        {
            "at": None,
            "level": "warn",
            "text": "",
        },
    ]
    assert token not in lines[0]["text"]
    assert bearer not in lines[0]["text"]


def test_hosted_attempt_log_lines_falls_back_when_no_call_log_entries(
    monkeypatch,
) -> None:
    filter_mock = MagicMock(return_value=_FakeQuerySet([]))
    monkeypatch.setattr(rl_ui.CallLogEntry.objects, "filter", filter_mock)
    fallback = (
        [{"at": "12:00:00.000", "level": "info", "text": "sandbox line"}],
        True,
    )
    monkeypatch.setattr(rl_ui, "_hosted_sandbox_log_lines", lambda _exec: fallback)

    execution: Any = SimpleNamespace(call_execution_id=uuid.uuid4())
    assert rl_ui._hosted_attempt_log_lines(execution) == fallback
