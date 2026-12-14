"""A connected version must not turn a ready-world binding into a direct call."""

from types import SimpleNamespace

import pytest

from simulate.services.harness_agent_versions import apply_agent_version


@pytest.mark.parametrize(
    ("connector", "stored_connector"),
    [
        ("retell", "retell"),
        ("retell_chat", "retell_chat"),
        ("vapi", "vapi"),
        ("retell_chat", "retell"),
    ],
    ids=["retell", "retell_chat", "vapi", "legacy-retell-chat"],
)
@pytest.mark.parametrize("kind", ["adaptation", "release_composition", "ordinary"])
def test_connected_provider_version_keeps_ready_world_import(
    connector, stored_connector, kind
):
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    runtime = SimpleNamespace(
        agent_version=SimpleNamespace(
            id="connected-version",
            agent_definition_id="connected-agent",
            configuration_snapshot={"version": 1},
        ),
        agent_payload={
            "connector": stored_connector,
            "mode": "connect_only",
            "config": {target_key: "version-target", "target_speaks_first": True},
        },
        credential_names=["VAPI_API_KEY" if connector == "vapi" else "RETELL_API_KEY"],
        credential_fingerprints={},
        source_kind="provider",
        source={},
        agent_definition_id=None,
    )
    payload = {
        "agent": {
            "connector": connector,
            "mode": "provider_import",
            "config": {target_key: "old-target"},
            "secret_refs": {runtime.credential_names[0]: "existing-reference"},
        },
        "metadata": {kind: {"suite": "ready-suite"}},
    }

    if kind == "adaptation":
        from simulate.services.harness_provider import _connected_build_source
        from simulate.services.harness_releases import agent_reference

        original_reference = agent_reference(
            runtime.agent_version, connector, payload["agent"]["config"]
        )
        payload["metadata"][kind]["agent"] = original_reference
        _connected_build_source(runtime, payload)
        assert payload["metadata"][kind]["agent"] == agent_reference(
            runtime.agent_version, connector, payload["agent"]["config"]
        )
        assert (
            payload["metadata"][kind]["agent"]["agent_config_digest"]
            != original_reference["agent_config_digest"]
        )
    else:
        apply_agent_version(payload, runtime)

    expected = "connect_only" if kind == "ordinary" else "provider_import"
    assert payload["agent"]["connector"] == connector
    assert payload["agent"]["mode"] == expected
    assert payload["agent"]["config"] == {
        target_key: "version-target",
        "target_speaks_first": True,
    }
    assert set(payload["agent"]["secret_refs"]) == set(runtime.credential_names)
    if kind == "adaptation":
        assert (
            payload["agent"]["secret_refs"][runtime.credential_names[0]]
            == "existing-reference"
        )
    assert runtime.agent_payload["mode"] == "connect_only"
    assert runtime.agent_payload["connector"] == stored_connector
