"""Regression tests for Retell unsupported response engine sync messages."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.provider_profile import RETELL, read_profile


def test_retell_custom_llm_engine_returns_complete_sentence_and_same_code():
    agent = {
        "agent_name": "support-agent",
        "response_engine": {"type": "custom-llm"},
    }
    with patch("simulate.services.provider_profile._get", return_value=agent):
        with pytest.raises(HostedHarnessError) as exc_info:
            read_profile(
                RETELL, assistant_id="agent-1", api_key="retell-key", modality="voice"
            )

    assert exc_info.value.code == "retell_response_engine_unsupported"
    assert exc_info.value.message == (
        "This Retell agent can't be synced: it uses a custom-llm response engine, which can't be read. "
        "Only retell-llm and conversation-flow engines can be synced."
    )


def test_retell_missing_engine_returns_complete_sentence_and_same_code():
    agent = {"agent_name": "support-agent", "response_engine": {}}
    with patch("simulate.services.provider_profile._get", return_value=agent):
        with pytest.raises(HostedHarnessError) as exc_info:
            read_profile(
                RETELL, assistant_id="agent-2", api_key="retell-key", modality="voice"
            )

    assert exc_info.value.code == "retell_response_engine_unsupported"
    assert exc_info.value.message == (
        "This Retell agent can't be synced: it uses a missing response engine, which can't be read. "
        "Only retell-llm and conversation-flow engines can be synced."
    )
