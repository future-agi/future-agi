"""Nobody is asked about a call that cannot succeed, twice about one wish, or about a
dry run. The model reads at once what is wrong."""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from ai_tools.base import ToolResult
from ai_tools.generated import register_generated_tools
from ai_tools.registry import registry
from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.before_asking import (
    takes_the_place_of,
    why_not_to_ask,
    writes_nothing,
)
from ee.falcon_ai.change_confirmation import open_confirmation
from ee.falcon_ai.models import Conversation
from ee.falcon_ai.tests.test_one_question_per_request import _turn
from simulate.models import HostedHarnessJob, HostedHarnessScenario
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

ID = "3f0c1a52-9a51-4c4f-8f5c-0a5f6f1f2f3a"
OTHER = "9a1f6f0e-2b7c-4d53-8f0b-6f6d0c1b7e21"
HELD = "confirmation_required"
LOOK = ("list_datasets", {})
SKILL = [
    {
        "path": "SKILL.md",
        "content": "---\nname: refund-policy\ndescription: Refunds.\n---\nin 37 days\n",
    }
]


def _transcript(**more):
    return (
        "create_evidence_import",
        {
            "id": ID,
            "source_kind": "transcript",
            "transcripts": [{"text": "Customer: my 40 USD", **more}],
        },
    )


@pytest.fixture
def ran(monkeypatch):
    """What really ran. The tools refuse what they always refuse, and then do nothing."""
    register_generated_tools()
    done: list[tuple[str, dict]] = []

    def stand_in(tool):
        def run(arguments, context):
            done.append((tool.name, dict(arguments)))
            return tool.refusal_before_run(arguments, context) or ToolResult(
                content=f"{tool.name} done"
            )

        return run

    for tool in registry.list_all():
        monkeypatch.setattr(tool, "run", stand_in(tool), raising=False)
    return done


@pytest.fixture(params=["python", "python_v2"])
def loop(request, monkeypatch):
    choice = EngineChoice(name=request.param, reason="setting")
    monkeypatch.setattr(AgentLoop, "engine_choice", choice)
    return request.param


chat = pytest.mark.django_db(transaction=True)


def _errors(reply):
    return [
        call["result_full"]
        for call in reply["tool_calls"]
        if call["status"] == "error" and not call.get("requires_confirmation")
    ]


async def _question(conversation):
    row = await Conversation.no_workspace_objects.aget(pk=conversation.pk)
    return open_confirmation(row.metadata)


@chat
@pytest.mark.asyncio
async def test_wrong_arguments_come_back_at_once_and_one_wish_is_one_question(
    falcon_context, conversation, ran, loop
):
    wrong, right = _transcript(), _transcript(name="Refund", format="text")
    missing = ("transcripts.0: 'name' is", "transcripts.0: 'format' is")
    if loop == "python":
        # There the tools for evidence are out of reach on most pages.
        cell = {"dataset_id": ID, "row_id": ID, "new_value": "Paris"}
        wrong = ("update_dataset_cell", cell)
        right = ("update_dataset_cell", {**cell, "column_id": OTHER})
        missing = ("'column_id' is",)
    page = {"context_page": "datasets"}
    asked, _, history = await _turn(
        falcon_context,
        conversation,
        "Import this",
        [],
        ("", [LOOK]),
        ("", [wrong]),
        ("", [right]),
        **page,
    )
    assert asked["finish_reason"] == HELD
    assert asked["content"].count("Confirmation required before running") == 1
    # Everything that is wrong, where, and what belongs there.
    [error] = [e for e in _errors(asked) if "Invalid tool arguments" in e]
    assert all(f"{one} a required property" in error for one in missing)
    assert ran == [LOOK]
    done, _, _ = await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [right]),
        ("Done.", []),
        **page,
    )
    assert ran == [LOOK, right]
    assert done["finish_reason"] == "stop"


@chat
@pytest.mark.asyncio
async def test_a_dry_run_needs_no_yes_and_the_real_one_does(
    falcon_context, conversation, ran, loop
):
    dry = ("publish_skill", {"files": SKILL, "dry_run": True})
    real = ("publish_skill", {"files": SKILL, "acknowledge_warnings": True})
    asked, _, _ = await _turn(
        falcon_context,
        conversation,
        "Publish a skill called refund-policy",
        [],
        ("", [LOOK]),
        ("", [dry]),
        ("", [real]),
        context_page="general",
    )
    assert ran == [LOOK, dry]
    assert asked["finish_reason"] == HELD
    assert len((await _question(conversation))["calls"]) == 1


@chat
@pytest.mark.asyncio
async def test_after_a_call_that_went_back_the_next_turn_still_holds_changes(
    falcon_context, conversation, ran, loop
):
    """The model gave up after its wrong call. What it had read may still steer it."""
    first, _, history = await _turn(
        falcon_context,
        conversation,
        "Tidy this up",
        [],
        ("", [LOOK]),
        ("", [("update_dataset_cell", {"dataset_id": ID})]),
        ("What shall I write?", []),
        context_page="datasets",
    )
    assert first["finish_reason"] == "stop"
    second, _, _ = await _turn(
        falcon_context,
        conversation,
        "thanks",
        history,
        ("", [("create_dataset", {"new_dataset_name": "B"})]),
        ("Done.", []),
        context_page="datasets",
    )
    assert second["finish_reason"] == HELD
    assert ran == [LOOK]


@pytest.mark.parametrize("value", [False, "true", 1, None, [True]])
def test_only_a_plain_true_is_a_dry_run(value):
    register_generated_tools()
    publish = registry.get("publish_skill")
    assert writes_nothing(publish, {"dry_run": True})
    assert not writes_nothing(publish, {"dry_run": value})
    assert not writes_nothing(publish, {})
    # A tool that does not know the word would run for good.
    assert not writes_nothing(registry.get("delete_datasets"), {"dry_run": True})
    assert not writes_nothing(registry.get("revoke_api_key"), {"dry_run": True})


@chat
@pytest.mark.asyncio
async def test_a_call_that_was_replaced_is_not_asked_about_again(
    falcon_context, conversation, ran, loop
):
    first = ("publish_skill", {"files": SKILL})
    second = ("publish_skill", {"files": SKILL, "acknowledge_warnings": True})
    dashboard = ("create_dashboard", {"name": "Refunds"})
    _, _, history = await _turn(
        falcon_context,
        conversation,
        "Publish it and make a dashboard",
        [],
        ("", [LOOK]),
        ("", [first, dashboard]),
        context_page="general",
    )
    asked, _, history = await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [second]),
        context_page="general",
    )
    assert asked["finish_reason"] == HELD
    # The other change the user agreed to is not lost.
    names = [call["tool_name"] for call in (await _question(conversation))["calls"]]
    assert sorted(names) == ["create_dashboard", "publish_skill"]
    assert ran == [LOOK]
    # And the one that was given up does not run on this yes.
    again, _, _ = await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [second, dashboard]),
        ("", [first]),
        context_page="general",
    )
    assert sorted(name for name, _ in ran[1:]) == ["create_dashboard", "publish_skill"]
    assert first not in ran and again["finish_reason"] == HELD


def _call(name, args, **more):
    return {"tool_name": name, "args": args, **more}


@pytest.mark.parametrize(
    ("old", "new", "replaces"),
    [
        # Another try at the same thing.
        (
            _call("set_skill_label", {"skill_id": ID, "label": "prod", "version": 1}),
            _call("set_skill_label", {"skill_id": ID, "label": "prod", "version": 2}),
            True,
        ),
        (
            _call(
                "decide_environment_draft_changes",
                {"id": ID, "decisions": [{"remaining": True}]},
            ),
            _call(
                "decide_environment_draft_changes",
                {"id": ID, "decisions": [{"id": "actor:rita"}]},
            ),
            True,
        ),
        (
            _call("create_dataset", {"new_dataset_name": "A"}),
            _call("create_dataset", {"new_dataset_name": "A", "row": 5}),
            True,
        ),
        # Another thing: both are wanted.
        (
            _call("set_skill_label", {"skill_id": ID, "label": "prod", "version": 1}),
            _call("set_skill_label", {"skill_id": ID, "label": "next", "version": 1}),
            False,
        ),
        (
            _call("delete_datasets", {"dataset_ids": [ID]}),
            _call("delete_datasets", {"dataset_ids": [OTHER]}),
            False,
        ),
        (
            _call("create_dataset", {"new_dataset_name": "A"}),
            _call("create_dataset", {"new_dataset_name": "B"}),
            False,
        ),
        (
            _call("add_dataset_rows", {"dataset_id": ID, "rows": [1]}),
            _call("add_dataset_rows", {"dataset_id": ID, "rows": [2]}),
            False,
        ),
        (
            _call("stop_epoch", {"id": ID}),
            _call("retry_epoch", {"id": ID}),
            False,
        ),
        (
            _call("update_user_role", {"user_id": ID}, access=True),
            _call("update_user_role", {"user_id": ID}),
            False,
        ),
    ],
)
def test_which_call_is_another_try(old, new, replaces):
    register_generated_tools()
    tool = registry.get(new["tool_name"])
    assert takes_the_place_of(new, old, tool) is replaces


@chat
@pytest.mark.asyncio
async def test_a_write_that_timed_out_can_be_tried_again_without_a_second_row(
    falcon_context, conversation, loop, monkeypatch
):
    """Our own words ask for the retry with its operation_id, which no schema knows."""
    register_generated_tools()
    written, waits = [], [1.5]

    def run(arguments, _context):
        written.append(arguments["rows"][0]["id"])
        time.sleep(waits.pop() if waits else 0)
        return ToolResult(content="done")

    monkeypatch.setattr(registry.get("add_dataset_rows"), "run", run)
    monkeypatch.setattr(AgentLoop, "BUILTIN_TOOL_TIMEOUT_SECONDS", 1)
    rows = [{"cells": [{"column_name": "ticket", "value": "T-1"}]}]
    kept = {}

    def stream_of(first):
        count = iter(range(9))

        async def stream(messages, tools=None, **_):
            at, call = next(count), None
            if first and at == 0:
                call = {"dataset_id": ID, "rows": rows}
            elif first and at == 1:
                found = re.search(r"operation_id='([^']+)'", json.dumps(messages))
                call = kept["call"] = {
                    "dataset_id": ID,
                    "rows": rows,
                    "operation_id": found[1],
                }
            elif not first and at == 0:
                call = kept["call"]
            function = {"name": "add_dataset_rows", "arguments": json.dumps(call)}
            delta = (
                {"tool_calls": [{"index": 0, "id": f"c{at}", "function": function}]}
                if call
                else {"content": "Done."}
            )
            finish = "tool_calls" if call else "stop"
            yield {"model": "t", "choices": [{"delta": delta, "finish_reason": finish}]}

        return stream

    history = []
    for message, ends in (("Add a row with ticket T-1", HELD), ("yes", "stop")):
        row = await Conversation.no_workspace_objects.aget(pk=conversation.pk)
        agent = AgentLoop(falcon_context, row)
        agent._maybe_generate_title = AsyncMock(return_value=None)
        agent.llm_client.stream_completion = stream_of(not history)
        reply = await agent.run(message, history, AsyncMock(), context_page="datasets")
        assert reply["finish_reason"] == ends, reply["tool_calls"]
        history += [
            {"role": "user", "content": message, "tool_calls": [], "files": []},
            {
                "role": "assistant",
                "content": reply["content"],
                "tool_calls": reply["tool_calls"],
                "files": [],
            },
        ]
    # The same row, written once more: the table has it once.
    assert len(written) == 2 and len(set(written)) == 1


# ── A right that is missing ───────────────────────────────────────────────────


@pytest.fixture
def viewer(falcon_context):
    user = falcon_context.user
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.VIEWER
    )
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(
        role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.WORKSPACE_VIEWER
    )
    user.organization_role = OrganizationRoles.MEMBER_VIEW_ONLY
    user.save(update_fields=["organization_role"])
    return user


@chat
@pytest.mark.asyncio
async def test_a_viewer_is_told_at_once_and_not_asked(
    falcon_context, conversation, ran, loop, viewer
):
    reply, _, _ = await _turn(
        falcon_context,
        conversation,
        "Delete the dataset tickets-a",
        [],
        ("", [("delete_datasets", {"dataset_ids": [ID]})]),
        ("You may not delete it.", []),
        context_page="datasets",
    )
    assert reply["finish_reason"] == "stop"
    assert ran == [] and await _question(conversation) is None
    assert "Write access denied to this workspace" in _errors(reply)[0]


# ── A scenario that is not there ──────────────────────────────────────────────


@pytest.fixture
def environment(falcon_context):
    job = HostedHarnessJob.no_workspace_objects.create(
        name="refunds",
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=2,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        organization=falcon_context.organization,
        workspace=falcon_context.workspace,
    )
    for number, key in enumerate(("refund-001", "status-001"), 1):
        HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key=key,
            number=number,
        )
    return job


@pytest.mark.django_db
def test_a_run_of_a_scenario_that_is_not_there_names_those_that_are(
    falcon_context, environment
):
    register_generated_tools()
    run = registry.get("run_environment")

    def why(**args):
        given = {"id": str(environment.pk), "idempotency_key": uuid.uuid4().hex, **args}
        refusal = why_not_to_ask(run, given, falcon_context)
        return refusal and refusal.content

    said = why(scenario_ids=["status 001", "refund-001"])
    assert "Not in this environment: status 001." in said
    assert "refund-001, status-001" in said
    assert why(scenario_ids=["status-001"]) is None
    assert why() is None


@pytest.mark.django_db
def test_a_column_type_that_there_is_not_names_those_there_are(falcon_context):
    register_generated_tools()
    create = registry.get("create_dataset_column")
    column = {"dataset_id": ID, "new_column_name": "city"}
    refusal = why_not_to_ask(
        create, {**column, "column_type": "string"}, falcon_context
    )
    assert "column_type: 'string' is not one of ['text', 'integer'" in refusal.content
    assert (
        why_not_to_ask(create, {**column, "column_type": "text"}, falcon_context)
        is None
    )


# ── What the look ahead does not do ───────────────────────────────────────────


@pytest.mark.django_db
def test_looking_ahead_changes_nothing_and_shows_no_secret(falcon_context):
    from model_hub.models.develop_dataset import Dataset

    register_generated_tools()
    create = registry.get("create_dataset")
    assert why_not_to_ask(create, {"new_dataset_name": "B"}, falcon_context) is None
    assert not Dataset.no_workspace_objects.filter(name="B").exists()

    secret = "sk-live-0123456789abcdef"
    for name in ("create_dataset", "create_workspace"):
        wrong = {"new_dataset_name": 5, "api_key": secret}
        refusal = why_not_to_ask(registry.get(name), wrong, falcon_context)
        assert refusal is not None and secret not in json.dumps(refusal.content)


@pytest.mark.django_db
def test_a_look_that_fails_leaves_the_question_to_the_person(falcon_context):
    class Broken:
        name = "broken"

        def refusal_before_run(self, *_):
            raise RuntimeError("no database")

    assert why_not_to_ask(Broken(), {}, falcon_context) is None
    assert why_not_to_ask(object(), {}, falcon_context) is None


@pytest.mark.django_db
def test_every_changing_tool_can_be_looked_at(falcon_context):
    """Without arguments each tool either has nothing to say or says what is missing."""
    register_generated_tools()
    for tool in registry.list_all():
        if getattr(tool, "is_read_only", False):
            continue
        required = tool.input_schema.get("required")
        refusal = why_not_to_ask(tool, {}, falcon_context)
        assert (refusal is not None) >= bool(required), tool.name
        if required:
            assert required[0] in refusal.content, tool.name
