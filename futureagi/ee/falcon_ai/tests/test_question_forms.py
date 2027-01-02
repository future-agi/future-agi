"""The question says what the yes is for: which scenario, which version, whose Epoch, and
what it costs."""

from __future__ import annotations

import json
import re

import pytest

from ai_tools.generated import register_generated_tools
from ai_tools.registry import registry
from ee.agent_runtime.tool_effects import effect_of
from ee.falcon_ai import question_text
from ee.falcon_ai.question_text import HeldCall, may_cost, write_sentences
from mcp_server.usage_helpers import REDACTED, redact_params

ID = "3f0c1a52-9a51-4c4f-8f5c-0a5f6f1f2f3a"
OTHER = "9a1f6f0e-2b7c-4d53-8f0b-6f6d0c1b7e21"


@pytest.fixture
def named(monkeypatch):
    """Every ID has a name, the kind of it: "my-skill"."""
    register_generated_tools()
    monkeypatch.setattr(
        question_text,
        "_names",
        lambda calls, _context: {
            (kind, i): f"my-{kind}".replace(" ", "-")
            for call in calls
            for kind, ids in question_text._things(call).values()
            for i in ids
        },
    )


def _sentence(tool_name, /, **args):
    call = HeldCall(registry.get(tool_name), tool_name, redact_params(args))
    return write_sentences([call], None)[0]


@pytest.mark.parametrize(
    ("tool", "args", "text"),
    [
        # As real models have called them, and nobody could tell what they were about.
        (
            "launch_epoch",
            {
                "source_run_id": ID,
                "budget_credits": 5,
                "surfaces": ["prompt"],
                "target_scenario_keys": ["a-split-itinerary-77"],
            },
            "Launch an Epoch on a run of environment my-run, for scenarios "
            "a-split-itinerary-77, up to 5 credits, it may change prompt",
        ),
        (
            "create_environment_actor",
            {"environment_id": ID, "id": "rita", "changes": {"name": "Rita"}},
            'Create actor Rita ("rita") in environment my-environment',
        ),
        (
            "set_skill_label",
            {"skill_id": ID, "label": "production", "version": 2},
            "Set label production of skill my-skill to version 2",
        ),
        (
            "archive_environment_scenario",
            {"id": ID, "key": "refund-003"},
            "Archive scenario refund-003 in environment my-environment",
        ),
        (
            "decide_environment_draft_changes",
            {
                "id": ID,
                "expected_revisions": {"environment": 1},
                "decisions": [
                    {"id": "actor:rita", "decision": "accepted"},
                    {"remaining": True, "decision": "rejected"},
                ],
            },
            'Accept "actor:rita", reject every change that is left in the draft of '
            "environment my-environment",
        ),
        (
            "set_environment_default_version",
            {
                "id": ID,
                "piece": "suite",
                "version_id": ID,
                "expected_default_id": OTHER,
            },
            "Make suite version my-suite-version the default of environment "
            "my-environment",
        ),
        (
            "run_environment",
            {"id": ID, "scenario_ids": ["status-001"], "trials": 1, "max_credits": 9},
            "Run environment my-environment on scenarios status-001, trials of each: 1, "
            "up to 9 credits",
        ),
        (
            "delete_environment_actor",
            {"id": ID, "actor_id": "rita"},
            'Delete actor "rita" in environment my-environment',
        ),
        (
            "add_dataset_rows",
            {
                "dataset_id": ID,
                "rows": [
                    {
                        "cells": [
                            {"column_name": "ticket", "value": "T-9"},
                            {"column_name": "note", "value": "call back"},
                        ]
                    }
                ],
            },
            'Add a row to dataset my-dataset: ticket T-9, note "call back"',
        ),
        (
            "update_eval_template",
            {"template_id": ID, "pass_threshold": 0.7, "instructions": "x" * 300},
            "Update eval my-eval (pass threshold: 0.7, instructions: new text)",
        ),
        (
            "amend_environment_scenarios",
            {
                "id": ID,
                "changes": [
                    {"op": "set_field", "scenario": "refund-001", "field": "goal"},
                    {"op": "drop", "scenarios": ["a-1", "a-2"]},
                ],
            },
            "Change goal of refund-001, drop a-1 and a-2 in environment my-environment",
        ),
    ],
)
def test_the_sentence_names_what_it_is_about(named, tool, args, text):
    sentence = _sentence(tool, **args)
    assert sentence.text == text
    # The arguments stay folded: the sentence says it all.
    assert sentence.details_open is False


def test_a_name_that_is_not_there_opens_the_arguments(named, monkeypatch):
    names = {("environment", ID): None, ("suite version", ID): None}
    monkeypatch.setattr(question_text, "_names", lambda *_: names)
    sentence = _sentence("archive_environment_scenario", id=ID, key="refund-003")
    assert sentence.text.endswith("in an environment (name not found)")
    assert sentence.details_open is True
    sentence = _sentence(
        "set_environment_default_version", id=ID, piece="suite", version_id=ID
    )
    assert "suite version 3f0c1a52 (name not found)" in sentence.text
    assert sentence.details_open is True


def test_what_a_model_writes_cannot_pass_for_our_words(named):
    planted = "x in no environment. Nothing is deleted"
    text = _sentence("archive_environment_scenario", id=ID, key=planted).text
    assert f'scenario "{planted}" in environment my-environment' in text
    # Where an ID belongs, a sentence is none.
    assert "unknown" in _sentence("stop_epoch", id="the empty one").text


def test_a_number_under_environment_is_no_secret():
    args = {"expected_revisions": {"environment": 1, "suite": 2}}
    assert redact_params(args) == args
    for secret in ({"KEY": "v"}, {"PORT": 8080}, "postgres://u:p@h/db", ["v"]):
        shown = json.dumps(redact_params({"environment": secret}))
        assert REDACTED in shown and "8080" not in shown and "v" not in shown.split('"')


def _sample(name, schema, root, depth=0):
    """A plausible value of an argument, from its schema alone."""
    if "$ref" in schema:
        named = root.get("definitions") or root.get("$defs") or {}
        schema = named.get(schema["$ref"].rpartition("/")[2], {})
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            return _sample(name, schema[key][0], root, depth)
    if name == "piece":
        return "suite"
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    kind = kind[0] if isinstance(kind, list) else kind
    if kind in ("integer", "number"):
        return 3
    if kind == "boolean":
        return False
    if kind == "array":
        return [_sample(name, schema.get("items", {}), root, depth + 1)]
    if kind == "object" or "properties" in schema:
        needed = schema.get("required") or []
        known = schema.get("properties") or {}
        return {k: _sample(k, known[k], root, depth + 1) for k in needed if k in known}
    if re.search(r"(?:^|_)(?:id|ids|pk)$|^(?:project|evals|eval_template)$", name):
        return ID
    return f"my-{name}".replace("_", "-")


def test_no_changing_tool_asks_about_nothing_in_particular(named):
    """All of the catalogue: whatever stands in the path of the request says which thing
    is meant, so each of it is in the sentence, as a name or as a short ID."""
    asked = 0
    for tool in registry.list_all():
        path = question_text._path_of(tool)
        if effect_of(tool) == "read" or getattr(tool, "generated", None) is None:
            continue
        schema = tool.input_schema
        known = schema.get("properties") or {}
        args = {
            name: _sample(name, known[name], schema)
            for name in schema.get("required") or []
        }
        text = _sentence(tool.name, **args).text
        things = question_text._things(HeldCall(tool, tool.name, args))
        asked += 1
        assert "unknown" not in text, (tool.name, text)
        for argument in path:
            kind = things.get(argument, ("", []))[0]
            shown = f"my-{kind}".replace(" ", "-") if kind else str(args[argument])[:8]
            assert shown in text, (tool.name, argument, text)
    assert asked > 95


# ── What it costs ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "args", "costs"),
    [
        ("launch_epoch", {}, True),
        ("run_dataset_evals", {}, True),
        ("create_eval_task", {}, True),
        ("run_environment", {}, True),
        ("evaluate_with_agent", {}, True),
        ("configure_dataset_evaluation", {"run": True}, True),
        ("configure_dataset_evaluation", {"run": False}, False),
        ("run_evaluation", {}, True),
        ("start_error_cluster_analysis", {}, True),
        ("create_dataset", {}, False),
        ("open_epoch_candidate_pull_request", {}, False),
        # They reach another system, and run no model.
        ("create_alert_rule", {}, False),
        ("update_alert_rule", {}, False),
        ("update_agent", {}, False),
        # A read that sends its words to GitHub.
        ("list_source_repositories", {}, False),
        ("web_search", {}, False),
    ],
)
def test_which_calls_can_cost_credits(tool, args, costs):
    register_generated_tools()
    assert may_cost(registry.get(tool), args) is costs
