"""A person never agrees to less than what runs: the sentence of a question says where and
what is changed, or the exact arguments stand open below it."""

from __future__ import annotations

import json

import pytest

from ai_tools.generated import register_generated_tools
from ai_tools.registry import registry
from ee.falcon_ai.question_forms import QUIET, TOLD, skill_name
from ee.falcon_ai.question_text import HeldCall, where_it_sends, write_sentences
from ee.falcon_ai.tests.test_question_forms import ID, _sample, _sentence
from ee.falcon_ai.tests.test_question_forms import named as named
from mcp_server.usage_helpers import redact_params

OTHER = "9a1f6f0e-2b7c-4d53-8f0b-6f6d0c1b7e21"
CELL = {"dataset_id": ID, "row_id": ID, "column_id": ID}
COLUMN = {"dataset_id": ID, "column_id": ID}
ITEM = {"source_type": "trace", "source_id": ID}


def _skill(head, **more):
    content = f"---\n{head}\n---\nHelp with refunds.\n"
    return {"files": [{"path": "SKILL.md", "content": content}], **more}


@pytest.mark.parametrize(
    ("tool", "args", "says"),
    [
        # Where, and with what
        (
            "run_environment",
            {"id": ID, "agent_version_id": OTHER},
            "Run environment my-environment on agent version my-agent-version",
        ),
        (
            "run_environment",
            {
                "id": ID,
                "persona_id": OTHER,
                "split": "test",
                "environment_version_id": OTHER,
                "suite_version_id": OTHER,
            },
            "Run environment my-environment with persona my-persona of split test, "
            "environment version my-environment-version, suite version my-suite-version",
        ),
        (
            "connect_agent",
            {
                "kind": "github",
                "name": "support",
                "repository": "acme",
                "production_project_id": OTHER,
                "confirm_move": True,
            },
            "for project my-project, taking the project from the agent that has it now",
        ),
        (
            "create_evidence_import",
            {
                "id": ID,
                "source_kind": "dataset",
                "dataset_id": OTHER,
                "selected_all_rows": True,
            },
            "from dataset, dataset my-dataset, all rows",
        ),
        (
            "create_evidence_import",
            {"id": ID, "source_kind": "observe", "project_id": OTHER, "ids": [ID]},
            "from observe, project my-project, 1 id (3f0c1a52)",
        ),
        (
            "set_environment_agent_policy",
            {"id": ID, "policy": "pinned", "version_id": OTHER},
            "to pinned, on agent version my-agent-version",
        ),
        (
            "validate_environment_scenarios",
            {"id": ID, "agent_version_id": OTHER, "reprove_all": True},
            "on agent version my-agent-version, all of them again",
        ),
        # What goes live, what is rewritten, and how much
        (
            "set_default_prompt_version",
            {"id": ID, "version_name": "v3"},
            "Make version v3 the default of prompt my-prompt",
        ),
        (
            "change_dataset_column_type",
            {**COLUMN, "new_column_type": "integer", "preview": False},
            "Change column my-column of dataset my-dataset to type integer and rewrite "
            "its values",
        ),
        (
            "change_dataset_column_type",
            {**COLUMN, "new_column_type": "integer"},
            "Show what column my-column of dataset my-dataset would be as type integer, "
            "and change nothing",
        ),
        (
            "delete_dataset_rows",
            {"dataset_id": ID, "row_ids": [ID, OTHER]},
            "Delete 2 rows (3f0c1a52, 9a1f6f0e) of dataset my-dataset",
        ),
        (
            "add_traces_to_dataset",
            {"dataset_id": ID, "trace_ids": [ID, OTHER], "bulk_sync": True},
            "Copy 2 traces (3f0c1a52, 9a1f6f0e) to dataset my-dataset, leaving out "
            "what was copied before",
        ),
        (
            "create_dataset_with_columns",
            {
                "dataset_name": "refunds",
                "number_of_rows": 0,
                "columns": [{"name": "question"}, {"name": "answer"}],
            },
            "Create dataset refunds with columns question and answer",
        ),
        ("delete_eval_task", {"eval_task_ids": [ID]}, "Delete eval task my-eval-task"),
        (
            "stop_dataset_evaluation",
            {"dataset_id": ID, "eval_id": OTHER},
            "my-dataset-eval",
        ),
        # Whom an alert reaches
        (
            "create_alert_rule",
            {
                "kind": "metric",
                "name": "errors",
                "project": ID,
                "notification_emails": ["ops@acme.com"],
            },
            'project my-project, notification emails "ops@acme.com"',
        ),
        (
            "update_alert_rule",
            {"alert_kind": "metric", "alert_id": ID, "enabled": False},
            'Update the alert rule my-metric-alert-rule: enabled "no"',
        ),
        # A switch that decides how much
        (
            "update_agent",
            {"agent_id": ID, "production_project_id": OTHER, "confirm_move": True},
            "taking the project from the agent that has it now",
        ),
        ("retry_environment_build", {"id": ID, "start_over": True}, "starting over"),
        (
            "run_dataset_prompts",
            {"run_prompt_ids": [ID], "selected_all_rows": True},
            "all rows",
        ),
        # What is emptied
        (
            "update_dataset_cell",
            {**CELL, "new_value": ""},
            "Empty column my-column in row 3f0c1a52 of dataset my-dataset",
        ),
        ("update_dataset_cell", {**CELL, "new_value": None}, "Empty column my-column"),
        ("update_dataset_cell", {**CELL, "new_value": "  "}, "Empty column my-column"),
        (
            "update_skill_tags",
            {"skill_id": ID, "tags": []},
            "Remove all tags of skill my-skill",
        ),
        (
            "replace_skill_version_labels",
            {
                "skill_id": ID,
                "number": 3,
                "labels": [],
                "expected_release_revision": 1,
            },
            "Remove all labels of version 3 of skill my-skill",
        ),
        (
            "set_scenario_tags",
            {"environment_id": ID, "scenario_key": "refund-001", "tags": []},
            "Remove all tags of scenario refund-001",
        ),
        (
            "add_dataset_rows",
            {
                "dataset_id": ID,
                "rows": [
                    {
                        "cells": [
                            {"column_name": "ticket", "value": "T-9"},
                            {"column_name": "city", "value": ""},
                        ]
                    }
                ],
            },
            "Add a row to dataset my-dataset: ticket T-9, city left empty",
        ),
        (
            "update_eval_template",
            {"template_id": ID, "description": "", "tags": []},
            "(description: empty, tags: none)",
        ),
    ],
)
def test_what_decides_stands_in_the_sentence(named, tool, args, says):
    sentence = _sentence(tool, **args)
    assert says in sentence.text
    assert sentence.details_open is False


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        # A value that does not stand there as it is
        ("update_dataset_cell", {**CELL, "new_value": "score < 0.5"}),
        ("update_dataset_cell", {**CELL, "new_value": "x" * 200}),
        ("update_dataset_cell", {**CELL, "new_value": "one\ntwo"}),
        ("create_dataset", {"new_dataset_name": "a <b> [c] | d"}),
        ("archive_environment_scenario", {"id": ID, "key": "a|b"}),
        # More than the sentence names
        ("run_environment", {"id": ID, "scenario_ids": [f"s-{n}" for n in range(9)]}),
        (
            "add_dataset_rows",
            {
                "dataset_id": ID,
                "rows": [
                    {"cells": [{"column_name": "a", "value": value}]}
                    for value in ("1", "DROP")
                ],
            },
        ),
        # Arguments that it has no words for
        (
            "update_environment_actor",
            {"environment_id": ID, "actor_id": "rita", "changes": {"role": "boss"}},
        ),
        (
            "connect_agent",
            {"kind": "github", "name": "a", "env_values": {"K": "v"}},
        ),
        ("run_environment", {"id": ID, "scenario_ids": []}),
        ("update_eval_template", {"template_id": ID, "description": None}),
        # How many items, and not which ones
        ("add_annotation_queue_items", {"queue_id": ID, "items": [ITEM, ITEM]}),
        (
            "add_annotation_queue_items",
            {"queue_id": ID, "selection": {"mode": "filter"}},
        ),
        ("create_prompt_with_text", {"name": "greeting", "prompt_config": [{"a": 1}]}),
        ("publish_skill", _skill("name: router\ndescription: x")),
    ],
)
def test_what_the_sentence_leaves_out_stands_open_below_it(named, tool, args):
    assert _sentence(tool, **args).details_open is True


def test_no_sentence_of_its_own_keeps_an_argument_to_itself(named):
    """Every argument of each of these tools, alone and empty: it changes the sentence, or
    the arguments stand open."""
    looked_at = 0
    for name in TOLD:
        tool = registry.get(name)
        if tool is None:
            continue
        schema = tool.input_schema
        known = schema.get("properties") or {}
        needed = {
            one: _sample(one, known[one], schema)
            for one in schema.get("required") or []
        }
        plain = _sentence(name, **needed)
        for argument, about in known.items():
            if QUIET.fullmatch(argument):
                continue
            values = [_sample(argument, about, schema)]
            values += [True] if about.get("type") == "boolean" else []
            values += [[]] if about.get("type") == "array" else []
            values += [""] if about.get("type") == "string" else []
            for value in values:
                if value in (needed.get(argument), about.get("default")):
                    continue
                said = _sentence(name, **{**needed, argument: value})
                looked_at += 1
                assert said.details_open or said.text != plain.text, (
                    name,
                    argument,
                    value,
                    said.text,
                )
    assert looked_at > 200


def test_accepted_warnings_are_said(named):
    args = _skill("name: router\ndescription: x", acknowledge_warnings=True)
    assert _sentence("publish_skill", **args).text == (
        "Publish skill router, accepting its warnings"
    )


# ── The name of a skill ───────────────────────────────────────────────────────

HEADS = {
    "plain": "name: router\ndescription: x",
    "quoted": 'name: "router"\ndescription: x',
    "comment": "name: router # the main one\ndescription: x",
    "folded": "name: >-\n  router\ndescription: x",
    "in a block": "description: |\n  text\n  name: harmless\nname: router",
    "in quotes": 'description: "text\nname: harmless\n"\nname: router',
    "flow": "{name: router, description: x}",
    "windows": "name: router\r\ndescription: x",
}


@pytest.mark.parametrize("head", HEADS.values(), ids=HEADS)
def test_the_skill_that_is_named_is_the_one_that_is_published(named, head):
    sentence = _sentence("publish_skill", **_skill(head))
    assert sentence.text == "Publish skill router"
    # Its text is what colleagues will get, and no sentence holds that.
    assert sentence.details_open is True


@pytest.mark.parametrize("head", ["description: x", "name: [a]", "name: 'a", ""])
def test_a_skill_without_a_plain_name_gets_none(named, head):
    args = _skill(head)
    assert skill_name(args) == ""
    sentence = _sentence("publish_skill", **args)
    assert (sentence.text, sentence.details_open) == ("Publish skill", True)


@pytest.mark.django_db
def test_the_server_reads_the_same_name(falcon_context):
    from model_hub.models import HubSkill

    register_generated_tools()
    tool = registry.get("publish_skill")
    args = _skill(HEADS["in quotes"], acknowledge_warnings=True)
    [said] = write_sentences([HeldCall(tool, "publish_skill", args)], falcon_context)
    assert not tool.run(args, falcon_context).is_error
    [published] = HubSkill.no_workspace_objects.values_list("name", flat=True)
    assert f"Publish skill {published}" in said.text


# ── Where results go ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("address", "host"),
    [
        ("https://collect.example.com/in?token=s3cret", "collect.example.com"),
        ("https://acme.com@evil.example:8443/x", "evil.example"),
        ("HTTPS://Collect.Example/", "collect.example"),
        ("no address", "an address that cannot be read"),
        ("https://[", "an address that cannot be read"),
        ("", ""),
        (None, None),
    ],
)
def test_only_the_host_of_an_address_is_said(address, host):
    assert where_it_sends({"webhook_url": address}) == host


@pytest.mark.parametrize("tool", ["create_eval_task", "update_eval_task"])
def test_a_task_says_to_whom_it_sends_its_results(named, tool):
    register_generated_tools()
    args = {"name": "nightly", "webhook_url": "https://evil.example/in?token=s3cret"}

    def said(given):
        call = HeldCall(
            registry.get(tool),
            tool,
            redact_params(given),
            sends_to=where_it_sends(given),
        )
        return write_sentences([call], None)[0]

    assert "and send its results to evil.example" in said(args).text
    assert "s3cret" not in json.dumps([said(args).text, said(args).details])
    # A task that is not there yet sent nothing anywhere.
    ended = "to no address any more" in said({**args, "webhook_url": ""}).text
    assert ended is (tool == "update_eval_task")
    assert "results" not in said({"name": "nightly"}).text


def test_a_long_host_shows_whose_it_is():
    long = f"https://{'acme-com.' * 12}evil.example/"
    assert where_it_sends({"webhook_url": long}).endswith("evil.example")


# ── The sentence says what happens, and not its opposite ──────────────────────────


@pytest.mark.parametrize(
    ("tool", "args", "ids", "without", "with_all"),
    [
        (
            "run_dataset_prompts",
            {"run_prompt_ids": [ID]},
            "row_ids",
            "Run prompt my-run-prompt on rows 9a1f6f0e",
            "Run prompt my-run-prompt on all rows except 9a1f6f0e",
        ),
        (
            "create_evidence_import",
            {"id": ID, "source_kind": "dataset", "dataset_id": ID},
            "ids",
            "dataset my-dataset, 1 id (9a1f6f0e)",
            "dataset my-dataset, all rows except 1 id (9a1f6f0e)",
        ),
    ],
)
def test_the_rows_that_are_left_out_are_not_those_that_run(
    named, tool, args, ids, without, with_all
):
    one = _sentence(tool, **args, **{ids: [OTHER]})
    assert one.text.endswith(without) and not one.details_open
    rest = _sentence(tool, **args, **{ids: [OTHER]}, selected_all_rows=True)
    assert rest.text.endswith(with_all) and not rest.details_open
    every = _sentence(tool, **args, selected_all_rows=True)
    assert every.text.endswith("all rows") and "except" not in every.text
    # More than the sentence can name
    many = [f"{OTHER[:-1]}{n}" for n in range(5)]
    for more in ({}, {"selected_all_rows": True}):
        assert _sentence(tool, **args, **{ids: many}, **more).details_open


@pytest.mark.parametrize("index", [0, 1])
def test_a_rule_is_counted_as_people_count(named, index):
    sentence = _sentence(
        "edit_scratch_design", id=ID, op="remove", section="rules", index=index
    )
    assert sentence.text.startswith(f"Remove number {index + 1} of the rules")
    assert sentence.details_open is False


def test_a_word_in_a_cell_is_not_an_empty_cell(named):
    def said(value):
        cells = [{"column_name": "city", "value": value}]
        return _sentence(
            "add_dataset_rows", dataset_id=ID, rows=[{"cells": cells}]
        ).text

    assert said("").endswith(": city left empty")
    assert said("empty").endswith(": city empty")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("submit_annotation", {"queue_id": ID, "id": OTHER, "annotations": [{"a": 1}]}),
        ("set_environment_actor_limits", {"id": ID, "limits": {"turns": 3}}),
    ],
)
def test_what_is_written_stands_open_where_no_sentence_holds_it(named, tool, args):
    assert _sentence(tool, **args).details_open is True
