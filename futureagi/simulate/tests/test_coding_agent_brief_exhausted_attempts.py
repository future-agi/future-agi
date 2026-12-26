from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from simulate.selectors.agent_fix_outside import (
    FINISHED_RUN_STATES,
    coding_agent_brief,
)
from simulate.services.hosted_harness import HostedHarnessError


class ExhaustedBriefArchiveSkipTests(SimpleTestCase):
    """Exhausted outside-attempt briefs skip reading the source archive."""

    def _run_brief(self, *, refused_error):
        env = SimpleNamespace(
            id="env-1",
            agent_version_id=None,
            environment_version=SimpleNamespace(version_number=1),
        )
        source_run = SimpleNamespace(
            id="run-1",
            test_execution_id="exec-1",
            organization_id="org-1",
            agent_version_id=None,
            environment=env,
            environment_version=SimpleNamespace(version_number=1),
            state=next(iter(FINISHED_RUN_STATES)),
            terminal_at=None,
            payload={},
            meta={},
        )
        fake_fix_qs = MagicMock()
        fake_fix_qs.order_by.return_value.prefetch_related.return_value = []
        fake_fix_run_model = SimpleNamespace(
            no_workspace_objects=SimpleNamespace(
                filter=MagicMock(return_value=fake_fix_qs)
            )
        )
        fake_job_qs = MagicMock()
        fake_job_qs.annotate.return_value.values_list.return_value.first.return_value = 1
        fake_job_model = SimpleNamespace(
            no_workspace_objects=SimpleNamespace(
                filter=MagicMock(return_value=fake_job_qs)
            )
        )
        fake_scope = SimpleNamespace(
            held_back_scenario_keys=[],
            target_scenario_keys=[],
            protected_scenario_keys=[],
            locked_paths=[],
        )

        patches = [
            patch(
                "simulate.selectors.agent_fix_outside.AgentFixRun",
                fake_fix_run_model,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.HostedHarnessJob",
                fake_job_model,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.run_number",
                return_value=1,
            ),
            patch(
                "simulate.selectors.agent_fix_outside._agent_kind_or_none",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.scenario_results",
                return_value=[],
            ),
            patch(
                "simulate.selectors.agent_fix_outside.launch_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.usage_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.epoch_org_limits",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside._org_epoch_quota_usage_fast",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.org_epoch_admission_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.tree_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.source_run_usage",
                return_value={},
            ),
            patch(
                "simulate.selectors.agent_fix_outside._source_run_result_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.readable_cases",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside._attempt_scope",
                return_value=fake_scope,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.attempt_budget_credits",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.attempts_used",
                return_value=refused_error,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.source_failures",
                return_value=[],
            ),
            patch(
                "simulate.selectors.agent_fix_outside.base_commit",
                return_value="abc123",
            ),
            patch(
                "simulate.selectors.agent_fix_outside.environment_name",
                return_value="Test Env",
            ),
            patch(
                "simulate.selectors.agent_fix_outside._instructions",
                return_value="instructions",
            ),
        ]

        with ExitStack() as stack:
            for ctx in patches:
                stack.enter_context(ctx)
            mock_archive_paths = stack.enter_context(
                patch(
                    "simulate.selectors.agent_fix_outside._source_archive_file_paths",
                    return_value=["agent/main.py"],
                )
            )
            brief = coding_agent_brief(source_run, reader=None)
        return brief, mock_archive_paths

    def test_exhausted_attempts_skips_source_archive_file_paths(self):
        refused = HostedHarnessError(
            "fix_outside_attempts_exhausted",
            "All attempts used.",
            status_code=409,
        )
        brief, mock_archive_paths = self._run_brief(refused_error=refused)
        mock_archive_paths.assert_not_called()
        self.assertEqual(brief.files, [])
        self.assertIsNotNone(brief.blocked)
        self.assertEqual(brief.blocked.code, "fix_outside_attempts_exhausted")

    def test_available_attempts_reads_source_archive_file_paths(self):
        brief, mock_archive_paths = self._run_brief(refused_error=None)
        mock_archive_paths.assert_called_once()
        self.assertEqual(brief.files, ["agent/main.py"])
        self.assertIsNone(brief.blocked)
