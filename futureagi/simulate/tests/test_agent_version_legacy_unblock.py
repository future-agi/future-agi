from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from simulate.models.harness_versioning import HarnessAgentVersionRuntime
from simulate.services.agent_versions import _has_runtime_version, manual_version
from simulate.services.harness_agent_changes import AgentEdit, Trigger
from simulate.services.hosted_harness import HostedHarnessError


class LegacyAgentUnblockTests(SimpleTestCase):
    """Unchanged saves on legacy agents without a runtime row still create a version."""

    def _run_manual(
        self, *, connector: str, runtime, has_runtime_version: bool = False
    ):
        definition = SimpleNamespace(
            connector_type=connector,
            id="agent-1",
            provider=connector,
            agent_type="voice",
            websocket_url=None,
            config={"url": "wss://lk.example.com"}
            if connector == "livekit"
            else {"phone_number": "+15551234567"},
            system_prompt="Be helpful",
        )
        parent = SimpleNamespace(
            id="ver-1",
            description="Legacy agent",
            prompt="Be helpful",
        )
        current_payload = {
            "kind": "livekit" if connector == "livekit" else "phone",
            "config": dict(definition.config),
        }
        no_change = AgentEdit(config=None, prompt=None)
        created = SimpleNamespace(id="ver-2")

        with (
            patch(
                "simulate.services.agent_versions._parent",
                return_value=parent,
            ),
            patch(
                "simulate.services.agent_versions._runtime",
                return_value=runtime,
            ),
            patch(
                "simulate.services.agent_versions._has_runtime_version",
                return_value=has_runtime_version,
            ),
            patch(
                "simulate.services.agent_versions.environment_owned",
                return_value=False,
            ),
            patch(
                "simulate.services.agent_versions._configured_connector",
                return_value=connector,
            ),
            patch(
                "simulate.services.agent_versions._configured_payload",
                return_value=current_payload,
            ),
            patch(
                "simulate.services.harness_agent_changes.edit_agent_config",
                return_value=no_change,
            ),
            patch(
                "simulate.services.agent_versions.create_agent_version",
                return_value=created,
            ) as mock_create,
        ):
            result = manual_version(definition, prompt=None, settings=None)
        return result, parent, created, current_payload, mock_create

    def test_legacy_livekit_without_runtime_creates_version_on_unchanged_save(self):
        result, _, created, current_payload, mock_create = self._run_manual(
            connector="livekit", runtime=None
        )
        self.assertIs(result, created)
        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        self.assertEqual(kwargs["source"], {})
        self.assertEqual(kwargs["agent_payload"], current_payload)
        self.assertEqual(kwargs["trigger"], Trigger.AGENT_PAYLOAD)

    def test_legacy_phone_without_runtime_creates_version_on_unchanged_save(self):
        result, _, created, current_payload, mock_create = self._run_manual(
            connector="phone", runtime=None
        )
        self.assertIs(result, created)
        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        self.assertEqual(kwargs["source"], {})
        self.assertEqual(kwargs["agent_payload"], current_payload)
        self.assertEqual(kwargs["trigger"], Trigger.AGENT_PAYLOAD)

    def test_existing_runtime_unchanged_save_remains_noop(self):
        runtime = SimpleNamespace(
            source_kind="livekit",
            agent_payload={
                "kind": "livekit",
                "config": {"url": "wss://lk.example.com"},
            },
            source={"type": "configured"},
        )
        result, parent, _, _, mock_create = self._run_manual(
            connector="livekit", runtime=runtime
        )
        self.assertIs(result, parent)
        mock_create.assert_not_called()

    def test_legacy_with_existing_backfilled_draft_remains_noop(self):
        result, parent, _, _, mock_create = self._run_manual(
            connector="livekit", runtime=None, has_runtime_version=True
        )
        self.assertIs(result, parent)
        mock_create.assert_not_called()

    def test_has_runtime_version_excludes_discarded_and_failed_statuses(self):
        definition = SimpleNamespace(id="agent-1")
        filtered_qs = MagicMock()
        excluded_qs = MagicMock()
        filtered_qs.exclude.return_value = excluded_qs
        excluded_qs.exists.return_value = False

        mock_filter = MagicMock(return_value=filtered_qs)
        fake_runtime_model = SimpleNamespace(
            no_workspace_objects=SimpleNamespace(filter=mock_filter)
        )

        with patch(
            "simulate.services.agent_versions.HarnessAgentVersionRuntime",
            fake_runtime_model,
        ):
            self.assertFalse(_has_runtime_version(definition))

        mock_filter.assert_called_once_with(
            agent_version__agent_definition=definition,
            agent_version__deleted=False,
        )
        filtered_qs.exclude.assert_called_once_with(
            preflight_status__in=(
                HarnessAgentVersionRuntime.PreflightStatus.FAILED,
                HarnessAgentVersionRuntime.PreflightStatus.DISCARDED,
            )
        )
        excluded_qs.exists.assert_called_once_with()

    def test_environment_owned_legacy_agent_is_refused(self):
        definition = SimpleNamespace(id="agent-1")

        with (
            patch(
                "simulate.services.agent_versions.environment_owned",
                return_value=True,
            ),
            self.assertRaises(HostedHarnessError) as refused,
        ):
            manual_version(definition)

        self.assertEqual(refused.exception.code, "managed_by_environment")
