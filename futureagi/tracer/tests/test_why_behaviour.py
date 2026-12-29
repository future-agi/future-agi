"""How agent behaviour differs between versions: per-run rows from fixture
sums and their order, the path share and ghost steps, too few runs or no
common day, matched-pair flips and the example pair (turns read by speaker,
the difference shown past the cut, credentials masked, nothing quoted from a
deleted trace or session), bounded reads, prompt versions the project can
see, and the API's licence, project and workspace scope, missing cluster,
read-only access and unrecorded response body."""

import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ServerException
from rest_framework import status
from rest_framework.views import APIView
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import query_service
from tracer.services.clickhouse.v2.query_builders import why_behaviour as sql
from tracer.services.why import behaviour, events, lanes, pairs
from tracer.views.why import WhyBehaviourView

BEHAVIOUR = "/tracer/why/behaviour/"
DAY = datetime(2026, 11, 30)
NEXT_DAY = datetime(2026, 12, 1)
MODEL = {
    "kind": "model",
    "value": "openai/gpt-5",
    "peers": [],
    "label": "openai/gpt-5",
}
PROJECT = SimpleNamespace(id="p1")


def tools(**calls):
    """A sumMap result: names in order, and their values."""
    names = sorted(calls)
    return (names, [calls[name] for name in names])


def side(had, traces, day=DAY, tool_sum=None, tool_sq=None, **sums):
    row = {
        "day": day,
        "had": had,
        "traces": traces,
        "llm_sum": 0.0,
        "llm_sq": 0.0,
        "span_sum": 0.0,
        "span_sq": 0.0,
        "token_sum": 0.0,
        "token_sq": 0.0,
        "token_llm": 0.0,
        "errored_sum": 0.0,
        "tool_sum": tool_sum or ([], []),
        "tool_sq": tool_sq or ([], []),
    }
    row.update(sums)
    return row


# Side a: 10 runs of 2 LLM calls, 5 spans and 200 output tokens, one search
# and one lookup each; one errored; one run in ten took notes.
A = side(
    0,
    10,
    llm_sum=20,
    llm_sq=40,
    span_sum=50,
    span_sq=250,
    token_sum=2000,
    token_sq=400_000,
    token_llm=4000,
    errored_sum=1,
    tool_sum=tools(lookup=10, notes=1, search=10),
    tool_sq=tools(lookup=10, notes=1, search=10),
)
# Side b: 5 runs of 1 call, 4 spans and 50 tokens, 5 of 3 calls, 6 spans and
# 90 tokens; three searches and one refund each; five errored; notes as a.
B = side(
    1,
    10,
    llm_sum=20,
    llm_sq=50,
    span_sum=50,
    span_sq=260,
    token_sum=700,
    token_sq=53_000,
    token_llm=1600,
    errored_sum=5,
    tool_sum=tools(notes=1, refund=10, search=30),
    tool_sq=tools(notes=1, refund=10, search=90),
)
# Side b also ran on a day side a did not: that day is not compared.
B_ALONE = side(1, 5, day=NEXT_DAY, llm_sum=50, llm_sq=500, errored_sum=5)
# Thirty runs a side, so thirty matched pairs fit on either side.
PAIRED = [{**A, "traces": 30}, {**B, "traces": 30}]
PATHS = [
    {
        "had": 0,
        "path": ["lookup", "refund", "reminder", "reply"],
        "truncated": 0,
        "traces": 6,
    },
    {"had": 1, "path": ["lookup", "refund", "reply"], "truncated": 0, "traces": 7},
]
EIGHT = [f"s{step}" for step in range(1, 9)]


def pair(rank, before, after, day=DAY):
    """A matched pair: whether the run without and the run with the change
    failed, and the hash it is ordered by."""
    return {
        "day": day,
        "a_trace": f"a-{rank}",
        "a_failed": before,
        "b_trace": f"b-{rank}",
        "b_failed": after,
        "pair_hash": rank,
    }


# 22 unchanged, then 6 worse from rank 22, then 2 better.
MATCHED = [
    *(pair(rank, 0, 0) for rank in range(22)),
    *(pair(rank, 0, 1) for rank in range(22, 28)),
    *(pair(rank, 1, 0) for rank in range(28, 30)),
]
ASKED = json.dumps(
    [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Where is my refund?"},
    ]
)
ASKED_AGAIN = json.dumps([{"role": "user", "content": "Has my refund gone out?"}])
LOOKING = json.dumps({"role": "assistant", "content": "Let me  look\nit up."})
TOOL_REPLY = json.dumps({"result": "Refund sent Monday"})
CONFIRM = "Please confirm the refund to the customer before you reply. " * 8


def transcript_span(trace, kind, input_text="", output_text=""):
    return {
        "trace_id": trace,
        "observation_type": kind,
        "input_text": input_text,
        "output_text": output_text,
    }


# The first worse pair's runs: the same first reply and tool reply, then a
# different, long last reply.
TRANSCRIPTS = [
    transcript_span("a-22", "llm", ASKED, LOOKING),
    transcript_span("a-22", "tool", output_text=TOOL_REPLY),
    transcript_span("a-22", "llm", ASKED, "Your refund was sent on Monday."),
    transcript_span("b-22", "llm", ASKED_AGAIN, LOOKING),
    transcript_span("b-22", "tool", output_text=TOOL_REPLY),
    transcript_span("b-22", "llm", ASKED_AGAIN, CONFIRM),
]


def reads(measures, paths=(), matched=(), transcripts=(), arrivals=()):
    """Answer the measures, path, pairs, transcript and arrival reads, and
    record each."""
    seen: list[tuple[str, dict]] = []

    def run(query, params):
        seen.append((query, params))
        if "min(created_at) AS arrived" in query:
            return list(arrivals)
        if "trace_ids" in params:
            return list(transcripts)
        if "pairs" in params:
            return list(matched)
        if "groupArraySortedIf" in query:
            return list(paths)
        return list(measures)

    return run, seen


def summarise(
    measures,
    paths=(),
    candidate=MODEL,
    matched=(),
    transcripts=(),
    outcome=None,
    arrivals=(),
):
    run, seen = reads(measures, paths, matched, transcripts, arrivals)
    result = behaviour.summarise(
        PROJECT, DAY, NEXT_DAY, candidate, run=run, outcome=outcome
    )
    return result, seen


def by_key(result):
    return {row["key"]: row for row in result["rows"]}


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


def project_in(organization, workspace, name):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def body(project, candidate=None, **fields):
    return {
        "project_id": str(project.id),
        "start": "2026-11-30T00:00:00Z",
        "end": "2026-12-02T00:00:00Z",
        "candidate": candidate or {"kind": "model", "value": "openai/gpt-5"},
        **fields,
    }


def test_rows_are_per_run_measures_of_each_side_on_the_same_days():
    result, _ = summarise([A, B, B_ALONE], PATHS)
    assert result["traces"] == {"a": 10, "b": 10}
    assert result["a"] == {"label": "Other models"}
    assert result["b"] == {"label": "openai/gpt-5"}
    assert result["reason"] is None
    rows = by_key(result)
    values = {key: (row["a"], row["b"], row["unit"]) for key, row in rows.items()}
    assert values == {
        "tool:search": (1.0, 3.0, "per run"),
        "tool:lookup": (1.0, 0.0, "per run"),
        "tool:refund": (0.0, 1.0, "per run"),
        "output_tokens": (100.0, 35.0, "tokens"),
        "errored_runs": (10.0, 50.0, "%"),
        "llm_calls": (2.0, 2.0, "per run"),
        "spans": (5.0, 5.0, "per run"),
    }
    # The tokens per call spread is the linearised one: none on side a, and
    # 2250 / 20 calls on side b, so the gap is -65 over sqrt(112.5 / 2).
    assert rows["output_tokens"]["change"] == -8.6667
    # Error shares: 0.4 over sqrt((0.09 + 0.25) / 2).
    assert rows["errored_runs"]["change"] == 0.9701
    assert rows["llm_calls"]["change"] == 0.0
    # Measures with no spread on either side reach the cap.
    assert rows["tool:search"]["change"] == behaviour.MAX_CHANGE
    assert rows["tool:lookup"]["change"] == -behaviour.MAX_CHANGE
    assert {row["label"] for row in result["rows"]} >= {"LLM calls", "Spans"}


def test_rows_come_largest_standardised_change_first_with_the_top_tools():
    result, _ = summarise([A, B], PATHS)
    # Notes moved least of the four tools, so only three tool rows show.
    assert [row["key"] for row in result["rows"]] == [
        "tool:search",
        "tool:lookup",
        "tool:refund",
        "output_tokens",
        "errored_runs",
        "llm_calls",
        "spans",
    ]


def test_a_side_with_no_llm_call_has_no_tokens_per_call():
    quiet = {**B, "llm_sum": 0, "llm_sq": 0, "token_sum": 0, "token_llm": 0}
    result, _ = summarise([A, quiet], PATHS)
    last = result["rows"][-1]
    assert last["key"] == "output_tokens"
    assert (last["a"], last["b"], last["change"]) == (100.0, None, None)


def test_the_path_is_each_sides_most_common_with_its_share():
    result, seen = summarise([A, B, B_ALONE], PATHS)
    path = result["path"]
    assert path["a"]["share"] == 0.6 and path["b"]["share"] == 0.7
    assert [step["name"] for step in path["a"]["steps"]] == [
        "lookup",
        "refund",
        "reminder",
        "reply",
    ]
    assert not any(step["ghost"] for step in path["a"]["steps"])
    assert path["a"]["truncated"] is False and path["b"]["truncated"] is False
    # The path read covers only the days both sides ran.
    assert seen[1][1]["days"] == ["2026-11-30"]


def test_a_step_only_one_side_has_is_a_ghost_on_the_other():
    result, _ = summarise([A, B], PATHS)
    assert result["path"]["b"]["steps"] == [
        {"name": "lookup", "ghost": False, "ms": None},
        {"name": "refund", "ghost": False, "ms": None},
        {"name": "reminder", "ghost": True, "ms": None},
        {"name": "reply", "ghost": False, "ms": None},
    ]
    old, new = behaviour.ghost_steps(
        ["read", "docs", "edit", "build", "report"],
        ["read", "search", "edit", "report"],
    )
    assert [(step["name"], step["ghost"]) for step in old] == [
        ("read", False),
        ("docs", False),
        ("search", True),
        ("edit", False),
        ("build", False),
        ("report", False),
    ]
    assert [(step["name"], step["ghost"]) for step in new] == [
        ("read", False),
        ("docs", True),
        ("search", False),
        ("edit", False),
        ("build", True),
        ("report", False),
    ]
    # A step both sides have, in another place, is not a ghost.
    swapped = behaviour.ghost_steps(["a", "b"], ["b", "a"])
    assert not any(step["ghost"] for steps in swapped for step in steps)


def named(steps):
    return [(step["name"], step["ghost"]) for step in steps]


def test_ghost_steps_line_up_only_where_the_differing_steps_are_unique():
    # A repeated search the old path has elsewhere gets no ghost, so the rows
    # differ in length.
    old, new = behaviour.ghost_steps(
        ["search", "think", "reminder", "reply"],
        ["search", "think", "search", "reply"],
    )
    assert named(old) == [
        ("search", False),
        ("think", False),
        ("reminder", False),
        ("reply", False),
    ]
    assert named(new) == [
        ("search", False),
        ("think", False),
        ("reminder", True),
        ("search", False),
        ("reply", False),
    ]
    # A replaced block holding a step the other path has elsewhere: the ghost
    # follows the block, not the place its step holds on the other side.
    old, new = behaviour.ghost_steps(["x", "x2", "p", "s"], ["s", "x", "x2", "q"])
    assert named(old) == [
        ("x", False),
        ("x2", False),
        ("p", False),
        ("s", False),
        ("q", True),
    ]
    assert named(new) == [
        ("s", False),
        ("x", False),
        ("x2", False),
        ("p", True),
        ("q", False),
    ]


def test_a_truncated_side_gets_no_ghost_step():
    # Side a's path goes on past eight steps, so it may still reply; side b's
    # path is whole, so it never takes s8.
    replies = [*EIGHT[:7], "reply"]
    old, new = behaviour.ghost_steps(EIGHT, replies, cut_a=True)
    assert named(old) == [(name, False) for name in EIGHT]
    assert named(new) == [
        *[(name, False) for name in EIGHT[:7]],
        ("s8", True),
        ("reply", False),
    ]
    # Uncut, side a would show reply as a ghost.
    assert ("reply", True) in named(behaviour.ghost_steps(EIGHT, replies)[0])
    paths = [
        {"had": 0, "path": EIGHT, "truncated": 1, "traces": 4},
        {"had": 1, "path": replies, "truncated": 0, "traces": 5},
    ]
    result, _ = summarise([A, B], paths)
    path = result["path"]
    assert path["a"]["truncated"] is True and path["b"]["truncated"] is False
    assert not any(step["ghost"] for step in path["a"]["steps"])
    assert path["a"]["share"] == 0.4


def test_a_step_with_no_name_is_shown_unnamed():
    old, new = behaviour.ghost_steps(["", "reply"], ["reply"])
    assert named(old) == [(behaviour.UNNAMED_STEP, False), ("reply", False)]
    assert named(new) == [(behaviour.UNNAMED_STEP, True), ("reply", False)]
    # Steps are matched on their names as sent, not on the shown name.
    same = behaviour.ghost_steps([""], [behaviour.UNNAMED_STEP])
    assert named(same[1]) == [
        (behaviour.UNNAMED_STEP, True),
        (behaviour.UNNAMED_STEP, False),
    ]


def test_a_most_common_path_of_one_run_gives_no_path_diff():
    # No two of side a's runs agree, so its top path is one arbitrary run's.
    lone = [{**PATHS[0], "traces": behaviour.MIN_PATH_TRACES - 1}, PATHS[1]]
    result, seen = summarise([A, B], lone)
    assert result["path"] is None and result["reason"] is None
    # The measures and path reads; ten runs a side can make no MIN_PAIRS
    # pairs, so the pairs are not read.
    assert result["rows"] and len(seen) == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [ReadDeadlineExceeded(), ServerException("Estimated runtime", code=160)],
    ids=["deadline", "too-slow"],
)
def test_only_a_path_budget_failure_preserves_the_computed_rows(
    auth_client, observe_project, licensed, monkeypatch, error
):
    def path_over_budget(_query, params):
        if "days" in params:
            raise error
        return [A, B]

    monkeypatch.setattr(events, "connected_rows", path_over_budget)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["rows"] == summarise([A, B], PATHS)[0]["rows"]
    assert result["traces"] == {"a": 10, "b": 10}
    assert result["path"] is None and result["reason"] == "path_budget_exceeded"

    def measures_over_budget(*_):
        raise error

    monkeypatch.setattr(events, "connected_rows", measures_over_budget)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert b"read_budget_exceeded" in response.content


def test_a_tool_with_no_name_is_labelled_unnamed():
    nameless = {
        **B,
        "tool_sum": (["", "search"], [20, 30]),
        "tool_sq": (["", "search"], [40, 90]),
    }
    result, _ = summarise([A, nameless], PATHS)
    row = by_key(result)["tool:"]
    assert (row["label"], row["a"], row["b"]) == (behaviour.UNNAMED_TOOL, 0.0, 2.0)


def test_each_step_a_side_takes_carries_its_median_time():
    timed = [
        {**PATHS[0], "step_ms": [420, 1200, 310, 1900]},
        # Spans that recorded no time read 0: that step has none.
        {**PATHS[1], "step_ms": [410.4, 0, 1300]},
    ]
    result, _ = summarise([A, B], timed)
    path = result["path"]
    assert [step["ms"] for step in path["a"]["steps"]] == [420, 1200, 310, 1900]
    # The ghost step has no time of its own; side b's own steps keep theirs,
    # in order, rounded to whole ms.
    assert [(step["name"], step["ms"]) for step in path["b"]["steps"]] == [
        ("lookup", 410),
        ("refund", None),
        ("reminder", None),
        ("reply", 1300),
    ]
    assert path["b"]["steps"][2]["ghost"] is True


def test_a_share_counted_on_a_later_read_stays_within_one():
    late = [{**PATHS[0], "traces": 11}, PATHS[1]]
    result, _ = summarise([A, B], late)
    assert result["path"]["a"]["share"] == 1.0


def test_a_side_with_no_path_has_no_path_diff():
    result, _ = summarise([A, B], PATHS[1:])
    assert result["path"] is None and result["reason"] is None
    assert result["rows"]


def test_too_few_runs_on_a_side_give_no_rows_or_path_and_a_reason():
    few = {**B, "traces": behaviour.MIN_TRACES - 1}
    result, seen = summarise([A, few, B_ALONE], PATHS)
    assert result["rows"] is None and result["path"] is None
    assert result["reason"] == behaviour.TOO_FEW_TRACES
    assert result["traces"] == {"a": 10, "b": 9}
    # The path is not read, and nothing is paired.
    assert len(seen) == 1
    assert result["flips"] is None and result["example_pair"] is None
    assert result["pairs_reason"] is None


def test_sides_with_no_common_day_are_not_compared():
    result, seen = summarise([A, B_ALONE], PATHS)
    assert result["rows"] is None and result["path"] is None
    assert result["reason"] == behaviour.NO_SAME_DAYS
    # Each side's runs on every day, so a reader sees both ran.
    assert result["traces"] == {"a": 10, "b": 5}
    assert len(seen) == 1


def test_matched_pairs_count_flips_on_the_same_days():
    result, seen = summarise([*PAIRED, B_ALONE], PATHS, matched=MATCHED)
    assert result["flips"] == {
        "worse": 6,
        "better": 2,
        "same": 22,
        "matched_on": pairs.MATCHED_ON,
    }
    assert result["pairs_reason"] is None
    # No side has fewer runs than there are pairs.
    assert 6 + 2 + 22 <= min(result["traces"].values())
    # The cell is what the runs share; it does not claim what was asked.
    assert "request" not in pairs.MATCHED_ON
    # The pairs read follows the path read and covers the days both sides ran.
    params = seen[2][1]
    assert params["days"] == ["2026-11-30"]
    assert params["pairs"] == sql.MAX_PAIRS == 200
    assert "config_id" not in params


def test_too_few_pairs_give_no_flips_and_a_reason():
    few = MATCHED[: pairs.MIN_PAIRS - 1]
    result, seen = summarise(PAIRED, PATHS, matched=few, transcripts=TRANSCRIPTS)
    assert result["flips"] is None and result["example_pair"] is None
    assert result["pairs_reason"] == pairs.TOO_FEW_PAIRS
    # The rows and path stand; no transcript is read.
    assert result["rows"] and result["path"] and result["reason"] is None
    assert len(seen) == 3


@pytest.mark.parametrize("runs", [behaviour.MIN_TRACES, pairs.MIN_PAIRS - 1])
def test_a_side_with_fewer_runs_than_the_minimum_pairs_reads_no_pairs(runs):
    # However many pairs the read would return, a side of fewer runs than
    # MIN_PAIRS cannot make them, so neither the pairs nor a transcript is read.
    small = [{**PAIRED[0], "traces": runs}, PAIRED[1]]
    result, seen = summarise(small, PATHS, matched=MATCHED, transcripts=TRANSCRIPTS)
    assert result["rows"] and result["path"] and result["reason"] is None
    assert result["flips"] is None and result["example_pair"] is None
    assert result["pairs_reason"] == pairs.TOO_FEW_PAIRS
    assert len(seen) == 2
    assert not any("pairs" in params or "trace_ids" in params for _, params in seen)


def test_the_example_is_the_first_worse_pair_by_hash():
    result, seen = summarise(
        PAIRED, PATHS, matched=MATCHED[::-1], transcripts=TRANSCRIPTS
    )
    in_order, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=TRANSCRIPTS)
    assert result == in_order
    example = result["example_pair"]
    assert example["before"]["trace_id"] == "a-22"
    assert example["after"]["trace_id"] == "b-22"
    assert example["before"]["label"] == "Other models · no error"
    assert example["after"]["label"] == "openai/gpt-5 · error"
    assert seen[3][1]["trace_ids"] == ("a-22", "b-22")
    # A tie on the hash goes to the lower trace id of the run with the change.
    tied = [{**MATCHED[23], "pair_hash": 22, "b_trace": "b-21"}, *MATCHED]
    result, seen = summarise(PAIRED, PATHS, matched=tied)
    assert seen[3][1]["trace_ids"] == ("a-23", "b-21")


def test_example_turns_are_cut_and_the_differing_turn_is_marked():
    result, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=TRANSCRIPTS)
    before = result["example_pair"]["before"]["turns"]
    after = result["example_pair"]["after"]["turns"]
    assert [(turn["role"], turn["text"]) for turn in before] == [
        ("user", "Where is my refund?"),
        ("assistant", "Let me look it up."),
        ("tool", "Refund sent Monday"),
        ("assistant", "Your refund was sent on Monday."),
    ]
    roles = [turn["role"] for turn in after]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert after[0]["text"] == "Has my refund gone out?"
    # The last reply is cut to its character cap.
    last = after[3]["text"]
    assert len(last) == pairs.MAX_TURN_CHARS and last.endswith(pairs.ELLIPSIS)
    assert last.startswith("Please confirm the refund")
    # The user's words always differ, so the first marked turn is the reply
    # that does.
    assert [turn["differs"] for turn in before] == [False, False, False, True]
    assert [turn["differs"] for turn in after] == [False, False, False, True]


def test_a_run_shows_at_most_six_turns_and_none_with_no_text():
    many = [
        transcript_span("a-22", "llm", ASKED, "Hello"),
        *(transcript_span("a-22", "tool", output_text=f"t{n}") for n in range(9)),
        transcript_span("b-22", "llm", ASKED, "Hello"),
        transcript_span("b-22", "tool", output_text=""),
        transcript_span("b-22", "tool", output_text="t0"),
        transcript_span("b-22", "tool", output_text="other"),
    ]
    result, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=many)
    before = result["example_pair"]["before"]["turns"]
    after = result["example_pair"]["after"]["turns"]
    assert len(before) == pairs.MAX_TURNS == 6
    # The empty tool reply is no turn.
    assert [turn["text"] for turn in after] == [
        "Where is my refund?",
        "Hello",
        "t0",
        "other",
    ]
    marked = [index for index, turn in enumerate(before) if turn["differs"]]
    assert marked == [3] and after[3]["differs"] and not after[2]["differs"]
    # A run with no turn gives no example; the flips stand.
    lone = [span for span in TRANSCRIPTS if span["trace_id"] == "a-22"]
    result, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=lone)
    assert result["example_pair"] is None and result["flips"]["worse"] == 6


def example_of(transcripts):
    """The example pair, a-22 against b-22, of these transcript spans."""
    result, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=transcripts)
    return result["example_pair"]


def said(side):
    return [(turn["role"], turn["text"], turn["differs"]) for turn in side["turns"]]


def test_each_turn_is_read_by_its_speaker():
    # A system prompt alone is no user's message; plain text input is.
    system_only = json.dumps([{"role": "system", "content": "Be brief."}])
    # A tool message's reply is the tool's, and in a chat only the tool's
    # message is.
    tool_message = json.dumps(
        {"role": "tool", "tool_call_id": "c1", "content": "Refund sent Monday"}
    )
    tool_chat = json.dumps(
        [
            {"role": "assistant", "content": "Calling the refunds tool."},
            {"role": "tool", "content": "Refund sent Tuesday"},
        ]
    )
    example = example_of(
        [
            transcript_span("a-22", "llm", system_only, "Looking."),
            transcript_span("a-22", "tool", output_text=tool_message),
            transcript_span("b-22", "llm", "Where is my refund?", "Looking."),
            transcript_span("b-22", "tool", output_text=tool_chat),
        ]
    )
    assert said(example["before"]) == [
        ("assistant", "Looking.", False),
        ("tool", "Refund sent Monday", True),
    ]
    assert said(example["after"]) == [
        ("user", "Where is my refund?", False),
        ("assistant", "Looking.", False),
        ("tool", "Refund sent Tuesday", True),
    ]


def test_a_difference_past_the_cut_shows_in_the_excerpt():
    # Both replies share their first 384 characters, past what a cut from
    # the start shows.
    shared = "Your refund of the order you placed last week has been checked. " * 6
    sent = shared + "It was sent on Monday."
    call = shared + "Please call us to confirm it. " * 20
    example = example_of(
        [
            transcript_span("a-22", "llm", ASKED, sent),
            transcript_span("b-22", "llm", ASKED_AGAIN, call),
        ]
    )
    before = example["before"]["turns"]
    after = example["after"]["turns"]
    assert [turn["differs"] for turn in before] == [False, True]
    assert [turn["differs"] for turn in after] == [False, True]
    for turn in (before[1], after[1]):
        assert len(turn["text"]) <= pairs.MAX_TURN_CHARS
        assert turn["text"].startswith(pairs.ELLIPSIS)
    assert before[1]["text"].endswith("It was sent on Monday.")
    assert "Please call us to confirm it." in after[1]["text"]
    assert after[1]["text"].endswith(pairs.ELLIPSIS)
    # A turn that does not differ is cut from its start.
    same = example_of(
        [
            transcript_span("a-22", "llm", ASKED, call),
            transcript_span("a-22", "tool", output_text="Done"),
            transcript_span("b-22", "llm", ASKED_AGAIN, call),
            transcript_span("b-22", "tool", output_text="Failed"),
        ]
    )
    reply = same["after"]["turns"][1]
    assert not reply["differs"] and reply["text"].startswith("Your refund")
    assert len(reply["text"]) == pairs.MAX_TURN_CHARS


def test_credentials_in_an_example_are_masked():
    leaked = json.dumps(
        {
            "status": 200,
            "headers": {"Authorization": "Bearer SENTINEL0token0value"},
            "api_key": "sk-proj-SENTINEL0key0value0000",
        }
    )
    example = example_of(
        [
            transcript_span("a-22", "llm", ASKED, "Looking."),
            transcript_span("a-22", "tool", output_text=leaked),
            transcript_span("b-22", "llm", ASKED_AGAIN, "Looking."),
            transcript_span("b-22", "tool", output_text=TOOL_REPLY),
        ]
    )
    assert "SENTINEL" not in json.dumps(example)
    # The rest of the tool's reply stays readable.
    leaked_turn = example["before"]["turns"][2]
    assert leaked_turn["role"] == "tool" and '"status": 200' in leaked_turn["text"]
    assert example["after"]["turns"][2]["text"] == "Refund sent Monday"


@pytest.mark.django_db
@pytest.mark.parametrize("gone", [None, "trace", "session", "unverifiable"])
def test_no_example_quotes_a_deleted_trace_or_session(
    observe_project, monkeypatch, gone
):
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSessionOverlay
    from tracer.services import analysis_retention

    before = str(uuid.uuid4())
    after, session = str(uuid.uuid4()), str(uuid.uuid4())
    if gone == "trace":
        before = str(Trace.objects.create(project=observe_project, deleted=True).id)
    if gone is not None and gone != "trace":
        # A deleted session of the project makes its sessions be checked.
        marked = session if gone == "session" else str(uuid.uuid4())
        TraceSessionOverlay._base_manager.create(
            project_id=observe_project.id, trace_session_id=marked, deleted=True
        )

    def aliases(ids):
        if gone == "unverifiable":
            raise RuntimeError("synthetic remap outage")
        return {value: value for value in ids}

    monkeypatch.setattr(analysis_retention, "_session_aliases", aliases)
    names = {"a-22": before, "b-22": after}
    matched = [
        {**row, "a_trace": before, "b_trace": after} if row["pair_hash"] == 22 else row
        for row in MATCHED
    ]
    spans = [
        {
            **span,
            "trace_id": names[span["trace_id"]],
            "trace_session_id": session if span["trace_id"] == "b-22" else None,
        }
        for span in TRANSCRIPTS
    ]
    run, _ = reads(PAIRED, PATHS, matched, spans)
    result = behaviour.summarise(observe_project, DAY, NEXT_DAY, MODEL, run=run)
    assert result["flips"]["worse"] == 6
    if gone is None:
        assert result["example_pair"]["before"]["trace_id"] == before
    else:
        assert result["example_pair"] is None


def test_the_transcript_read_is_bounded_to_the_pairs_day():
    later = [{**row, "day": NEXT_DAY} for row in MATCHED]
    run, seen = reads(PAIRED, PATHS, later, TRANSCRIPTS)
    window_end = datetime(2026, 12, 9)
    behaviour.summarise(PROJECT, DAY, window_end, MODEL, run=run)
    params = seen[3][1]
    assert params["start"] == NEXT_DAY
    assert params["end"] == NEXT_DAY + pairs.TRANSCRIPT_SPAN
    assert params["spans"] == sql.MAX_TRANSCRIPT_SPANS
    assert params["chars"] == sql.MAX_TEXT_CHARS


def test_a_transcript_read_over_budget_gives_no_example():
    run, seen = reads(PAIRED, PATHS, MATCHED, TRANSCRIPTS)

    def budget(query, params):
        if "trace_ids" in params:
            raise ReadDeadlineExceeded("over budget")
        return run(query, params)

    result = behaviour.summarise(PROJECT, DAY, NEXT_DAY, MODEL, run=budget)
    assert result["example_pair"] is None and result["flips"]["worse"] == 6

    def broken(query, params):
        if "trace_ids" in params:
            raise RuntimeError("not a budget error")
        return run(query, params)

    with pytest.raises(RuntimeError):
        behaviour.summarise(PROJECT, DAY, NEXT_DAY, MODEL, run=broken)


def test_a_pairs_read_over_budget_keeps_the_rows_and_path():
    run, seen = reads(PAIRED, PATHS, MATCHED, TRANSCRIPTS)

    def budget(query, params):
        if "pairs" in params:
            raise ReadDeadlineExceeded("over budget")
        return run(query, params)

    result = behaviour.summarise(PROJECT, DAY, NEXT_DAY, MODEL, run=budget)
    assert result["rows"] and result["path"] and result["reason"] is None
    assert result["flips"] is None and result["example_pair"] is None
    assert result["pairs_reason"] == pairs.UNREADABLE
    # No transcript is read.
    assert len(seen) == 2


def test_an_eval_outcome_flips_on_its_pass():
    config = uuid.uuid4()
    outcome = pairs.eval_outcome(config, True)
    result, seen = summarise(
        PAIRED, PATHS, matched=MATCHED, transcripts=TRANSCRIPTS, outcome=outcome
    )
    assert seen[2][1]["config_id"] == str(config)
    assert result["flips"]["worse"] == 6
    assert result["example_pair"]["before"]["label"] == "Other models · pass"
    assert result["example_pair"]["after"]["label"] == "openai/gpt-5 · fail"
    # An eval that is not pass/fail has no pass to flip, and nothing is read.
    outcome = pairs.eval_outcome(config, False)
    result, seen = summarise(PAIRED, PATHS, matched=MATCHED, outcome=outcome)
    assert result["flips"] is None and result["example_pair"] is None
    assert result["pairs_reason"] == pairs.NOT_PASS_FAIL
    assert len(seen) == 2


def test_only_a_pass_fail_eval_that_is_not_reversed_flips_on_its_pass():
    config = uuid.uuid4()
    assert pairs.flips_on_pass({"output": "PASS_FAIL"}) is True
    assert pairs.flips_on_pass({"output": "PASS_FAIL", "reverse_output": True}) is False
    assert pairs.flips_on_pass({"output": "SCORE"}) is False
    assert pairs.flips_on_pass({}) is False
    metric = {"id": config, "output": "PASS_FAIL"}
    assert pairs.outcome_for_metric(metric) == pairs.eval_outcome(config, True)
    reversed_metric = {**metric, "reverse_output": True}
    assert pairs.outcome_for_metric(reversed_metric) == pairs.eval_outcome(
        config, False
    )


def test_no_transcript_text_is_logged(caplog):
    caplog.set_level(logging.DEBUG)
    with capture_logs() as logged:
        result, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=TRANSCRIPTS)
    assert result["example_pair"] is not None
    for text in ("Where is my refund", "Has my refund", "Please confirm", "Monday"):
        assert text not in caplog.text
        assert text not in repr(logged)


@pytest.mark.parametrize("build", ["measures", "path", "pairs"])
def test_reads_are_bounded_by_project_window_and_bound_values(build):
    start, end = datetime(2026, 11, 1), datetime(2026, 11, 8)
    candidate = {"kind": "prompt", "value": "v-new", "peers": ["v-old"]}
    if build == "measures":
        query, params = sql.measures_query("p1", start, end, candidate)
        # The stored output length counts its structure as well as the reply,
        # so the measures read no length of it.
        assert "output_length" not in query
    elif build == "pairs":
        query, params = sql.pairs_query("p1", start, end, candidate, ["2026-11-02"])
        assert params["days"] == ["2026-11-02"]
        assert "CAST(%(days)s, 'Array(String)')" in query
        assert params["pairs"] == sql.MAX_PAIRS
        assert "LIMIT %(pairs)s" in query
    else:
        query, params = sql.path_query("p1", start, end, candidate, ["2026-11-02"])
        assert params["days"] == ["2026-11-02"]
        assert "CAST(%(days)s, 'Array(String)')" in query
        # The roots are read with the same bounds as the spans.
        assert query.count("project_id = %(project_id)s") == 2
        assert query.count("start_time < %(end)s") == 2
        assert "parent_span_id = ''" in query
        # One step past the cap is read, so a longer path is marked truncated.
        assert f"groupArraySortedIf({sql.MAX_STEPS + 1})" in query
        assert f"arraySlice(steps, 1, {sql.MAX_STEPS}) AS path" in query
        assert f"length(steps) > {sql.MAX_STEPS} AS truncated" in query
        assert "GROUP BY had, path, truncated" in query
        # Each step's median time, from the same per-run steps; the roots
        # read no time.
        assert "(start_time, name, latency_ms)" in query
        median = "quantileExactForEach(0.5)(arraySlice(durations, 1, {}))"
        assert median.format(sql.MAX_STEPS) in query
        assert query.count("latency_ms") == 2
    for bound in (
        "project_id = %(project_id)s",
        "start_time >= %(start)s AND start_time < %(end)s",
        "is_deleted = 0",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s",
        "max_result_bytes = %(result_bytes)s",
        "result_overflow_mode = 'throw'",
        "has(prompts, %(value)s)",
        "CAST(%(peers)s, 'Array(String)')",
    ):
        assert bound in query, bound
    assert params["result_bytes"] == sql.MAX_RESULT_BYTES
    # Each span counts once, by its newest stored copy, and the live check is
    # applied to that copy only.
    assert "ORDER BY _version DESC" in query
    assert "LIMIT 1 BY trace_id, id" in query
    assert query.count("FROM spans") == query.count("LIMIT 1 BY trace_id, id")
    assert "AND is_deleted = 0" not in query
    # Every span of the trace is read; the versions, models, LLM calls and
    # tokens come from its LLM spans only.
    assert "observation_type = 'llm' AND prompt_version_id IS NOT NULL" in query
    assert "observation_type = 'llm' AND model != ''" in query
    assert "v-new" not in query and "v-old" not in query
    assert params["project_id"] == "p1" and params["start"] == start
    assert params["value"] == "v-new" and params["peers"] == ["v-old"]
    assert "FINAL" not in query
    # No read here takes a span's text: the bounds hold as they did.
    assert not re.search(r"\b(input|output)\b", query)
    assert params["read_bytes"] == 1024**3


def test_a_model_is_compared_with_traces_that_ran_any_other_model():
    query, params = sql.measures_query("p1", DAY, NEXT_DAY, MODEL)
    assert "notEmpty(models)" in query
    # With or without its provider, as a span may name only the model.
    assert "hasAny(models, arrayConcat(CAST(%(spellings)s, 'Array(String)')" in query
    assert params["spellings"] == [MODEL["value"]]
    assert params["spellings_bare"] == [MODEL["value"].split("/")[1]]
    # The providers are looked for as long before the window as the lane looks.
    assert params["served_from"] == DAY - lanes.LOOKBACK
    assert params["peers"] == []


def test_pairs_are_ranked_by_trace_hash_within_a_day_and_cell():
    query, params = sql.pairs_query("p1", DAY, NEXT_DAY, MODEL, ["2026-11-30"])
    assert "PARTITION BY day, service, entry, tool, had" in query
    assert "ORDER BY cityHash64(trace_id), trace_id" in query
    assert "GROUP BY day, service, entry, tool, slot" in query
    assert "HAVING count() = 2" in query
    assert "ORDER BY pair_hash, b_trace" in query
    assert "cityHash64(b_trace) AS pair_hash" in query
    # The cell is the earliest root's service and name and the first tool; a
    # run with no root in the window is not paired.
    assert "argMinIf(service_name, (start_time, id), parent_span_id = '')" in query
    assert "argMinIf(name, (start_time, id), observation_type = 'tool')" in query
    assert "AND rooted" in query
    # With no eval, a run failed when a span errored.
    assert "errored AS failed" in query
    assert "eval" not in query and "config_id" not in params
    # Nothing of the runs' text is read.
    assert "input" not in query and "output" not in query


def test_an_eval_pairs_read_scores_runs_by_that_eval_only():
    config = str(uuid.uuid4())
    as_of = datetime(2027, 2, 1)
    query, params = sql.pairs_query(
        "p1", DAY, NEXT_DAY, MODEL, ["2026-11-30"], config, as_of=as_of
    )
    assert params["config_id"] == config and config not in query
    assert "custom_eval_config_id = toUUID(%(config_id)s)" in query
    # Scores from the window's start up to the read, however long after the
    # window a run was scored.
    assert "created_at >= %(start)s" in query
    assert "created_at <= %(as_of)s" in query
    assert params["as_of"] == as_of
    assert "eval_end" not in query and "eval_end" not in params
    # Only the scores of traces with a live span in the window are read, so
    # the months up to the read are searched by trace id, not scanned.
    scores = query[query.index("PREWHERE custom_eval_config_id") :]
    scores = scores[: scores.index("LIMIT 1 BY id")]
    assert "AND trace_id IN (" in scores
    assert "SELECT toUUIDOrZero(trace_id)" in scores
    assert "LIMIT 1 BY trace_id, id" in scores
    assert "start_time >= %(start)s AND start_time < %(end)s" in scores
    assert "WHERE is_deleted = 0" in scores
    # The newest copy of each log row, live and completed, then the newest of
    # those per scored target by creation time and log id, joined on the
    # trace; a run the eval did not score is not paired.
    assert "LIMIT 1 BY id" in query
    assert (
        "WHERE row_live AND output_bool IS NOT NULL AND row_completed"
        " AND trace_id IS NOT NULL"
    ) in " ".join(query.split())
    assert "ifNull(observation_span_id, '') AS target" in query
    assert "ORDER BY created_at DESC, log_id DESC" in query
    assert "LIMIT 1 BY scored_trace, target" in query
    assert query.index("LIMIT 1 BY id") < query.index("LIMIT 1 BY scored_trace")
    assert "INNER JOIN" in query
    assert "ON runs.trace_id = scores.scored_trace" in query
    assert "scores.failed AS failed" in query
    assert "FINAL" not in query


@pytest.mark.parametrize("build", ["measures", "path", "pairs", "transcript"])
def test_the_window_applies_to_each_spans_newest_copy(build):
    # A partial-hour window: spans are compared in the whole hours it
    # touches, and the window is applied after the newest copy is chosen.
    start, end = datetime(2026, 11, 30, 9, 30), datetime(2026, 11, 30, 11, 15)
    candidate = {"kind": "prompt", "value": "v-new", "peers": ["v-old"]}
    query, params = {
        "measures": lambda: sql.measures_query("p1", start, end, candidate),
        "path": lambda: sql.path_query("p1", start, end, candidate, ["2026-11-30"]),
        "pairs": lambda: sql.pairs_query("p1", start, end, candidate, ["2026-11-30"]),
        "transcript": lambda: sql.transcript_query("p1", start, end, ["a-1", "b-1"]),
    }[build]()
    assert params["scan_start"] == datetime(2026, 11, 30, 9)
    assert params["scan_end"] == datetime(2026, 11, 30, 12)
    scan = "start_time >= %(scan_start)s AND start_time < %(scan_end)s"
    window = "start_time >= %(start)s AND start_time < %(end)s"
    assert query.count(scan) == query.count("LIMIT 1 BY trace_id, id") >= 1
    # Every window check follows the collapse it filters.
    collapse = query.index("LIMIT 1 BY trace_id, id")
    assert query.index(window) > collapse
    # A window on the hour scans just its hours.
    _, on_the_hour = sql.transcript_query("p1", DAY, NEXT_DAY, ["a-1"])
    assert on_the_hour["scan_start"] == DAY and on_the_hour["scan_end"] == NEXT_DAY


def test_the_transcript_read_is_bounded_to_two_traces():
    query, params = sql.transcript_query("p1", DAY, NEXT_DAY, ["a-1", "b-1"])
    assert params["trace_ids"] == ("a-1", "b-1")
    assert "a-1" not in query and "b-1" not in query
    for bound in (
        "PREWHERE project_id = %(project_id)s",
        "start_time >= %(start)s AND start_time < %(end)s",
        "AND trace_id IN %(trace_ids)s",
        "substringUTF8(input, 1, %(chars)s)",
        "substringUTF8(output, 1, %(chars)s)",
        "LIMIT %(spans)s BY trace_id",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s",
        "max_result_bytes = %(result_bytes)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query, bound
    assert params["chars"] == sql.MAX_TEXT_CHARS
    assert params["spans"] == sql.MAX_TRANSCRIPT_SPANS
    # Each span by its newest copy, live and of a type a transcript shows.
    assert "ORDER BY _version DESC" in query
    assert "LIMIT 1 BY trace_id, id" in query
    assert "WHERE is_deleted = 0 AND observation_type IN ('llm', 'tool')" in query
    assert "FINAL" not in query
    # When a span arrived is the arrival read's, not the transcript's.
    assert "created_at" not in query


def test_the_transcript_read_selects_content_refs_only_while_pointers_are_projected():
    plain, _ = sql.transcript_query("p1", DAY, NEXT_DAY, ["a-1", "b-1"])
    refs, params = sql.transcript_query("p1", DAY, NEXT_DAY, ["a-1", "b-1"], refs=True)
    pointers = (
        "payload_encoding",
        "payload_envelope",
        "item_scope_id",
        "input_item_hashes",
        "output_item_hashes",
        "tool_def_hashes",
    )
    # Dormant: the statement names no pointer column, as before the store.
    assert not any(column in plain for column in pointers)
    assert all(column in refs for column in pointers)
    # Each ref wraps the same cut, so an inline span reads exactly as before.
    assert "tuple(substringUTF8(input, 1, %(chars)s)" in refs
    assert "tuple(substringUTF8(output, 1, %(chars)s)" in refs
    assert params["chars"] == sql.MAX_TEXT_CHARS
    for bound in ("AND trace_id IN %(trace_ids)s", "LIMIT %(spans)s BY trace_id"):
        assert bound in refs


def test_a_run_whose_turn_cannot_be_rebuilt_gives_no_example():
    # The last reply's full text could not be rebuilt from its items.
    lost = [dict(span) for span in TRANSCRIPTS]
    lost[5] = {**lost[5], "output_text": "", "output_unavailable": True}
    result, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=lost)
    assert result["flips"] is not None
    assert result["example_pair"] is None
    # A side the run's turns do not read changes nothing.
    unread = [dict(span) for span in TRANSCRIPTS]
    unread[2] = {**unread[2], "input_text": "", "input_unavailable": True}
    result, _ = summarise(PAIRED, PATHS, matched=MATCHED, transcripts=unread)
    assert result["example_pair"] is not None


def test_the_arrival_read_counts_every_stored_copy_of_the_two_traces():
    # A partial-hour window: every copy in the whole hours the transcript
    # read scans counts.
    start = datetime(2026, 11, 30, 9, 30, tzinfo=UTC)
    end = datetime(2026, 11, 30, 11, 15, tzinfo=UTC)
    query, params = sql.arrival_query("p1", start, end, ["a-1", "b-1"])
    _, transcript = sql.transcript_query("p1", start, end, ["a-1", "b-1"])
    assert params["trace_ids"] == transcript["trace_ids"] == ("a-1", "b-1")
    assert "a-1" not in query and "b-1" not in query
    assert params["project_id"] == "p1"
    assert (params["scan_start"], params["scan_end"]) == (
        transcript["scan_start"],
        transcript["scan_end"],
    )
    assert params["scan_end"] - params["scan_start"] == timedelta(hours=3)
    for bound in (
        "project_id = %(project_id)s",
        "start_time >= %(scan_start)s AND start_time < %(scan_end)s",
        "AND trace_id IN %(trace_ids)s AND is_deleted = 0",
        "min(created_at) AS arrived",
        "GROUP BY trace_id",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s",
        "max_result_bytes = %(result_bytes)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query, bound
    # Every stored copy of a span, not only its newest, and no window on a
    # copy's own start.
    assert "LIMIT 1 BY" not in query and "_version" not in query
    assert "%(start)s" not in query and "%(end)s" not in query
    assert "FINAL" not in query
    # Nothing of the runs' text is read.
    assert not re.search(r"\b(input|output)\b", query)


@pytest.mark.django_db
def test_prompt_peers_are_the_other_versions_of_a_visible_template(
    observe_project, organization, user, workspace
):
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    gone = PromptVersion.objects.create(
        original_template=template, template_version="0", deleted=True
    )
    old = PromptVersion.objects.create(original_template=template, template_version="1")
    new = PromptVersion.objects.create(original_template=template, template_version="2")
    found = behaviour.prompt_candidate(observe_project, str(new.id))
    assert found is not None
    # A deleted version stays a peer: its traces ran before it was deleted.
    assert set(found.pop("peers")) == {str(old.id), str(gone.id)}
    assert found == {
        "kind": "prompt",
        "value": str(new.id),
        "label": "Support 2",
        "peers_truncated": False,
    }
    PromptTemplate.objects.filter(id=template.id).update(deleted=True)
    assert behaviour.prompt_candidate(observe_project, str(new.id)) is None


@pytest.mark.django_db
def test_only_an_overflowing_peer_list_marks_side_a_as_limited(
    observe_project, organization, user, workspace, monkeypatch
):
    assert behaviour.MAX_PEERS == 500
    monkeypatch.setattr(behaviour, "MAX_PEERS", 1)
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    candidate = PromptVersion.objects.create(
        original_template=template, template_version="1"
    )
    for number, label in [
        (2, "Earlier versions"),
        (3, "Earlier versions (newest 1 only)"),
    ]:
        peer = PromptVersion.objects.create(
            original_template=template, template_version=str(number)
        )
        found = behaviour.prompt_candidate(observe_project, str(candidate.id))
        result, seen = summarise([], candidate=found)
        assert seen[0][1]["peers"] == [str(peer.id)]
        assert result["a"]["label"] == label


def test_viewers_can_call_the_read_only_behaviour_post():
    assert WhyBehaviourView.workspace_write_exempt is True


@pytest.mark.parametrize("path", [BEHAVIOUR, BEHAVIOUR.rstrip("/")])
def test_no_example_pair_is_recorded_on_the_request_span(settings, path):
    from unittest.mock import MagicMock

    from django.http import JsonResponse
    from django.test import RequestFactory

    from tfc.telemetry.middleware import OTelContextMiddleware

    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    run, _ = reads(PAIRED, PATHS, MATCHED, TRANSCRIPTS)
    result = behaviour.summarise(PROJECT, DAY, NEXT_DAY, MODEL, run=run)
    assert result["example_pair"] is not None
    response = JsonResponse({"status": True, "result": result})
    request = RequestFactory().post(
        path, data=json.dumps(body(PROJECT)), content_type="application/json"
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    middleware = OTelContextMiddleware(lambda req: response)
    middleware._capture_request(span, request)
    middleware._capture_response(span, request, response, 1.0)
    recorded = {
        call.args[0]: call.args[1] for call in span.set_attribute.call_args_list
    }
    assert "http.response.body" not in recorded
    assert "Where is my refund" not in str(recorded)
    # A route outside the Insights namespace still has its response recorded, as
    # a control (the telemetry middleware truncates turn text, so check the
    # recorded body and trace id). Every Why route is private.
    request = RequestFactory().post("/tracer/project/")
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    middleware._capture_response(span, request, response, 1.0)
    control_recorded = {
        call.args[0]: call.args[1] for call in span.set_attribute.call_args_list
    }
    assert "http.response.body" in control_recorded
    assert (
        result["example_pair"]["after"]["trace_id"]
        in control_recorded["http.response.body"]
    )


@pytest.mark.django_db
def test_a_request_with_no_workspace_reads_only_workspaces_the_caller_can(
    organization, user, licensed, monkeypatch
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="member-password-1",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    other = project_in(
        organization,
        Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        ),
        "Other",
    )
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    initial = APIView.initial

    def initial_without_workspace(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", initial_without_workspace)
    client = WorkspaceAwareAPIClient()
    # With no workspace selected, the organization's projects are in scope;
    # a member of no workspace still does not find one, and nothing is read.
    client.force_authenticate(user=member)
    response = client.post(BEHAVIOUR, body(other), format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert seen == []
    # The owner reads every workspace's projects.
    client.force_authenticate(user=user)
    response = client.post(BEHAVIOUR, body(other), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(seen) == 1 and seen[0][1]["project_id"] == str(other.id)


@pytest.mark.django_db
def test_behaviour_api_summarises_a_model(
    auth_client, observe_project, licensed, monkeypatch
):
    run, seen = reads([A, B], PATHS)
    monkeypatch.setattr(events, "connected_rows", run)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["traces"] == {"a": 10, "b": 10} and result["reason"] is None
    assert result["rows"][0]["key"] == "tool:search"
    assert result["path"]["b"]["steps"][2] == {
        "name": "reminder",
        "ghost": True,
        "ms": None,
    }
    assert seen[0][1]["project_id"] == str(observe_project.id)
    assert seen[0][1]["value"] == "openai/gpt-5"
    assert seen[0][1]["start"] == datetime(2026, 11, 30)

    few = {**B, "traces": 3}
    monkeypatch.setattr(events, "connected_rows", reads([A, few])[0])
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["rows"] is None and result["path"] is None
    assert result["reason"] == "too_few_traces"


def test_the_example_keeps_when_the_first_copy_of_its_runs_arrived():
    """A saved explanation's retention cutoff is read against when the first
    stored copy of a span of the example's two runs arrived, from one read
    over both runs after the transcript. A time read without a zone is UTC.
    With a run's arrival not read or not known, the example's is not known
    either. The behaviour API leaves it out."""
    first = datetime(2026, 11, 30, 9, tzinfo=UTC)
    arrivals = [
        {"trace_id": "a-22", "arrived": first + timedelta(minutes=5)},
        {"trace_id": "b-22", "arrived": first.replace(tzinfo=None)},
    ]

    def example(arrived):
        return summarise(
            PAIRED, PATHS, matched=MATCHED, transcripts=TRANSCRIPTS, arrivals=arrived
        )

    result, seen = example(arrivals)
    assert result["example_pair"][pairs.ARRIVED] == first
    assert set(pairs.shown(result)["example_pair"]) == {"before", "after"}
    assert len(seen) == 5
    query, params = seen[-1]
    assert "min(created_at) AS arrived" in query
    assert params["trace_ids"] == ("a-22", "b-22")
    assert params["start"] == seen[3][1]["start"]
    assert params["end"] == seen[3][1]["end"]
    for arrived in (
        arrivals[:1],
        [arrivals[0], {"trace_id": "b-22", "arrived": None}],
        [],
    ):
        result, _ = example(arrived)
        assert result["example_pair"][pairs.ARRIVED] is None
        assert result["example_pair"]["after"]["trace_id"] == "b-22"


def test_an_arrival_read_over_budget_gives_no_example():
    run, seen = reads(PAIRED, PATHS, MATCHED, TRANSCRIPTS)

    def budget(query, params):
        if "min(created_at) AS arrived" in query:
            raise ReadDeadlineExceeded("over budget")
        return run(query, params)

    result = behaviour.summarise(PROJECT, DAY, NEXT_DAY, MODEL, run=budget)
    assert result["example_pair"] is None and result["flips"]["worse"] == 6
    # The transcript was read first.
    assert seen[-1][1]["chars"] == sql.MAX_TEXT_CHARS

    def broken(query, params):
        if "min(created_at) AS arrived" in query:
            raise RuntimeError("not a budget error")
        return run(query, params)

    with pytest.raises(RuntimeError):
        behaviour.summarise(PROJECT, DAY, NEXT_DAY, MODEL, run=broken)


@pytest.mark.django_db
def test_behaviour_api_returns_flips_and_the_example_pair(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    run, seen = reads(PAIRED, PATHS, MATCHED, TRANSCRIPTS)
    monkeypatch.setattr(events, "connected_rows", run)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["flips"]["worse"] == 6 and result["pairs_reason"] is None
    # When the runs arrived is kept on a saved explanation only.
    assert set(result["example_pair"]) == {"before", "after"}
    after = result["example_pair"]["after"]
    assert after["trace_id"] == "b-22" and after["turns"][3]["differs"] is True
    assert "config_id" not in seen[2][1]

    # With a pass/fail eval of the project, pairs flip on its pass.
    eval_template.config = {**eval_template.config, "output": "Pass/Fail"}
    eval_template.save()
    config = CustomEvalConfig.objects.create(
        name="Judge",
        project=observe_project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    metric = {"type": "eval_metric", "id": str(config.id)}
    response = auth_client.post(
        BEHAVIOUR, body(observe_project, metric=metric), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    pairs_reads = [params for _, params in seen if "pairs" in params]
    assert pairs_reads[-1]["config_id"] == str(config.id)
    example = response.json()["result"]["example_pair"]
    assert example["after"]["label"] == "openai/gpt-5 · fail"

    # A reversed pass/fail eval has no failing side, as on the topic path.
    eval_template.config = {**eval_template.config, "reverse_output": True}
    eval_template.save()
    response = auth_client.post(
        BEHAVIOUR, body(observe_project, metric=metric), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["flips"] is None and result["example_pair"] is None
    assert result["pairs_reason"] == "not_pass_fail"
    eval_template.config = {**eval_template.config, "reverse_output": False}
    eval_template.save()

    # A score eval has no pass to flip; the rows still come.
    eval_template.config = {**eval_template.config, "output": "score"}
    eval_template.save()
    response = auth_client.post(
        BEHAVIOUR, body(observe_project, metric=metric), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["rows"] and result["flips"] is None
    assert result["pairs_reason"] == "not_pass_fail"

    # An eval of another project is not found, and nothing is read.
    read = len(seen)
    elsewhere = project_in(
        observe_project.organization, observe_project.workspace, "Elsewhere"
    )
    theirs = CustomEvalConfig.objects.create(
        name="Theirs",
        project=elsewhere,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    metric = {"type": "eval_metric", "id": str(theirs.id)}
    response = auth_client.post(
        BEHAVIOUR, body(observe_project, metric=metric), format="json"
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert len(seen) == read


@pytest.mark.django_db
def test_behaviour_api_reads_only_prompt_versions_the_project_can_see(
    auth_client, observe_project, user, workspace, licensed, monkeypatch
):
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    old = PromptVersion.objects.create(original_template=template, template_version="1")
    new = PromptVersion.objects.create(original_template=template, template_version="2")
    candidate = {"kind": "prompt", "value": str(new.id)}
    response = auth_client.post(
        BEHAVIOUR, body(observe_project, candidate), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert seen[0][1]["peers"] == [str(old.id)]
    result = response.json()["result"]
    assert result["b"] == {"label": "Support 2"}
    assert result["reason"] == "no_same_days"

    # A version of another organization, or of another workspace of the same
    # organization, is not found, and nothing is read.
    other_org = Organization.objects.create(name="Elsewhere")
    foreign = PromptTemplate.objects.create(name="Foreign", organization=other_org)
    next_door = Workspace.objects.create(
        name="Next door", organization=observe_project.organization, created_by=user
    )
    hidden = PromptTemplate.objects.create(
        name="Hidden",
        organization=observe_project.organization,
        workspace=next_door,
        created_by=user,
    )
    for elsewhere in (foreign, hidden):
        theirs = PromptVersion.objects.create(
            original_template=elsewhere, template_version="1"
        )
        candidate = {"kind": "prompt", "value": str(theirs.id)}
        response = auth_client.post(
            BEHAVIOUR, body(observe_project, candidate), format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, elsewhere.name
    assert len(seen) == 1
    bad = {"kind": "prompt", "value": "not-a-uuid"}
    response = auth_client.post(BEHAVIOUR, body(observe_project, bad), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_behaviour_api_needs_insights_and_a_project_in_scope(
    auth_client, observe_project, organization, user, licensed, monkeypatch
):
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    ok = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert ok.status_code == status.HTTP_200_OK, ok.content
    assert len(seen) == 1

    elsewhere = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere):
        hidden = project_in(
            org,
            Workspace.objects.create(name="Other", organization=org, created_by=user),
            "Hidden",
        )
        response = auth_client.post(BEHAVIOUR, body(hidden), format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
    long = body(
        observe_project, start="2026-10-30T00:00:00Z", end="2026-11-30T00:00:01Z"
    )
    assert auth_client.post(BEHAVIOUR, long, format="json").status_code == 400
    licensed.clear()
    refused = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert refused.json()["error"]["detail"]["feature"] == "insights"
    assert len(seen) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("enabled, per_query", [(False, True), (True, False)])
def test_behaviour_with_no_cluster_to_read_is_not_connected(
    auth_client, observe_project, licensed, monkeypatch, enabled, per_query
):
    class Service:
        def __init__(self):
            self.ch_client = SimpleNamespace(
                is_enabled=enabled, is_configured=True, is_available=True
            )
            self.supports_per_query_read_settings = per_query

        def execute_ch_query(self, *_args, **_kwargs):
            raise AssertionError("a read without a cluster")

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert b"not_connected" in response.content
