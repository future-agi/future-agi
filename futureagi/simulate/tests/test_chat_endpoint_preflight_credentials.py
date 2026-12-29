"""Regression tests ensuring non-voice / chat-endpoint credentials never alias to VAPI_API_KEY."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from rest_framework import status

from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_versions import connected_payload, manual_version
from simulate.services.harness_agent_versions import (
    _key_fields,
    _row_values,
    chat_endpoint_adaptation_key,
    create_agent_version,
    preflight_agent_version,
    redaction_values_for,
    stored_version_values,
    version_credential_names,
    version_values_for,
)
from simulate.services.harness_releases import connected_agent_connection
from simulate.services.hosted_harness_read_scrub import (
    resolve_version_runtime_read_scrub_context,
)
from simulate.services.hosted_runner import TARGET_API_KEY_ENV, _build_target
from simulate.services.voice_binding import MARKER

NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
CHAT_URL = "https://agent.acme.test/v1/chat/completions"
OTHER_URL = "https://elsewhere.acme.test/v1/chat/completions"
PHONE = "+14155550123"
CREDENTIALS = HarnessAgentVersionRuntime.Trigger.CREDENTIALS


def _fake_401(*args, **kwargs):
    response = requests.Response()
    response.status_code = 401
    response._content = b'{"message":"Unauthorized"}'
    return response


def _row(
    *,
    provider_type,
    api_key="sk-secret",
    api_secret="",
    server_url="",
    assistant_id="",
    agent_name="",
    snapshot=None,
    def_provider="",
    def_agent_type="text",
    listed=(),
    on_agent=None,
    **def_fields,
):
    definition = SimpleNamespace(
        provider=def_provider,
        agent_type=def_agent_type,
        **def_fields,
        **(on_agent or {}),
    )
    version = SimpleNamespace(
        configuration_snapshot=snapshot if snapshot is not None else {},
        agent_definition=definition,
        harness_runtime=SimpleNamespace(
            credential_fingerprints=dict.fromkeys(listed, "fingerprint")
        ),
    )
    return SimpleNamespace(
        provider_type=provider_type,
        api_key=api_key,
        api_secret=api_secret,
        server_url=server_url,
        assistant_id=assistant_id,
        agent_name=agent_name,
        agent_version=version,
        agent_definition=definition,
        get_api_key=lambda: api_key,
        get_api_secret=lambda: api_secret,
    )


class TestRowValuesAndKeyFields:
    def test_unknown_or_others_provider_type_never_aliases_to_vapi(self):
        others_row = _row(provider_type="others", def_provider="others")
        empty_row = _row(provider_type="", def_provider="others")

        assert _row_values(others_row) == {}
        assert _row_values(empty_row) == {}
        assert _row_values(others_row, allow_chat_endpoint=True) == {
            TARGET_API_KEY_ENV: "sk-secret"
        }
        assert _key_fields("others") == (("api_key", None), ("api_secret", None))
        assert _key_fields("") == (("api_key", None), ("api_secret", None))

    def test_unbound_chat_endpoint_vapi_fallback_row_never_aliases_to_vapi(self):
        row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            snapshot={"provider": "others", "agent_type": "text"},
            def_provider="others",
            def_agent_type="text",
        )

        assert _row_values(row) == {}
        assert _row_values(row, allow_chat_endpoint=True) == {
            TARGET_API_KEY_ENV: "sk-secret"
        }

    @pytest.mark.parametrize("label", ["http", "chat_endpoint"])
    def test_http_chat_key_not_listed_as_vapi_is_the_endpoint_key(self, label):
        row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            def_provider=label,
            listed=(TARGET_API_KEY_ENV,),
        )

        assert _row_values(row) == {}
        assert _row_values(row, allow_chat_endpoint=True) == {
            TARGET_API_KEY_ENV: "sk-secret"
        }

    @pytest.mark.parametrize("label", ["phone", "livekit_bridge", "retell"])
    def test_vapi_key_listed_by_its_version_is_read_under_any_connector_label(
        self, label
    ):
        named = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            def_provider=label,
            def_agent_type="voice",
            listed=("VAPI_API_KEY",),
        )
        unnamed = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            def_provider=label,
            def_agent_type="voice",
        )

        assert _row_values(named) == {"VAPI_API_KEY": "sk-secret"}
        assert _row_values(unnamed) == {}

    @pytest.mark.parametrize("label", ["others", "bland", "eleven_labs"])
    def test_agents_page_key_listed_as_vapi_by_an_older_version_stays_unread(
        self, label
    ):
        row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            def_provider=label,
            listed=("VAPI_API_KEY",),
        )

        assert _row_values(row) == {}

    @pytest.mark.parametrize(
        "changed, expected",
        [
            ({}, {"VAPI_API_KEY": "sk-secret"}),
            ({"on_agent": {"api_key": "sk-secret"}}, {}),
            ({"websocket_url": CHAT_URL}, {}),
            ({"on_agent": {"assistant_id": "agent-1"}}, {}),
            ({"contact_number": ""}, {}),
            ({"def_agent_type": "text"}, {}),
            ({"def_provider": "eleven_labs"}, {}),
            ({"def_provider": "twilio"}, {}),
            ({"def_provider": "bland"}, {}),
            ({"listed": ()}, {}),
        ],
        ids=[
            "phone-agent",
            "own-key",
            "own-endpoint",
            "own-assistant",
            "no-number",
            "chat",
            "eleven-labs",
            "twilio",
            "bland",
            "not-listed",
        ],
    )
    def test_vapi_key_given_by_name_is_read_for_a_phone_agent_alone(
        self, changed, expected
    ):
        row = _row(
            **{
                "provider_type": ProviderCredentials.ProviderType.VAPI,
                "def_provider": "others",
                "def_agent_type": "voice",
                "listed": ("VAPI_API_KEY",),
                "contact_number": PHONE,
                **changed,
            }
        )

        assert _row_values(row) == expected
        assert _row_values(row, unread_alias="ROW_API_KEY") == (
            expected or {"ROW_API_KEY": "sk-secret"}
        )

    def test_bland_row_never_aliases_to_vapi(self):
        stamped = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            assistant_id="pathway-1",
            snapshot={MARKER: {"provider": "bland"}, "provider": "bland"},
            def_provider="bland",
            def_agent_type="voice",
        )
        unstamped = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            assistant_id="pathway-1",
            snapshot={"provider": "bland"},
            def_provider="bland",
            def_agent_type="voice",
        )

        assert _row_values(stamped) == {}
        assert _row_values(unstamped) == {}
        assert _row_values(unstamped, allow_chat_endpoint=True) == {}

    def test_real_voice_and_code_agent_vapi_rows_keep_expected_aliases(self):
        vapi_row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            assistant_id="asst-1",
            snapshot={MARKER: {"provider": "vapi"}, "provider": "vapi"},
            def_provider="vapi",
            def_agent_type="voice",
        )
        code_agent_row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            snapshot={},
            def_provider="",
            def_agent_type="text",
        )
        http_code_agent_row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            snapshot={"provider": "http"},
            def_provider="http",
            def_agent_type="text",
            listed=("VAPI_API_KEY",),
        )
        retell_row = _row(
            provider_type=ProviderCredentials.ProviderType.RETELL,
            assistant_id="agent-1",
            snapshot={"provider": "retell"},
            def_provider="retell",
            def_agent_type="voice",
        )
        livekit_row = _row(
            provider_type=ProviderCredentials.ProviderType.LIVEKIT,
            api_key="lk-key",
            api_secret="lk-secret",
            server_url="wss://lk.example.test",
            agent_name="worker-1",
            snapshot={"provider": "livekit"},
            def_provider="livekit",
            def_agent_type="voice",
        )

        assert _row_values(vapi_row) == {"VAPI_API_KEY": "sk-secret"}
        assert _row_values(code_agent_row) == {"VAPI_API_KEY": "sk-secret"}
        assert _row_values(http_code_agent_row) == {"VAPI_API_KEY": "sk-secret"}
        assert _row_values(retell_row) == {"RETELL_API_KEY": "sk-secret"}
        assert _row_values(livekit_row) == {
            "LIVEKIT_URL": "wss://lk.example.test",
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        }
        assert _key_fields(ProviderCredentials.ProviderType.VAPI) == (
            ("api_key", "VAPI_API_KEY"),
            ("api_secret", None),
        )
        assert _key_fields(ProviderCredentials.ProviderType.RETELL) == (
            ("api_key", "RETELL_API_KEY"),
            ("api_secret", None),
        )


@pytest.mark.django_db
class TestChatEndpointPreflightCredentials:
    @pytest.fixture(autouse=True)
    def versioning_on(self, settings):
        settings.HARNESS_VERSIONING_ENABLED = True
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
        settings.HARNESS_PROVIDER = "hosted"

    def _connect_authenticated_chat_endpoint(self, auth_client, *, api_key):
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            {
                "agent_name": f"Chat Endpoint {uuid.uuid4().hex[:8]}",
                "agent_type": "text",
                "provider": "others",
                "websocket_url": CHAT_URL,
                "authentication_method": "api_key",
                "api_key": api_key,
                "model": "gpt-4o-mini",
                "description": "Answer support questions briefly.",
                "commit_message": "Connected from Agents",
                "inbound": True,
                "languages": ["en"],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content
        return AgentDefinition.objects.get(id=response.json()["agent"]["id"])

    def _agent_without_runtime(
        self, organization, workspace, *, provider, agent_type="text", snapshot=None
    ):
        definition = AgentDefinition.no_workspace_objects.create(
            agent_name=f"Older agent {uuid.uuid4().hex[:8]}",
            agent_type=agent_type,
            provider=provider,
            websocket_url=CHAT_URL if agent_type == "text" else None,
            description="Help customers.",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.no_workspace_objects.create(
            agent_definition=definition,
            version_number=1,
            status=AgentVersion.StatusChoices.ACTIVE,
            organization=organization,
            workspace=workspace,
            description="Help customers.",
            commit_message="initial",
            configuration_snapshot=snapshot or {},
        )
        return definition, version

    def _runtime(self, version):
        return HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=version.id
        )

    def _key_a_run_sends(self, definition, version):
        target = _build_target(
            AgentDefinition.no_workspace_objects.get(id=definition.id),
            agent_version=AgentVersion.no_workspace_objects.get(id=version.id),
        )
        ref = target["secret_refs"].get("api_key")
        if ref is None:
            return None
        row = ProviderCredentials.objects.get(id=ref["credential_id"])
        assert row.agent_version_id == version.id
        return row.get_api_key()

    def test_authenticated_chat_endpoint_preflight_never_probes_vapi_and_activates(
        self, auth_client
    ):
        secret = "sk-private-chat-endpoint-token"
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key=secret
        )
        version = AgentVersion.objects.get(agent_definition=definition)

        assert ProviderCredentials.objects.filter(agent_version=version).exists()

        probed = []

        def record_probe(method, url, **kwargs):
            probed.append((method, url, kwargs))
            return _fake_401()

        with (
            patch(
                "simulate.services.harness_credential_probes._request",
                side_effect=record_probe,
            ),
            patch(NUDGE),
        ):
            result = preflight_agent_version(version)

        assert probed == [], f"Unexpected credential probe requests: {probed}"
        assert result.status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
        version.refresh_from_db()
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        assert definition.active_version.id == version.id

        values = stored_version_values(version.id)
        assert values == {TARGET_API_KEY_ENV: secret}
        assert "VAPI_API_KEY" not in values

        preflight = auth_client.get(
            f"/simulate/agent-definitions/{definition.id}/build-preflight/"
        )
        assert preflight.status_code == status.HTTP_200_OK, preflight.content
        body = preflight.json()
        assert body["ok"] is True
        assert body["version_id"] == str(version.id)

        conn, secrets = connected_agent_connection(definition.organization, version)
        assert conn["connector"] == "http"
        assert conn["config"]["url"] == CHAT_URL
        assert secrets == {"API_KEY": secret}

    def test_chat_endpoint_child_versions_do_not_inherit_vapi_key_or_probe_vapi(
        self, auth_client, user
    ):
        secret = "sk-private-chat-endpoint-v1"
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key=secret
        )
        v1 = AgentVersion.objects.get(agent_definition=definition)
        probed = []

        def record_probe(method, url, **kwargs):
            probed.append((method, url, kwargs))
            return _fake_401()

        with (
            patch(
                "simulate.services.harness_credential_probes._request",
                side_effect=record_probe,
            ),
            patch(NUDGE),
        ):
            assert (
                preflight_agent_version(v1).status
                == HarnessAgentVersionRuntime.PreflightStatus.PASSED
            )
            v2 = manual_version(definition, prompt="Updated concise prompt.", user=user)
            assert (
                preflight_agent_version(v2).status
                == HarnessAgentVersionRuntime.PreflightStatus.PASSED
            )
            v2_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
                agent_version=v2
            )
            assert "VAPI_API_KEY" not in (v2_runtime.credential_fingerprints or {})
            assert stored_version_values(v2.id) == {TARGET_API_KEY_ENV: secret}

            edit_resp = auth_client.put(
                f"/simulate/agent-definitions/{definition.id}/edit/",
                {
                    "websocket_url": "https://agent-v2.acme.test/v1/chat/completions",
                    "api_key": "sk-private-chat-endpoint-v3",
                },
                format="json",
            )
            assert edit_resp.status_code == status.HTTP_200_OK, edit_resp.content
            v3 = (
                AgentVersion.objects.filter(agent_definition=definition)
                .order_by("-version_number")
                .first()
            )
            assert (
                preflight_agent_version(v3).status
                == HarnessAgentVersionRuntime.PreflightStatus.PASSED
            )

        assert probed == [], f"Unexpected credential probe requests: {probed}"
        v3_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=v3
        )
        assert "VAPI_API_KEY" not in (v3_runtime.credential_fingerprints or {})
        assert stored_version_values(v3.id) == {
            TARGET_API_KEY_ENV: "sk-private-chat-endpoint-v3"
        }
        assert "VAPI_API_KEY" not in stored_version_values(v1.id)
        assert "VAPI_API_KEY" not in stored_version_values(v2.id)

    def test_legacy_orm_chat_endpoint_without_runtime_reads_target_api_key_not_vapi(
        self, organization, workspace
    ):
        definition = AgentDefinition.no_workspace_objects.create(
            agent_name="Legacy HTTP Chat",
            agent_type="text",
            provider="others",
            assistant_id="",
            websocket_url=CHAT_URL,
            model="gpt-4o-mini",
            description="Help customers.",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.no_workspace_objects.create(
            agent_definition=definition,
            version_number=1,
            version_name="v1",
            organization=organization,
            workspace=workspace,
            description="Help customers.",
            commit_message="initial",
            configuration_snapshot={},
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-legacy-chat-key",
        )

        values = version_values_for(None, version.id, job=None)
        assert values == {TARGET_API_KEY_ENV: "sk-legacy-chat-key"}
        assert "VAPI_API_KEY" not in values

        conn, secrets = connected_agent_connection(organization, version)
        assert conn["connector"] == "http"
        assert secrets == {"API_KEY": "sk-legacy-chat-key"}

    def test_run_on_an_edited_version_sends_the_saved_key(self, auth_client, user):
        secret = "sk-private-chat-endpoint-token"
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key=secret
        )
        v1 = AgentVersion.objects.get(agent_definition=definition)

        v2 = manual_version(definition, prompt="Updated concise prompt.", user=user)

        assert v2.id != v1.id
        assert self._key_a_run_sends(definition, v2) == secret
        assert stored_version_values(v2.id) == {TARGET_API_KEY_ENV: secret}
        assert version_credential_names(self._runtime(v2)) == [TARGET_API_KEY_ENV]
        detail = auth_client.get(
            f"/simulate/agent-definitions/{definition.id}/versions/{v2.id}/"
        )
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert detail.json()["api_key"] == mask_key(secret)

    @pytest.mark.parametrize(
        "change, moved, expected",
        [
            ({"secret_values": {TARGET_API_KEY_ENV: "sk-new"}}, False, "sk-new"),
            ({"remove_names": [TARGET_API_KEY_ENV]}, False, None),
            ({}, True, None),
            ({"secret_values": {TARGET_API_KEY_ENV: "sk-new"}}, True, "sk-new"),
        ],
        ids=["replaced", "removed", "moved", "moved-with-a-new-key"],
    )
    def test_changed_endpoint_key_never_leaves_the_old_one_on_the_new_version(
        self, auth_client, change, moved, expected
    ):
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key="sk-old-chat-endpoint-token"
        )
        v1 = AgentVersion.objects.get(agent_definition=definition)
        payload = self._runtime(v1).agent_payload
        if moved:
            payload = {**payload, "config": {**payload["config"], "url": OTHER_URL}}

        v2 = create_agent_version(
            definition,
            parent=v1,
            env=None,
            agent_payload=payload,
            trigger=CREDENTIALS,
            activate=False,
            **change,
        )

        assert v2.id != v1.id
        assert self._key_a_run_sends(definition, v2) == expected
        assert stored_version_values(v2.id) == (
            {TARGET_API_KEY_ENV: expected} if expected else {}
        )
        assert self._key_a_run_sends(definition, v1) == "sk-old-chat-endpoint-token"

    def test_version_listing_the_chat_key_as_vapi_names_only_values_it_holds(
        self, auth_client, user
    ):
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key="sk-private-chat-endpoint-token"
        )
        child = manual_version(definition, prompt="Edited earlier.", user=user)
        runtime = self._runtime(child)
        fingerprints = runtime.credential_fingerprints
        runtime.credential_fingerprints = {
            **fingerprints,
            "VAPI_API_KEY": fingerprints[TARGET_API_KEY_ENV],
        }
        runtime.save(update_fields=["credential_fingerprints"])

        names = version_credential_names(self._runtime(child))

        assert names == [TARGET_API_KEY_ENV]
        assert set(names) == set(stored_version_values(child.id))

    def test_vapi_key_named_on_a_chat_endpoint_is_kept_apart_from_its_own_key(
        self, auth_client
    ):
        secret = "sk-private-chat-endpoint-token"
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key=secret
        )
        v1 = AgentVersion.objects.get(agent_definition=definition)

        v2 = create_agent_version(
            definition,
            parent=v1,
            env=None,
            secret_values={"VAPI_API_KEY": "val-vapi"},
            trigger=CREDENTIALS,
            activate=False,
        )
        v3 = create_agent_version(
            definition,
            parent=v2,
            env=None,
            remove_names=[TARGET_API_KEY_ENV],
            trigger=CREDENTIALS,
            activate=False,
        )

        assert stored_version_values(v2.id) == {
            TARGET_API_KEY_ENV: secret,
            "VAPI_API_KEY": "val-vapi",
        }
        assert "VAPI_API_KEY" in version_credential_names(self._runtime(v2))
        assert self._key_a_run_sends(definition, v2) == secret
        assert stored_version_values(v3.id) == {"VAPI_API_KEY": "val-vapi"}
        assert self._key_a_run_sends(definition, v3) is None
        assert (
            chat_endpoint_adaptation_key(
                definition.organization_id, v3, TARGET_API_KEY_ENV
            )
            == ""
        )

    @pytest.mark.parametrize("provider", ["phone", "others"])
    def test_vapi_key_named_on_a_voice_agent_of_another_provider_is_read_back(
        self, organization, workspace, provider
    ):
        definition, version = self._agent_without_runtime(
            organization, workspace, provider=provider, agent_type="voice"
        )

        child = create_agent_version(
            definition,
            parent=version,
            env=None,
            secret_values={"VAPI_API_KEY": "val-vapi"},
            trigger=CREDENTIALS,
            activate=False,
        )

        assert stored_version_values(child.id) == {"VAPI_API_KEY": "val-vapi"}
        assert version_credential_names(self._runtime(child)) == ["VAPI_API_KEY"]

    def _phone_version_with_its_key_on_the_row(self, organization, workspace, **fields):
        definition = AgentDefinition.no_workspace_objects.create(
            agent_name=f"Phone agent {uuid.uuid4().hex[:8]}",
            agent_type="voice",
            provider="others",
            contact_number=PHONE,
            description="Help callers.",
            inbound=True,
            organization=organization,
            workspace=workspace,
            **fields,
        )
        version = create_agent_version(
            definition,
            parent=None,
            env=None,
            prompt="Help callers.",
            agent_payload=connected_payload(
                "phone",
                target=PHONE,
                inbound=True,
                speaks_first=None,
                prompt="Help callers.",
            ),
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            activate=False,
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="val-row-key",
            max_concurrency=9,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(credential_fingerprints={"VAPI_API_KEY": "listed-earlier"})
        return definition, version

    def test_phone_agent_keeps_the_vapi_key_an_older_version_holds_on_its_row(
        self, organization, workspace, user
    ):
        definition, version = self._phone_version_with_its_key_on_the_row(
            organization, workspace
        )

        edited = manual_version(definition, prompt="Help callers fast.", user=user)
        replaced = create_agent_version(
            definition,
            parent=edited,
            env=None,
            secret_values={"VAPI_API_KEY": "val-new-key"},
            trigger=CREDENTIALS,
            activate=False,
        )

        assert edited.id != version.id
        for one, key in (
            (version, "val-row-key"),
            (edited, "val-row-key"),
            (replaced, "val-new-key"),
        ):
            assert stored_version_values(one.id) == {"VAPI_API_KEY": key}
            assert version_credential_names(self._runtime(one)) == ["VAPI_API_KEY"]
            row = ProviderCredentials.objects.get(agent_version=one)
            assert row.max_concurrency == 9

    def test_phone_agent_with_its_own_key_never_names_it_as_a_vapi_key(
        self, organization, workspace
    ):
        _, version = self._phone_version_with_its_key_on_the_row(
            organization, workspace, api_key="val-row-key"
        )

        assert stored_version_values(version.id) == {}
        assert version_credential_names(self._runtime(version)) == []

    @pytest.mark.parametrize("named", [False, True])
    def test_a_key_only_the_row_holds_is_masked_and_read_by_no_run(
        self, auth_client, named
    ):
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key="sk-first-chat-endpoint-token"
        )
        version = AgentVersion.objects.get(agent_definition=definition)
        held = {TARGET_API_KEY_ENV: "sk-first-chat-endpoint-token"}
        if named:
            version = create_agent_version(
                definition,
                parent=version,
                env=None,
                secret_values={"VAPI_API_KEY": "val-vapi"},
                trigger=CREDENTIALS,
                activate=False,
            )
            held["VAPI_API_KEY"] = "val-vapi"
        row = ProviderCredentials.objects.get(agent_version=version)
        row.api_key = "sk-second-chat-endpoint-token"
        row.save()

        masked = redaction_values_for(
            definition.organization_id, version.id, environment=None
        )
        scrub = resolve_version_runtime_read_scrub_context(
            version, self._runtime(version)
        )

        expected = {*held.values(), "sk-second-chat-endpoint-token"}
        assert set(masked.values()) == expected
        assert set(scrub.secret_values) == expected
        assert scrub.held_values_unavailable is False
        assert stored_version_values(version.id) == held

    def test_vapi_key_named_on_an_http_agent_is_read_back(
        self, organization, workspace
    ):
        definition = AgentDefinition.no_workspace_objects.create(
            agent_name="Built HTTP agent",
            agent_type="text",
            provider="http",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )

        version = create_agent_version(
            definition,
            parent=None,
            env=None,
            agent_payload=connected_payload(
                "http", target=CHAT_URL, inbound=True, speaks_first=None
            ),
            secret_values={"VAPI_API_KEY": "val-vapi"},
            trigger=CREDENTIALS,
            activate=False,
        )

        assert stored_version_values(version.id) == {"VAPI_API_KEY": "val-vapi"}
        assert version_credential_names(self._runtime(version)) == ["VAPI_API_KEY"]

    @pytest.mark.parametrize("provider", ["others", "http"])
    @pytest.mark.parametrize(
        "snapshot, kept",
        [({}, True), ({"websocket_url": OTHER_URL}, False)],
        ids=["same-endpoint", "endpoint-moved-since"],
    )
    def test_editing_an_agent_whose_key_is_only_on_its_row_keeps_it_for_its_endpoint(
        self, organization, workspace, user, provider, snapshot, kept
    ):
        definition, version = self._agent_without_runtime(
            organization, workspace, provider=provider, snapshot=snapshot
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-older-chat-key",
        )

        child = manual_version(definition, prompt="Be concise.", user=user)

        assert child.id != version.id
        assert stored_version_values(child.id) == (
            {TARGET_API_KEY_ENV: "sk-older-chat-key"} if kept else {}
        )
        row = ProviderCredentials.objects.get(agent_version=child)
        assert row.get_api_key() == ("sk-older-chat-key" if kept else "")
        if provider == "others":
            assert self._key_a_run_sends(definition, child) == (
                "sk-older-chat-key" if kept else None
            )

    @pytest.mark.parametrize("provider", ["", "http"])
    def test_adaptation_reads_the_key_of_a_chat_agent_without_an_others_label(
        self, organization, workspace, provider
    ):
        definition, version = self._agent_without_runtime(
            organization, workspace, provider=provider
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-older-chat-key",
        )

        assert (
            chat_endpoint_adaptation_key(organization.id, version, TARGET_API_KEY_ENV)
            == "sk-older-chat-key"
        )
