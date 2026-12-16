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
@pytest.mark.parametrize(
    "kind", ["adaptation", "release_composition", "ordinary", "ordinary-github"]
)
def test_connected_provider_version_keeps_ready_world_import(
    connector, stored_connector, kind
):
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    runtime = _connected_runtime(connector, stored_connector)
    payload = {
        "agent": {
            "connector": connector,
            "mode": "provider_import",
            "config": {target_key: "old-target"},
            "secret_refs": {runtime.credential_names[0]: "existing-reference"},
        },
        "metadata": {kind: {"suite": "ready-suite"}},
    }
    if kind == "ordinary-github":
        payload["source"] = dict(_GITHUB_SOURCE)
        payload["agent"]["config"].update(_WEBHOOK_CONFIG)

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
    elif kind == "ordinary-github":
        from simulate.services.harness_provider import _connected_build_source

        assert _connected_build_source(runtime, payload) == _GITHUB_SOURCE
    else:
        apply_agent_version(payload, runtime)

    expected = "connect_only" if kind == "ordinary" else "provider_import"
    assert payload["agent"]["connector"] == connector
    assert payload["agent"]["mode"] == expected
    assert payload["agent"]["config"] == {
        target_key: "version-target",
        "target_speaks_first": True,
        **(_WEBHOOK_CONFIG if kind == "ordinary-github" else {}),
    }
    assert set(payload["agent"]["secret_refs"]) == set(runtime.credential_names)
    if kind == "adaptation":
        assert (
            payload["agent"]["secret_refs"][runtime.credential_names[0]]
            == "existing-reference"
        )
    assert runtime.agent_payload["mode"] == "connect_only"
    assert runtime.agent_payload["connector"] == stored_connector


_GITHUB_SOURCE = {"kind": "github", "repository": "acme/agent", "visibility": "public"}
_WEBHOOK_CONFIG = {
    "tool_path": "/tools",
    "event_path": "/events",
    "public_capability": "target_http",
    "lifecycle_manifest": "alk.yaml",
}


def _connected_runtime(connector: str, stored_connector: str) -> SimpleNamespace:
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    return SimpleNamespace(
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


@pytest.mark.parametrize("connector", ["vapi", "retell"])
def test_a_run_keeps_the_environments_provider_import_and_webhooks(connector):
    """A run of a repo-backed clone environment pinned to its connected version."""
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    runtime = _connected_runtime(connector, connector)
    payload = {
        "agent": {
            "connector": connector,
            "mode": "provider_import",
            "config": {target_key: "old-target", **_WEBHOOK_CONFIG},
            "secret_refs": {
                "DB_URL": _REPO_REF,
                runtime.credential_names[0]: "stale-environment-reference",
            },
        },
        "source": dict(_GITHUB_SOURCE),
        "metadata": {},
    }

    apply_agent_version(payload, runtime, environment_id="environment")

    assert payload["agent"]["mode"] == "provider_import"
    assert payload["agent"]["config"] == {
        target_key: "version-target",
        "target_speaks_first": True,
        **_WEBHOOK_CONFIG,
    }
    assert payload["source"] == _GITHUB_SOURCE
    refs = payload["agent"]["secret_refs"]
    # The repo's tool-server key the environment was built with still resolves.
    assert refs["DB_URL"] == _REPO_REF
    assert refs[runtime.credential_names[0]] != "stale-environment-reference"


_REPO_REF = {"manager": "platform", "key": "hosted-secret/db-url"}


@pytest.mark.parametrize("kind", ["adaptation", "release_composition"])
def test_a_ready_world_binding_on_a_bundle_runtime_keeps_provider_import(kind):
    runtime = _connected_runtime("vapi", "vapi")
    runtime.source_kind = "bundle"
    payload = {
        "agent": {
            "connector": "vapi",
            "mode": "provider_import",
            "config": {"assistant_id": "old-target"},
            "secret_refs": {"DB_URL": _REPO_REF},
        },
        "metadata": {kind: {"suite": "ready-suite"}},
    }

    apply_agent_version(payload, runtime)

    assert payload["agent"]["mode"] == "provider_import"
    assert set(payload["agent"]["secret_refs"]) == {"VAPI_API_KEY"}


def test_a_repo_build_on_a_code_version_runtime_is_unchanged():
    runtime = _connected_runtime("vapi", "vapi")
    runtime.source_kind = "bundle"
    payload = {
        "agent": {
            "connector": "vapi",
            "mode": "provider_import",
            "config": {"assistant_id": "old-target", **_WEBHOOK_CONFIG},
            "secret_refs": {"DB_URL": _REPO_REF},
        },
        "source": dict(_GITHUB_SOURCE),
        "metadata": {},
    }

    apply_agent_version(payload, runtime)

    assert payload["agent"]["mode"] == "connect_only"
    assert "tool_path" not in payload["agent"]["config"]
    assert set(payload["agent"]["secret_refs"]) == {"VAPI_API_KEY"}


@pytest.mark.parametrize("connector", ["vapi", "retell"])
def test_an_environment_backed_request_is_unchanged(connector):
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    runtime = _connected_runtime(connector, connector)
    payload = {
        "agent": {
            "connector": connector,
            "mode": "environment_backed",
            "config": {"lifecycle_manifest": "deploy/alk.yaml"},
            "secret_refs": {},
        },
        "source": dict(_GITHUB_SOURCE),
        "metadata": {},
    }

    apply_agent_version(payload, runtime)

    assert payload["agent"]["mode"] == "connect_only"
    assert payload["agent"]["config"] == {
        target_key: "version-target",
        "target_speaks_first": True,
    }
