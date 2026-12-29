"""Evals that are not hosted harness calls get exactly the prompt they got before hosted call guidance existed.

The expected prompts in golden/non_hosted_prompts.json were captured from dev before the change. A deliberate
change to the shared prompt updates that file in the same PR."""

import pytest

from ee.evals.llm.agent_evaluator.tests.prompt_capture import CASES, GOLDEN, prompt_sent


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_prompt_is_byte_for_byte_the_stored_one(name):
    evaluator_kwargs, inputs = CASES[name]

    assert prompt_sent(dict(evaluator_kwargs), inputs) == GOLDEN[name]
