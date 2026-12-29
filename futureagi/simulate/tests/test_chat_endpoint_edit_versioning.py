"""Regression tests for connected chat endpoint edit versioning and snapshots."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.services.agent_version_diff import (
    compare_agent_versions,
    compute_parameter_diff,
)
from simulate.services.agent_versions import will_create_endpoint_version
from simulate.services.harness_agent_versions import (
    _changed_settings,
    _own_snapshot_facts,
    _summary,
)
from simulate.services.voice_binding_writer import edit_binding

OLD_URL = "https://agent-v1.example.test/v1/chat/completions"
NEW_URL = "https://agent-v2.example.test/v1/chat/completions"
SAME_HOST_URL = "https://agent-v1.example.test/v2/chat/completions"


def _mock_edit_binding_context(*, moved: bool = False, api_key: str = ""):
    version = MagicMock()
    version.configuration_snapshot = {
        "provider": "others",
        "agent_type": "text",
        "websocket_url": OLD_URL,
        "model": "gpt-4o-mini",
    }
    source = MagicMock()
    source.version = version
    source.provider = "others"
    source.provenance.return_value = "others"

    plan = MagicMock()
    plan.successor = None
    plan.row_values = {"api_key": api_key} if api_key else {}
    plan.written_row = None
    plan.leaving_voice = False
    plan.clear_fallback = False
    plan.identity_fields = {}
    plan.provider = "others"

    agent = SimpleNamespace(
        pk="agent-1",
        id="agent-1",
        provider="others",
        agent_type="text",
        websocket_url=OLD_URL,
        model="gpt-4o-mini",
        api_key=api_key,
        assistant_id="",
        description="Helpful assistant.",
        organization_id="org-1",
        updated_at="t0",
    )
    return agent, version, source, plan, moved


class TestEditBindingDeferVersionWrite:
    def test_defer_version_write_keeps_active_snapshot_immutable(self):
        agent, version, source, plan, _ = _mock_edit_binding_context()
        values = {"websocket_url": NEW_URL}

        with (
            patch(
                "simulate.services.harness_agent_versions.environment_owned",
                return_value=False,
            ),
            patch(
                "simulate.services.voice_binding_writer.writer_source",
                return_value=source,
            ),
            patch(
                "simulate.services.voice_binding_writer.refuse_moved_endpoint_key",
                return_value=False,
            ),
            patch(
                "simulate.services.voice_binding_writer.plan_write",
                return_value=plan,
            ),
            patch(
                "simulate.services.voice_binding_writer.clear_superseded_keys",
            ) as clear_keys,
        ):
            with edit_binding(
                agent,
                values,
                values,
                workspace=None,
                defer_version_write=lambda: True,
            ):
                agent.websocket_url = NEW_URL

        plan.apply.assert_not_called()
        version.save.assert_not_called()
        clear_keys.assert_not_called()
        assert version.configuration_snapshot["websocket_url"] == OLD_URL

        v2_snapshot = {**version.configuration_snapshot, "websocket_url": NEW_URL}
        diffs = compute_parameter_diff(version.configuration_snapshot, v2_snapshot)
        assert diffs == [
            {
                "key": "websocket_url",
                "change_type": "modified",
                "base_value": OLD_URL,
                "target_value": NEW_URL,
            }
        ]

    def test_defer_version_write_still_clears_superseded_keys_on_host_move(self):
        agent, version, source, plan, _ = _mock_edit_binding_context(
            moved=True, api_key="sk-fresh"
        )
        values = {"websocket_url": NEW_URL, "api_key": "sk-fresh"}

        with (
            patch(
                "simulate.services.harness_agent_versions.environment_owned",
                return_value=False,
            ),
            patch(
                "simulate.services.voice_binding_writer.writer_source",
                return_value=source,
            ),
            patch(
                "simulate.services.voice_binding_writer.refuse_moved_endpoint_key",
                return_value=True,
            ),
            patch(
                "simulate.services.voice_binding_writer.plan_write",
                return_value=plan,
            ),
            patch(
                "simulate.services.voice_binding_writer.clear_superseded_keys",
            ) as clear_keys,
        ):
            with edit_binding(
                agent,
                values,
                values,
                workspace=None,
                defer_version_write=lambda: True,
            ):
                agent.websocket_url = NEW_URL
                agent.api_key = "sk-fresh"

        plan.apply.assert_not_called()
        version.save.assert_not_called()
        assert version.configuration_snapshot["websocket_url"] == OLD_URL
        assert plan.written_row is None
        clear_keys.assert_called_once()

    def test_without_defer_syncs_legacy_snapshot_in_place(self):
        agent, version, source, plan, _ = _mock_edit_binding_context()
        values = {"websocket_url": NEW_URL}

        with (
            patch(
                "simulate.services.harness_agent_versions.environment_owned",
                return_value=False,
            ),
            patch(
                "simulate.services.voice_binding_writer.writer_source",
                return_value=source,
            ),
            patch(
                "simulate.services.voice_binding_writer.refuse_moved_endpoint_key",
                return_value=False,
            ),
            patch(
                "simulate.services.voice_binding_writer.plan_write",
                return_value=plan,
            ),
            patch(
                "simulate.services.voice_binding_writer.clear_superseded_keys",
            ),
        ):
            with edit_binding(
                agent,
                values,
                values,
                workspace=None,
                defer_version_write=lambda: False,
            ):
                agent.websocket_url = NEW_URL

        plan.apply.assert_called_once_with(version)
        assert version.configuration_snapshot["websocket_url"] == NEW_URL
        version.save.assert_called_once_with(
            update_fields=["configuration_snapshot", "updated_at"]
        )


class TestEndpointSettingsSummaryAndSnapshot:
    @pytest.mark.parametrize(
        ("previous", "current", "diff", "expected_summary"),
        [
            (
                {"connector": "http", "config": {"url": OLD_URL, "model": "gpt-4o"}},
                {"connector": "http", "config": {"url": NEW_URL, "model": "gpt-4o"}},
                {
                    "source": False,
                    "prompt": False,
                    "variables": {"added": [], "removed": [], "changed": []},
                },
                "Endpoint URL changed",
            ),
            (
                {"connector": "http", "config": {"url": OLD_URL, "model": "gpt-4o"}},
                {
                    "connector": "http",
                    "config": {"url": OLD_URL, "model": "gpt-4o-mini"},
                },
                {
                    "source": False,
                    "prompt": False,
                    "variables": {"added": [], "removed": [], "changed": []},
                },
                "Model changed",
            ),
            (
                {"connector": "http", "config": {"url": OLD_URL, "model": "gpt-4o"}},
                {
                    "connector": "http",
                    "config": {"url": NEW_URL, "model": "gpt-4o-mini"},
                },
                {
                    "source": False,
                    "prompt": False,
                    "variables": {"added": [], "removed": [], "changed": []},
                },
                "Endpoint URL changed, model changed",
            ),
            (
                {"connector": "http", "config": {"url": OLD_URL}},
                {"connector": "http", "config": {"url": NEW_URL}},
                {
                    "source": False,
                    "prompt": False,
                    "variables": {
                        "added": [],
                        "removed": [],
                        "changed": ["ALK_RUNNER_TARGET_API_KEY"],
                    },
                },
                "Endpoint URL changed, 1 variable changed",
            ),
            (
                {"connector": "http", "config": {"url": OLD_URL, "transport": "http"}},
                {"connector": "http", "config": {"url": OLD_URL, "transport": "sse"}},
                {
                    "source": False,
                    "prompt": False,
                    "variables": {"added": [], "removed": [], "changed": []},
                },
                "Settings changed",
            ),
            (
                {"connector": "vapi", "config": {"assistant_id": "a1"}},
                {
                    "connector": "vapi",
                    "config": {"assistant_id": "a1", "target_speaks_first": True},
                },
                {
                    "source": False,
                    "prompt": False,
                    "variables": {"added": [], "removed": [], "changed": []},
                },
                "No change",
            ),
            (
                {"connector": "livekit", "config": {"url": "wss://a.example.test"}},
                {"connector": "livekit", "config": {"url": "wss://b.example.test"}},
                {
                    "source": True,
                    "prompt": False,
                    "variables": {"added": [], "removed": [], "changed": []},
                },
                "Source changed",
            ),
            (
                {"connector": "http", "config": {"url": OLD_URL}},
                {"connector": "http", "config": {"url": OLD_URL}},
                {
                    "source": False,
                    "prompt": False,
                    "variables": {"added": [], "removed": [], "changed": []},
                },
                "No change",
            ),
        ],
    )
    def test_summary_reflects_non_secret_agent_settings_changes(
        self, previous, current, diff, expected_summary
    ):
        changed = _changed_settings(previous, current, diff=diff)
        assert _summary(diff, settings_changed=changed) == expected_summary

    def test_own_snapshot_facts_preserves_http_endpoint_url_and_model(self):
        snapshot = {"websocket_url": NEW_URL, "model": "gpt-4o-mini"}
        _own_snapshot_facts(
            snapshot,
            "Prompt",
            HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            {"provider": "http"},
            {"url": OLD_URL, "model": "gpt-4o"},
        )
        assert snapshot["websocket_url"] == OLD_URL
        assert snapshot["model"] == "gpt-4o"

    def test_own_snapshot_facts_ignores_livekit_url_for_websocket_url(self):
        snapshot = {"websocket_url": OLD_URL}
        _own_snapshot_facts(
            snapshot,
            "Prompt",
            HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
            {"agent_name": "worker-1"},
            {"url": "wss://lk.example.test"},
        )
        assert snapshot["websocket_url"] == OLD_URL

    def test_will_create_endpoint_version_for_connected_vs_legacy_agent(self):
        definition = SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url=NEW_URL,
        )
        parent = SimpleNamespace(id="v1")
        http_runtime = SimpleNamespace(
            agent_payload={"connector": "http", "config": {"url": OLD_URL}}
        )
        legacy_runtime = SimpleNamespace(agent_payload={})

        with (
            patch(
                "simulate.services.agent_versions.production_version",
                return_value=parent,
            ),
            patch(
                "simulate.services.agent_versions._change_parent_runtime",
                return_value=http_runtime,
            ),
        ):
            assert will_create_endpoint_version(definition) is True

        with (
            patch(
                "simulate.services.agent_versions.production_version",
                return_value=parent,
            ),
            patch(
                "simulate.services.agent_versions._change_parent_runtime",
                return_value=legacy_runtime,
            ),
        ):
            assert will_create_endpoint_version(definition) is False


@pytest.mark.django_db
class TestChatEndpointEditVersioningAPI:
    def test_editing_unauthenticated_chat_endpoint_url_keeps_v1_immutable(
        self, auth_client, organization, workspace
    ):
        with patch(
            "simulate.services.harness_agent_versions._schedule_preflight",
        ):
            created = auth_client.post(
                "/simulate/agent-definitions/create/",
                {
                    "agent_name": "Unauth chat endpoint",
                    "agent_type": "text",
                    "provider": "others",
                    "description": "Answer support questions.",
                    "commit_message": "Initial version",
                    "websocket_url": OLD_URL,
                    "model": "gpt-4o-mini",
                    "languages": ["en"],
                },
                format="json",
            )
            assert created.status_code == status.HTTP_201_CREATED, created.content
            definition = AgentDefinition.objects.get(id=created.json()["agent"]["id"])
            v1 = AgentVersion.objects.get(agent_definition=definition)
            v1.status = AgentVersion.StatusChoices.ACTIVE
            v1.save(update_fields=["status"])

            edited = auth_client.put(
                f"/simulate/agent-definitions/{definition.id}/edit/",
                {"websocket_url": SAME_HOST_URL},
                format="json",
            )

        assert edited.status_code == status.HTTP_200_OK, edited.content
        v1.refresh_from_db()
        versions = list(
            AgentVersion.objects.filter(agent_definition=definition).order_by(
                "version_number"
            )
        )
        assert len(versions) == 2
        v1, v2 = versions
        assert v1.configuration_snapshot["websocket_url"] == OLD_URL
        assert v2.configuration_snapshot["websocket_url"] == SAME_HOST_URL
        assert "Endpoint URL changed" in v2.commit_message
        assert "No change" not in v2.commit_message

        runtime_v2 = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=v2
        )
        assert runtime_v2.summary == "Endpoint URL changed"

        diff = compare_agent_versions(v1, v2, include_template_evals=False)
        assert {
            "key": "websocket_url",
            "change_type": "modified",
            "base_value": OLD_URL,
            "target_value": SAME_HOST_URL,
        } in diff["parameter_diffs"]
