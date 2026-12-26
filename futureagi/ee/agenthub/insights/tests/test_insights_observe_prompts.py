"""What the engine says to the model about Observe's own units did not change
when reports over a run's calls were added: the prompts for sessions, traces
and users are byte for byte what they were (fingerprinted)."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from ee.agenthub.insights import facets, llm, report, summary

OBSERVE_UNITS = ("traces", "sessions", "users")


def _result():
    def stats(count, users):
        return {"count": count, "share": count / 10, "users": users}

    return {
        "categories": [
            {
                "id": "t1",
                "level": 1,
                "name": "Loops",
                "description": "d",
                "stats": stats(6, 3),
            },
            {
                "id": "s1",
                "level": 2,
                "parent_id": "t1",
                "name": "Asks twice",
                "description": "d",
                "stats": stats(4, 2),
            },
        ],
        "totals": {"count": 10, "users": 5},
        "sample_size": 10,
        "population_size": 40,
    }


def fingerprints(summary_module, facets_module, unit, monkeypatch) -> dict[str, str]:
    """A hash of each prompt the engine builds for ``unit``."""
    sent = []

    def chat_json(system, prompt, **_):
        sent.append((system, prompt))
        return {"title": "t", "findings": [], "highlights": []}

    monkeypatch.setattr(summary_module, "chat_json", chat_json)
    summary_module.write_summary(
        question="Where does it fail?",
        unit=unit,
        agent_description="a support agent",
        result=_result(),
        units_by_category={},
        spend=summary.Spend(),
    )
    texts = {
        "summary_system": sent[0][0],
        "summary_prompt": sent[0][1],
        "read_system": facets_module._system(unit, "a support agent"),
        "read_prompt": facets_module.build_prompt(
            unit,
            "User: hello\nAssistant: hi",
            lens_key="failures",
            question="Where does it fail?",
            instructions="",
            attributes=[],
        ),
    }
    return {
        name: hashlib.sha256(text.encode()).hexdigest()[:16]
        for name, text in texts.items()
    }


def ask_fingerprint(report_module, unit, monkeypatch) -> str:
    """A hash of the prompt a question about a report of ``unit`` sends."""
    sent = []

    def chat_json(system, prompt, **_):
        sent.append((system, prompt))
        return {}

    monkeypatch.setattr(llm, "chat_json", chat_json)
    run = SimpleNamespace(
        unit=unit,
        settings={
            "question": "Where does it fail?",
            "engine": {"kind": "builtin", "version": "builtin/v1"},
        },
    )
    units = [
        {
            "key": "u1",
            "unit_id": "u1",
            "time": "2026-10-01T10:00:00Z",
            "summary": "Asked twice.",
            "category_id": "t1",
            "sub_category_id": "s1",
        }
    ]
    result = _result()
    for category in result["categories"]:
        category["stats"].update(failure_rate=0.5, unresolved_rate=0.25)
    report_module.answer(
        run,
        result,
        units,
        {},
        "Why?",
        [{"role": "user", "content": "Hi"}],
        summary.Spend(),
    )
    return hashlib.sha256("\n".join(sent[0]).encode()).hexdigest()[:16]


# Taken from the code before reports over calls were added. The summary
# prompts since then ask for the design's number-first finding headlines
# (summary.HEADLINE_RULE), for each highlight's card title of six words at
# most (summary.SHORT_TITLE_WORDS) and for the examples that call for each fix
# of an action (summary.action_text), and say that a quote is shown on one
# line, the changes made to them on purpose. The reading prompts since then say
# whose cut a note marks, that a message is shown on one line and that a code
# block or a numbered list asked for and not given counts all the same, what
# shows a mistake, and that a sentiment is taken from the user's own words.
GOLDEN = {
    "traces": {
        "summary_system": "5fa7ded7f42fd498",
        "summary_prompt": "8e2144e84aee3466",
        "read_system": "aef8091b14483a53",
        "read_prompt": "95798f896f747ba3",
    },
    "sessions": {
        "summary_system": "5fa7ded7f42fd498",
        "summary_prompt": "ac23028629e56190",
        "read_system": "65ee2943a51b63e0",
        "read_prompt": "bf08c55b1e62f2c6",
    },
    "users": {
        "summary_system": "5fa7ded7f42fd498",
        "summary_prompt": "12f00c01eeb77c73",
        "read_system": "a36235d3147a89ae",
        "read_prompt": "95798f896f747ba3",
    },
}


@pytest.mark.parametrize("unit", OBSERVE_UNITS)
def test_observes_prompts_are_byte_identical(unit, monkeypatch):
    assert fingerprints(summary, facets, unit, monkeypatch) == GOLDEN[unit]


def test_a_calls_summary_names_no_users(monkeypatch):
    sent = []
    monkeypatch.setattr(
        summary, "chat_json", lambda s, p, **_: sent.append(p) or {"findings": []}
    )
    summary.write_summary(
        question="Q",
        unit="calls",
        agent_description="",
        result=_result(),
        units_by_category={},
        spend=summary.Spend(),
    )
    assert "users" not in sent[0].split("Categories")[0].replace("a user", "")
    assert " calls (" in sent[0] and "users" not in sent[0].split("Examples:")[0]


GOLDEN_ASK = dict.fromkeys(OBSERVE_UNITS, "4ca6cc3589a0f7e3")


@pytest.mark.parametrize("unit", OBSERVE_UNITS)
def test_observes_ask_prompts_are_byte_identical(unit, monkeypatch):
    assert ask_fingerprint(report, unit, monkeypatch) == GOLDEN_ASK[unit]


def test_a_calls_ask_prompt_names_calls_and_no_users(monkeypatch):
    sent = []
    monkeypatch.setattr(
        llm, "chat_json", lambda system, prompt, **_: sent.append(prompt) or {}
    )
    run = SimpleNamespace(
        unit="calls",
        settings={
            "question": "Where does it fail?",
            "engine": {"kind": "builtin", "version": "builtin/v1"},
        },
    )
    result = _result()
    report.answer(run, result, [], {}, "Why?", [], summary.Spend())
    prompt = sent[0]
    assert "users" not in prompt
    assert "Totals: 10 calls analysed." in prompt
    assert "[t1] Loops: 6 calls (60%)" in prompt
