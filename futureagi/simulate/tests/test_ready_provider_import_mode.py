"""A connected version must not turn a ready-world binding into a direct call."""

from types import SimpleNamespace

import pytest

from simulate.services.harness_agent_versions import apply_agent_version


@pytest.mark.parametrize("connector", ["retell", "retell_chat", "vapi"])
@pytest.mark.parametrize("kind", ["adaptation", "release_composition", "ordinary"])
def test_connected_provider_version_keeps_ready_world_import(connector, kind):
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    runtime = SimpleNamespace(
        agent_payload={
            "connector": connector,
            "mode": "connect_only",
            "config": {target_key: "version-target", "target_speaks_first": True},
        },
        credential_names=["VAPI_API_KEY" if connector == "vapi" else "RETELL_API_KEY"],
        credential_fingerprints={},
        source_kind="provider",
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

        _connected_build_source(runtime, payload)
    else:
        apply_agent_version(payload, runtime)

    expected = "connect_only" if kind == "ordinary" else "provider_import"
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
