"""`explore_trace` `get` reads a long list in slices, so nothing past the size of one read is out of reach."""

import json
import re

import pytest

from ai_tools.tools.web.trace_explorer import GET_MAX_CHARS, TraceExplorerTool

TURNS = [
    {"speaker": "agent", "text": f"turn {index} " + "x" * 200} for index in range(60)
]
DATA = {"transcript": TURNS, "harness": {"tool_calls": TURNS[:3]}}


def _get(query):
    return TraceExplorerTool()._get_path(DATA, query)


def _body(result):
    return result.content.split("\n\n", 1)[1]


@pytest.mark.parametrize(
    "query, expected",
    [
        ("transcript[10:13]", TURNS[10:13]),
        ("transcript[:2]", TURNS[:2]),
        ("transcript[58:]", TURNS[58:]),
        ("transcript[-2:]", TURNS[-2:]),
        ("harness.tool_calls[1:3]", TURNS[1:3]),
        ("transcript[70:80]", []),
    ],
)
def test_a_slice_returns_those_items(query, expected):
    result = _get(query)

    assert not result.is_error
    assert json.loads(_body(result)) == expected


def test_a_slice_then_a_field_is_refused_as_a_non_list_index():
    assert _get("transcript[0:2].text").is_error


def test_one_item_still_reads_by_index():
    assert json.loads(_body(_get("transcript[5]"))) == TURNS[5]


@pytest.mark.parametrize(
    "query", ["transcript[a:b]", "transcript[1:2:3]", "harness[0:1]"]
)
def test_a_malformed_slice_or_a_slice_of_a_mapping_is_an_error(query):
    assert _get(query).is_error


def test_a_list_too_long_for_one_read_is_cut_and_its_length_given():
    result = _get("transcript")

    body = _body(result)
    assert len(body) > GET_MAX_CHARS
    assert body.startswith(
        json.dumps(TURNS, indent=2, ensure_ascii=False)[:GET_MAX_CHARS]
    )
    # Every part of the list is reachable within one read each.
    step = 10
    for start in range(0, len(TURNS), step):
        part = _get(f"transcript[{start}:{start + step}]")
        assert json.loads(_body(part)) == TURNS[start : start + step]


def _turns(size):
    return [
        {"speaker": "agent", "text": f"turn {index} " + "x" * size}
        for index in range(60)
    ]


def _suggested(data, query):
    """The read a cut read suggests, and what that read returns."""
    result = TraceExplorerTool()._get_path(data, query)
    assert len(_body(result)) > GET_MAX_CHARS
    # The cut marker's suggested query is the last one quoted in the read.
    suggested = re.findall(r"`([^`]+)`", result.content)[-1]
    return suggested, TraceExplorerTool()._get_path(data, suggested)


@pytest.mark.parametrize("size", [200, 600])
@pytest.mark.parametrize(
    "query, asked",
    [
        ("transcript", slice(None)),
        ("transcript[20:60]", slice(20, 60)),
        ("transcript[20:30]", slice(20, 30)),
        ("transcript[:50]", slice(None, 50)),
        ("transcript[-40:]", slice(-40, None)),
    ],
)
def test_a_cut_read_suggests_one_read_that_fits_from_the_start_of_what_was_asked(
    size, query, asked
):
    turns = _turns(size)
    data = {"transcript": turns}
    if len(json.dumps(turns[asked], indent=2)) <= GET_MAX_CHARS:
        pytest.skip("this read is not cut")

    suggested, read = _suggested(data, query)
    part = json.loads(_body(read))

    # Read whole, never itself cut, and a different read from the one asked.
    assert len(_body(read)) <= GET_MAX_CHARS
    assert suggested != query
    part = part if isinstance(part, list) else [part]
    assert part and part == turns[asked][: len(part)]
    # One slice or index of the list itself, never a slice of a slice.
    assert suggested.count("[") == 1


@pytest.mark.parametrize(
    "query, asked",
    [
        ("transcript[-5:-1]", slice(-5, -1)),
        ("transcript[3:5]", slice(3, 5)),
        ("transcript[3:4]", slice(3, 4)),
    ],
)
def test_a_suggested_read_never_runs_past_the_asked_stop(query, asked):
    turns = _turns(4500)
    data = {"transcript": turns}

    suggested, read = _suggested(data, query)
    part = (
        json.loads(_body(read))
        if not read.is_error and len(_body(read)) <= GET_MAX_CHARS
        else None
    )

    if part is None:
        # One item larger than a read: the suggestion is that single item.
        assert re.fullmatch(r"transcript\[\d+\]", suggested)
        assert int(suggested[11:-1]) == range(60)[asked][0]
    else:
        part = part if isinstance(part, list) else [part]
        assert part and part == turns[asked][: len(part)]
