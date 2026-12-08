"""On a hosted call's context, `explore_trace` `get` reads a long list in slices, so nothing past one read is out of
reach; any other context reads exactly as before."""

import json
import re
from unittest.mock import patch

import pytest

from ai_tools.base import ToolContext
from ai_tools.tools.web.trace_explorer import (
    GET_MAX_CHARS,
    TraceExploreInput,
    TraceExplorerTool,
    _key_path,
    clear_context_data,
    load_context_data,
)
from common.utils.data_injection import HostedCallContext

TURNS = [
    {"speaker": "agent", "text": f"turn {index} " + "x" * 200} for index in range(60)
]
DATA = {"transcript": TURNS, "harness": {"tool_calls": TURNS[:3]}}


def _get(query):
    return TraceExplorerTool()._get_path(DATA, query, hosted=True)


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


def _turns(size, count=60):
    return [
        {"speaker": "agent", "text": f"turn {index} " + "x" * size}
        for index in range(count)
    ]


def _read(data, query):
    return TraceExplorerTool()._get_path(data, query, hosted=True)


def _cut(result):
    return "[truncated" in result.content


def _marker(result):
    parts = result.content.rsplit("[truncated", 1)
    return parts[1] if len(parts) == 2 else ""


def _hints(result):
    """The `get` reads a cut read's marker names, and the paths it says to list with action='keys'."""
    marker = _marker(result)
    listed = re.findall(r"action='keys' query=`([^`]+)`", marker)
    gets = [one for one in re.findall(r"`([^`]+)`", marker) if one not in listed]
    return gets, listed


def _act(data, action, query):
    """One explore_trace call as the evaluator makes it, on ``data`` loaded as a hosted call's context."""
    load_context_data("walk", "call", data)
    try:
        with patch("ai_tools.tools.web.trace_explorer._hosted_call", return_value=True):
            return TraceExplorerTool().execute(
                TraceExploreInput(
                    eval_id="walk", root="call", action=action, query=query
                ),
                ToolContext(user=None, organization=None, workspace=None),
            )
    finally:
        clear_context_data("walk")


def _walk(data, root, limit=2000):
    """Every read reached from ``root`` by following only what the reads say: (query, value read, body shown,
    cut). Asserts a cut read always names a next read, never itself, and the walk ends."""
    tool = TraceExplorerTool()
    whole, todo, seen = [], [root], set()
    while todo:
        assert len(seen) < limit, "the hints never end"
        query = todo.pop(0)
        if query in seen:
            continue
        seen.add(query)
        result = _act(data, "get", query)
        assert not result.is_error, result.content
        shown = _body(result).split("\n... [truncated", 1)[0]
        whole.append(
            (query, tool._resolve(data, query, hosted=True)[0], shown, _cut(result))
        )
        if not _cut(result):
            continue
        gets, listed = _hints(result)
        assert gets, f"{query} was cut with nothing to read next"
        assert query not in gets
        todo.extend(gets)
        for path in listed:
            todo.extend(re.findall(r"- `([^`]+)`", _act(data, "keys", path).content))
    return whole


def _leaves(value, path):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, _key_path(path, str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaves(item, f"{path}[{index}]")
    else:
        yield path, value


def _read_whole(data, root):
    """Asserts every leaf under ``root`` is read whole by following the hints: a short one inside one read that is
    not cut; a long text by its own read and the character ranges the hints name, every character read, in
    order, each read showing exactly its part."""
    reads = _walk(data, root)
    bodies = [body for _, _, body, cut in reads if not cut]
    texts: dict[str, dict[int, str]] = {}
    for query, value, body, _ in reads:
        if not isinstance(value, str):
            continue
        sliced = re.fullmatch(r"(.*)\[(\d+):(\d+)\]", query)
        base, start = (sliced.group(1), int(sliced.group(2))) if sliced else (query, 0)
        texts.setdefault(base, {})[start] = body
    for path, leaf in _leaves(
        TraceExplorerTool()._resolve(data, root, hosted=True)[0], root
    ):
        if isinstance(leaf, str) and len(leaf) > GET_MAX_CHARS:
            parts = texts.get(path, {})
            got, at = "", 0
            while at < len(leaf):
                assert at in parts, (path, at)
                got += parts[at]
                at += len(parts[at])
            assert got == leaf, path
            continue
        text = leaf if isinstance(leaf, str) else json.dumps(leaf)
        shown = json.dumps(leaf, ensure_ascii=False)
        assert any(text in body or shown in body for body in bodies), path
    return reads


def _mixed(count):
    return [
        {
            "speaker": "agent",
            "text": f"{index:04d}" + "x" * [50, 200, 600, 1500, 3700][index % 5],
            "at": index,
        }
        for index in range(count)
    ]


SHAPES = {
    "transcript of mixed lengths": ({"transcript": _mixed(300)}, "transcript"),
    "a slice of it": ({"transcript": _mixed(300)}, "transcript[40:-30]"),
    "tool calls with two 2000-char fields": (
        {
            "harness": {
                "tool_calls": [
                    {"name": f"t{n}", "arguments": "a" * 2000, "result": "r" * 2000}
                    for n in range(4)
                ]
            }
        },
        "harness.tool_calls",
    ),
    "a 12,500-char text": (
        {"t": [{"text": "".join(f"{n:05d}" for n in range(2500))}]},
        "t",
    ),
    "a 9,000-char text two deep": (
        {"harness": {"world": {"start": {"note": "n" * 9000, "state": "seeded"}}}},
        "harness",
    ),
    "a list of large objects": (
        {"x": [{"k": [{"a": "a" * 1500, "b": "b" * 1500} for _ in range(3)]}]},
        "x",
    ),
    "unicode text": ({"u": "नमस्ते \U0001f600 " * 900}, "u"),
    "an object of 30 keys": (
        {"m": {f"k{n}": f"{n:03d}" + "v" * 300 for n in range(30)}},
        "m",
    ),
    "keys holding dots and brackets": (
        {"d": {"a.b": "z" * 5000, "c[0]": "y" * 3000, "e": "w" * 100}},
        "d",
    ),
    "nested lists": ({"a": {"b": [_turns(200, 40), _turns(200, 40)]}}, "a"),
}
SHAPES.update(
    {
        f"many-line items {count}x{width}": (
            {"x": [{"rows": [10 ** (width - 1)] * count} for _ in range(40)]},
            "x",
        )
        for count in range(20, 400, 7)
        for width in (1, 3, 6)
    }
)


@pytest.mark.parametrize("name", list(SHAPES))
def test_following_only_the_hints_reads_every_value_whole(name):
    data, root = SHAPES[name]

    _read_whole(data, root)


@pytest.mark.parametrize(
    "size, query, asked",
    [
        (size, query, asked)
        for size in (200, 600)
        for query, asked in (
            ("transcript", slice(None)),
            ("transcript[20:60]", slice(20, 60)),
            ("transcript[:50]", slice(None, 50)),
            ("transcript[-40:]", slice(-40, None)),
        )
    ]
    # Ten turns are cut only when each is long.
    + [(600, "transcript[20:30]", slice(20, 30))],
)
def test_a_cut_list_is_read_in_order_from_the_start_of_what_was_asked(
    size, query, asked
):
    turns = _turns(size)
    data = {"transcript": turns}
    assert len(json.dumps(turns[asked], indent=2)) > GET_MAX_CHARS, (
        "every case is a cut read"
    )

    items = []
    for _, value, _, cut in _walk(data, query):
        if not cut:
            items.extend(value if isinstance(value, list) else [value])

    assert items == turns[asked]


@pytest.mark.parametrize(
    "query, asked",
    [("transcript[-5:-1]", slice(-5, -1)), ("transcript[3:5]", slice(3, 5))],
)
def test_no_suggested_read_runs_past_the_asked_stop(query, asked):
    data = {"transcript": _turns(4500)}
    indexes = range(60)[asked]

    for one in _hints(_read(data, query))[0]:
        read = [
            int(n)
            for n in re.findall(r"\[(-?\d+)", one) + re.findall(r":(-?\d+)\]", one)
        ]
        assert indexes[0] <= min(read) and max(read) <= indexes[-1] + 1


def test_one_large_item_among_small_ones_does_not_shrink_every_read():
    turns = _turns(100)
    turns[0] = {"speaker": "agent", "text": "H" * 3900}
    data = {"transcript": turns}

    first, after, _rest = _hints(_read(data, "transcript"))[0]

    assert first == "transcript[0]"
    low, high = (int(n) for n in re.findall(r"\d+", after))
    assert low == 1 and high - low > 10 and not _cut(_read(data, after))


def test_a_key_holding_a_dot_is_read_by_its_quoted_path():
    data = {"d": {"a.b": "z", "c[0]": "y", 'say "hi"': "x"}}

    assert [_body(_read(data, _key_path("d", key))) for key in data["d"]] == [
        "z",
        "y",
        "x",
    ]


def test_top_level_keys_holding_a_dot_are_listed_by_a_path_that_reads_them():
    data = {"a.b": "z", "plain": "y"}

    listed = re.findall(r"- `([^`]+)`", _act(data, "keys", None).content)

    assert sorted(_body(_read(data, one)) for one in listed) == ["y", "z"]


def test_keys_on_a_list_path_points_to_its_first_item():
    data = {"turns": [{"text": "first"}, {"text": "second"}]}

    query = re.search(r"query='([^']+)'", _act(data, "keys", "turns").content).group(1)

    assert json.loads(_body(_read(data, query))) == {"text": "first"}


def test_a_list_of_many_tiny_items_is_read_in_windows_that_fit():
    data = {"n": list(range(50_000))}

    _read_whole(data, "n")


def _execute(root, data, action, query):
    load_context_data("gate", root, data)
    try:
        return TraceExplorerTool().execute(
            TraceExploreInput(eval_id="gate", root=root, action=action, query=query),
            ToolContext(user=None, organization=None, workspace=None),
        )
    finally:
        clear_context_data("gate")


def test_a_hosted_call_s_context_is_read_in_slices():
    result = _execute("call", HostedCallContext(DATA), "get", "transcript[10:13]")

    assert json.loads(_body(result)) == TURNS[10:13]


@pytest.mark.parametrize(
    "root, data",
    [
        ("call", {"transcript": TURNS}),
        # The same keys a hosted call has, sent as plain JSON by any caller.
        ("call", DATA),
        ("call", HostedCallContext({"transcript": TURNS, "harness": {}})),
        ("row", HostedCallContext(DATA)),
        ("span", DATA),
    ],
)
def test_any_other_context_reads_as_before(root, data):
    sliced = _execute(root, data, "get", "transcript[10:13]")
    long = _execute(root, data, "get", "transcript")

    assert sliced.is_error and "Non-integer index '10:13'" in sliced.content
    assert re.search(r"\n\.\.\. \[truncated, \d+ chars total\]\Z", long.content)
