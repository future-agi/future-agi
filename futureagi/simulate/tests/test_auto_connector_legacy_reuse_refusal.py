"""Refuse automatic-connector runs reusing legacy agent versions before spend."""

from types import SimpleNamespace
from unittest.mock import patch

from simulate.services import harness_provider
from simulate.services.harness_agent_versions import (
    LEGACY_VERSION_REFUSAL,
    agent_version_secret_ref,
)


def _fake_runtime(*, legacy: bool, names: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        id="rt-1",
        agent_version_id="ver-1",
        agent_definition_id="def-1",
        preflight_status="passed",
        credential_names=names,
        credential_fingerprints={},
        credential_blob=b"" if legacy else b"encrypted-blob",
        agent_payload={"connector": "auto"},
    )


def test_legacy_reused_version_refusal_blocks_legacy_runtime_with_names():
    legacy = _fake_runtime(legacy=True, names=["OPENAI_API_KEY"])
    with patch(
        "simulate.services.harness_agent_versions.own_credential_set",
        return_value=False,
    ):
        refusal = harness_provider._legacy_reused_version_refusal(legacy)

    assert refusal is not None
    assert refusal.code == "credential_missing"
    assert refusal.status_code == 422
    assert refusal.message == LEGACY_VERSION_REFUSAL
    assert refusal.details == {"names": ["OPENAI_API_KEY"]}


def test_legacy_reused_version_refusal_allows_own_credential_set_runtime():
    current = _fake_runtime(legacy=False, names=["OPENAI_API_KEY"])
    with patch(
        "simulate.services.harness_agent_versions.own_credential_set",
        return_value=True,
    ):
        assert harness_provider._legacy_reused_version_refusal(current) is None


def test_with_reused_agent_names_skips_legacy_runtime_and_keeps_own_set():
    payload = {"agent": {"connector": "auto", "secret_refs": {}}}
    legacy = _fake_runtime(legacy=True, names=["OPENAI_API_KEY"])
    with patch(
        "simulate.services.harness_agent_versions.own_credential_set",
        return_value=False,
    ):
        unchanged = harness_provider._with_reused_agent_names(legacy, payload)
    assert unchanged["agent"]["secret_refs"] == {}

    current = _fake_runtime(legacy=False, names=["OPENAI_API_KEY"])
    with (
        patch(
            "simulate.services.harness_agent_versions.own_credential_set",
            return_value=True,
        ),
        patch.object(harness_provider, "configured_runtime", return_value=False),
    ):
        enriched = harness_provider._with_reused_agent_names(current, payload)
    assert enriched["agent"]["secret_refs"] == {
        "OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")
    }
