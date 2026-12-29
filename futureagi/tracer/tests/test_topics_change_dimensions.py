"""Deployment evidence from live units and the Why system series."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.clickhouse.v2.query_builders.why_series import EVAL_COUNTED
from tracer.services.topics import change_dimensions as dims
from tracer.services.topics import unit_data
from tracer.services.why import deployment_sample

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
    assert "gen_ai.prompt.template.name" in params["keys"]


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


def test_multiple_versions_never_count_as_unambiguous(monkeypatch):
    def fake(*args, **kwargs):
        return SimpleNamespace(
            data=[
                {"trace_key": "t", "strings": {"tool.version": version, "git.sha": SHA}}
                for version in ("1", "2", "1")
            ]
            + [{"trace_key": "unknown", "model_name": "out-of-scope"}]
        )

    from tracer.services.clickhouse.v2 import query_service

    monkeypatch.setattr(
        query_service,
        "V2AnalyticsQueryService",
        lambda: SimpleNamespace(
            supports_per_query_read_settings=True, execute_ch_query=fake
        ),
    )
    by_trace = dims.trace_batch("p", ["t"], (START, END), unit_data._deadline())
    assert set(by_trace) == {"t"}
    assert dims.combine([{"tool_version": "2"}], by_trace.values()) == {"code_sha": SHA}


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


def test_sample_keeps_scope_bound_and_excludes_message_fields(monkeypatch):
    pid = uuid4()
    filters = [{"key": "service_name", "op": "eq", "value": "PAYMENTS"}]

    def read(sql, params):
        assert params["project_id"] == str(pid)
        assert params["cap"] == 9 and params["scope_service_0"] == "payments"
        assert "payments" not in sql and "input.value" not in params["keys"]
        assert "max_bytes_to_read" in sql and "max_result_rows" in sql
        return [
            {
                "observed_at": START,
                "failed": 1,
                "strings": {"git.sha": SHA, "raw": "secret"},
            }
        ]

    monkeypatch.setattr(deployment_sample.events, "connected_rows", read)
    assert deployment_sample.sample(
        SimpleNamespace(pk=pid), START, END, filters, 9
    ) == [{"time": START, "failed": True, "attrs": {"code_sha": SHA}}]


@pytest.mark.integration
def test_native_span_versions():
    from conftest import _ch_test_native_client, _ch_test_owned_database
    from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements

    pid = str(uuid4())
    ddl = (
        Path(__file__).parents[1]
        / "services"
        / "clickhouse"
        / "v2"
        / "schema"
        / "002_spans_v2.sql"
    )
    with (
        _ch_test_owned_database("test_topic_deploy_") as db,
        _ch_test_native_client(database=db) as ch,
    ):
        for sql in split_statements(ddl.read_text()):
            ch.execute(sql)
        ch.execute("ALTER TABLE spans REMOVE TTL")
        ch.execute("SYSTEM STOP MERGES spans")

        def insert(
            key, version=1, *, project=pid, deleted=0, selected="yes", stamp=START
        ):
            ch.execute(
                """INSERT INTO spans
                (project_id, observation_type, start_time, trace_id, id, name, status,
                 attrs_string, attrs_number, resource_attrs, _version, is_deleted)
                SELECT toUUID(%(p)s), 'tool', toDateTime64(%(time)s,6,'UTC'),
                    'abc', %(key)s, 'search', 'ERROR',
                    map('tenant', %(selected)s, 'input.value', 'private'),
                    map('tool.version', toFloat64(%(version)s)),
                    CAST(%(resource)s,'JSON'), %(version)s, %(deleted)s""",
                {
                    "p": project,
                    "key": key,
                    "version": version,
                    "selected": selected,
                    "resource": '{"git.commit.sha":"'
                    + SHA
                    + '","service.version":"rev5"}',
                    "time": stamp.strftime("%Y-%m-%d %H:%M:%S.%f"),
                    "deleted": deleted,
                },
            )

        insert("live")
        insert("live", 2)
        insert("gone")
        insert("gone", 2, deleted=1)
        insert("moved")
        insert("moved", 2, selected="no")
        insert("other", project=str(uuid4()))
        insert("early", stamp=START - timedelta(microseconds=1))
        insert("late", stamp=END)
        sql, params = dims.deployment_query(
            pid,
            START,
            END,
            30,
            filters=[{"key": "attr:tenant", "op": "eq", "value": "YES"}],
            trace_ids=["abc"],
        )
        rows, cols = ch.execute(sql, params, with_column_types=True)
        assert len(rows) == 1
        row = dict(zip([c[0] for c in cols], rows[0], strict=True))
        assert row["failed"] and "private" not in str(row)
        assert dims.span_dimensions(row) == {
            "code_sha": SHA,
            "service_version": "rev5",
            "tool_version": "2",
            "tool_name": "search",
        }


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
@pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_eval_sample_versions_and_trace_scope(monkeypatch, settings, output, table):
    settings.CH25_EVAL_LOGGER_TABLE = table
    pid, cid = uuid4(), str(uuid4())
    metric = {"type": "eval_metric", "output": output, "id": cid}
    monkeypatch.setattr(deployment_sample.eval_lane, "_configs", lambda p, c: {cid: {}})
    monkeypatch.setattr(
        deployment_sample.eval_lane, "_has_hash_column", lambda *a: True
    )

    def read(sql, params):
        assert params["config_id"] == cid and params["cap"] == 11 and cid not in sql
        assert sql.index("LIMIT 1 BY id") < sql.index(
            f"WHERE row_live AND {EVAL_COUNTED[output]}"
        )
        assert ("_peerdb_is_deleted" in sql) == (table == "tracer_eval_logger")
        assert (
            "output_bool IS NOT NULL"
            if output == "PASS_FAIL"
            else "isFinite(output_float)"
        ) in sql
        return [
            {
                "observed_at": START,
                "trace_key": "abc",
                "definition_hash": "eval-v2",
                "failed": 1,
            },
            {
                "observed_at": START,
                "trace_key": None,
                "definition_hash": None,
                "failed": 0,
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
            {"trace_key": f"t{i:03d}", "observed_at": START, "failed": i % 2}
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


@pytest.mark.integration
@pytest.mark.parametrize("v2", [True, False])
def test_native_eval_definition(monkeypatch, settings, v2):
    """Both eval logger schemas must ignore superseded and incomplete answers."""
    from conftest import _ch_test_native_client, _ch_test_owned_database

    table = "tracer_eval_logger_v2" if v2 else "tracer_eval_logger"
    settings.CH25_EVAL_LOGGER_TABLE = table
    monkeypatch.setattr(
        deployment_sample.eval_lane, "_has_hash_column", lambda *a: not v2
    )
    schema = (
        "is_deleted UInt8, _version UInt64"
        if v2
        else "deleted UInt8 DEFAULT 0, _peerdb_is_deleted UInt8, _peerdb_version UInt64, "
        "config_hash String DEFAULT 'h4', status String DEFAULT 'completed'"
    )
    config = uuid4()
    with (
        _ch_test_owned_database("test_topics_eval_") as db,
        _ch_test_native_client(database=db) as ch,
    ):
        ch.execute(
            f"CREATE TABLE {table} (id UInt64, custom_eval_config_id UUID, "
            "trace_id Nullable(UUID), created_at DateTime64(6, 'UTC'), "
            "output_float Nullable(Float64), output_bool Nullable(UInt8), "
            f"output_str Nullable(String), error UInt8, {schema}) ENGINE = MergeTree ORDER BY (custom_eval_config_id,created_at,id)"
        )
        dead, version = (
            ("is_deleted", "_version")
            if v2
            else ("_peerdb_is_deleted", "_peerdb_version")
        )

        def answer(key, rev=1, *, gone=0, failed=0, error=0, cid=config, time=START):
            return (
                key,
                cid,
                uuid4(),
                time,
                0.8 if not failed else 0.1,
                1 - failed,
                error,
                gone,
                rev,
            )

        ch.execute(
            f"INSERT INTO {table} (id,custom_eval_config_id,trace_id,created_at,"
            f"output_float,output_bool,error,{dead},{version}) VALUES",
            [
                answer(1),
                answer(1, 2, failed=1),
                answer(2),
                answer(2, 2, gone=1),
                answer(3),
                answer(3, 2, error=1),
                answer(4, cid=uuid4()),
                answer(5, time=END),
            ],
        )
        for output in ("PASS_FAIL", "SCORE"):
            sql, params = deployment_sample._eval_query(
                {"id": str(config), "output": output}, START, END, 5
            )
            rows = ch.execute(sql, params)
            assert len(rows) == 1
            assert rows[0][2] == (1 if output == "PASS_FAIL" else None)
            assert rows[0][3] == ("" if v2 else "h4")
