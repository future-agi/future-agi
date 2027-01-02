import json

import pytest

from futureagi_migrate.routing import route_for, route_rows
from futureagi_migrate.rows import RESERVED_SPAN_ATTRIBUTES, protect_span_row
from futureagi_migrate.vector_etl import normalize_vector

SPAN = {"project_id": "mine", "trace_id": "t", "span_id": "s", "_version": 7, "is_deleted": 0}
NAMES = ("project_id", "org_id", "workspace_id", "tenant_id", "ingested_at_ns", "is_deleted", "_version", "PROJECT_ID", "id")


@pytest.mark.parametrize("column", ["attributes", "attrs_string", "attributes_extra", "resource_attrs"])
@pytest.mark.parametrize("as_text", [False, True])
def test_a_reserved_name_is_kept_under_another(column, as_text):
    sent = {name: "evil" for name in NAMES} | {"customer_id": "00123456", "Customer_ID": "00123456", "region": "eu"}
    if as_text and column in ("attributes", "attrs_string"):
        pytest.skip("a map, never a text")
    row = protect_span_row({**SPAN, column: json.dumps(sent) if as_text else sent})
    stored = json.loads(row[column]) if as_text else row[column]
    assert stored["region"] == "eu"
    assert stored["customer_id"] == "00123456"
    assert stored["Customer_ID"] == "00123456"
    assert "attr.customer_id" not in stored and "attr.Customer_ID" not in stored
    assert "customer_id" not in RESERVED_SPAN_ATTRIBUTES
    assert all(stored[f"attr.{name}"] == "evil" for name in NAMES)
    assert "evil" not in [v for k, v in stored.items() if k.lower() in RESERVED_SPAN_ATTRIBUTES]
    assert (row["project_id"], row["_version"], row["is_deleted"]) == ("mine", 7, 0)


def test_what_decides_a_row_is_always_there():
    row = protect_span_row({"project_id": "mine", "trace_id": "t", "span_id": "s"})
    assert (row["is_deleted"], row["_version"], row["ingested_at_ns"], row["id"]) == (0, 0, 0, "s")
    for missing in ({"project_id": ""}, {"project_id": None}):
        with pytest.raises(ValueError):
            protect_span_row({**SPAN, **missing})


def test_a_trace_goes_to_its_own_table():
    assert (route_for("traces").target, route_for("traces").mechanism) == ("curated_traces", "coordinator-http")
    legacy = {"id": "t", "project_id": "p", "session_id": "s", "name": None, "tags": '["a"]', "metadata": {"k": 1}, "created_at": "2026-12-01 00:00:00.000000", "_version": 9, "is_deleted": 1}
    target, rows = route_rows("traces", [legacy])
    [row] = rows
    assert target == "curated_traces"
    assert (row["trace_id"], row["trace_session_id"], row["version"], row["is_deleted"]) == ("t", "s", 9, 1)
    assert (row["name"], row["tags"], row["metadata"]) == ("", '["a"]', '{"k": 1}')
    with pytest.raises(ValueError):
        list(route_rows("traces", [{"id": "t"}])[1])
    with pytest.raises(ValueError):
        route_rows("schema_versions", [])


def test_vector_metadata_gives_the_tenant_but_never_the_project():
    nested = {"key": ["organization_id", "project_id", "is_deleted", "_version", "kind"], "value": ["o", "evil", "1", "9", "x"]}
    row = normalize_vector({"id": "a", "vector": [1.0], "metadata": nested})
    assert (row["organization_id"], row["kind"]) == ("o", "x")
    assert not {"project_id", "is_deleted", "_version"} & set(row)
    assert json.loads(row["metadata_json"])["project_id"] == "evil"


def test_migrated_spans_stamp_root_and_tag_marks_and_rename_spoofed_ones():
    root = protect_span_row({
        **SPAN,
        "parent_span_id": "0000000000000000",
        "tags": ["prod", "vip"],
        "attrs_string": {"fi.is_root": "0", "fi.tags": '["spoof"]', "region": "us"},
    })
    assert root["attrs_string"]["fi.is_root"] == "1"
    assert root["attrs_string"]["fi.tags"] == '["prod","vip"]'
    assert root["attrs_string"]["attr.fi.is_root"] == "0"
    assert root["attrs_string"]["attr.fi.tags"] == '["spoof"]'
    assert root["attrs_string"]["region"] == "us"

    child = protect_span_row({**SPAN, "parent_span_id": "parent123", "tags": []})
    assert child["attrs_string"]["fi.is_root"] == "0"
    assert child["attrs_string"]["fi.tags"] == "[]"

    wrapped = protect_span_row({**SPAN, "parent_span_id": "", "tags": '{"values": ["prod", {"name": "vip"}, ""]}'})
    assert wrapped["attrs_string"]["fi.tags"] == '["prod","vip"]'

    unexpected = protect_span_row({**SPAN, "parent_span_id": "", "tags": '{"other": 1}'})
    assert unexpected["attrs_string"]["fi.tags"] == "[]"


def test_fast_json_orjson_and_stdlib_fallback_parity(monkeypatch):
    from futureagi_migrate import rows as rows_mod
    from futureagi_migrate.adapters import encoded

    assert rows_mod.HAS_ORJSON is True
    raw_span = {
        "project_id": "11111111-1111-4111-8111-111111111111",
        "trace_id": "00000000-0000-4000-8000-000000000001",
        "id": "0000000000000001",
        "parent_span_id": "0000000000000000",
        "name": 'step "1"\nünï',
        "observation_type": "llm",
        "service_name": "svc",
        "start_time": "2026-12-01 10:00:00.123456",
        "end_time": "2026-12-01 10:00:01.654321",
        "latency_ms": 1531,
        "status": "ok",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 20,
        "cost": 0.125,
        "attrs_string": {"region": "eu", "project_id": "spoof", "metadata": '{"seat": 4}'},
        "attrs_number": {"score": 1.5, "bad": "nan"},
        "attrs_bool": {"cached": 1},
        "attributes_extra": '{"deep": {"list": [1, 2.5, "ünï"]}, "is_deleted": 1}',
        "resource_attrs": {"service": {"name": "svc"}, "org_id": "evil"},
        "metadata": {"plan": "pro"},
        "tags": '{"values": [{"string_value": "prod"}, {"int_value": 7}]}',
        "span_events": '[{"name": "ev", "timestamp": 1796119200123456789, "attributes": {"k": "v"}}]',
        "input": 'hello "world"',
        "output": "ok",
        "created_at": "2026-12-01 10:00:00.000000",
        "updated_at": "2026-12-01 10:00:01.000000",
        "is_deleted": 0,
        "_version": 1_798_000_000_000_000_001,
    }

    def run_all():
        shaped, extra = rows_mod.legacy_span_parts(raw_span)
        assert shaped == rows_mod.legacy_span_row(raw_span)
        shard_direct = rows_mod.shard_span_row(shaped, extra=extra)
        shard_reparse = rows_mod.shard_span_row(shaped)
        assert shard_direct == shard_reparse
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError):
                encoded({"x": bad_val})
            with pytest.raises(ValueError):
                encoded({"nested": [1, {"y": bad_val}]})
        with pytest.raises(ValueError):
            encoded({"bad_utf8": "\ud800"})
        big = encoded({"big": 1 << 70})
        assert rows_mod.json_loads(big) == {"big": 1 << 70}
        return rows_mod.json_loads(encoded(shard_direct))

    with_orjson = run_all()
    monkeypatch.setattr(rows_mod, "_orjson", None)
    with_stdlib = run_all()
    assert with_orjson == with_stdlib


def test_single_pass_span_conversion_avoids_redundant_json_roundtrips(monkeypatch):
    from futureagi_migrate import rows as rows_mod

    loads_calls = []
    dumps_calls = []
    real_loads = rows_mod.json_loads
    real_dumps = rows_mod.json_dumps

    def counted_loads(raw):
        loads_calls.append(raw)
        return real_loads(raw)

    def counted_dumps(value, **kw):
        dumps_calls.append(value)
        return real_dumps(value, **kw)

    monkeypatch.setattr(rows_mod, "json_loads", counted_loads)
    monkeypatch.setattr(rows_mod, "json_dumps", counted_dumps)

    raw_extra = '{"deep": {"items": [1, 2, 3]}, "scalar": "keep"}'
    raw_resource = '{"service.name": "svc", "host": "h1"}'
    raw_metadata = '{"plan": "pro"}'
    raw = {
        "project_id": "11111111-1111-4111-8111-111111111111",
        "trace_id": "00000000-0000-4000-8000-000000000001",
        "id": "0000000000000001",
        "start_time": "2026-12-01 10:00:00.123456",
        "end_time": "2026-12-01 10:00:01.000000",
        "attributes_extra": raw_extra,
        "resource_attrs": raw_resource,
        "metadata": raw_metadata,
        "tags": "[]",
        "span_events": "[]",
        "_version": 5,
    }
    shaped, extra = rows_mod.legacy_span_parts(raw)
    shard = rows_mod.shard_span_row(shaped, extra=extra)
    # Unchanged strings are reused verbatim without re-serialization, and extra is parsed only once.
    assert shaped["attributes_extra"] is raw_extra
    assert shaped["resource_attrs"] is raw_resource
    assert shaped["metadata"] is raw_metadata
    assert shard["attrs_string"]["scalar"] == "keep"
    assert loads_calls.count(raw_extra) == 1
    assert loads_calls.count(raw_resource) == 1
    assert loads_calls.count(raw_metadata) == 1
    assert dumps_calls == []


def test_adapter_classifies_transient_midstream_errors_and_undecodable():
    from futureagi_migrate.adapters import AdapterError, ClickHouseSource, Undecodable
    from futureagi_migrate.tests.mock_clickhouse import NOT_UTF8, MockClickHouse

    mock = MockClickHouse()
    try:
        mock.create("t", {"id": "String", "body": "String"}, engine="MergeTree", key="id")
        mock.insert("t", {"id": "1", "body": "a"}, {"id": "2", "body": f"bad {NOT_UTF8}"}, {"id": "3", "body": "c"})
        source = ClickHouseSource(mock.url, retries=0, sleep=lambda _: None)

        # Undecodable UTF-8 rows must remain Undecodable (not broken stream) with orjson active.
        got = list(source.query("SELECT id, body FROM t", tolerant=True))
        assert [r["id"] for r in got] == ["1", "2", "3"]
        assert isinstance(got[1], Undecodable) and not isinstance(got[0], Undecodable)

        # Mid-stream ClickHouse NetException (Code: 209) -> transient=True.
        mock.drop_mid_stream = "FROM t"
        mock.drop_mid_stream_count = 1
        mock.drop_mid_stream_mode = "net_exception"
        with pytest.raises(AdapterError) as exc_net:
            list(source.query("SELECT id, body FROM t", tolerant=True))
        assert exc_net.value.transient is True and "Code: 209" in exc_net.value.detail

        # Truncated JSON line without trailing newline -> transient=True.
        mock.drop_mid_stream = "FROM t"
        mock.drop_mid_stream_count = 1
        mock.drop_mid_stream_mode = "truncated"
        with pytest.raises(AdapterError) as exc_trunc:
            list(source.query("SELECT id, body FROM t", tolerant=True))
        assert exc_trunc.value.transient is True

        # Code: 241 Memory limit exceeded -> NOT transient (too_heavy=True).
        mock.break_next = "FROM t"
        with pytest.raises(AdapterError) as exc_oom:
            list(source.query("SELECT id, body FROM t", tolerant=True))
        assert exc_oom.value.transient is False and exc_oom.value.too_heavy is True
    finally:
        mock.close()


def test_orjson_falls_back_to_stdlib_for_lone_surrogates_and_unquoted_nan_in_http_stream():
    """Valid-UTF-8 JSON lines with lone UTF-16 surrogates (\\ud800) or unquoted NaN/Infinity
    must decode via stdlib fallback so only the bad row is quarantined instead of aborting the stream."""
    import math
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from futureagi_migrate import rows as rows_mod
    from futureagi_migrate.adapters import ClickHouseSource, Loader, Undecodable

    assert rows_mod.HAS_ORJSON is True
    body = (
        b'{"id":"1","body":"good","score":1.5}\n'
        b'{"id":"2","body":"bad\\ud800","score":2.0}\n'
        b'{"id":"3","body":"nanrow","score":NaN}\n'
        b'{"id":"4","body":"infrow","score":Infinity}\n'
        b'{"id":"5","body":"raw\xff\xfe","score":0.0}\n'
        b'{"id":"6","body":"after","score":3.0}\n'
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        source = ClickHouseSource(f"http://127.0.0.1:{server.server_port}", retries=0, sleep=lambda _: None)
        got = list(source.query("SELECT id, body, score FROM t", tolerant=True))
        assert [r["id"] for r in got] == ["1", "2", "3", "4", "5", "6"]
        assert got[1]["body"] == "bad\ud800"
        assert math.isnan(got[2]["score"]) and math.isinf(got[3]["score"])
        assert isinstance(got[4], Undecodable) and not isinstance(got[1], Undecodable)

        # Loader quarantines ONLY the surrogate / NaN / Inf rows and stores the good rows cleanly.
        stored: list[bytes] = []
        refused: list[str] = []

        class StubTarget:
            def insert(self, table, lines):
                stored.extend(lines)
                return len(lines)

        loader = Loader(StubTarget(), "t", 10, refused=lambda origin, exc: refused.append(origin["id"]))
        for row in got:
            if isinstance(row, Undecodable):
                refused.append(row["id"])
            else:
                loader.add(row, row)
        loader.flush()
        assert refused == ["2", "3", "4", "5"]
        assert [rows_mod.json_loads(line)["id"] for line in stored] == ["1", "6"]
    finally:
        server.shutdown()
        server.server_close()
