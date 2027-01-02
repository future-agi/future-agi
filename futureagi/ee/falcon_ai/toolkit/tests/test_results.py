"""What the model can read of a tool result: everything, and it knows how."""

import json
import random
import re
import time
import uuid
from types import SimpleNamespace

import pytest

from ai_tools.generated import render_result
from ee.falcon_ai.toolkit import results as results_module
from ee.falcon_ai.toolkit.facts import facts_line
from ee.falcon_ai.toolkit.results import RunResults, resolve_path

READ_ON = re.compile(r"Read on: read_result\((.*?)\)\.")
ARGUMENT = re.compile(r'(\w+)=("[^"]*"|\d+)')

GENERATED = SimpleNamespace(name="search_traces", generated=object())
NATIVE = SimpleNamespace(name="explore_trace")


def uid(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, repr(parts)))


def add(store, tool, data=None, *, content=None, args=None, max_chars=12_000, **kwargs):
    if content is None:
        content = render_result(data)
    return store.add(
        tool=tool,
        args=args or {},
        content=content,
        data=data,
        is_error=kwargs.get("is_error", False),
        max_chars=max_chars,
    )


def read(store, context, max_chars=12_000, **args):
    """A read_result call, handled as the host handles every tool call."""
    result = store.read_tool.run(args, context)
    return store.add(
        tool=store.read_tool,
        args=args,
        content=result.content,
        data=result.data,
        is_error=result.is_error,
        max_chars=max_chars,
    )


def next_read(view):
    """The call a result asks for, as a model that follows instructions reads it."""
    found = READ_ON.search(view)
    if not found:
        return None
    return {key: json.loads(value) for key, value in ARGUMENT.findall(found.group(1))}


def read_to_the_end(store, context, first, max_chars=12_000):
    views = [first.view]
    while arguments := next_read(views[-1]):
        views.append(read(store, context, max_chars, **arguments).view)
        assert len(views) < 500
    return views


def trace(index, chars=400):
    return {
        "trace_id": uid("trace", index),
        "trace_name": f"support-agent {index}",
        "input": "I was charged twice. " * (chars // 21),
        "output": "I am sorry to hear that. " * (chars // 25),
        "status": "ERROR",
        "latency": 1800 + index,
        uid("eval"): 0.5,
    }


@pytest.fixture
def trace_page():
    """One page of search_traces with its real column block."""
    from tracer.utils.helper import FieldConfig, get_default_trace_config

    score = {
        **FieldConfig(
            id=uid("eval"),
            name="Avg. Toxicity",
            is_visible=True,
            group_by="Evaluation Metrics",
        ).__dict__,
        "property_kind": "eval_config",
    }
    return {
        "metadata": {"total_rows": 120},
        "table": [trace(index) for index in range(30)],
        "config": [*get_default_trace_config(), score],
    }


def test_thirty_traces_are_readable_by_paging(trace_page, context):
    # Before: the column block took the whole space and one trace was visible.
    store = RunResults()
    first = add(store, GENERATED, trace_page)
    seen = [i for i in range(30) if uid("trace", i) in first.view]
    assert len(seen) >= 8
    assert "is_visible" not in first.view
    assert "30 records on this page, 120 in total" in first.view
    text = "".join(read_to_the_end(store, context, first))
    assert all(uid("trace", i) in text for i in range(30))


def test_a_score_column_keeps_its_name(trace_page):
    view = add(RunResults(), GENERATED, trace_page).view
    assert f'"{uid("eval")}":"Avg. Toxicity"' in view


def test_the_columns_of_a_dataset_keep_what_the_rows_need():
    column = {
        "id": uid("column"),
        "name": "answer",
        "is_visible": True,
        "is_frozen": None,
        "data_type": "text",
        "choices_map": {},
    }
    data = {"column_config": [column], "table": [{uid("column"): "yes"}]}
    view = add(RunResults(), GENERATED, data).view
    assert '{"name":"answer","data_type":"text"}' in view
    # The payload of the tool itself is not changed.
    assert data["column_config"] == [column]


def queue_page(page, size=50, total=120):
    from mcp_server.api_executor import _mcp_pagination
    from mcp_server.generated_registry import registry

    base = "http://testserver/model-hub/annotation-queues/x/items/"
    last = page * size >= total
    data = {
        "count": total,
        "next": None if last else f"{base}?page={page + 1}&page_size={size}",
        "previous": f"{base}?page={page - 1}&page_size={size}" if page > 1 else None,
        "results": [
            {
                "id": uid("item", index),
                "order": index,
                "status": "pending",
                "source_id": uid("source", index),
                "source_preview": {"input_preview": "Where is my refund? " * 5},
            }
            for index in range((page - 1) * size, min(page * size, total))
        ],
    }
    tool = next(
        t for t in registry.list_all() if t.name == "list_annotation_queue_items"
    )
    return _mcp_pagination(tool, data, {"queue_id": uid("queue"), "page_size": size})


def test_all_queue_items_are_seen_by_following_the_instructions(context):
    # Before: 39 of 120, because the next page was offered after a trimmed one.
    store = RunResults()
    tool = SimpleNamespace(name="list_annotation_queue_items", generated=object())
    text, page, pages = "", 1, 0
    while page:
        pages += 1
        views = read_to_the_end(store, context, add(store, tool, queue_page(page)))
        for view in views[:-1]:
            assert "next_arguments" not in view
        text += "".join(views)
        found = re.search(r'"?next_arguments"?: ?(\{.*?\})', views[-1])
        page = json.loads(found.group(1))["page"] if found else None
        page = int(page) if page else None
    assert pages == 3
    assert [i for i in range(120) if uid("item", i) not in text] == []


def test_the_next_page_cannot_be_asked_for_by_path_before_the_records(context):
    store = RunResults()
    first = add(store, GENERATED, queue_page(1))
    early = store.read_tool.run(
        {"handle": first.handle, "path": "next_arguments"}, context
    )
    assert early.is_error
    assert "have not read yet" in early.content
    read_to_the_end(store, context, first)
    late = store.read_tool.run(
        {"handle": first.handle, "path": "next_arguments"}, context
    )
    assert '"page"' in late.content


def test_a_jump_to_the_last_record_says_what_was_skipped(context):
    store = RunResults()
    first = add(store, GENERATED, queue_page(1))
    view = read(store, context, handle=first.handle, offset=49).view
    assert "next_arguments" in view
    assert "earlier records of this page were not read" in view


def test_running_the_read_tool_alone_does_not_count_as_read(context):
    # The host may still shorten what the tool returned.
    store = RunResults()
    first = add(store, GENERATED, queue_page(1))
    store.read_tool.run({"handle": first.handle, "offset": 49}, context)
    early = store.read_tool.run(
        {"handle": first.handle, "path": "next_arguments"}, context
    )
    assert early.is_error


def test_a_long_cursor_is_given_by_path_and_whole(context):
    store = RunResults()
    cursor = "c" * 3000
    data = {"metadata": {"next_cursor": cursor}, "table": [trace(i) for i in range(30)]}
    views = read_to_the_end(store, context, add(store, GENERATED, data))
    assert 'path="metadata.next_cursor"' in views[-1]
    view = read(store, context, handle="r1", path="metadata.next_cursor").view
    assert cursor in view


def test_one_long_field_is_read_exactly(context):
    secret = "".join(random.Random(3).choices('abc "\n\\é漢', k=30_000))
    data = {"trace": {"id": uid("t")}, "spans": [{"id": "a", "input": secret, "n": 1}]}
    store = RunResults()
    first = add(store, GENERATED, data)
    assert '"n":1' in first.view
    assert 'path="spans.0.input"' in first.view
    text, arguments = "", {"handle": "r1", "path": "spans.0.input"}
    while arguments:
        view = read(store, context, **arguments).view
        arguments = next_read(view)
        body = view.split("\n", 1)[1]
        text += body.rpartition("\n[r1] ")[0] if arguments else body
    assert text == secret


def test_contains_finds_a_record_and_a_passage(context):
    spans = [{"id": uid("s", i), "error": ""} for i in range(300)]
    spans[217]["error"] = "ToolTimeout: refund-api did not answer"
    store = RunResults()
    add(store, GENERATED, {"spans": spans})
    view = read(store, context, handle="r1", contains="TOOLTIMEOUT").view
    assert '"index":217' in view
    assert "1-1 of 1" in view

    text = "x" * 9_000 + " the decisive line " + "y" * 20_000
    add(store, NATIVE, content=text)
    view = read(store, context, handle="r2", contains="Decisive LINE").view
    assert "the decisive line" in view
    assert "Nothing in" in read(store, context, handle="r2", contains="absent").view


def test_contains_also_looks_beside_the_records(context):
    data = {
        "trace": {"error": "quota exceeded for the refund key"},
        "spans": [{"id": uid(i), "name": f"step {i}"} for i in range(40)],
    }
    store = RunResults()
    add(store, GENERATED, data)
    view = read(store, context, handle="r1", contains="Quota exceeded").view
    assert "quota exceeded for the refund key" in view
    view = read(store, context, handle="r1", contains="step 7").view
    assert '"index":7' in view


@pytest.mark.parametrize("seed", range(40))
def test_parts_and_matches_fit_too(seed, context):
    rng = random.Random(seed)
    limit = rng.choice([500, 900, 5_000])
    record = {"id": uid(seed), "deep": {"text": "ab c" * 4_000, "x": random_value(rng)}}
    store = RunResults()
    add(store, GENERATED, {"spans": [record] * 9}, max_chars=limit)
    for args in (
        {"contains": "b c"},
        {"contains": "z" * 3_000},
        {"path": "spans.3"},
        {"path": "spans.3.deep"},
        {"path": "spans.3.deep.text", "offset": 50},
        {"path": "spans.3.deep.text", "contains": "AB"},
    ):
        view = read(store, context, limit, handle="r1", **args).view
        assert len(view) <= limit, args


def test_a_key_with_dots_can_be_read():
    data = {"rows": [{"attributes": {"llm.token_count.total": 7}}]}
    path, value = resolve_path(data, "rows[0].attributes.llm.token_count.total")
    assert path == ("rows", 0, "attributes", "llm.token_count.total")
    assert value == 7


def test_a_key_with_brackets_can_be_read():
    data = {"attributes": {"gen_ai.prompt[0].content": "hi"}, "rows": [{"a": 1}]}
    assert resolve_path(data, "attributes.gen_ai.prompt[0].content")[1] == "hi"
    assert resolve_path(data, "rows[0].a")[1] == 1


def test_an_empty_page_says_zero_and_not_another_list():
    data = {"count": 0, "results": [], "legend": [{"id": "a"}, {"id": "b"}]}
    result = add(RunResults(), GENERATED, data)
    assert "complete, 0 records" in result.view
    assert result.facts["total"] == 0
    # Without a count an empty side list means nothing.
    data = {"items": [], "clusters": [{"id": "a"}, {"id": "b"}]}
    assert "complete, 2 records" in add(RunResults(), GENERATED, data).view


def test_a_wrong_handle_or_path_says_what_there_is(context):
    store = RunResults()
    add(store, GENERATED, {"spans": [{"id": "a"}]})
    wrong = store.read_tool.run({"handle": "r9"}, context)
    assert wrong.is_error and "Known: r1" in wrong.content
    wrong = store.read_tool.run({"handle": "r1", "path": "table"}, context)
    assert wrong.is_error and "spans" in wrong.content


def test_native_text_is_shown_as_it_came(context):
    store = RunResults()
    text = '{"b": 1.00,\n "a": [1, 2]}'
    assert add(store, NATIVE, content=text).view.endswith(text)
    long = "\n".join(f"line {i} of the evidence" for i in range(3000))
    views = read_to_the_end(store, context, add(store, NATIVE, content=long))
    bodies = [view.split("\n", 1)[1] for view in views]
    whole = "".join(b.rpartition("\n[r2] ")[0] for b in bodies[:-1]) + bodies[-1]
    assert whole == long


def test_an_error_is_shown_and_has_no_facts():
    result = add(
        RunResults(),
        GENERATED,
        {"code": "support_session"},
        content=f"**Error:** no access to {uid(1)}",
        is_error=True,
    )
    assert "**Error:** no access" in result.view
    assert result.facts == {}


def test_reading_makes_no_new_handle(context):
    store = RunResults()
    first = add(store, GENERATED, {"spans": [trace(i) for i in range(30)]})
    assert read(store, context, handle=first.handle, offset=5).handle == "r1"
    assert add(store, NATIVE, content="ok").handle == "r2"


def test_receipts_name_the_handle_and_are_never_longer_than_the_view(trace_page):
    store = RunResults()
    result = add(store, GENERATED, trace_page, args={"project_id": uid("p")})
    assert result.receipt.startswith("[r1] search_traces")
    assert 'read_result(handle="r1")' in result.receipt
    assert uid("trace", 0) in result.receipt
    assert len(result.receipt) <= 700
    short = add(store, NATIVE, content="ok")
    assert short.receipt == short.view


def test_an_unchanged_repeat_is_noticed_and_a_late_change_is_not_missed():
    store = RunResults()
    data = {"spans": [trace(i) for i in range(60)]}
    call = {"tool": GENERATED, "args": {"id": 1}}
    add(store, GENERATED, data, args={"id": 1})
    assert store.repeat_of(**call, content=render_result(data), data=data) == "r1"
    changed = {"spans": [*data["spans"][:-1], trace(999)]}
    # The text a generated tool returns is cut, so it is the same for both.
    assert render_result(changed) == render_result(data)
    assert store.repeat_of(**call, content=render_result(data), data=changed) is None


def test_an_eval_input_is_held_and_read_exactly(context):
    store = RunResults()
    text = "word " * 20_000
    held = store.hold("transcript", text, max_chars=2_000)
    assert held.handle == "r1"
    assert len(held.view) <= 2_000
    assert "input transcript" in held.view
    assert (
        text[50_000:50_100]
        in read(store, context, handle="r1", offset=50_000, limit=100).view
    )


def test_a_larger_side_list_does_not_become_the_page():
    data = {
        "legend": [{"text": "x" * 900} for _ in range(30)],
        "next_cursor": "n3xt",
        "results": [{"id": uid(i), "text": "y" * 300} for i in range(20)],
    }
    view = add(RunResults(), GENERATED, data, max_chars=4_000).view
    assert "20 records on this page" in view
    assert "n3xt" not in view


def random_value(rng, depth=0):
    kind = rng.random()
    if depth > 2 or kind < 0.35:
        return rng.choice(
            [
                rng.randint(-5, 10**9),
                None,
                True,
                "",
                uid(rng.random()),
                rng.choice('ab "\n\\é[]')
                * rng.randint(0, rng.choice([10, 60, 60, 900, 9000])),
            ]
        )
    if kind < 0.65:
        return [random_value(rng, depth + 1) for _ in range(rng.randint(0, 6))]
    return {f"key_{i}": random_value(rng, depth + 1) for i in range(rng.randint(0, 6))}


@pytest.mark.parametrize("seed", range(120))
def test_any_result_fits_and_loses_nothing(seed, context):
    rng = random.Random(seed)
    records = [
        {"id": uid(seed, i), "x": random_value(rng)} for i in range(rng.randint(1, 60))
    ]
    # Generated tools answer with 64 KiB at most.
    while len(json.dumps(records)) > 65_536 and len(records) > 1:
        records.pop()
    data = {
        "meta": {"note": random_value(rng, 3)},
        "next_cursor": "n3xt",
        "table": records,
    }
    limit = rng.choice([500, 700, 2_000, 12_000, 24_000])
    store = RunResults()
    first = add(store, GENERATED, data, max_chars=limit)
    assert len(first.view) <= limit
    assert len(first.receipt) <= min(700, len(first.view))
    json.dumps(first.facts)
    stored = store._stored["r1"]
    at = max(stored.seen, default=-1) + 1
    if at < len(records):
        assert "n3xt" not in first.view
    while at < len(records):
        view = read(store, context, limit, handle="r1", offset=at)
        assert len(view.view) <= limit
        assert at in stored.seen
        at = max(stored.seen) + 1
    assert stored.page_was_read
    assert stored.seen == set(range(len(records)))


def test_a_result_dropped_for_its_size_is_named_with_its_call(context, monkeypatch):
    monkeypatch.setattr(results_module, "MAX_STORED_CHARS", 5_000)
    store = RunResults()
    held = store.hold("transcript", "i" * 3_000, max_chars=500)
    add(store, NATIVE, content="a" * 1_500, args={"trace_id": "t1"}, max_chars=500)
    add(store, NATIVE, content="b" * 1_500, args={"trace_id": "t2"}, max_chars=500)

    dropped = store.read_tool.run({"handle": "r2"}, context)
    assert dropped.is_error and "was dropped" in dropped.content
    assert 'explore_trace({"trace_id":"t1"})' in dropped.content.replace(": ", ":")
    assert "Never repeat a call that changes something" in dropped.content
    # An eval input stays, although it is the oldest: no call can bring it back.
    assert held.handle == "r1"
    assert not store.read_tool.run({"handle": "r1"}, context).is_error
    assert not store.read_tool.run({"handle": "r3"}, context).is_error


def test_the_newest_result_stays_even_when_it_is_too_large_alone(context, monkeypatch):
    monkeypatch.setattr(results_module, "MAX_STORED_CHARS", 1_000)
    store = RunResults()
    add(store, NATIVE, content="a" * 3_000, max_chars=500)
    assert not store.read_tool.run({"handle": "r1"}, context).is_error
    add(store, NATIVE, content="b" * 3_000, max_chars=500)
    assert not store.read_tool.run({"handle": "r2"}, context).is_error
    assert "was dropped" in store.read_tool.run({"handle": "r1"}, context).content


def test_an_error_is_not_called_complete(context):
    store = RunResults()
    text = "Tool 'update_dataset' timed out after 30s"
    first = add(store, NATIVE, content=text, is_error=True)
    assert first.view == f"[r1] {NATIVE.name}: an error\n{text}"
    assert read(store, context, handle="r1").view == first.view


# ── Text that can be sent and saved ──

HALF, NUL = "Refund please \ud83d", "Refund\0 please"


def unsendable(value):
    """What the provider's client or PostgreSQL would refuse."""
    if isinstance(value, dict):
        value = [*value, *value.values()]
    if isinstance(value, list):
        return any(map(unsendable, value))
    text = str(value)
    return "\0" in text or text.encode("utf-8", "replace").decode() != text


@pytest.mark.parametrize("title", [HALF, NUL], ids=["half an emoji", "NUL"])
@pytest.mark.parametrize("rows", [1, 80], ids=["short", "long"])
def test_a_title_that_nobody_can_send_or_save_is_made_whole(title, rows, context):
    page = [{"id": uid(n), "title": title, title: "x" * 200} for n in range(rows)]
    args = {"dataset_id": "x1", "note": title}
    for tool, content, data in (
        (NATIVE, json.dumps({"tickets": page}), None),
        (NATIVE, json.dumps({"tickets": page}, ensure_ascii=False), None),
        (GENERATED, "cut", {"tickets": page}),
        (NATIVE, f"{title} " * 300 * rows, None),
    ):
        store = RunResults()
        result = add(store, tool, data, content=content, args=args)
        failed = add(store, tool, None, content=title, args=args, is_error=True)
        for one in (result, failed):
            assert not unsendable([one.view, one.receipt, one.facts])
        # The model looks for the piece just as it was cut.
        for look in ({"contains": title}, {"contains": title, "path": "tickets"}):
            answer = store.read_tool.run({"handle": "r1", **look}, context)
            assert not unsendable(answer.content)
        found = read(store, context, handle="r1", contains=title).view
        assert not unsendable(found)
        # A short JSON text stays as it came, with six plain letters for such a piece.
        if "\\ud83d" not in result.view and "\\u0000" not in result.view:
            assert "1-" in found
    held = RunResults().hold(title, title * 900, max_chars=600)
    assert not unsendable([held.view, held.receipt])


@pytest.mark.parametrize("slashes", range(5))
@pytest.mark.parametrize("halves", [r"\ud83d\udc00", r"\ud83d", r"\udc00", r"\u0000"])
def test_a_backslash_that_was_written_hides_no_half(slashes, halves):
    # In JSON two backslashes are one, so letters like a half can stand before a half.
    text = "see " + "\\" * slashes + halves
    try:
        json.loads(f'"{text}"')
    except ValueError:
        return
    for rows in (1, 80):
        row = f'{{"id": 7, "title": "{text}", "body": "{"word " * 40}"}}'
        body = f'{{"tickets": [{", ".join([row] * rows)}]}}'
        result = add(RunResults(), NATIVE, content=body)
        assert not unsendable([result.view, result.receipt, result.facts])


def test_whole_emojis_and_equal_names_survive_the_cleaning():
    from ee.falcon_ai.toolkit.clean import clean_value

    whole = {"a": "ok 😀", "b": [HALF]}
    view = add(RunResults(), NATIVE, content=json.dumps(whole) + " " * 13_000).view
    assert "ok 😀" in view
    assert "please \ufffd" in view
    two = clean_value({"a": 1, "a\0": 2, "a\0\0": 3})
    assert sorted(two.values()) == [1, 2, 3]
    assert two["a"] == 1


# ── Searches ──


def two_lists():
    store = RunResults()
    for hit in (100, 350):
        rows = [{"id": n, "t": "refund" if n == hit else "x" * 60} for n in range(400)]
        add(store, NATIVE, content=json.dumps(rows), args={"hit": hit}, max_chars=2_000)
    return store


def test_a_search_belongs_to_its_result_and_its_part(context):
    store = two_lists()
    views = [
        read(store, context, handle=r, contains="refund").view for r in ("r1", "r2")
    ]
    assert ['"index":100' in views[0], '"index":350' in views[1]] == [True, True]
    data = {
        "spans": [{"id": 1, "t": "refund"}],
        "logs": ["a refund", "x"],
        "n": "y" * 13_000,
    }
    add(store, GENERATED, data)
    for path, there in (
        ("logs", "a refund"),
        ("spans", '"id":1'),
        ("n", "Nothing in n"),
    ):
        view = read(store, context, handle="r3", path=path, contains="refund").view
        assert there in view


def test_a_search_is_made_again_once_the_page_was_read(context):
    # Before that the next page is hidden, so nothing is found of it.
    store = RunResults()
    page = {"metadata": {"next_cursor": "N3XT", "total_rows": 9}, "table": [{"id": 1}]}
    page["table"] = [{"id": n, "t": "x" * 300} for n in range(60)]
    first = add(store, GENERATED, page)
    look = {"handle": "r1", "path": "metadata", "contains": "n3xt"}
    assert "Nothing in metadata" in read(store, context, **look).view
    read_to_the_end(store, context, first)
    assert "N3XT" in read(store, context, **look).view


def test_facts_know_whose_field_names_they_have(context):
    # The answer of our API, the same from a connected app, and a part of either.
    page = {
        "results": [{"cluster_id": f"K-{n:08X}", "title": f"t {n}"} for n in range(3)],
        "clusters": [{"cluster_id": "K-0000AAAA", "title": "Refund fails"}],
        "attributes": {"session_id": uid(2), "note": "x" * 13_000},
    }
    theirs = SimpleNamespace(name="mcp_x", category="mcp_external")
    for tool, ours in ((GENERATED, True), (theirs, False)):
        store = RunResults()
        args = {"project_id": uid(1)}
        kept = add(store, tool, page, content=json.dumps(page), args=args)
        kinds = {entry["id"]: entry.get("key") for entry in kept.facts["ids"]}
        assert kinds["K-00000000"] == ("cluster_id" if ours else None)
        assert kinds[uid(1)] == ("project_id" if ours else None)
        assert kinds[uid(2)] is None
        part = read(store, context, handle="r1", path="clusters", offset=0)
        entry = {"id": "K-0000AAAA", "name": "Refund fails"}
        if ours:
            entry["key"] = "cluster_id"
        assert part.facts["ids"] == [entry]
        part = read(store, context, handle="r1", path="attributes.session_id")
        assert "key" not in json.dumps(part.facts)


def test_a_name_that_a_call_gave_stays_with_its_id():
    ours = SimpleNamespace(name="update_dataset", generated=object())
    theirs = SimpleNamespace(
        name="mcp_app_update_page_ab12cd34", category="mcp_external"
    )
    args = {"id": uid(1), "name": "Refund cases 2"}
    named = [{"id": uid(1), "name": "Refund cases 2"}]
    assert add(RunResults(), ours, {"message": "ok"}, args=args).facts["ids"] == named
    for text, ids in (
        ("Page updated", named),
        # It did not do it, or not all of it.
        ("Error: the page is locked", [{"id": uid(1)}]),
        ('{"error": "locked", "note": "%s"}' % ("x" * 13_000), [{"id": uid(1)}]),
    ):
        kept = add(RunResults(), theirs, content=text, args=args)
        assert kept.facts["ids"] == ids
    # What the answer says about this ID goes first.
    answer = {"id": uid(1), "name": "Refund cases II"}
    kept = add(RunResults(), ours, answer, args=args)
    assert kept.facts["ids"] == [{"id": uid(1), "name": "Refund cases II"}]


@pytest.mark.parametrize(
    ("path", "ours"),
    [
        ("summary", True),
        ("attributes", False),
        ("table.0", False),
        ("table.0.c", False),
    ],
)
def test_a_part_that_is_read_keeps_whose_field_names_it_has(path, ours, context):
    part = {"users": 3, "session_id": uid(1), "note": "x" * 700}
    page = {
        "summary": part,
        "attributes": part,
        "table": [{"row_id": uid(2), **part, "c": part}] * 20,
    }
    store = RunResults()
    add(store, GENERATED, page)
    facts = read(store, context, handle="r1", path=path).facts
    entry = {"id": uid(1), "key": "session_id"} if ours else {"id": uid(1)}
    assert entry in facts["ids"]
    assert facts["numbers"][0].get("own", False) is ours


def test_storing_a_step_never_searches_again(context, monkeypatch):
    # The tools of a step run in threads, their answers are stored on the event loop.
    from ee.falcon_ai.toolkit import results

    store = two_lists()
    calls = [
        {"handle": handle, "contains": text}
        for text in ("refund", "x", "absent")
        for handle in ("r1", "r2")
    ]
    answers = [store.read_tool.run(args, context) for args in calls]

    def again(*_):
        raise AssertionError("searched again")

    monkeypatch.setattr(results, "_matching", again)
    monkeypatch.setattr(results, "_passages", again)

    def stored(max_chars=12_000):
        return [
            store.add(
                tool=store.read_tool,
                args=args,
                content=answer.content,
                data=None,
                is_error=False,
                max_chars=max_chars,
            )
            for args, answer in zip(calls, answers, strict=True)
        ]

    assert [one.view for one in stored()] == [answer.content for answer in answers]
    assert all(len(one.view) <= 700 for one in stored(700))
    # Also when the hits are not kept any more: then the answer is used as it is.
    store._searches.forget("r1")
    store._searches.forget("r2")
    assert [one.view for one in stored()] == [answer.content for answer in answers]
    for one, args in zip(stored(700), calls, strict=True):
        assert len(one.view) <= 700
        assert one.handle == args["handle"]


def test_the_kept_searches_are_bounded(context, monkeypatch):
    from ee.falcon_ai.toolkit import results

    monkeypatch.setattr(results, "_MAX_SEARCHES", 3)
    monkeypatch.setattr(results, "_MAX_HITS", 500)
    store = two_lists()
    for text in ("refund", "x", "id", "t", "absent"):
        for handle in ("r1", "r2"):
            read(store, context, handle=handle, contains=text)
            kept = store._searches._hits
            assert len(kept) <= 3
            assert sum(map(len, kept.values())) <= 500


@pytest.mark.parametrize("seed", range(20))
def test_a_text_written_in_pieces_is_the_same_text(seed):
    from ee.falcon_ai.toolkit.results import _compact, _compact_in_pieces

    rng = random.Random(seed)
    rows = [random_value(rng, 2) for _ in range(rng.choice([1, 200, 201, 900]))]
    value = {'a "b"': rows, 7: rows[:3], None: {}, "é": {"in": {"x": rows}}, "": ""}
    for one in (value, rows, [value], {"in": {"in": {"in": {"in": {"in": rows}}}}}, []):
        assert _compact_in_pieces(one) == _compact(one)


def test_a_search_in_the_way_json_is_written_still_finds(context, monkeypatch):
    # No name and no value holds this, but a model that read the JSON asks for it.
    from ee.falcon_ai.toolkit import results

    store = RunResults()
    page = {"rows": [{"id": n, "ok": n != 70_000} for n in range(90_000)]}
    add(store, NATIVE, content=json.dumps(page))
    longest = []
    write = results._compact

    def written(value):
        longest.append(len(value) if isinstance(value, list) else 0)
        return write(value)

    monkeypatch.setattr(results, "_compact", written)
    view = read(store, context, handle="r1", contains='"ok":false').view
    assert "Matching passages 1-1 of 1" in view
    assert "70000" in view
    # Never the whole list in one go, which would stop everything else.
    assert max(longest) == results._PIECE_RECORDS


def test_the_searches_of_a_step_take_turns(context, monkeypatch):
    # Each holds everything else for a moment. Five at once held it for a second.
    from concurrent.futures import ThreadPoolExecutor

    from ee.falcon_ai.toolkit import results

    store = two_lists()
    running, most = [], []
    look = results._matching

    def slowly(records, needle):
        running.append(needle)
        most.append(len(running))
        time.sleep(0.02)
        running.pop()
        return look(records, needle)

    monkeypatch.setattr(results, "_matching", slowly)

    def search(text):
        return read(store, context, handle="r1", contains=text).view

    with ThreadPoolExecutor(5) as pool:
        views = list(pool.map(search, ["refund", "x", "xx", "xxx", "refun"]))
    assert all("Matching records" in view for view in views)
    assert len(most) == 5
    assert max(most) == 1


def test_the_hits_of_a_dropped_result_go_with_it(context, monkeypatch):
    from ee.falcon_ai.toolkit import results

    store = two_lists()
    for handle in ("r1", "r2"):
        read(store, context, handle=handle, contains="refund")
    monkeypatch.setattr(results, "MAX_STORED_CHARS", 1)
    add(store, NATIVE, content="new " * 9_000)
    assert list(store._stored) == ["r3"]
    assert not store._searches._hits


def test_an_unchanged_repeat_is_found_with_any_arguments():
    store, args = RunResults(), {"title": HALF, "note": NUL}
    add(store, NATIVE, content="the same", args=args)
    call = {"tool": NATIVE, "args": args, "data": None}
    assert store.repeat_of(content="the same", **call) == "r1"
    assert store.repeat_of(content="another", **call) is None


@pytest.mark.parametrize(
    ("piece", "allowed"), [("[]", 250), ("{}", 500), ('{"a":1}', 333)]
)
def test_a_text_stays_a_text_above_a_limit_of_work(piece, allowed, monkeypatch):
    # A list costs four, an object two and a field name one.
    from ee.falcon_ai.toolkit import results

    monkeypatch.setattr(results, "_MAX_JSON_WORK", 1_000)
    for count, first_line in ((allowed - 5, "records"), (allowed + 5, "characters")):
        body = json.dumps([json.loads(piece)] * count) + " " * 13_000
        view = add(RunResults(), NATIVE, content=body).view
        assert first_line in view.split("\n")[0]


def test_near_matches_are_one_passage(context):
    store = RunResults()
    text = "a" * 5_000 + "b" * 9_000 + " needle " + "c" * 300 + "needle" + "d" * 9_000
    add(store, NATIVE, content=text)
    assert "1-1 of 1" in read(store, context, handle="r1", contains="A").view
    view = read(store, context, handle="r1", contains="Needle").view
    assert "1-1 of 1" in view
    assert view.count("needle") == 2


# ── Long names, small views ──


@pytest.mark.parametrize("seed", range(80))
def test_long_field_names_never_break_a_view(seed, context):
    # A name of 60 characters around the records was enough in a view of 500.
    rng = random.Random(seed)
    name = "Which of them are open? " * 900
    names = [
        name[: rng.choice([1, 40, 60, 300, 2_000, 11_990, 20_000])] for _ in range(4)
    ]
    rows = [{"id": uid(seed, n), names[0]: random_value(rng, 2)} for n in range(30)]
    data = {names[1]: {names[2]: {"rows": rows}}, "x": random_value(rng, 1)}
    if seed % 4 == 0:
        data = {names[1]: random_value(rng), names[2]: 1, names[3] + "z": rows}
    for limit in (200, 500, 2_000, 12_000):
        store = RunResults()
        result = add(store, GENERATED, data, max_chars=limit)
        assert len(result.view) <= max(limit, 500)
        assert "30 records" in result.view
        assert result.facts["total"] == 30
        assert uid(seed, 29) in json.dumps(result.facts)
        for args in (
            {"offset": 3},
            {"contains": uid(seed, 7)},
            {"path": names[1]},
            {"path": f"{names[1]}.{names[2]}.rows"},
        ):
            view = read(store, context, limit, handle="r1", **args).view
            assert len(view) <= max(limit, 500)
        views = read_to_the_end(store, context, result, limit)
        assert store._stored["r1"].page_was_read, views[-1][-300:]


@pytest.mark.parametrize("first", [{}, [], "", None, {"id": 1}, "word " * 90])
@pytest.mark.parametrize("nested", [False, True])
def test_no_length_of_a_field_name_breaks_a_view(first, nested):
    # Down to the last character of room: an empty record was a division by zero.
    for length in range(1, 530):
        data = {"n" * length: [first, {"id": 2}, {"text": "word " * 200}]}
        data = {"in": data, "n": 1} if nested else data
        result = add(RunResults(), GENERATED, data, max_chars=500)
        assert len(result.view) <= 500
        assert "3 records" in result.view


def test_a_text_view_leads_on(context):
    # One object without records and with a name that fits nowhere.
    data = {"n" * 20_000: "v" * 900, "m" * 15_000: "w" * 900}
    store = RunResults()
    first = add(store, GENERATED, data)
    views = read_to_the_end(store, context, first)
    bodies = [view.split("\n", 1)[1] for view in views]
    whole = "".join(b.rpartition("\n[r1] ")[0] for b in bodies[:-1]) + bodies[-1]
    assert json.loads(whole) == data


# ── The next page of a list that stays a text ──


@pytest.mark.parametrize(
    "holder", ["{}", '{{"legend": [{{"next_cursor": 1}}], "metadata": {}']
)
def test_the_next_page_is_not_shown_before_the_text_was_read(
    holder, context, monkeypatch
):
    from ee.falcon_ai.toolkit import results

    monkeypatch.setattr(results, "_MAX_JSON_WORK", 10)
    page = '{"has_more": true, "next_cursor" : "N3XT, [1] \\"q\\"", "next_page": null, '
    rows = json.dumps([{"id": n, "next_cursor": f"row {n}"} for n in range(900)])
    body = holder.format(page.replace("{", "{") + f'"results": {rows}}}')
    if holder != "{}":
        body += "}"
    json.loads(body)
    store = RunResults()
    first = add(store, NATIVE, content=body)
    assert "characters 1-" in first.view
    for args in ({}, {"offset": 1}, {"contains": "n3xt"}, {"contains": "has_more"}):
        assert "N3XT" not in read(store, context, handle="r1", **args).view
    # Neither at the end, as long as something before it was left out.
    end = read(store, context, handle="r1", offset=len(body) - 50).view
    assert "N3XT" not in end
    assert "were not read: read_result(" in end

    views = read_to_the_end(store, context, first)
    assert not any("N3XT" in view for view in views[:-1])
    assert 'next_cursor: "N3XT, [1] \\"q\\"".' in views[-1]
    text = "".join(views)
    # Everything else is exact, the fields of the records as well.
    assert text.count("[shown when the text was read to its end]") == 2
    assert all(f'"next_cursor": "row {n}"' in body for n in (0, 899))
    assert '"next_cursor": "row 0"' in text and '"next_cursor": "row 899"' in text
    # Now it was read, and nothing is hidden any more.
    assert "N3XT" in read(store, context, handle="r1", limit=200).view


def test_a_short_text_does_not_repeat_its_next_page(context):
    body = json.dumps({"next_cursor": "N3XT", "rows": [{"id": 1}, {"id": 2}]})
    store = RunResults()
    assert add(store, NATIVE, content=body).view.endswith(body)
    view = read(store, context, handle="r1", offset=1).view
    assert view.endswith(body[1:])


def test_a_search_does_not_show_the_next_page_early(context):
    store = RunResults()
    first = add(store, GENERATED, queue_page(1))
    for text in ("next_arguments", "has_more", "page_size"):
        view = read(store, context, handle="r1", contains=text).view
        assert "Nothing in" in view
    read_to_the_end(store, context, first)
    assert store._stored["r1"].page_was_read


def test_an_eval_input_hides_nothing():
    text = '{"next_cursor": "N3XT", "results": [' + '{"id": 1}, ' * 900 + "{}]}"
    assert "N3XT" in RunResults().hold("answer", text, max_chars=600).view


@pytest.mark.parametrize(
    "mark", ["total_rows_is_lower_bound", "lower_bound"], ids=["named", "plain"]
)
def test_a_lower_limit_is_not_told_as_the_total(mark):
    """ "Across the entire project there are 13 traces in total", and there were 22."""
    rows = [{"id": f"t{n}"} for n in range(13)]
    page = {
        "metadata": {"total_rows": 13, mark: True, "has_more": False},
        "table": rows,
    }
    tool = SimpleNamespace(name="search_traces", generated=object(), category="tracing")

    def add(data):
        return RunResults().add(
            tool=tool,
            args={},
            content=json.dumps(data),
            data=data,
            is_error=False,
            max_chars=12_000,
        )

    stored = add(page)
    assert "at least 13 in total" in stored.view
    assert "at least 13 in total" in stored.receipt
    assert facts_line(stored.facts, 500, "").startswith("at least 13 in total")

    page["metadata"][mark] = False
    stored = add(page)
    assert "at least" not in stored.view
    assert facts_line(stored.facts, 500, "").startswith("13 in total")
