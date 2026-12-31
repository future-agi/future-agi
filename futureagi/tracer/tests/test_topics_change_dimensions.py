"""Deployment evidence from live units and the Why system series."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.topics import change_dimensions as dims
from tracer.services.topics import unit_data
from tracer.services.trajectdb.query_builders.why_events import (
    EVAL_COUNTED,
    EVAL_LIVE_PREDICATE,
)
from tracer.services.why import deployment_sample
from tracer.tests._tdb_seed import seed_spans

START = datetime(2026, 12, 8, 10, 0, 0, 123456, tzinfo=UTC)
END = START + timedelta(hours=1)
SHA = "a7b8c9d" * 5 + "fedcb"
ID_KEY, TEMPLATE_KEY = dims.PROMPT_VERSION_ID, dims.PROMPT_TEMPLATE


def test_code_is_a_sha_on_an_explicit_key_only():
    attrs = {
        "git.commit.sha": SHA.upper(),
        "service.version": "release-6",
        "agent.version": 3,
        "tool.version": 2.0,
        "knowledge_base.version": "feb-23",
        "gateway.route": "route-13",
        "eval.config_hash": "d13ed9",
        "config.version": "conf-v2",
        "gen_ai.prompt.template.version": "1.1",
        "gen_ai.request.model": "alias",
        "gen_ai.response.model": "model-r",
        "llm.input_messages": "private",
        "code": "do not capture",
    }
    assert dims.canonical_dimensions(attrs) == {
        "code_sha": SHA,
        "service_version": "release-6",
        "agent_version": "3",
        "tool_version": "2",
        "kb_version": "feb-23",
        "gateway_route": "route-13",
        "evaluator_version": "d13ed9",
        "config_version": "conf-v2",
        "prompt_version": "1.1",
        "model": "model-r",
    }
    assert "code_sha" not in dims.canonical_dimensions({"service.version": SHA})
    assert set(dims.CHANGE_KEYS) <= set(unit_data.SYSTEM_DIMS)


def test_a_linked_prompt_version_keeps_its_id_next_to_its_name():
    linked = uuid4()
    for prompt_id in (linked, str(linked)):
        found = dims.span_dimensions(
            {"strings": {"llm.prompt_template.version": "v2"}, "prompt_id": prompt_id}
        )
        assert found == {"prompt_version": "v2", ID_KEY: str(linked)}
    # No link: no id, and the NIL id is never taken for one.
    for prompt_id in ("", None, "00000000-0000-0000-0000-000000000000"):
        found = dims.span_dimensions(
            {"strings": {"llm.prompt_template.version": "v2"}, "prompt_id": prompt_id}
        )
        assert found == {"prompt_version": "v2"}
    # A span with no link next to one that linked keeps the link; two links
    # of one name are ambiguous and keep neither.
    nil = dims.span_dimensions({"prompt_id": "00000000-0000-0000-0000-000000000000"})
    llm = dims.span_dimensions({"prompt_id": str(linked)})
    assert dims.combine([nil, llm], [])[ID_KEY] == str(linked)
    other = dims.span_dimensions(
        {"strings": {"llm.prompt_template.version": "v2"}, "prompt_id": str(uuid4())}
    )
    first = dims.span_dimensions(
        {"strings": {"llm.prompt_template.version": "v2"}, "prompt_id": str(linked)}
    )
    assert dims.combine([first, other], []) == {"prompt_version": "v2"}
    assert ID_KEY in unit_data.SYSTEM_DIMS


def test_a_span_never_linked_keeps_the_template_it_names():
    name = {"gen_ai.prompt.template.version": "v2"}
    found = dims.span_dimensions(
        {"strings": {**name, "gen_ai.prompt.template.name": "Billing desk"}}
    )
    assert found == {"prompt_version": "v2", TEMPLATE_KEY: "Billing desk"}
    # A linked span keeps its id instead; a template name with no version, an
    # empty one or one too long is not kept.
    linked = str(uuid4())
    assert dims.span_dimensions(
        {
            "strings": {**name, "gen_ai.prompt.template.name": "Billing"},
            "prompt_id": linked,
        }
    ) == {"prompt_version": "v2", ID_KEY: linked}
    for strings in (
        {"gen_ai.prompt.template.name": "Billing"},
        {**name, "gen_ai.prompt.template.name": " "},
        {**name, "gen_ai.prompt.template.name": "x" * 129},
    ):
        assert TEMPLATE_KEY not in dims.span_dimensions({"strings": strings})
    # Two templates in one session name neither.
    support, billing = (
        dims.span_dimensions(
            {"strings": {**name, "gen_ai.prompt.template.name": template}}
        )
        for template in ("Support", "Billing")
    )
    assert dims.combine([support, billing], []) == {"prompt_version": "v2"}
    assert TEMPLATE_KEY in unit_data.SYSTEM_DIMS
    # The child spans' read keeps the attribute.
    _, params = dims.deployment_query("p", START, END, 9)
    assert "gen_ai.prompt.template.name" in params.values()


def test_a_linked_id_is_never_listed_or_grouped_by():
    from tracer.services.topics import map_lobes, split, transcript
    from tracer.services.topics.explore import hurt

    attrs = {
        "prompt_version": "v2",
        ID_KEY: str(uuid4()),
        TEMPLATE_KEY: "Billing",
    }
    assert [c["key"] for c in transcript.chips_for(attrs)] == ["prompt_version"]
    parts = list(map_lobes._attr_values({"attrs": attrs}, set()))
    assert parts == [("prompt_version", "v2")]
    listed = {entry["key"] for entry in hurt.catalog_from_sample([attrs])}
    assert "prompt_version" in listed and ID_KEY not in listed
    assert TEMPLATE_KEY not in listed
    for key in (ID_KEY, TEMPLATE_KEY):
        assert split.eligible({"key": key})[0] is False
        assert key in split.NOT_GROUPS
    # A customer's own attributes of the plain names are listed as before.
    own = {**attrs, "prompt_template": "Raw", "prompt_version_id": "v2"}
    listed = {entry["key"] for entry in hurt.catalog_from_sample([own])}
    assert {"prompt_template", "prompt_version_id"} <= listed
    assert not {"prompt_template", "prompt_version_id"} & split.NOT_GROUPS


@pytest.mark.parametrize(
    "bad", [None, 9999999, "release-1", "abcdef", "a" * 41, {"text": SHA}]
)
def test_rejects_untyped_ambiguous_and_raw_values(bad):
    assert (
        dims.canonical_dimensions(
            {
                "code_sha": bad,
                "agent.version": False,
                "tool.version": float("inf"),
                "config_version": "x" * 129,
                "gateway.route": "https://invalid.example/",
                "prompt.version": "4",
                "prompt_version": "5",
                "model": "private message",
            }
        )
        == {}
    )


def test_child_enrichment_is_batched_and_optional(monkeypatch):
    roots = {}
    for n in range(501):
        roots[str(n)] = [
            SimpleNamespace(
                trace_id=f"t{n}",
                project_id="p",
                attrs_string={"plan": "free", "agent.version": "A"},
            )
        ]
    calls = []

    def batch(pid, ids, window, deadline):
        calls.append((pid, len(ids)))
        return {i: {"code_sha": SHA, "agent_version": "B"} for i in ids}

    monkeypatch.setattr(unit_data, "roots_for_units", lambda *a, **kw: roots)
    monkeypatch.setattr(unit_data, "_annotations", lambda *a: {})
    monkeypatch.setattr(dims, "trace_batch", batch)
    got = unit_data.attrs_for_units("p", "sessions", list(roots), (START, END))
    assert calls == [("p", 500), ("p", 1)]
    assert got["0"] == {"plan": "free", "code_sha": SHA}

    def offline(*a):
        raise TimeoutError

    monkeypatch.setattr(dims, "trace_batch", offline)
    assert (
        unit_data.attrs_for_units("p", "sessions", list(roots), (START, END))["1"][
            "plan"
        ]
        == "free"
    )


@pytest.mark.integration
def test_sample_keeps_scope_bound_and_excludes_message_fields(monkeypatch):
    pid, other = uuid4(), uuid4()
    filters = [{"key": "service_name", "op": "eq", "value": "PAYMENTS"}]

    def stored(project, service, **fields):
        return {
            "id": uuid4().hex[:16],
            "project_id": str(project),
            "trace_id": str(uuid4()),
            "name": "call",
            "observation_type": "llm",
            "start_time": START,
            "end_time": START,
            "status": "ERROR",
            "input": "secret question",
            "span_attributes": {"git.sha": SHA, "raw": "secret"},
            "resource_attributes": {"service.name": service},
            **fields,
        }

    seed_spans(
        [
            stored(pid, "Payments"),
            stored(pid, "Search"),
            stored(pid, "Payments", start_time=END),
            stored(other, "Payments"),
        ]
    )
    asked = []
    connected_rows = deployment_sample.events.connected_rows

    def read(sql, params):
        asked.append((sql, params))
        return connected_rows(sql, params)

    monkeypatch.setattr(deployment_sample.events, "connected_rows", read)
    # Of the four spans only the one of this project, service and window, and
    # of that one only what names a version.
    assert deployment_sample.sample(
        SimpleNamespace(pk=pid), START, END, filters, 9
    ) == [{"time": START, "failed": True, "attrs": {"code_sha": SHA}}]
    ((sql, params),) = asked
    assert params["project_id"] == str(pid) and params["cap"] == 9
    assert "payments" in params.values() and "payments" not in sql.lower()
    assert "input" not in sql and "input.value" not in params.values()


def test_eval_requires_project_ownership_before_read(monkeypatch):
    monkeypatch.setattr(deployment_sample.eval_lane, "_configs", lambda p, c: {})
    monkeypatch.setattr(
        deployment_sample.events, "connected_rows", lambda *a: pytest.fail("read")
    )
    with pytest.raises(ValueError, match="unavailable"):
        deployment_sample.sample_eval(
            SimpleNamespace(pk=uuid4()),
            {"type": "eval_metric", "output": "SCORE", "id": str(uuid4())},
            START,
            END,
            9,
        )


@pytest.mark.parametrize("output", ["PASS_FAIL", "SCORE"])
def test_eval_sample_versions_and_trace_scope(monkeypatch, output):
    pid, cid = uuid4(), str(uuid4())
    metric = {"type": "eval_metric", "output": output, "id": cid}
    monkeypatch.setattr(deployment_sample.eval_lane, "_configs", lambda p, c: {cid: {}})
    monkeypatch.setattr(
        deployment_sample.eval_lane, "_has_hash_column", lambda *a: True
    )

    def read(sql, params):
        assert params["config_id"] == cid and params["cap"] == 11 and cid not in sql
        # Only live rows the eval series counts.
        assert EVAL_LIVE_PREDICATE in sql
        assert f"WHERE {EVAL_COUNTED[output]}" in sql
        passed = output == "PASS_FAIL"
        return [
            {
                "observed_at": START,
                "trace_key": "abc",
                "definition_hash": "eval-v2",
                "output_bool": False if passed else None,
            },
            {
                "observed_at": START,
                "trace_key": None,
                "definition_hash": None,
                "output_bool": True if passed else None,
            },
        ]

    monkeypatch.setattr(deployment_sample.events, "connected_rows", read)

    def batch(project, ids, window, deadline):
        assert project == pid and ids == ["abc"]
        assert window == (START - timedelta(days=1), END)
        return {
            "abc": {"code_sha": SHA, "model": None, "evaluator_version": "unrelated"}
        }

    monkeypatch.setattr(deployment_sample, "trace_batch", batch)
    assert deployment_sample.sample_eval(
        SimpleNamespace(pk=pid), metric, START, END, 11
    ) == [
        {
            "time": START,
            "failed": True if output == "PASS_FAIL" else None,
            "attrs": {"code_sha": SHA, "evaluator_version": "eval-v2"},
        },
        {
            "time": START,
            "failed": False if output == "PASS_FAIL" else None,
            "attrs": {},
        },
    ]


@pytest.fixture
def evals_of_501_traces(monkeypatch):
    monkeypatch.setattr(deployment_sample.eval_lane, "_configs", lambda p, c: {c: {}})
    monkeypatch.setattr(
        deployment_sample.eval_lane, "_has_hash_column", lambda *a: False
    )
    monkeypatch.setattr(
        deployment_sample.events,
        "connected_rows",
        lambda *a: [
            {"trace_key": f"t{i:03d}", "observed_at": START, "output_bool": i % 2 == 0}
            for i in range(501)
        ],
    )
    return {"type": "eval_metric", "id": str(uuid4()), "output": "PASS_FAIL"}


def test_evals_of_many_traces_are_joined_a_batch_at_a_time(
    monkeypatch, evals_of_501_traces
):
    asked, deadlines = [], set()

    def batch(project, ids, window, deadline):
        assert window == (START - timedelta(days=1), END)
        asked.append(ids)
        deadlines.add(id(deadline))
        return {trace: {"model": trace} for trace in ids}

    monkeypatch.setattr(deployment_sample, "trace_batch", batch)
    records = deployment_sample.sample_eval(
        SimpleNamespace(pk=uuid4()), evals_of_501_traces, START, END, 501
    )
    assert [len(ids) for ids in asked] == [500, 1]
    # One deadline for the whole comparison, not one a batch.
    assert len(deadlines) == 1
    assert [r["attrs"]["model"] for r in records] == [f"t{i:03d}" for i in range(501)]


def test_overfull_eval_join_never_returns_a_prefix(monkeypatch, evals_of_501_traces):
    # The second batch can't be read whole: nothing is compared.
    monkeypatch.setattr(
        deployment_sample,
        "trace_batch",
        lambda project, ids, *a: {} if len(ids) == 500 else None,
    )
    with pytest.raises(ValueError, match="incomplete"):
        deployment_sample.sample_eval(
            SimpleNamespace(pk=uuid4()), evals_of_501_traces, START, END, 501
        )


