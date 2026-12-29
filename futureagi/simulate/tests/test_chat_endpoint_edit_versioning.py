"""Regression tests for connected chat endpoint edit versioning and snapshots."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from temporalio.exceptions import ApplicationError

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_version_diff import (
    compare_agent_versions,
    compute_parameter_diff,
)
from simulate.services.agent_versions import (
    _endpoint_parent,
    credentials_version,
    manual_version,
    set_production,
)
from simulate.services.harness_agent_versions import (
    _changed_settings,
    _own_snapshot_facts,
    _summary,
    version_credential_names,
)
from simulate.services.harness_releases import connected_agent_connection
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_runner import _build_target, _chat_target_credentials
from simulate.services.voice_binding_writer import edit_binding
from simulate.temporal.activities.hosted_runner import _resolve_provider_credential
from simulate.tests.test_endpoint_key_clear_on_move import _resolve_for

OLD_URL = "https://agent-v1.example.test/v1/chat/completions"
NEW_URL = "https://agent-v2.example.test/v1/chat/completions"
SAME_HOST_URL = "https://agent-v1.example.test/v2/chat/completions"
THIRD_URL = "https://agent-v3.example.test/v1/chat/completions"
OLD_KEY = "saved-endpoint-key"
NEW_KEY = "typed-endpoint-key"
TARGET_KEY = "ALK_RUNNER_TARGET_API_KEY"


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

    def test_only_a_connected_chat_endpoint_is_versioned_on_edit(self):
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
            assert _endpoint_parent(definition) == (parent, http_runtime)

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
            assert _endpoint_parent(definition) is None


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


@pytest.fixture
def _no_preflight():
    with patch("simulate.services.harness_agent_versions._schedule_preflight"):
        yield


def _live_endpoint(client, **fields):
    created = client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_name": "Keyed chat endpoint",
            "agent_type": "text",
            "provider": "others",
            "description": "Answer support questions.",
            "commit_message": "Initial version",
            "websocket_url": OLD_URL,
            "model": "gpt-4o-mini",
            "languages": ["en"],
            **fields,
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    definition = AgentDefinition.objects.get(id=created.json()["agent"]["id"])
    AgentVersion.objects.filter(agent_definition=definition).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    return definition


def _edit(client, definition, how="put", **fields):
    if how == "put":
        edited = client.put(
            f"/simulate/agent-definitions/{definition.id}/edit/", fields, format="json"
        )
    else:
        edited = client.patch(
            f"/simulate/api/agent-definition-operations/{definition.id}/",
            fields,
            format="json",
        )
    assert edited.status_code == status.HTTP_200_OK, edited.content


def _versions(definition):
    return list(
        AgentVersion.objects.filter(agent_definition=definition).order_by(
            "version_number"
        )
    )


def _targets(definition):
    definition = AgentDefinition.objects.get(id=definition.id)
    targets = [
        _chat_target_credentials(definition, agent_version=version)
        for version in _versions(definition)
    ]
    return [(target.server_url, target.api_key) for target in targets]


def _checked(version, preflight_status):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=preflight_status)


def _promoted(version):
    _checked(version, "passed")
    set_production(AgentVersion.objects.get(id=version.id))


def _prompt_edited(definition):
    return manual_version(
        AgentDefinition.objects.get(id=definition.id), prompt="Answer in one sentence."
    )


def _rewritten_in_place(definition):
    version = _versions(definition)[0]
    AgentVersion.objects.filter(id=version.id).update(
        configuration_snapshot={
            **version.configuration_snapshot,
            "websocket_url": NEW_URL,
        }
    )
    ProviderCredentials.objects.update_or_create(
        agent_version=version, defaults={"provider_type": "vapi", "api_key": NEW_KEY}
    )
    AgentDefinition.objects.filter(id=definition.id).update(websocket_url=NEW_URL)
    return AgentDefinition.objects.get(id=definition.id)


@pytest.mark.django_db
@pytest.mark.usefixtures("_no_preflight")
class TestEndpointKeyFollowsTheEditedVersion:
    @pytest.mark.parametrize("how", ["put", "patch"])
    @pytest.mark.parametrize(
        ("saved", "edit", "live_key", "edited"),
        [
            ({"api_key": OLD_KEY}, {"api_key": NEW_KEY}, NEW_KEY, (OLD_URL, NEW_KEY)),
            (
                {"api_key": OLD_KEY},
                {"websocket_url": SAME_HOST_URL, "api_key": NEW_KEY},
                NEW_KEY,
                (SAME_HOST_URL, NEW_KEY),
            ),
            (
                {"api_key": OLD_KEY},
                {"websocket_url": NEW_URL, "api_key": NEW_KEY},
                OLD_KEY,
                (NEW_URL, NEW_KEY),
            ),
            ({}, {"api_key": NEW_KEY}, NEW_KEY, (OLD_URL, NEW_KEY)),
            (
                {},
                {"websocket_url": NEW_URL, "api_key": NEW_KEY},
                "",
                (NEW_URL, NEW_KEY),
            ),
            (
                {"api_key": OLD_KEY},
                {"websocket_url": SAME_HOST_URL},
                OLD_KEY,
                (SAME_HOST_URL, OLD_KEY),
            ),
        ],
        ids=[
            "same_host_new_key",
            "new_path_new_key",
            "new_host_new_key",
            "first_key",
            "new_host_first_key",
            "url_only",
        ],
    )
    def test_the_live_version_keeps_its_url_and_takes_a_key_for_its_own_host(
        self, auth_client, how, saved, edit, live_key, edited
    ):
        definition = _live_endpoint(auth_client, **saved)

        _edit(auth_client, definition, how, **edit)

        assert _targets(definition) == [(OLD_URL, live_key), edited]

    def test_a_key_for_the_moved_endpoint_never_reaches_the_live_version(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key="first-new-key")

        _edit(auth_client, definition, api_key=NEW_KEY)

        targets = _targets(definition)
        assert targets[0] == (OLD_URL, OLD_KEY)
        assert targets[-1] == (NEW_URL, NEW_KEY)

    @pytest.mark.parametrize("checked", ["pending", "failed", "passed"])
    def test_a_prompt_edit_while_the_moved_version_is_a_draft_keeps_its_endpoint(
        self, auth_client, checked
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key=NEW_KEY)
        _checked(_versions(definition)[1], checked)

        version = _prompt_edited(definition)

        config = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        ).agent_payload["config"]
        assert config["url"] == NEW_URL
        assert config["target_system_prompt"] == "Answer in one sentence."
        assert version.description == "Answer in one sentence."
        assert _targets(definition) == [
            (OLD_URL, OLD_KEY),
            (NEW_URL, NEW_KEY),
            (NEW_URL, NEW_KEY),
        ]

    def test_a_prompt_edit_after_moving_production_back_keeps_its_endpoint(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key=NEW_KEY)
        first, second = _versions(definition)
        _promoted(second)
        _promoted(first)

        version = _prompt_edited(definition)

        assert version.version_number == 3
        assert _targets(definition)[-1] == (OLD_URL, OLD_KEY)

    def test_a_key_typed_after_moving_production_back_moves_the_endpoint_again(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key="first-new-key")
        first, second = _versions(definition)
        _promoted(second)
        _promoted(first)
        _edit(auth_client, definition, api_key=NEW_KEY)

        _prompt_edited(definition)

        assert _targets(definition)[-1] == (NEW_URL, NEW_KEY)

    def test_a_prompt_edit_after_returning_to_an_earlier_url_keeps_that_url(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _checked(_versions(definition)[0], "passed")
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key=NEW_KEY)
        _promoted(_versions(definition)[1])
        _edit(auth_client, definition, websocket_url=OLD_URL, api_key=OLD_KEY)

        _prompt_edited(definition)

        assert _targets(definition)[-1] == (OLD_URL, OLD_KEY)

    @pytest.mark.parametrize("how", ["put", "patch"])
    @pytest.mark.parametrize(
        "edit",
        [
            {"websocket_url": SAME_HOST_URL},
            {"websocket_url": NEW_URL, "api_key": NEW_KEY},
        ],
        ids=["same_host", "new_host"],
    )
    def test_a_sessions_limit_is_saved_with_an_endpoint_change(
        self, auth_client, how, edit
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)

        _edit(auth_client, definition, how, livekit_max_concurrency=3, **edit)

        assert [
            version.credentials.max_concurrency for version in _versions(definition)
        ] == [3, 3]
        assert _targets(definition)[0] == (OLD_URL, OLD_KEY)

    def test_a_sessions_limit_alone_is_saved_while_the_live_url_differs(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key=NEW_KEY)

        _edit(auth_client, definition, livekit_max_concurrency=3)

        assert _versions(definition)[0].credentials.max_concurrency == 3
        assert _targets(definition) == [(OLD_URL, OLD_KEY), (NEW_URL, NEW_KEY)]

    def test_a_copy_of_a_version_rewritten_in_place_keeps_its_url_beside_its_key(
        self, auth_client
    ):
        definition = _rewritten_in_place(_live_endpoint(auth_client, api_key=OLD_KEY))

        credentials_version(definition, secret_values={"ORDERS_TOKEN": "orders-token"})

        assert _targets(definition) == [(NEW_URL, NEW_KEY), (NEW_URL, NEW_KEY)]

    @pytest.mark.parametrize("url", [OLD_URL, NEW_URL], ids=["same_host", "new_host"])
    def test_a_cleared_key_leaves_the_new_version_without_one(self, auth_client, url):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)

        _edit(auth_client, definition, websocket_url=url, api_key="")

        assert _targets(definition) == [(OLD_URL, OLD_KEY), (url, "")]
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=_versions(definition)[-1]
        )
        assert version_credential_names(runtime) == []

    def test_a_cleared_key_does_not_return_with_the_next_url_edit(self, auth_client):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, api_key="")

        _edit(auth_client, definition, websocket_url=SAME_HOST_URL)

        assert _targets(definition) == [
            (OLD_URL, OLD_KEY),
            (OLD_URL, ""),
            (SAME_HOST_URL, ""),
        ]

    def test_an_agent_left_without_a_key_moves_again_without_typing_one(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key="")

        _edit(auth_client, definition, websocket_url=THIRD_URL)

        assert _targets(definition) == [
            (OLD_URL, OLD_KEY),
            (NEW_URL, ""),
            (THIRD_URL, ""),
        ]

    def test_saving_the_moved_endpoint_again_leaves_the_live_version_alone(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        moved = {"websocket_url": NEW_URL, "api_key": NEW_KEY}
        _edit(auth_client, definition, **moved)

        _edit(auth_client, definition, **moved)

        assert _targets(definition) == [(OLD_URL, OLD_KEY), (NEW_URL, NEW_KEY)]

    def test_a_key_held_only_on_the_credential_row_survives_a_url_edit(
        self, auth_client
    ):
        definition = _live_endpoint(auth_client)
        ProviderCredentials.objects.update_or_create(
            agent_version=_versions(definition)[0],
            defaults={"provider_type": "vapi", "api_key": OLD_KEY},
        )

        _edit(auth_client, definition, websocket_url=SAME_HOST_URL)

        assert _targets(definition) == [(OLD_URL, OLD_KEY), (SAME_HOST_URL, OLD_KEY)]

    def test_moving_back_restores_a_version_rewritten_in_place(self, auth_client):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        version = _versions(definition)[0]
        AgentVersion.objects.filter(id=version.id).update(
            configuration_snapshot={
                **version.configuration_snapshot,
                "websocket_url": NEW_URL,
            }
        )
        AgentDefinition.objects.filter(id=definition.id).update(websocket_url=NEW_URL)

        _edit(auth_client, definition, websocket_url=OLD_URL, api_key=OLD_KEY)

        assert _targets(definition) == [(OLD_URL, OLD_KEY)]

    def test_the_live_versions_key_is_sent_only_to_its_own_endpoint(self, auth_client):
        definition = _live_endpoint(auth_client, api_key=OLD_KEY)
        _edit(auth_client, definition, websocket_url=NEW_URL, api_key=NEW_KEY)
        definition.refresh_from_db()
        live = _versions(definition)[0]
        target = _build_target(definition, agent_version=live)

        def chat_key(url):
            return _resolve_provider_credential(
                target["secret_refs"]["api_key"],
                {},
                organization_id=str(definition.organization_id),
                endpoint_url=url,
            )

        assert target["config"]["url"] == OLD_URL
        assert chat_key(OLD_URL) == OLD_KEY
        with pytest.raises(ApplicationError) as chat_refused:
            chat_key(NEW_URL)
        assert chat_refused.value.type == "target_endpoint_changed"

        assert _resolve_for(live, OLD_URL)[TARGET_KEY] == OLD_KEY
        with pytest.raises(HostedHarnessError) as build_refused:
            _resolve_for(live, NEW_URL)
        assert build_refused.value.code == "endpoint_key_refused"

        connection, secrets = connected_agent_connection(definition.organization, live)
        assert connection["config"]["url"] == OLD_URL
        assert secrets == {"API_KEY": OLD_KEY}
