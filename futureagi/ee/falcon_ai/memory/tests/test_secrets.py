"""What ``save_memory`` refuses, and what it must not refuse."""

from __future__ import annotations

import time

import pytest

from ee.agent_runtime import process as engine_process
from ee.agent_runtime.tests.fake_engine import installed
from ee.falcon_ai.memory import memory_write_refusal
from ee.falcon_ai.memory.tests import secret_cases

ORDINARY = [line.split(" | ", 1) for line in secret_cases.ORDINARY]


def refusal(key, value):
    return memory_write_refusal({"key": key, "value": value})


def test_ordinary_memories_are_saved():
    """Most of these were written to look like a secret. None may be refused."""
    refused = [(key, value) for key, value in ORDINARY if refusal(key, value)]
    assert len(ORDINARY) > 230
    assert refused == []


@pytest.fixture(params=["with an engine", "without Node"])
def engine(request, settings, monkeypatch):
    if request.param == "with an engine":
        with installed("memory"):
            yield
    else:
        settings.OMEGA_ENGINE_NODE = settings.OMEGA_ENGINE_BUNDLE = ""
        monkeypatch.setattr(engine_process, "_processes", {})
        yield
        assert engine_process._processes == {}  # nobody has asked for one


def test_every_secret_is_refused_with_and_without_node(engine):
    passed = [
        name for name, key, value in secret_cases.secrets() if not refusal(key, value)
    ]
    assert passed == []


@pytest.mark.parametrize("case", secret_cases.secrets(), ids=lambda case: case[0])
def test_a_secret_is_refused_and_not_repeated(case):
    _, key, value = case
    said = refusal(key, value)
    assert said and said.startswith("This memory was not saved")
    in_key = secret_cases.made_up(40) in key
    assert f"its {'key' if in_key else 'value'} seems to hold a secret" in said
    for length in (14, 20, 32, 40):
        assert secret_cases.made_up(length) not in said
    assert key not in said and value not in said


def test_nearly_all_generated_values_are_noticed():
    """By form, so now and then one passes for a word."""
    cases = [case for seed in range(20) for case in secret_cases.secrets(seed)]
    passed = [name for name, key, value in cases if not refusal(key, value)]
    assert len(cases) > 1_500
    assert len(passed) / len(cases) < 0.02, passed


@pytest.mark.parametrize(
    "args",
    [{"key": "a", "value": 45}, {"key": "a", "value": None}, {"key": "a"}, None, "a"],
)
def test_an_argument_that_is_no_text_is_not_called_a_secret(args):
    said = memory_write_refusal(args)
    assert said and "must both be text" in said and "secret" not in said


def test_what_the_tool_refuses_anyway_is_not_searched():
    assert "4000 characters" in refusal("notes", "secret: " * 10_000)
    assert "200" in refusal("k" * 201, "value")
    assert refusal("notes", "word " * 800) is None


@pytest.mark.parametrize(
    "piece",
    ["secret:", "password is ", "token a a a a ", "-eyJ", "://", "a", "Ab1", "://a:b@"],
)
def test_the_check_is_quick_on_the_longest_text(piece):
    text = (piece * 4_000)[:4_000]
    begin = time.monotonic()
    refusal("notes", text)
    assert time.monotonic() - begin < 2.0


def test_a_check_that_fails_refuses(monkeypatch):
    def broken(text):
        raise RuntimeError("scanner unavailable")

    monkeypatch.setattr("model_hub.services.skills_hub.checks._secret_matches", broken)
    said = refusal("tone", "Answer in short sentences.")
    assert said and "nothing was stored" in said and "unavailable" not in said
