"""The work of shortening one answer has limits on time, values and depth."""

import json
import re
import time
from types import SimpleNamespace

import pytest

from mcp_server import response_limits
from mcp_server.response_limits import (
    MAX_RESPONSE_BYTES,
    ResponseTooLargeError,
    bounded_response,
    shortened_response,
)


class Clock:
    """A clock that jumps by ``seconds`` after a number of readings."""

    def __init__(self, readings=0, seconds=0.0):
        self.readings = readings
        self.seconds = seconds
        self.read = 0

    def monotonic(self):
        self.read += 1
        return self.seconds if self.read > self.readings else 0.0


@pytest.fixture
def set_clock(monkeypatch):
    def use(clock):
        # raising=False: the module may not read a clock at all.
        monkeypatch.setattr(
            response_limits,
            "time",
            SimpleNamespace(monotonic=clock.monotonic),
            raising=False,
        )
        return clock

    return use


def json_bytes(value):
    return len(json.dumps(value, default=str, ensure_ascii=False).encode())


def nested(depth, value):
    for _ in range(depth):
        value = {"child": value}
    return value


def rows_with_long_texts():
    return {
        f"group{group}": [
            {"id": index, "output": "x" * 2500, "tags": ["a", "b"]}
            for index in range(100 + group)
        ]
        for group in range(4)
    }


def test_the_answer_comes_back_while_there_is_time(set_clock):
    set_clock(Clock(readings=1, seconds=1.9))
    assert json_bytes(shortened_response(rows_with_long_texts())) <= MAX_RESPONSE_BYTES


def test_the_size_error_comes_at_whichever_step_the_time_ends(set_clock):
    data = rows_with_long_texts()
    clock = set_clock(Clock())
    shortened_response(data)
    # The copy alone has over 2,000 values: the clock is read inside each walk.
    assert clock.read > 20
    for readings in range(1, clock.read):
        set_clock(Clock(readings=readings, seconds=2.1))
        with pytest.raises(ResponseTooLargeError, match="smaller page"):
            shortened_response(data)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param([[1] * 2000 for _ in range(250)], id="lists"),
        pytest.param(
            {"rows": [{f"c{i}": i for i in range(200)} for _ in range(2000)]},
            id="objects",
        ),
        pytest.param(nested(150, "x"), id="depth"),
        pytest.param(nested(5000, "x"), id="far too deep"),
    ],
)
def test_too_many_values_or_levels_are_an_error_not_a_partial_answer(data, set_clock):
    set_clock(Clock())
    with pytest.raises(ResponseTooLargeError, match="smaller page"):
        shortened_response(data)


def test_everything_down_to_the_last_allowed_level_is_kept(set_clock):
    set_clock(Clock())
    data = {"tree": nested(95, "the last value"), "rows": ["x" * 90] * 1500}
    answer = shortened_response(data)
    assert answer["tree"] == data["tree"]
    assert [note["path"] for note in answer["_mcp"]["left_out"]] == ["/rows"]


# Processor time of this thread, so a busy machine does not matter; the work
# asked for here takes several times the limit when it is repeated per round,
# per value or per text.
@pytest.mark.parametrize(
    ("function", "make", "seconds", "fits"),
    [
        pytest.param(
            shortened_response,
            lambda: {f"list{i}": [1] * 900 for i in range(100)},
            5,
            True,
            id="many lists of one size",
        ),
        pytest.param(
            shortened_response,
            lambda: {
                f"a{i}": {
                    f"b{j}": dict.fromkeys("cdefghijklmn", 1.5) for j in range(70)
                }
                for i in range(100)
            },
            5,
            True,
            id="wide objects without a list",
        ),
        pytest.param(
            shortened_response,
            lambda: {"cursor": "é" * 60_000_000},
            1,
            False,
            id="one long text that is never cut",
        ),
        pytest.param(
            shortened_response,
            lambda: {"file": b"\x00" * 19_000_000},
            2,
            False,
            id="one long value of bytes",
        ),
        pytest.param(
            shortened_response,
            lambda: {f"list{i}": [10**4000] * 2000 for i in range(20)},
            2,
            False,
            id="many long numbers",
        ),
        pytest.param(
            bounded_response,
            lambda: {"k" * 4_000_000: {f"c{i}": i for i in range(50_000)}},
            2,
            False,
            id="many values under a long key",
        ),
    ],
)
def test_the_work_does_not_grow_with_rounds_or_long_texts(
    function, make, seconds, fits, set_clock
):
    set_clock(Clock())
    data = make()
    began = time.thread_time()
    if fits:
        assert json_bytes(function(data)) <= MAX_RESPONSE_BYTES
    else:
        with pytest.raises(ResponseTooLargeError):
            function(data)
    assert time.thread_time() - began < seconds


def test_rounds_over_lists_inside_lists_keep_the_right_rows(set_clock):
    set_clock(Clock())
    data = {
        "results": [
            {"id": row, "events": [{"n": n, "text": "é" * 60} for n in range(300)]}
            for row in range(3)
        ],
        "next": "page=2",
    }
    answer = shortened_response(
        data, arguments={"q": "a"}, parameters=["page_size", "q"]
    )
    # Three rows cannot stay, so one row with the ends of its event log does.
    assert [row["id"] for row in answer["results"]] == [0]
    note = {item["path"]: item for item in answer["_mcp"]["left_out"]}
    assert note["/results"] == {"path": "/results", "kept": 1, "total": 3}
    assert answer["_mcp"]["retry_arguments"] == {"q": "a", "page_size": 1}
    assert "next" not in answer and answer["has_more"] is True
    assert json_bytes(answer) <= MAX_RESPONSE_BYTES


def test_an_object_makes_room_and_a_cursor_stays_whole(set_clock):
    set_clock(Clock())
    data = {
        "page": {"next_cursor": "c" * 35_000, "id": "one"},
        "usage": {f"day{i}": "x" * 20 for i in range(1200)},
    }
    answer = shortened_response(data)
    assert answer["page"] == data["page"]
    assert answer["usage"].startswith("[left out: ")
    assert answer["_mcp"]["left_out"] == [{"path": "/usage", "kept": 0, "total": 1}]


def _page(count=100, size=2000):
    return [{"id": i, "values": [i] * (size // 4)} for i in range(count)]


@pytest.mark.parametrize(
    "position",
    [{"cursor": "c1"}, {"page": 5}, {"page_number": 5}, {"current_page_index": 5}],
)
def test_a_smaller_page_starts_from_the_first_one(position):
    answer = shortened_response(
        {"metadata": {"next_cursor": "c2", "has_more": True}, "table": _page()},
        arguments={"q": "a", "page_size": 100, **position},
        parameters=["page_size", "q", *position],
    )
    kept = len(answer["table"])
    assert 0 < kept < 100
    assert answer["_mcp"]["retry_arguments"] == {"q": "a", "page_size": kept}
    assert "starts again from the first page" in answer["_mcp"]["message"]
    assert answer["metadata"] == {"has_more": True}


def test_an_offset_stays_in_the_smaller_page():
    answer = shortened_response(
        {"rows": _page()},
        arguments={"offset": 200, "limit": 100},
        parameters=["offset", "limit"],
    )
    assert answer["_mcp"]["retry_arguments"] == {
        "offset": 200,
        "limit": len(answer["rows"]),
    }
    assert "first page" not in answer["_mcp"]["message"]


@pytest.mark.parametrize(
    ("page", "left"),
    [
        (
            {"metadata": {"has_more": False, "next_page_index": None}},
            {"metadata": {"has_more": True}},
        ),
        (
            {"metadata": {"has_more": True, "next_page_index": 1}},
            {"metadata": {"has_more": True}},
        ),
        # What get_dataset sends: its metadata holds a list too.
        (
            {"metadata": {"error_messages": [], "next_page_index": 1}},
            {"metadata": {"error_messages": [], "has_more": True}},
        ),
        (
            {"metadata": {"error_messages": [], "has_more": True, "next": 1}},
            {"metadata": {"error_messages": [], "has_more": True}},
        ),
        ({"next_offset": 100}, {"has_more": True}),
        ({"table_has_more": False, "table_next": None}, {"table_has_more": True}),
        # The page of another list is still right.
        (
            {"has_more": False, "other": {"items": [1], "next": "p2"}},
            {"has_more": True, "other": {"items": [1], "next": "p2"}},
        ),
    ],
)
def test_no_pointer_to_the_next_page_after_rows_were_cut(page, left):
    answer = shortened_response(
        {**page, "table": _page()},
        arguments={"page_size": 100},
        parameters=["page_size"],
    )
    assert len(answer.pop("table")) < 100
    answer.pop("_mcp")
    assert answer == left


def test_the_marker_counts_all_the_text_that_is_missing():
    answer = shortened_response({"rows": [{"t": "x" * 100_000} for _ in range(100)]})
    text = answer["rows"][0]["t"]
    missing = int(re.search(r"\[(\d+) characters left out\]", text)[1])
    assert missing + text.count("x") == 100_000


def test_the_advised_page_size_is_one_that_the_tool_takes():
    data = {"items": [{"id": i, "text": "x" * 200} for i in range(900)]}
    answer = shortened_response(
        data, parameters={"page_size": {"type": "integer", "maximum": 100}}
    )
    assert len(answer["items"]) > 100
    assert answer["_mcp"]["retry_arguments"] == {"page_size": 100}

    columns = shortened_response(
        {"column_config": _page()},
        arguments={"column_config_only": True},
        parameters=["page_size", "column_config_only"],
    )
    assert "retry_arguments" not in columns["_mcp"]


def test_a_smaller_page_is_not_the_way_to_the_columns_that_are_missing():
    answer = shortened_response(
        {
            "metadata": {"has_more": True, "next_page_index": 1},
            "column_config": _page(300, 400),
            "table": [{"id": 1}],
        },
        arguments={"page_size": 1},
        parameters=["page_size", "current_page_index"],
    )
    assert len(answer["column_config"]) < 300
    assert "retry_arguments" not in answer["_mcp"]
    assert answer["metadata"] == {"has_more": True, "next_page_index": 1}
