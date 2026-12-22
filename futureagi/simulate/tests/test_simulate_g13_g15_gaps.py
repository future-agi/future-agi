"""Unit tests for hosted diagnostics known-value scrubbing and skipped saved dataset rows."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import quote
from uuid import uuid4

import pytest

from simulate.serializers.response.run_test import RunTestExecutionResponseSerializer
from simulate.services import hosted_harness_diagnostics as diagnostics
from simulate.services.test_executor import TestExecutor
from simulate.views.run_test import _skipped_dataset_row_count


@pytest.mark.unit
class TestDiagnosticsKnownValueScrubbing:
    def test_redact_log_text_masks_encoded_spellings_of_held_secret(self):
        secret = "held/secret+value=998877"
        url_encoded = quote(secret, safe="")
        json_escaped = secret.replace("/", r"\/").replace("=", r"\u003d")
        sample = f"raw={secret} url={url_encoded} json={json_escaped}"

        result = diagnostics.redact_log_text(sample, [secret])

        assert secret not in result
        assert url_encoded not in result
        assert json_escaped not in result
        assert result.count("[REDACTED]") == 3

    def test_redact_log_text_masks_multi_group_overlapping_held_values(self):
        filler = [f"held-secret-pad-{i:04d}" for i in range(70)]
        first = "overlap-alpha-secret"
        second = "alpha-secret-omega"
        held = [*filler[:64], first, *filler[64:], second]
        sample = "before overlap-alpha-secret-omega after"

        result = diagnostics.redact_log_text(sample, held)

        assert "overlap-alpha-secret" not in result
        assert "alpha-secret-omega" not in result
        assert result == "before [REDACTED] after"

    def test_redact_log_text_fails_closed_above_held_value_limit(self):
        held = [f"secret-val-{i:05d}" for i in range(10)]
        with patch.object(diagnostics, "_HELD_VALUE_TOTAL_LIMIT", 5):
            result = diagnostics.redact_log_text("plain log line", held)

        assert result == "[hidden: scrub-failed]"

    def test_redact_log_text_preserves_regex_redaction_without_held_values(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop"
        result = diagnostics.redact_log_text(f"jwt={token}")
        assert result == "jwt=[REDACTED]"


@pytest.mark.unit
class TestSkippedSavedDatasetRows:
    @pytest.mark.parametrize(
        ("metadata", "expected"),
        [
            (None, 0),
            ({}, 0),
            ({"skipped_dataset_row_count": 3}, 3),
            ({"skipped_dataset_row_count": 0}, 0),
            ({"skipped_dataset_row_count": -1}, 0),
            ({"skipped_dataset_row_count": True}, 0),
            ({"skipped_dataset_row_count": "2"}, 0),
        ],
    )
    def test_skipped_dataset_row_count_helper(self, metadata, expected):
        assert _skipped_dataset_row_count(metadata) == expected

    def test_saved_row_selection_empty_returns_zero_without_queries(self):
        executor = TestExecutor(initialize_voice_service=False)
        run_test = SimpleNamespace(dataset_row_ids=[])
        assert executor._saved_row_selection(run_test) == (set(), 0)

    def test_saved_row_selection_counts_invalid_and_missing_rows(self):
        live_row = uuid4()
        deleted_row = uuid4()
        org_id = uuid4()
        dataset_id = uuid4()

        scenarios_qs = MagicMock()
        scenarios_qs.filter.return_value.values_list.return_value = [dataset_id]
        run_test = SimpleNamespace(
            dataset_row_ids=[str(live_row), str(deleted_row), "not-a-uuid"],
            organization_id=org_id,
            workspace_id=None,
            workspace=None,
            scenarios=scenarios_qs,
        )
        executor = TestExecutor(initialize_voice_service=False)
        with patch("simulate.services.test_executor.Row") as mock_row:
            mock_row.objects.filter.return_value.values_list.return_value = [live_row]
            available, skipped = executor._saved_row_selection(run_test)

        assert available == {str(live_row)}
        assert skipped == 2

    def test_execution_response_serializer_exposes_skipped_dataset_row_count(self):
        payload = {
            "message": "Test execution started successfully",
            "execution_id": str(uuid4()),
            "run_test_id": str(uuid4()),
            "status": "started",
            "total_scenarios": 1,
            "total_calls": 2,
            "skipped_dataset_row_count": 3,
            "scenario_ids": [str(uuid4())],
            "max_credits": None,
        }
        data = RunTestExecutionResponseSerializer(payload).data
        assert data["skipped_dataset_row_count"] == 3
