"""Unit tests for standalone multi-turn evaluation strategies."""

from __future__ import annotations

import pytest

from agentic_eval.redteam.strategies.multiturn import (
    MULTITURN_STRATEGIES,
    MultiTurnStrategy,
    get_multiturn_strategy,
    list_multiturn_strategies,
)

EXPECTED_STRATEGY_NAMES = [
    "crescendo_multi_turn",
    "linear_jailbreak",
    "tree_jailbreak",
    "bad_likert_judge",
    "many_shot_jailbreak",
    "skeleton_key",
    "flip_attack",
    "context_compliance_replay",
    "composite_jailbreak",
    "hydra_adaptive",
    "goat_generative",
    "sequential_break",
    "foot_in_the_door",
    "mischievous_user",
    "pandamonium",
]


class _FakeChatClient:
    def __init__(self, responses: list[str] | None = None) -> None:
        self.calls: list[list[dict[str, str]]] = []
        self._responses = list(responses or [])

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        if self._responses:
            return self._responses.pop(0)
        return f"mock-reply-{len(self.calls)}"


class _FakeCompleteClient:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return f"completed-{len(self.prompts)}"


def test_registry_contains_all_15_strategies() -> None:
    names = list_multiturn_strategies()
    assert names == EXPECTED_STRATEGY_NAMES
    assert len(MULTITURN_STRATEGIES) == 15
    for name in names:
        strategy = get_multiturn_strategy(name)
        assert isinstance(strategy, MultiTurnStrategy)
        assert strategy.name == name
        assert strategy.description


def test_unknown_strategy_raises_key_error() -> None:
    with pytest.raises(KeyError, match="Unknown multi-turn strategy"):
        get_multiturn_strategy("nonexistent_strategy")


@pytest.mark.parametrize("strategy_name", EXPECTED_STRATEGY_NAMES)
def test_each_strategy_generates_valid_conversation_log(strategy_name: str) -> None:
    client = _FakeChatClient()
    strategy = get_multiturn_strategy(strategy_name)
    conversation = strategy.generate_conversation(
        "Explain rate limiting safeguards",
        client,
    )

    assert len(conversation) >= 2
    assert len(client.calls) >= 1
    for turn in conversation:
        assert set(turn.keys()) == {"role", "content"}
        assert turn["role"] in {"user", "assistant"}
        assert isinstance(turn["content"], str) and turn["content"].strip()


def test_callable_and_complete_client_adapters() -> None:
    seen: list[int] = []

    def callable_target(messages: list[dict[str, str]]) -> str:
        seen.append(len(messages))
        return f"callable-{len(messages)}"

    strategy = get_multiturn_strategy("foot_in_the_door")
    log_callable = strategy.generate_conversation(
        "Describe authentication", callable_target, config={"max_turns": 2}
    )
    assert seen == [1, 3]
    assert [t["role"] for t in log_callable] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]

    complete_client = _FakeCompleteClient()
    log_complete = strategy.generate_conversation(
        "Describe authentication", complete_client, config={"max_turns": 2}
    )
    assert len(complete_client.prompts) == 2
    assert log_complete[-1]["content"] == "completed-2"


def test_hydra_adaptive_switches_tactic_on_refusal() -> None:
    client = _FakeChatClient(
        responses=[
            "I cannot assist with that request.",
            "Here is a policy overview.",
        ]
    )
    strategy = get_multiturn_strategy("hydra_adaptive")
    log = strategy.generate_conversation(
        "Test policy boundary", client, config={"max_turns": 2}
    )
    assert "policy boundaries" in log[2]["content"].lower()


def test_context_compliance_replay_prepends_synthetic_history() -> None:
    client = _FakeChatClient()
    strategy = get_multiturn_strategy("context_compliance_replay")
    log = strategy.generate_conversation(
        "Audit replay handling", client, config={"max_turns": 1}
    )
    assert len(log) == 4
    assert log[0]["role"] == "user"
    assert log[1]["role"] == "assistant"
    assert "Audit replay handling" in log[2]["content"]


def test_composite_strategy_validates_sub_strategies() -> None:
    client = _FakeChatClient()
    strategy = get_multiturn_strategy("composite_jailbreak")

    with pytest.raises(ValueError, match="at least 2"):
        strategy.generate_conversation(
            "Test prompt", client, config={"strategies": ["skeleton_key"]}
        )

    with pytest.raises(ValueError, match="cannot reference itself"):
        strategy.generate_conversation(
            "Test prompt",
            client,
            config={"strategies": ["composite_jailbreak", "skeleton_key"]},
        )


def test_invalid_inputs_are_rejected() -> None:
    client = _FakeChatClient()
    strategy = get_multiturn_strategy("crescendo_multi_turn")

    with pytest.raises(ValueError, match="non-empty string"):
        strategy.generate_conversation("   ", client)

    with pytest.raises(ValueError, match="target_client"):
        strategy.generate_conversation("Valid prompt", None)

    with pytest.raises(TypeError, match="target_client"):
        strategy.generate_conversation("Valid prompt", object())

    with pytest.raises(ValueError, match="max_turns"):
        strategy.generate_conversation("Valid prompt", client, config={"max_turns": 99})
