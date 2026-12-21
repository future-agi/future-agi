from types import SimpleNamespace

from simulate.services.test_executor import TestExecutor


def _executor() -> TestExecutor:
    return TestExecutor.__new__(TestExecutor)


def _agent_version(agent_type: str = "voice", inbound: bool = True):
    return SimpleNamespace(
        configuration_snapshot={
            "agent_type": agent_type,
            "inbound": inbound,
            "agent_name": "Clinic Desk",
        },
        agent_definition=SimpleNamespace(
            agent_type=agent_type,
            inbound=inbound,
            agent_name="Clinic Desk",
        ),
    )


def test_voice_dynamic_prompt_includes_conversation_branch():
    executor = _executor()
    prompt = executor._generate_dynamic_prompt(
        prompt_template="You are {{persona}}. Currently, {{situation}}.",
        row_data={
            "persona": {"name": "Asha Patel"},
            "situation": "You need to cancel your appointment.",
            "conversation_branch": "Greeting -> Verify Identity -> Cancel Appointment -> Confirmation",
        },
        agent_version=_agent_version("voice"),
    )
    assert "## Conversation Flow to Follow" in prompt
    assert (
        "Target conversation branch: Greeting -> Verify Identity -> Cancel Appointment -> Confirmation"
        in prompt
    )


def test_chat_dynamic_prompt_includes_conversation_branch():
    executor = _executor()
    prompt = executor._generate_dynamic_prompt(
        prompt_template="You are {{persona}}. Currently, {{situation}}.",
        row_data={
            "persona": {"name": "Asha Patel"},
            "situation": "You need to cancel your appointment.",
            "Conversation Branch": "Greeting -> Cancel Appointment",
        },
        agent_version=_agent_version("chat"),
    )
    assert "## Conversation Flow to Follow" in prompt
    assert "Target conversation branch: Greeting -> Cancel Appointment" in prompt


def test_dynamic_prompt_omits_conversation_branch_section_when_empty():
    executor = _executor()
    prompt = executor._generate_dynamic_prompt(
        prompt_template="You are {{persona}}. Currently, {{situation}}.",
        row_data={
            "persona": {"name": "Asha Patel"},
            "situation": "General inquiry.",
            "conversation_branch": "   ",
        },
        agent_version=_agent_version("voice"),
    )
    assert "## Conversation Flow to Follow" not in prompt
    assert "Target conversation branch:" not in prompt
