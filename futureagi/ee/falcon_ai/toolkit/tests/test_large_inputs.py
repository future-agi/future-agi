"""A large answer of somebody else's server must not stop the process.

The limits are CPU seconds, not time on the clock, so other work on the machine
does not count. Each is several times what the code needs, and far below what it
took before: the work grew with the square of the size there.
"""

import json
import random
import signal
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from ee.falcon_ai.context_manager import ContextManager
from ee.falcon_ai.toolkit import results
from ee.falcon_ai.toolkit.facts import result_facts
from ee.falcon_ai.toolkit.page_context import page_context
from ee.falcon_ai.toolkit.results import RunResults, _compact, _fold, _size_within
from ee.falcon_ai.toolkit.tests.test_results import random_value, uid

MB = 1_000_000
CONNECTOR = SimpleNamespace(name="desk_list")


class TooSlow(BaseException):
    """Not an ``Exception``: a tool turns those into an answer."""


@contextmanager
def cpu_seconds(limit):
    def stop(*_):
        raise TooSlow

    before = signal.signal(signal.SIGPROF, stop)
    signal.setitimer(signal.ITIMER_PROF, limit)
    try:
        yield
    except TooSlow:
        pytest.fail(f"needed more than {limit} CPU seconds")
    finally:
        signal.setitimer(signal.ITIMER_PROF, 0)
        signal.signal(signal.SIGPROF, before)


def ids(size):
    return "Tickets: " + ", ".join(uid(n) for n in range(size // 38))


def json_after_a_word(size):
    rows = [{"id": uid(n), "name": f"t{n}"} for n in range(size // 65)]
    return f"Results: {json.dumps(rows)}"


def rows(size):
    row = {"id": uid(1), "note": "n" * 130, "tokens": 5}
    return json.dumps({"results": [row] * (size // 200)})


def nested(size):
    row = {"x": {"y": [{"z": "q" * 40}] * 5}}
    return json.dumps({"a": {"b": {"c": {"rows": [row] * (size // 270)}}}})


def chain(size):
    value = [{"z": "q" * 40}] * (size // 52)
    for level in range(400):
        value = {f"level{level}": value}
    return json.dumps(value)


def many_keys(size):
    return json.dumps({f"key_{n}": n for n in range(size // 20)})


def empty_lists(size):
    return json.dumps({f"key_{n}": [] for n in range(size // 18)})


def add(store, body, max_chars=12_000):
    return store.add(
        tool=CONNECTOR,
        args={},
        content=body,
        data=None,
        is_error=False,
        max_chars=max_chars,
    )


@pytest.mark.parametrize(
    ("shape", "megabytes"),
    [
        (ids, 1),
        (ids, 5),
        (json_after_a_word, 1),
        (json_after_a_word, 5),
        (chain, 1),
        (chain, 5),
        (empty_lists, 5),
    ],
)
def test_a_large_answer_is_stored_in_a_moment(shape, megabytes):
    body = shape(megabytes * MB)
    with cpu_seconds(5):
        result = add(RunResults(), body)
    assert 5_000 < len(result.view) <= 12_000
    assert len(result.facts.get("ids", [])) <= 40


@pytest.mark.parametrize("megabytes", [1, 5])
@pytest.mark.parametrize("shape", [rows, nested, chain, many_keys])
def test_a_value_is_not_measured_again_and_again(shape, megabytes, monkeypatch):
    # Counted, not timed. It was written out 3 to 400 times, depending on its depth.
    # Now once, and what is looked at to choose what is shown.
    body = shape(megabytes * MB)
    written = []

    def counted(value):
        text = _compact(value)
        written.append(len(text))
        return text

    monkeypatch.setattr(results, "_compact", counted)
    add(RunResults(), body)
    assert sum(written) < len(body) + MB


def test_a_repeated_answer_is_compared_once(monkeypatch):
    store, body = RunResults(), rows(MB)
    call = {"tool": CONNECTOR, "args": {}, "content": body, "data": None}
    add(store, body)
    taken = []
    fingerprint = results._fingerprint
    monkeypatch.setattr(
        results,
        "_fingerprint",
        lambda content, data: taken.append(1) or fingerprint(content, data),
    )
    assert store.repeat_of(**call) == "r1"
    add(store, body)
    assert len(taken) == 1
    # Another text is not taken for the one that was just compared.
    assert store.repeat_of(**{**call, "content": body[:-1] + " }"}) is None


@pytest.mark.parametrize("start", ["", "results.0."])
def test_a_senseless_path_is_answered_in_a_moment(start, context):
    store = RunResults()
    add(store, rows(MB))
    args = {"handle": "r1", "path": start + "a." * 60_000}
    with cpu_seconds(1.5):
        answer = store.read_tool.run(args, context)
    assert answer.is_error


def test_paging_through_a_search_looks_once(context, monkeypatch):
    store = RunResults()
    add(store, rows(5 * MB))
    looked = []
    holds = results._holds
    monkeypatch.setattr(
        results, "_holds", lambda *args: looked.append(1) or holds(*args)
    )
    for offset in range(0, 60, 10):
        args = {"handle": "r1", "contains": "nnn", "offset": offset}
        answer = store.read_tool.run(args, context)
        store.add(
            tool=store.read_tool,
            args=args,
            content=answer.content,
            data=None,
            is_error=False,
            max_chars=12_000,
        )
    assert len(looked) == 5 * MB // 200


def test_long_names_and_keys_are_looked_at_up_to_a_point():
    long = "word " * MB
    value = {
        "rows": [
            {"id": n, "name": long, "title_id": list(range(500))} for n in range(40)
        ]
    }
    with cpu_seconds(1.5):
        facts = result_facts(value, ("rows",), {"dataset_id": long})
    assert len(facts["ids"]) == 40
    assert all(len(entry["name"]) <= 120 for entry in facts["ids"])


def test_a_filter_of_the_page_is_read_up_to_a_point():
    one = {"column": "model", "operator": "in", "value": ["w " * (MB // 2)] * 10}
    with cpu_seconds(1.5):
        text, free = page_context({"page": "tracing", "view": {"filters": [one] * 12}})
    assert free is True
    assert len(text) < 30_000


def test_a_deep_answer_can_still_be_read(context):
    # Python walks about 900 levels. A deeper text is not taken apart.
    for levels in (900, 100_000):
        body = '{"a":' * levels + json.dumps(["x" * 50] * 1_000) + "}" * levels
        store = RunResults()
        result = add(store, body)
        assert result.handle == "r1"
        assert len(result.view) <= 12_000
        for args in ({}, {"offset": 100}, {"contains": "xxx"}, {"path": "a.a.a"}):
            answer = store.read_tool.run({"handle": "r1", **args}, context)
            assert answer.content


def test_very_many_values_stay_a_text_that_can_be_read(context):
    # Taking this apart would need some ten seconds.
    body = "[" + "[]," * (8 * MB // 3) + '"the last one"]'
    store = RunResults()
    with cpu_seconds(1.5):
        result = add(store, body)
    assert f"of {len(body)}" in result.view
    answer = store.read_tool.run({"handle": "r1", "contains": "LAST one"}, context)
    assert '[],\\"the last one\\"]' in answer.content


def ticket(number):
    """An ordinary row of a help desk: a user, tags, links, own fields."""
    return {
        "id": uid(number),
        "subject": "refund, see [1] and {2}",
        "tags": ["a", "b"],
        "user": {"id": number, "name": "Ann"},
        "links": [{"rel": "self", "href": f"https://desk/{number}"}],
        "custom": [{"id": 1, "value": "x"}, {"id": 2, "value": None}],
    }


@pytest.mark.parametrize("separators", [(",", ":"), (", ", ": ")])
def test_a_large_list_of_ordinary_rows_stays_a_list(separators, monkeypatch):
    # 5 MB, with the work that may be done for 25 MB cut to the same part.
    monkeypatch.setattr(results, "_MAX_JSON_WORK", results._MAX_JSON_WORK // 5)
    size = len(json.dumps(ticket(20_000), separators=separators)) + len(separators[0])
    rows = [ticket(number) for number in range(5 * MB // size)]
    page = {"total_count": 90_000, "next_cursor": "N3XT", "results": rows}
    with cpu_seconds(5):
        result = add(RunResults(), json.dumps(page, separators=separators))
    assert f"{len(rows)} records on this page, 90000 in total" in result.view
    assert "N3XT" not in result.view
    assert result.facts["total"] == 90_000
    assert [entry["id"] for entry in result.facts["ids"]][:39] == [
        uid(n) for n in range(39)
    ]


def nested_lists(depth, values):
    value = [1] * 10
    for _ in range(depth):
        value = [value, [1] * (values // depth)]
    return json.dumps(value, separators=(",", ":"))


@pytest.mark.parametrize("max_chars", [12_000, 24_000])
def test_a_small_nested_answer_costs_next_to_nothing(max_chars):
    # The host stores these on the event loop. One of them took 0.8 to 1.7 seconds.
    with cpu_seconds(1.5):
        for depth in (30, 60, 60, 120, 300):
            result = add(RunResults(), nested_lists(depth, 18_000), max_chars)
            assert max_chars // 2 < len(result.view) <= max_chars


@pytest.mark.parametrize("filler", ["-", "- ", "|-", "| ", ",", '"', "\t", "x "])
def test_a_text_full_of_the_marks_of_a_table_is_read_in_a_moment(filler):
    # A pattern for the line below the head took minutes for a line of dashes.
    line = (filler * 1_900)[:1_900]
    text = f"{line}\n" * 300 + "".join(f"{line}|{uid(n)}|\n" for n in range(60))
    with cpu_seconds(1.5):
        for body in (text, text + "|" * 900_000, text.replace("\n", "\r")):
            assert len(add(RunResults(), body).facts["ids"]) == 40


def test_what_a_long_chat_costs_per_turn():
    # 30 messages, 10 calls with 40 IDs each: at most 0.05 seconds a turn. It was up
    # to 0.56, three times. Ten turns here, with room for a busy machine.
    def reply(turn):
        calls = []
        for number in range(10):
            entries = [
                {
                    "id": uid(turn, number, n),
                    "name": f"Refund agent {turn}-{number}-{n}",
                }
                for n in range(40)
            ]
            calls.append(
                {
                    "tool_name": "list_datasets",
                    "status": "completed",
                    "facts": {"ids": entries},
                }
            )
        said = "The refund agent of Ann is fine \u2014 "
        return {"role": "assistant", "content": said * 90, "tool_calls": calls}

    typed = {"role": "user", "content": "please look at the refund agent " * 100}
    history = [one for turn in range(15) for one in (typed, reply(turn))]
    with cpu_seconds(1.5):
        for _ in range(10):
            manager = ContextManager(profile="v2")
            manager.memory_char_budget("sys", history, "and now?")
            manager.get_compaction_tier(history)
            messages = manager.prepare_messages("sys", history, "and now?")
    assert uid(14, 9, 0) in messages[-2]["content"]


def test_a_long_history_is_prepared_in_a_moment():
    # For the search of names in the chat, which came with the rule for names.
    entries = [{"id": uid(n), "name": f"a name {n} " * 7} for n in range(40)]
    call = {"tool_name": "list_datasets", "facts": {"ids": entries}}
    history = [
        message
        for _ in range(15)
        for message in (
            {"role": "user", "content": "please look " * 100_000},
            {
                "role": "assistant",
                "content": "I looked. " * 100_000,
                "tool_calls": [call] * 60,
            },
        )
    ]
    manager = ContextManager(profile="v2")
    with cpu_seconds(5):
        manager.get_compaction_tier(history)
        manager.prepare_messages("sys", manager.light_compact(history), "go " * 100_000)


# ── The bounded measure and the comparison are exact ──


@pytest.mark.parametrize("seed", range(60))
def test_the_measure_is_the_length_of_the_json(seed):
    rng = random.Random(seed)
    odd = {1: None, None: 2.5, False: uid(seed)}
    value = [random_value(rng), odd, ("a", "é\n")]
    size = len(_compact(value))
    for limit in (size, size + 1, 10 * size):
        assert _size_within(value, limit) == size
    for limit in (0, 1, size // 2, size - 1):
        assert _size_within(value, limit) > limit


def test_folding_keeps_every_character_in_its_place():
    text = "Straße İstanbul ﬁn ŉ ΑΒΓ word"
    assert len(_fold(text)) == len(text)
    assert _fold(text).index("word") == text.index("word")
    assert _fold("STRASSE") == "strasse"
    assert _fold("ß") in _fold("Straße")
