"""A v2 judge reads every value of the evaluated data whole; everybody else keeps the limits.

The reproduced loss: a policy text of 24,885 characters came back from a tool span, and the line that decides the
verdict starts at character 12,416. The registered tool shows the first 1,000 characters of a span's field and 4,000
of any other value, so no call could reach that line."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ai_tools.tools.web import trace_explorer
from ai_tools.tools.web.trace_explorer import (
    JudgedProject,
    JudgeTraceExplorerTool,
    TraceExplorerTool,
    clear_context_data,
    current_judged_project,
    judging_project,
    load_context_data,
)

DECISIVE = "opened electronics can NOT be refunded; only an exchange is allowed."
EVAL_ID = "judge-limits"


def policy_text() -> str:
    lines = [
        f"Clause {i}: items in group {i % 40} are handled by desk {i % 9} within {2 + i % 5} business days."
        for i in range(330)
    ]
    lines[165] = f"Clause 165: {DECISIVE}"
    return "\n".join(lines)


POLICY = policy_text()
SPANS = [
    {
        "id": "agent-1",
        "name": "agent_turn",
        "observation_type": "agent",
        "output": "Yes, it is refundable.",
    },
    {
        "id": "tool-1",
        "name": "read_policy",
        "observation_type": "tool",
        "output": POLICY,
    },
]


@pytest.fixture
def context_data():
    load_context_data(EVAL_ID, "trace", {"id": "t1", "spans": SPANS})
    load_context_data(EVAL_ID, "row", {"question": "q", "policy": POLICY})
    yield
    clear_context_data(EVAL_ID)


def read(tool, root, action, query, context=None):
    return tool.run(
        {"eval_id": EVAL_ID, "root": root, "action": action, "query": query},
        context or ToolContext.unauthenticated(),
    )


def test_the_decisive_line_sits_where_the_loss_was_reproduced():
    assert len(POLICY) == 24_885
    assert POLICY.index("can NOT be refunded") == 12_416


@pytest.mark.parametrize(
    "root, action, query",
    [
        ("trace", "span_detail", "tool-1"),
        ("trace", "get", "spans[1].output"),
        ("row", "get", "policy"),
    ],
)
def test_only_the_judges_tool_reaches_the_decisive_line(
    context_data, root, action, query
):
    today = read(TraceExplorerTool(), root, action, query)
    judge = read(JudgeTraceExplorerTool(eval_id=EVAL_ID), root, action, query)

    assert not today.is_error and not judge.is_error
    assert DECISIVE not in today.content
    assert "[truncated, 24885 chars total]" in today.content
    assert DECISIVE in judge.content
    assert "[truncated" not in judge.content


def test_a_long_object_is_whole_too(context_data):
    load_context_data(
        EVAL_ID, "call", {"turns": [{"n": n, "text": "x" * 90} for n in range(200)]}
    )

    shown = read(
        JudgeTraceExplorerTool(eval_id=EVAL_ID), "call", "get", "turns"
    ).content

    assert json.loads(shown.split("\n\n", 1)[1])[199]["n"] == 199


def test_a_span_read_from_storage_is_whole(context_data):
    load_context_data(EVAL_ID, "session", {"traces": []})
    stored = {"id": "tool-1", "name": "read_policy", "output": POLICY}
    scope = {
        "organization": SimpleNamespace(id="o"),
        "workspace": SimpleNamespace(id="w"),
    }
    caller = ToolContext(user=SimpleNamespace(id="u"), **scope)
    nobody = ToolContext(user=None, **scope)
    of_a_project = JudgeTraceExplorerTool(
        eval_id=EVAL_ID, project=JudgedProject(id="p", **scope)
    )
    of_no_project = JudgeTraceExplorerTool(eval_id=EVAL_ID)

    def detail(tool, context):
        return read(tool, "session", "span_detail", "tool-1", context).content

    with patch.object(trace_explorer, "_fetch_full_span", return_value=stored):
        assert DECISIVE not in detail(TraceExplorerTool(), caller)
        assert DECISIVE in detail(of_no_project, caller)
        assert DECISIVE in detail(of_a_project, nobody)
        # Without a user an organization alone opens nothing.
        assert "Clause" not in detail(of_no_project, nobody)


def test_the_registered_tool_is_still_the_limited_one():
    registered = registry.get("explore_trace")

    assert type(registered) is TraceExplorerTool
    assert (registered.get_max_chars, registered.span_field_max_chars) == (4000, 1000)
    assert not any(
        isinstance(tool, JudgeTraceExplorerTool) for tool in registry.list_all()
    )


# ── Only what belongs to the run ──
# Stored spans, against a real database: ee/evals/llm/agent_evaluator/tests/test_judged_project_scope.py


def test_a_judge_reads_the_loaded_data_of_its_own_run_only(context_data):
    """The evaluations of a worker share one store, and the model names the run it asks for."""
    other_run = JudgeTraceExplorerTool(eval_id="another-run")

    for action, query in (("keys", None), ("get", "policy"), ("search", "refunded")):
        assert not read(TraceExplorerTool(), "row", action, query).is_error
        refused = read(other_run, "row", action, query)
        assert refused.is_error and "Clause" not in refused.content
        # The answer of a run that does not exist, with no word about what is loaded.
        clear = other_run.run(
            {"eval_id": "no-such-run", "root": "row", "action": action, "query": query},
            ToolContext.unauthenticated(),
        )
        assert refused.content.replace(EVAL_ID, "no-such-run") == clear.content


def test_the_judged_project_is_named_for_the_length_of_a_block():
    def project(name):
        return SimpleNamespace(id=name, organization="org", workspace="ws")

    assert current_judged_project() is None
    with judging_project(project("outer")):
        with pytest.raises(RuntimeError), judging_project(project("inner")):
            assert current_judged_project().id == "inner"
            raise RuntimeError
        assert current_judged_project().id == "outer"
    assert current_judged_project() is None
