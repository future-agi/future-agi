"""Replay leaves an agent an environment made as it is.

Such an agent takes its settings from its environment. When a replay
session resolves to it, replay writes no name, description, voice provider
or assistant onto it and makes no new version of it.
"""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from tracer.utils.replay_session import get_or_create_agent_definition

VOICE_CONFIG = {
    "assistant_id": "replayed-assistant",
    "provider": "retell",
    "contact_number": "+15550100",
    "model": "replayed-model",
}


def _resolved_agent():
    agent = MagicMock()
    agent.id = uuid.uuid4()
    return agent


@pytest.mark.unit
@patch("tracer.utils.replay_session._update_agent_definition")
@patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
def test_replay_writes_nothing_onto_an_agent_an_environment_made(resolve, update):
    agent = _resolved_agent()
    resolve.return_value = agent

    with patch(
        "tracer.utils.replay_session.environment_owned", return_value=True
    ) as owned:
        result = get_or_create_agent_definition(
            MagicMock(), "Replayed", "Replayed description", "voice", VOICE_CONFIG
        )

    assert result is agent
    owned.assert_called_once_with(agent.id)
    update.assert_not_called()
    agent.save.assert_not_called()
    agent.create_version.assert_not_called()


@pytest.mark.unit
@patch("tracer.utils.replay_session._update_agent_definition")
@patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
def test_replay_still_updates_an_agent_no_environment_made(resolve, update):
    agent = _resolved_agent()
    resolve.return_value = agent

    with patch("tracer.utils.replay_session.environment_owned", return_value=False):
        result = get_or_create_agent_definition(
            MagicMock(), "Replayed", "Replayed description", "voice", VOICE_CONFIG
        )

    assert result is agent
    update.assert_called_once_with(
        agent_def=agent,
        agent_name="Replayed",
        agent_description="Replayed description",
        agent_type="voice",
        voice_config=VOICE_CONFIG,
    )
