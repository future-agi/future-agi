"""A page that our machine was too slow to finish is no zero. No database is needed here."""

from types import SimpleNamespace

import pytest

from ee.agent_bench.chat import prove, tools
from ee.agent_bench.chat.plan import count_traces
from ee.agent_bench.chat.tools import NotMeasured, Tools, is_unfinished

PROJECT = SimpleNamespace(id="3f0c1a52")


def page(rows, *, more=False, complete=True):
    metadata = {"has_more": more, "query_complete": complete}
    return {"table": [{}] * rows, "metadata": metadata}


@pytest.mark.parametrize(
    ("data", "unfinished"),
    [
        (page(0, more=True, complete=False), True),
        ({"result": page(0, complete=False)}, True),
        ({"query_complete": False}, True),
        (page(0), False),
        ({"results": [], "count": 0}, False),
        # Not known is not "no".
        ({"metadata": {"query_complete": None}}, False),
        ({"table": [{"query_complete": False}]}, False),
        ("a text", False),
        (None, False),
    ],
)
def test_the_tool_says_itself_whether_it_read_to_the_end(data, unfinished):
    assert is_unfinished(data) == unfinished


@pytest.fixture
def real_tools(monkeypatch):
    """The caller of the tools, with a tool that gives these answers in turn."""
    waited = []
    monkeypatch.setattr(tools.time, "sleep", waited.append)
    monkeypatch.setattr(Tools, "_context", lambda self: None)

    def with_answers(*answers):
        left = iter(answers)

        def run(_arguments, _context):
            return SimpleNamespace(data=next(left), is_error=False, content="")

        call = object.__new__(Tools)
        call.log, call.waited = [], waited
        call._registry = {"search_traces": SimpleNamespace(run=run)}
        return call

    return with_answers


def test_a_page_that_was_cut_short_is_read_again(real_tools):
    call = real_tools(page(0, more=True, complete=False), page(7))
    assert count_traces(call, PROJECT) == 7
    # A script that makes the calls again needs it once.
    assert len(call.log) == 1 and len(call.waited) == 1


def test_what_is_never_read_to_the_end_is_no_zero(real_tools):
    call = real_tools(*[page(0, more=True, complete=False)] * 3)
    with pytest.raises(NotMeasured):
        count_traces(call, PROJECT)


def test_a_page_that_is_not_full_cannot_be_followed_by_its_number(real_tools):
    full, short = page(50, more=True), page(3, more=True)
    assert count_traces(real_tools(full, page(4)), PROJECT) == 54
    with pytest.raises(NotMeasured):
        count_traces(real_tools(full, short), PROJECT)


def test_the_table_says_not_measured_and_not_no():
    lost = prove.Proof("slow_but_fine", "chat_filter", 2, measured=False)
    failed = prove.Proof("slow_but_fine", "chat_filter", 3)
    solved = prove.Proof("slow_but_fine", "chat_filter", 4, solved=True)
    [line] = prove.table([lost, failed, solved]).splitlines()[2:]
    assert "| not measured NO yes |" in line


def test_a_proof_that_was_cut_short_is_marked(monkeypatch):
    def cut(_call):
        raise NotMeasured("search_traces could not read to the end")

    monkeypatch.setattr(
        prove, "Tools", lambda *_: SimpleNamespace(log=[("search_traces", {})])
    )
    monkeypatch.setattr(
        prove, "changes", SimpleNamespace(now=lambda: 0, undo=lambda _: None)
    )
    proof = prove.Proof("slow_but_fine", "chat_filter", 2)
    plan = SimpleNamespace(actor="me", solve=cut, found=4, change=None)
    prove.prove_solvable(plan, proof, None)
    assert (proof.measured, proof.solved, proof.calls) == (False, False, 1)
    assert proof.trouble == ["not measured: search_traces could not read to the end"]
