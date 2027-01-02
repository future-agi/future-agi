"""Unit tests for hosted diagnostics known-value scrubbing and skipped saved dataset rows."""

from __future__ import annotations

import gzip
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import quote
from uuid import uuid4

import pytest

from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.run_prompt import PromptTemplate
from simulate.models import RunTest, Scenarios
from simulate.serializers.response.run_test import RunTestExecutionResponseSerializer
from simulate.services import hosted_harness_diagnostics as diagnostics
from simulate.services.test_executor import TestExecutor
from simulate.views.run_test import _skipped_dataset_row_count
from tfc.logging import credential_scrub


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
        token = ".".join(("eyJ" + "a" * 12, "eyJ" + "b" * 12, "c" * 16))
        result = diagnostics.redact_log_text(f"jwt={token}")
        assert result == "jwt=[REDACTED]"

    def test_redact_log_text_gives_each_held_value_its_own_step_limit(self):
        # Every held value starts and ends like a character the log is full of.
        held = [f"alpha-secret-{i:02d}-0" for i in range(10)]
        noise = "a% 0 " * 1000
        with patch.object(credential_scrub, "_KNOWN_WORK_LIMIT", 10_000):
            result = diagnostics.redact_log_text(noise + held[3], held)

        assert result == f"{noise}[REDACTED]"

    def test_poll_keeps_the_shown_part_of_captures_over_the_scrub_limit(self):
        secret = "held-secret-value-0001"
        filler = "step done\n" * 30_000
        log = f"first line\n{filler}key {secret}\nlast line\n"
        authored = f"first file\nkey {secret}\n{filler}last file\n"

        def run(command, **_kwargs):
            wants_files = command == diagnostics._authored_files_command()
            return SimpleNamespace(result=authored if wants_files else log)

        sandbox = SimpleNamespace(
            process=SimpleNamespace(
                exec=run,
                get_session_command_logs=lambda *_args, **_kwargs: SimpleNamespace(
                    output=log
                ),
            )
        )
        attempt = SimpleNamespace(
            id="attempt-1",
            job_id="job-1",
            job=SimpleNamespace(organization_id="org-1"),
            attempt_number=1,
            provider_ref="sandbox-1",
            snapshot_name="",
            sandbox_runtime={},
            diagnostics_object_key="",
            diagnostics_error="",
            save=lambda **_kwargs: None,
        )
        with (
            patch.object(credential_scrub, "DECODED_BODY_LIMIT", 200_000),
            patch.multiple(
                diagnostics,
                _ENTRYPOINT_LOG_LIMIT_BYTES=1000,
                _PROCESS_LOG_LIMIT_BYTES=1000,
                _AUTHORED_FILES_LIMIT_BYTES=1000,
                # The capture is returned as it is when it cannot be stored.
                get_storage_client=MagicMock(side_effect=OSError("no storage")),
            ),
        ):
            capture = diagnostics.poll_sandbox_diagnostics(
                attempt,
                sandbox,
                session_id="entrypoint",
                command_id="command-1",
                command=SimpleNamespace(status="running", exit_code=None),
                secret_values=[secret],
            )

        for shown in (capture.entrypoint_log, capture.process_logs):
            assert shown.startswith("[earlier output truncated]\n")
            assert shown.endswith("step done\nkey [REDACTED]\nlast line\n")
        assert capture.authored_files.startswith("first file\nkey [REDACTED]\n")
        assert capture.authored_files.endswith("\n[later output truncated]")

    def test_ephemeral_log_over_the_scrub_limit_keeps_its_redacted_end(self):
        secret = "held-secret-value-0001"
        log = "step done\n" * 30_000 + f"key {secret}\nlast line\n"
        bodies = []

        def store(_key, data, _length, **_kwargs):
            bodies.append(data.read())

        with (
            patch.object(credential_scrub, "DECODED_BODY_LIMIT", 200_000),
            patch.multiple(
                diagnostics,
                _EPHEMERAL_LOG_LIMIT_BYTES=1000,
                get_storage_client=MagicMock(),
                put_private_object=store,
            ),
        ):
            meta = diagnostics.persist_ephemeral_diagnostics(
                scope="scan",
                organization_id="org-1",
                resource_id="scan-1",
                sandbox_id="sandbox-1",
                entrypoint_log=log,
                process_logs=log,
                secret_values=[secret],
            )

        assert meta is not None
        document = json.loads(gzip.decompress(bodies[0]))
        for shown in (document["entrypoint_log"], document["process_logs"]):
            assert shown.startswith("[earlier output truncated]\n")
            assert shown.endswith("step done\nkey [REDACTED]\nlast line\n")

    @pytest.mark.parametrize("keep_start", [False, True])
    def test_a_secret_split_by_the_cut_is_not_shown(self, keep_start):
        # Redaction shortens the cut text enough for the split secret to be in reach.
        secret = "held-secret-value-with-a-distinct-ending"
        secrets, plain = f"{secret}\n" * 100, "done\n" * 300
        text = plain + secrets if keep_start else secrets + plain
        with patch.object(diagnostics, "_CUT_MARGIN_CHARS", 100):
            shown = diagnostics._redact_to_limit(
                text, [secret], 2000, keep_start=keep_start
            )

        assert "done\ndone\n" in shown
        assert "held-" not in shown
        assert "distinct" not in shown
        if keep_start:
            assert shown.endswith("\n[later output truncated]")
        else:
            assert shown.startswith("[earlier output truncated]\n")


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

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("saved", "expected"),
        [
            # Ids that never named a row of the scenario: every row runs.
            ("source rows", (set(), 0)),
            ("no row ids", (set(), 0)),
            # Chosen rows, some or all of them deleted since.
            ("one of two deleted", ({"kept"}, 1)),
            ("all deleted", (set(), 1)),
        ],
    )
    def test_saved_row_selection_is_empty_only_when_chosen_rows_were_deleted(
        self, organization, workspace, user, saved, expected
    ):
        def dataset(name):
            return Dataset.no_workspace_objects.create(
                name=name, organization=organization, workspace=workspace, user=user
            )

        source_row = Row.objects.create(dataset=dataset("Source"), order=0)
        copy = dataset("Scenario copy")
        kept = Row.objects.create(dataset=copy, order=0)
        removed = Row.objects.create(dataset=copy, order=1)
        removed.delete()
        scenario = Scenarios.objects.create(
            name="Copied rows",
            source="synthetic",
            organization=organization,
            workspace=workspace,
            dataset=copy,
        )
        run_test = RunTest.objects.create(
            name="Prompt simulation",
            source_type="prompt",
            organization=organization,
            workspace=workspace,
            dataset_row_ids={
                "source rows": [str(source_row.id)],
                "no row ids": ["row-1"],
                "one of two deleted": [str(kept.id), str(removed.id)],
                "all deleted": [str(removed.id)],
            }[saved],
        )
        run_test.scenarios.add(scenario)

        rows, skipped = TestExecutor(
            initialize_voice_service=False
        )._saved_row_selection(run_test)

        names = {str(kept.id): "kept", str(removed.id): "removed"}
        assert ({names[row] for row in rows}, skipped) == expected

    @pytest.mark.django_db
    def test_prompt_simulation_with_ids_of_the_source_dataset_runs_every_row(
        self, organization, workspace, user
    ):
        copy = Dataset.no_workspace_objects.create(
            name="Scenario copy",
            organization=organization,
            workspace=workspace,
            user=user,
        )
        for order in range(2):
            Row.objects.create(dataset=copy, order=order)
        scenario = Scenarios.objects.create(
            name="Copied rows",
            source="synthetic",
            organization=organization,
            workspace=workspace,
            dataset=copy,
        )
        run_test = RunTest.objects.create(
            name="Prompt simulation",
            source_type="prompt",
            prompt_template=PromptTemplate.objects.create(
                name="Prompt", organization=organization, workspace=workspace
            ),
            organization=organization,
            workspace=workspace,
            dataset_row_ids=[str(uuid4())],
        )
        run_test.scenarios.add(scenario)

        result = TestExecutor(initialize_voice_service=False).execute_test(
            run_test_id=str(run_test.id),
            user_id=str(user.id),
            scenario_ids=[str(scenario.id)],
        )

        assert result["success"] is True, result
        assert result["total_calls"] == 2
        assert not result.get("skipped_dataset_row_count")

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
