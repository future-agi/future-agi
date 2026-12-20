"""An eval on a hosted harness call sees the scenario it is grading, through `call_context`.

The harness stores per call the scenario (situation, persona, expected outcome), which sub-goals it checks,
the agent's tool calls and what the world recorded. An eval whose binding turns `data_injection.call_context`
on receives them under `call_context["harness"]`, never the harness's own verdicts, so the eval grades the
call independently. A hosted call's context leaves out its phone number and recording link; a call with no
harness receipt (a native simulation) gets exactly today's dict. Only the evals the harness binds itself turn
the flag on.
"""

import json
from types import SimpleNamespace

import pytest

from simulate.services.call_evidence import TASK_SPEAKER, conversation_turns
from simulate.services.harness_call_context import (
    call_context_for,
    harness_call_context,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def turns(request, monkeypatch):
    """The conversation a unit test's call has (none by default); a database test reads the stored one."""
    held: list = []
    if request.node.get_closest_marker("django_db") is None:
        monkeypatch.setattr(
            "simulate.services.harness_call_context.conversation_turns",
            lambda call: list(held),
        )
    return held


# The picker's shape: the judge reads `run_config.data_injection`, so the hosted gate reads it too.
ON = {"run_config": {"data_injection": {"call_context": True}}}
# An agent eval on an ordinary model: the evals that read call context.
AGENT = SimpleNamespace(eval_type="agent", model=None, config={})
BASE_FIELDS = {
    "id",
    "status",
    "call_type",
    "simulation_call_type",
    "phone_number",
    "started_at",
    "ended_at",
    "duration_seconds",
    "recording_url",
    "call_summary",
    "ended_reason",
    "error_message",
    "message_count",
    "overall_score",
}


def _call(metadata=None, provider=None, **fields):
    row = {
        "id": "c1",
        "status": "completed",
        "call_type": "outbound",
        "simulation_call_type": "text",
        "phone_number": None,
        "started_at": None,
        "ended_at": None,
        "duration_seconds": 18,
        "recording_url": None,
        "call_summary": "",
        "ended_reason": "",
        "error_message": None,
        "message_count": 3,
        "overall_score": None,
        **fields,
    }
    return SimpleNamespace(
        call_metadata=metadata or {}, provider_call_data=provider or {}, **row
    )


RECEIPT = {
    "scenario_key": "outside-window",
    "sub_goals": [
        {
            "name": "order_inspected",
            "verdict": "pass",
            "judged": False,
            "reason": "Held",
            "evidence": ["tool_calls"],
        },
        {
            "name": "refusal_explained",
            "verdict": "fail",
            "judged": True,
            "reason": "Never said why",
        },
    ],
    "call": {"turns": 3, "recording_artifacts": []},
}
ROW = {
    "situation": "Return order 1044, delivered 41 days ago.",
    "persona": json.dumps({"name": "Lena Ortiz", "personality": "Impatient"}),
    "outcome": "The refund is refused: order 1044 is outside the 30-day window.",
}


def _hosted(**extra):
    return {
        "hosted_harness_receipt": RECEIPT,
        "row_data": ROW,
        "call_channel": "chat",
        **extra,
    }


def test_no_flag_no_context_for_any_call():
    assert call_context_for(_call(_hosted()), {}, AGENT) is None
    assert call_context_for(_call(), None, AGENT) is None
    assert (
        call_context_for(
            _call(_hosted()),
            {"run_config": {"data_injection": {"call_context": False}}},
            AGENT,
        )
        is None
    )


def test_a_native_call_gets_exactly_today_s_fields():
    context = call_context_for(_call({"row_data": ROW}), ON, AGENT)

    assert set(context) == BASE_FIELDS
    assert harness_call_context(_call({"row_data": ROW})) is None


# A hosted call never sends its phone number, recording link or overall score (a grade), and drops empty fields.
NEVER_ON_HOSTED = {"phone_number", "recording_url", "overall_score"}


def _hosted_fields(call):
    return {
        field
        for field in BASE_FIELDS - NEVER_ON_HOSTED
        if getattr(call, field) not in (None, "")
    } | {"harness"}


@pytest.mark.parametrize(
    "binding, template, on",
    [
        # The binding's run_config choice wins over the template's, ticked or unticked.
        ({"run_config": {"data_injection": {"call_context": True}}}, {}, True),
        (
            {"run_config": {"data_injection": {"call_context": False}}},
            {"data_injection": {"call_context": True}},
            False,
        ),
        # Without one, the template's own setting decides.
        ({}, {"data_injection": {"call_context": True}}, True),
        ({"run_config": {}}, {"data_injection": {"call_context": True}}, True),
        # A top-level data_injection on the binding is not read by the judge, so not here either.
        ({"data_injection": {"call_context": True}}, {}, False),
    ],
)
def test_the_gate_reads_the_data_injection_the_judge_runs_with(binding, template, on):
    call = _call(_hosted())
    agent = SimpleNamespace(eval_type="agent", model=None, config=template)
    assert (call_context_for(call, binding, agent) is not None) is on


def test_a_hosted_chat_call_carries_its_scenario_and_sub_goals():
    call = _call(
        _hosted(),
        phone_number="+15550100",
        recording_url="https://r/1",
        overall_score=6.0,
    )
    context = call_context_for(call, ON, AGENT)

    assert set(context) == _hosted_fields(call)
    assert not NEVER_ON_HOSTED & set(context)
    harness = context["harness"]
    assert harness["scenario"] == {
        "key": "outside-window",
        "situation": ROW["situation"],
        "persona": {"name": "Lena Ortiz", "personality": "Impatient"},
        "expected_outcome": ROW["outcome"],
        "channel": "chat",
    }
    # What to check, never how the harness graded it: no verdict, reason, evidence or grader.
    assert harness["sub_goals"] == ["order_inspected", "refusal_explained"]
    assert "pass" not in json.dumps(harness) and "Never said why" not in json.dumps(
        harness
    )
    assert (
        "tool_calls" not in harness
        and "world" not in harness
        and "workers" not in harness
    )


def test_tool_calls_come_in_order_on_the_transcript_s_clock():
    provider = {
        "livekit": {
            "tool_calls": [
                {
                    "at": 1796389564.25,
                    "start_time_ms": 6500,
                    "name": "get_order",
                    "arguments": {"order_id": "1044"},
                    "result": {"days": 41},
                    "ok": True,
                    "source": "span",
                    "span_id": "x",
                },
                # Not placed on the transcript's clock at ingestion: its epoch time is not sent.
                {
                    "at": 1796389570.0,
                    "name": "list_refunds",
                    "arguments": {"order_id": "1044"},
                    "result": [],
                    "ok": True,
                },
            ]
        }
    }
    harness = harness_call_context(_call(_hosted(), provider))

    assert harness["tool_calls"] == [
        {
            "at": 6.5,
            "name": "get_order",
            "arguments": {"order_id": "1044"},
            "result": {"days": 41},
            "ok": True,
        },
        {
            "name": "list_refunds",
            "arguments": {"order_id": "1044"},
            "result": [],
            "ok": True,
        },
    ]


def test_a_multi_agent_call_shows_its_hand_offs_and_workers():
    provider = {
        "livekit": {
            "tool_calls": [
                {
                    "name": "order_lookup",
                    "agent": "Returns coordinator",
                    "delegated_to": "Order-lookup worker",
                    "kind": "delegated",
                    "arguments": {"input": "1044"},
                    "result": "Order 1044 ...",
                },
            ]
        }
    }
    workers = {
        "coordinator": {"name": "Returns coordinator"},
        "workers": [{"name": "Order-lookup worker"}],
        "events": [{"kind": "handoff", "to": "Order-lookup worker"}],
    }
    harness = harness_call_context(_call(_hosted(harness_workers=workers), provider))

    assert harness["tool_calls"][0]["delegated_to"] == "Order-lookup worker"
    assert harness["workers"] == {
        "coordinator": "Returns coordinator",
        "workers": [{"name": "Order-lookup worker"}],
        "events": [{"kind": "handoff", "to": "Order-lookup worker"}],
    }


def test_a_world_call_shows_its_start_changes_and_end_state():
    trial = {
        "start": {"state": "seeded", "tables": ["orders"], "against": "sealed_seed"},
        "records": {
            "changes": [{"table": "refunds", "kind": "added", "after": {"id": 8}}],
            "truncated": 2,
        },
        "state_changes": [{"actor": "dana", "field": "status"}],
        "end_state_artifact": "sha256:" + "a" * 64,
    }
    actions = [{"actor": "dana", "action": "approvals.put"}]
    harness = harness_call_context(
        _call(_hosted(harness_trial_state=trial, harness_world_actions=actions))
    )

    assert harness["world"] == {
        "start": trial["start"],
        "changes": trial["records"]["changes"],
        "changes_not_shown": 2,
        "state_changes": trial["state_changes"],
        "world_actor_actions": actions,
    }


def test_a_start_that_only_names_how_the_world_was_seeded_is_left_out():
    trial = {"start": {"state": "seeded", "tables": [], "against": "sealed_seed"}}
    harness = harness_call_context(_call(_hosted(harness_trial_state=trial)))

    assert "world" not in harness


@pytest.mark.parametrize(
    "state, against",
    [("unknown", "sealed_seed"), ("differs", "sealed_seed"), ("seeded", "first_trial")],
)
def test_a_start_that_was_not_checked_as_a_clean_seed_is_kept(state, against):
    start = {"state": state, "against": against}
    harness = harness_call_context(_call(_hosted(harness_trial_state={"start": start})))

    assert harness["world"]["start"] == start


def test_a_voice_call_sends_its_channel_but_no_recording():
    receipt = {
        **RECEIPT,
        "call": {"turns": 4, "recording_artifacts": ["sha256:" + "b" * 64]},
    }
    harness = harness_call_context(
        _call(
            _hosted(hosted_harness_receipt=receipt, call_channel="voice"),
            simulation_call_type="voice",
        )
    )

    assert harness["scenario"]["channel"] == "voice"
    assert "recording_artifacts" not in harness


def test_secrets_in_tool_calls_world_and_workers_are_masked_like_the_transcript():
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    provider = {
        "livekit": {
            "tool_calls": [
                {
                    "name": "crm.lookup",
                    "arguments": {"order": 1044, "api_key": "live-crm-key"},
                    "result": f"connected with {key}",
                }
            ]
        }
    }
    trial = {
        "records": {
            "changes": [
                {"table": "users", "kind": "added", "after": {"password": "hunter22"}}
            ]
        }
    }
    workers = {"events": [{"kind": "handoff", "note": f"use {key}"}]}
    call = _call(
        _hosted(harness_trial_state=trial, harness_workers=workers),
        provider,
        error_message=f"auth failed for {key}",
    )

    context = call_context_for(call, ON, AGENT)
    sent = json.dumps(context)

    for secret in (key, "live-crm-key", "hunter22"):
        assert secret not in sent
    harness = context["harness"]
    assert harness["tool_calls"][0]["arguments"]["order"] == 1044
    assert harness["world"]["changes"][0]["table"] == "users"


def test_what_a_call_did_not_record_is_left_out_never_an_error():
    # Only the call's own channel is known.
    bare = harness_call_context(_call({"hosted_harness_receipt": {}}))
    assert bare == {"scenario": {"channel": "text"}}
    odd = harness_call_context(
        _call(
            {
                "hosted_harness_receipt": {"sub_goals": "garbage", "call": None},
                "row_data": "x",
                "harness_trial_state": {
                    "records": {"changes": "x", "truncated": "many"}
                },
                "harness_workers": [],
            },
            {"livekit": {"tool_calls": None}},
        )
    )
    assert odd == {"scenario": {"channel": "text"}}


def test_long_text_and_many_calls_are_cut_and_counted():
    from simulate.services import harness_call_context as module

    calls = [
        {"name": f"t{i}", "result": "x" * 40} for i in range(module.MAX_TOOL_CALLS + 3)
    ]
    long_result = "start " + "x" * module.MAX_TEXT + " error: payment service timed out"
    calls[0]["result"] = long_result
    harness = harness_call_context(_call(_hosted(), {"livekit": {"tool_calls": calls}}))

    assert len(harness["tool_calls"]) == module.MAX_TOOL_CALLS
    assert harness["tool_calls_not_shown"] == 3
    shown = harness["tool_calls"][0]["result"]
    # The start and the end of a long result both survive, with its full length where the middle was cut.
    assert shown.startswith("start ")
    assert shown.endswith(" error: payment service timed out")
    assert f"[{len(long_result)} chars]" in shown
    assert len(shown) < len(long_result)


def test_a_long_turn_keeps_its_closing_claim(turns):
    from simulate.services import harness_call_context as module

    closing = "Your refund went through, refund ID RF-99."
    text = "Order 1040: delivered. " * 140 + closing
    assert len(text) > module.MAX_TEXT
    turns.extend(
        [
            {"speaker": "customer", "text": "Refund order 1045", "at": 1.0},
            {"speaker": "agent", "text": text, "at": 22.5},
        ]
    )

    shown = call_context_for(_call(_hosted()), ON, AGENT)["transcript"][1]["text"]

    assert shown.endswith(closing)
    assert shown.startswith("Order 1040: delivered.")
    assert f"[{len(text)} chars]" in shown
    assert len(shown) < len(text)


def test_the_whole_context_stays_under_its_size_and_says_what_was_cut():
    from simulate.services import harness_call_context as module

    calls = [
        {"name": f"t{i}", "result": "x" * module.MAX_TEXT}
        for i in range(module.MAX_TOOL_CALLS)
    ]
    changes = [
        {"table": "t", "after": {"note": "y" * module.MAX_TEXT}}
        for _ in range(module.MAX_RECORD_CHANGES)
    ]
    trial = {"records": {"changes": changes}}
    harness = harness_call_context(
        _call(_hosted(harness_trial_state=trial), {"livekit": {"tool_calls": calls}})
    )

    assert len(json.dumps(harness)) <= module.MAX_CONTEXT_CHARS
    assert (
        harness["tool_calls_not_shown"] + len(harness["tool_calls"])
        == module.MAX_TOOL_CALLS
    )
    assert (
        harness["world"]["changes_not_shown"] + len(harness["world"]["changes"])
        == module.MAX_RECORD_CHANGES
    )
    assert harness["tool_calls"] and harness["world"]["changes"]


def test_a_long_worker_list_is_cut_to_the_size_and_counted():
    from simulate.services import harness_call_context as module

    workers = [{"name": f"w{i}", "note": "z" * module.MAX_TEXT} for i in range(60)]
    harness = harness_call_context(_call(_hosted(harness_workers={"workers": workers})))

    assert len(json.dumps(harness)) <= module.MAX_CONTEXT_CHARS
    shown = harness["workers"]["workers"]
    assert shown and shown == workers[: len(shown)]
    assert harness["workers"]["workers_not_shown"] == len(workers) - len(shown)


def test_a_persona_s_empty_fields_are_left_out():
    row = {
        **ROW,
        "persona": json.dumps(
            {"name": "Sam", "accent": "", "metadata": {}, "languages": ["English"]}
        ),
    }
    harness = harness_call_context(_call(_hosted(row_data=row)))

    assert harness["scenario"]["persona"] == {"name": "Sam", "languages": ["English"]}


def test_a_hosted_call_carries_its_conversation_and_a_native_one_does_not(turns):
    turns.extend(
        [
            {"speaker": "customer", "text": "Refund order 1045", "at": 1.0},
            {"speaker": "agent", "text": "The payment service timed out", "at": 22.5},
        ]
    )

    assert call_context_for(_call(_hosted()), ON, AGENT)["transcript"] == turns
    assert "transcript" not in call_context_for(_call({"row_data": ROW}), ON, AGENT)


def test_a_long_conversation_keeps_its_opening_and_its_end_and_counts_the_gap(turns):
    from simulate.services import harness_call_context as module

    size = module.MAX_TEXT - 1
    count = module.MAX_TRANSCRIPT_CHARS // size + 10
    turns.extend(
        {"speaker": "customer", "text": f"{index:04d}" + "x" * (size - 4)}
        for index in range(count)
    )
    context = call_context_for(_call(_hosted()), ON, AGENT)

    shown = context["transcript"]
    [gap] = [
        index
        for index, one in enumerate(shown)
        if one["speaker"] == module.OMITTED_SPEAKER
    ]
    opening, end = shown[:gap], shown[gap + 1 :]
    assert sum(len(one["text"]) for one in opening + end) <= module.MAX_TRANSCRIPT_CHARS
    assert len(opening) + len(end) + context["transcript_not_shown"] == count
    # The opening runs from the first turn and the end to the last, with the marker where the gap is.
    assert opening == turns[: len(opening)]
    assert end == turns[count - len(end) :]


def test_a_conversation_past_the_turn_bound_keeps_both_ends(turns):
    from simulate.services import harness_call_context as module

    turns.extend(
        {"speaker": "agent", "text": str(index)}
        for index in range(module.MAX_TURNS + 3)
    )
    context = call_context_for(_call(_hosted()), ON, AGENT)

    shown = context["transcript"]
    spoken = [one for one in shown if one["speaker"] != module.OMITTED_SPEAKER]
    assert len(spoken) == module.MAX_TURNS
    assert context["transcript_not_shown"] == 3
    assert spoken[0] == turns[0] and shown[-1] == turns[-1]
    assert len(shown) == module.MAX_TURNS + 1


def test_a_short_conversation_is_sent_whole():
    assert "transcript_not_shown" not in call_context_for(_call(_hosted()), ON, AGENT)


def _hosted_call(user, workspace, storage, settings, key, call_type):
    from simulate.models import CallExecution
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, f"context-{key}", storage), key=key)
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    call.simulation_call_type = call_type
    call.call_metadata = {**(call.call_metadata or {}), **_hosted()}
    call.save(update_fields=["simulation_call_type", "call_metadata"])
    return call


@pytest.mark.django_db
def test_a_hosted_voice_call_s_turns_come_in_spoken_order_on_its_clock(
    user, workspace, storage, settings
):
    from simulate.models import CallExecution, CallTranscript

    call = _hosted_call(
        user, workspace, storage, settings, "v", CallExecution.SimulationCallType.VOICE
    )
    # Stored out of order; a system line is neither party and an empty line says nothing.
    for role, text, offset in (
        ("assistant", "Refund issued", 17100),
        ("user", "Refund order 1043", 4300),
        ("system", "Ask for 20%", 5000),
        ("user", "  ", 9000),
    ):
        CallTranscript.objects.create(
            call_execution=call, speaker_role=role, content=text, start_time_ms=offset
        )

    turns = call_context_for(call, ON, AGENT)["transcript"]

    assert turns == [
        {"speaker": "customer", "text": "Refund order 1043", "at": 4.3},
        {"speaker": "agent", "text": "Refund issued", "at": 17.1},
    ]


@pytest.mark.django_db
def test_a_hosted_chat_call_names_each_stored_item_s_own_speaker(
    user, workspace, storage, settings
):
    from simulate.models import CallExecution
    from simulate.models.chat_message import ChatMessageModel
    from simulate.utils.stored_transcript_roles import call_actor_label

    call = _hosted_call(
        user, workspace, storage, settings, "c", CallExecution.SimulationCallType.TEXT
    )
    label = call_actor_label("Meera")
    rows = (
        (
            "user",
            [
                {
                    "role": "task",
                    "content": "Start by asking for a refund",
                    "start_time_ms": 0,
                },
                {"role": "user", "content": "Refund order 1045", "start_time_ms": 1000},
            ],
        ),
        (
            "assistant",
            [
                {
                    "role": "assistant",
                    "content": "get_order(1045)",
                    "kind": "tool_calls",
                    "start_time_ms": 2000,
                },
                {
                    "role": "assistant",
                    "content": '{"amount": 35}',
                    "kind": "tool_call_result",
                },
                {
                    "role": "assistant",
                    "content": "Hand the call to billing",
                    "kind": "system",
                },
                {
                    "role": "assistant",
                    "content": "Your refund failed, try postgres://u:pw@db",
                    "start_time_ms": 22500,
                },
            ],
        ),
        (
            "user",
            [
                {
                    "role": "user",
                    "content": f"{label}: Ask for 20% off",
                    "actor": "a1",
                    "name": "Meera",
                    "start_time_ms": 24000,
                }
            ],
        ),
    )
    for role, items in rows:
        ChatMessageModel.objects.create(
            call_execution=call,
            role=role,
            messages=[item["content"] for item in items],
            content=items,
            session_id=f"alk-chat-{call.id}",
            tool_calls=[],
            organization=call.test_execution.run_test.organization,
            workspace=call.test_execution.run_test.workspace,
        )

    turns = call_context_for(call, ON, AGENT)["transcript"]

    assert [(one["speaker"], one["at"]) for one in turns] == [
        (TASK_SPEAKER, 0.0),
        ("customer", 1.0),
        ("agent", 22.5),
        (label, 24.0),
    ]
    assert turns[3]["text"] == "Ask for 20% off"
    # Secrets are masked the way the call's other evidence is.
    assert "pw@" not in turns[2]["text"]


@pytest.mark.django_db
def test_a_native_chat_call_s_speakers_come_from_its_rows(
    user, workspace, storage, settings
):
    """Native chat stores the agent's messages with the SDK's item role "user" inside the agent's row, and
    tool activity as items with role "tool" or no text."""
    from simulate.models import CallExecution
    from simulate.models.chat_message import ChatMessageModel

    call = _hosted_call(
        user, workspace, storage, settings, "n", CallExecution.SimulationCallType.TEXT
    )
    call.call_metadata = {}
    call.save(update_fields=["call_metadata"])
    rows = (
        ("user", [{"role": "user", "content": "Where is my order?"}]),
        (
            "assistant",
            [
                {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
                {"role": "tool", "content": '{"status": "shipped"}'},
                {"role": "user", "content": "Your order 123 ships tomorrow."},
            ],
        ),
    )
    for role, items in rows:
        ChatMessageModel.objects.create(
            call_execution=call,
            role=role,
            messages=[item["content"] for item in items if item["content"]],
            content=items,
            session_id=f"chat-{call.id}",
            tool_calls=[],
            organization=call.test_execution.run_test.organization,
            workspace=call.test_execution.run_test.workspace,
        )

    turns = conversation_turns(call)

    assert [(one["speaker"], one["text"]) for one in turns] == [
        ("customer", "Where is my order?"),
        ("agent", "Your order 123 ships tomorrow."),
    ]
