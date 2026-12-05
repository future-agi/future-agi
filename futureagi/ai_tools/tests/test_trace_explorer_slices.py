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


def _read(data, query):
    return TraceExplorerTool()._get_path(data, query)


def _hints(result):
    """The reads a cut read's marker suggests, in order."""
    marker = result.content.rsplit("[truncated", 1)
    return re.findall(r"`([^`]+)`", marker[1]) if len(marker) == 2 else []


def _cut(result):
    return "[truncated" in result.content


def _follow(data, query, limit=60):
    """Every read reached by following the hints from ``query``: (query, body) of each read that is not cut."""
    whole, todo, seen = [], [query], set()
    while todo and len(seen) < limit:
        one = todo.pop(0)
        if one in seen:
            continue
        seen.add(one)
        result = _read(data, one)
        assert not result.is_error, result.content
        if _cut(result):
            hints = _hints(result)
            keys = re.search(r"\(keys: ([^)]*)\)", result.content)
            if keys:
                # An object is read one key at a time: every key it names.
                hints = [f"{one}.{key}" for key in keys.group(1).split(", ")]
            todo.extend(hints)
        else:
            whole.append((one, _body(result)))
    return whole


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
def test_a_cut_list_suggests_two_reads_that_fit_from_the_start_of_what_was_asked(
    size, query, asked
):
    turns = _turns(size)
    data = {"transcript": turns}
    if len(json.dumps(turns[asked], indent=2)) <= GET_MAX_CHARS:
        pytest.skip("this read is not cut")

    first, after, *rest = _hints(_read(data, query))
    parts = [json.loads(_body(_read(data, one))) for one in (first, after)]

    # Each read whole, the second going on where the first stopped, within what was asked.
    assert all(not _cut(_read(data, one)) for one in (first, after))
    assert parts[0] + parts[1] == turns[asked][: len(parts[0]) + len(parts[1])]
    # One slice of the list itself, never a slice of a slice.
    assert first.count("[") == 1 and after.count("[") == 1
    # Following the hints, the rest included, reads every item asked for, once and in order.
    items = []
    for _, body in _follow(data, query):
        part = json.loads(body)
        items.extend(part if isinstance(part, list) else [part])
    assert items == turns[asked]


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
    indexes = range(60)[asked]

    for one in _hints(_read(data, query)):
        read = [int(n) for n in re.findall(r"-?\d+", one)]
        assert indexes[0] <= read[0] and read[-1] <= indexes[-1] + 1


def test_one_large_item_among_small_ones_does_not_shrink_every_read():
    turns = _turns(100)
    turns[0] = {"speaker": "agent", "text": "H" * 3900}
    data = {"transcript": turns}

    first, after, _rest = _hints(_read(data, "transcript"))

    assert first == "transcript[0]"
    # The small items after it are read many at a time, not one by one.
    low, high = (int(n) for n in re.findall(r"\d+", after))
    assert low == 1 and high - low > 10 and not _cut(_read(data, after))


def test_every_field_of_a_tool_call_too_long_for_one_read_is_read_whole_by_its_hints():
    calls = [
        {"name": f"tool_{n}", "arguments": "a" * 2000, "result": "r" * 2000}
        for n in range(4)
    ]
    data = {"harness": {"tool_calls": calls}}

    bodies = [body for _, body in _follow(data, "harness.tool_calls")]

    for call in calls:
        for value in call.values():
            assert any(value in body for body in bodies)


def test_a_long_text_is_read_to_its_end_by_character_ranges():
    text = "".join(f"{n:05d}" for n in range(2500))
    data = {"transcript": [{"speaker": "agent", "text": text}]}

    first = _read(data, "transcript[0].text")
    read = _body(first).split("\n... [truncated", 1)[0]
    hints = _hints(first)
    while hints:
        result = _read(data, hints[0])
        read += _body(result).split("\n... [truncated", 1)[0]
        hints = _hints(result)
        if not _cut(result):
            nxt = len(read)
            hints = (
                [f"transcript[0].text[{nxt}:{nxt + GET_MAX_CHARS}]"]
                if nxt < len(text)
                else []
            )

    assert read == text
