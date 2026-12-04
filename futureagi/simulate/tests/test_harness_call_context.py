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

from simulate.services.harness_call_context import (
    call_context_for,
    harness_call_context,
)

pytestmark = pytest.mark.unit

ON = {"data_injection": {"call_context": True}}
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
    assert call_context_for(_call(_hosted()), {}) is None
    assert call_context_for(_call(), None) is None
    assert (
        call_context_for(_call(_hosted()), {"data_injection": {"call_context": False}})
        is None
    )


def test_a_native_call_gets_exactly_today_s_fields():
    context = call_context_for(_call({"row_data": ROW}), ON)

    assert set(context) == BASE_FIELDS
    assert harness_call_context(_call({"row_data": ROW})) is None


HOSTED_FIELDS = BASE_FIELDS - {"phone_number", "recording_url"} | {"harness"}


def test_the_run_config_flag_is_read_first_as_before():
    nested = {
        "run_config": {"data_injection": {"call_context": True}},
        "data_injection": {},
    }
    assert set(call_context_for(_call(_hosted()), nested)) == HOSTED_FIELDS


def test_a_hosted_chat_call_carries_its_scenario_and_sub_goals():
    context = call_context_for(
        _call(_hosted(), phone_number="+15550100", recording_url="https://r/1"), ON
    )

    assert set(context) == HOSTED_FIELDS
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


def test_in_process_and_world_tool_calls_come_in_order_with_their_time():
    provider = {
        "livekit": {
            "tool_calls": [
                {
                    "at": 2.1,
                    "name": "get_order",
                    "arguments": {"order_id": "1044"},
                    "result": {"days": 41},
                    "ok": True,
                    "source": "span",
                    "span_id": "x",
                },
                {
                    "at": 3.4,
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
            "at": 2.1,
            "name": "get_order",
            "arguments": {"order_id": "1044"},
            "result": {"days": 41},
            "ok": True,
        },
        {
            "at": 3.4,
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
        "end_state_artifact": trial["end_state_artifact"],
        "world_actor_actions": actions,
    }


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
    calls[0]["result"] = "x" * (module.MAX_TEXT + 50)
    harness = harness_call_context(_call(_hosted(), {"livekit": {"tool_calls": calls}}))

    assert len(harness["tool_calls"]) == module.MAX_TOOL_CALLS
    assert harness["tool_calls_not_shown"] == 3
    assert harness["tool_calls"][0]["result"].endswith(
        f"[{module.MAX_TEXT + 50} chars]"
    )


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
