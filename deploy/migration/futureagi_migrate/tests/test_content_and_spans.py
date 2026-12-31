import hashlib
import json

import pytest

from futureagi_migrate.adapters import ClickHouseSource, Credentials, base_url, sql_text
from futureagi_migrate.content import ContentError, with_full_content
from futureagi_migrate.engine import Table, make_plan
from futureagi_migrate.live_verify import source_span, target_span
from futureagi_migrate.rows import SPAN_COLUMNS, coerced, epoch_ns, event_list, legacy_span_row, tag_list
from futureagi_migrate.tables import spec_for

SPAN = {"project_id": "p", "trace_id": "t", "id": "a1", "start_time": "2026-12-01 10:00:00.123456", "_version": 5}


def pointer(text, parts, **fields):
    side = {"g": parts, "r": "m" * (len(parts) - 1), "x": hashlib.sha256(text.encode()).digest()[:16].hex()}
    return {**SPAN, "input": "pre", "payload_encoding": "items_v1", "item_scope_id": "s", "payload_envelope": json.dumps({"v": 2, "in": side}),
            "input_item_hashes": ["h1", "p:h2"][: len(parts) - 1], "output_item_hashes": [], "tool_def_hashes": [], **fields}


def items(project, refs):
    return {k: v for k, v in {("s", "h1"): "ONE", ("__project__", "h2"): "TWO"}.items() if k in refs}


def test_preview_and_items_are_one_text_again():
    [row] = with_full_content([pointer("[ONE,TWO]", ["[", ",", "]"])], items)
    assert row["input"] == "[ONE,TWO]" and not {"payload_encoding", "payload_envelope", "input_item_hashes"} & set(row)


@pytest.mark.parametrize("row", [
    pointer("[ONE,TWX]", ["[", ",", "]"]),
    pointer("[ONE]", ["[", "]"], input_item_hashes=["gone"]),
    pointer("[ONE]", ["[", "]"], input_item_hashes=["h1", "h1"]),
    pointer("[ONE]", ["[", "]"], payload_encoding="pointer"),
    pointer("[ONE]", ["[", "]"], payload_envelope='{"v": 3}'),
    pointer("[ONE]", ["[", "]"], payload_encoding="inline"),
])
def test_a_preview_never_passes_for_the_content(row):
    with pytest.raises(ContentError, match="a1"):
        with_full_content([row], items)


def test_a_customers_attribute_with_the_name_of_a_mark_is_kept():
    extra = '{"__fi_promoted_input_key": "my own"}'
    [row] = with_full_content([{**SPAN, "input": "x", "attributes_extra": extra}], items)
    assert row["attributes_extra"] == extra


def test_a_span_the_target_would_change_or_drop_is_refused():
    assert legacy_span_row(SPAN)["status"] == "UNSET"
    for bad in ({"id": "0" * 16}, {"brand_new_column": 1}, {"start_time": ""}, {"tags": "123"}, {"tags": "{"}, {"span_events": "[1]"}, {"span_events": '{"a": 1}'}, {"metadata": "{"}):
        with pytest.raises(ValueError):
            legacy_span_row({**SPAN, **bad})


def test_wrapped_and_dict_tags_and_numeric_event_timestamps_convert_and_verify():
    wrapped = legacy_span_row({
        **SPAN,
        "tags": '{"values": ["env:prod", {"name": "tier:gold"}, "", null, 3, {"name": ""}]}',
        "span_events": json.dumps([
            {"name": "ns", "timestamp": 1_796_119_200_123_456_789},
            {"name": "us", "timestamp": 1_796_119_200_123_456},
            {"name": "ms", "timestamp": 1_796_119_200_123},
            {"name": "sec", "timestamp": 1_796_119_200},
            {"name": "fsec", "timestamp": 1_796_000_000.5},
            {"name": "time_key", "time": 1_796_119_200_123_456_789},
            {"name": "str_ns", "timestamp": "1796119200123456789"},
            {"name": "zero", "timestamp": 0},
        ]),
    })
    assert wrapped["tags"] == ["env:prod", "tier:gold", "3"]
    assert wrapped["attrs_string"]["fi.tags"] == '["env:prod","tier:gold","3"]'
    assert "fi.legacy" not in json.loads(wrapped["attributes_extra"])
    assert [ev["timestamp_ns"] for ev in wrapped["events"]] == [
        1_796_119_200_123_456_789,
        1_796_119_200_123_456_000,
        1_796_119_200_123_000_000,
        1_796_119_200_000_000_000,
        1_796_000_000_500_000_000,
        1_796_119_200_123_456_789,
        1_796_119_200_123_456_789,
        0,
    ]

    odd = legacy_span_row({**SPAN, "tags": '{"a": 1}'})
    assert odd["tags"] == [] and odd["attrs_string"]["fi.tags"] == "[]"
    assert json.loads(odd["attributes_extra"])["fi.legacy"] == {"tags": {"a": 1}}

    empty_obj = legacy_span_row({**SPAN, "tags": "{}"})
    assert empty_obj["tags"] == [] and "fi.legacy" not in json.loads(empty_obj["attributes_extra"])

    extra_keys = legacy_span_row({**SPAN, "tags": '{"values": ["a"], "extra": 1}'})
    assert extra_keys["tags"] == ["a"]
    assert json.loads(extra_keys["attributes_extra"])["fi.legacy"] == {"tags": {"values": ["a"], "extra": 1}}

    # Verify source_span and target_span agree on wrapped tags, unexpected dicts and numeric events.
    raw = {
        **SPAN,
        "tags": '{"values": ["env:prod", {"name": "tier:gold"}, "", 3]}',
        "span_events": '[{"name": "ns", "timestamp": 1796119200123456789}]',
    }
    stored = {
        "project_id": "p", "trace_id": "t", "span_id": "a1", "start_ns": "1796119200123456000", "end_ns": "0",
        "observation_type": "unknown", "status": "UNSET", "cost_usd": 0.0, "attributes": {"project_id": "p"},
        "attributes_extra": "{}", "metadata": "{}", "resource_attrs": "{}", "_version": "5",
        "tags": ["env:prod", "tier:gold", "3"],
        "events": [{"name": "ns", "timestamp_ns": 1_796_119_200_123_456_789, "attributes": {}}],
    }
    assert source_span(raw) == target_span(stored, (), has_end=False)
    assert source_span({**raw, "tags": '{"a": 1}'}) == target_span({**stored, "tags": [], "attributes_extra": '{"fi.legacy":{"tags":{"a":1}}}'}, (), has_end=False)
    assert source_span(raw) != target_span({**stored, "events": [{"name": "ns", "timestamp_ns": 0, "attributes": {}}]}, (), has_end=False)

    for bad_ts in (True, False, float("nan"), float("inf"), float("-inf"), -1, 42, 10**20, 1 << 63):
        with pytest.raises(ValueError):
            event_list([{"name": "e", "timestamp": bad_ts}])
    for bad_ns in (True, False, -1, 1 << 63, float("inf")):
        with pytest.raises(ValueError):
            event_list([{"name": "e", "timestamp_ns": bad_ns}])


def test_resource_metadata_fallback_and_canonical_status_match_trajectdb():
    # Empty metadata column + resource_attrs['metadata'] JSON text
    raw = {**SPAN, "status": "ok", "metadata": {}, "resource_attrs": {"service": {"name": "svc"}, "metadata": '{"tier": "eu"}'}}
    converted = legacy_span_row(raw)
    assert converted["status"] == "OK"
    assert "metadata" not in converted
    assert json.loads(converted["resource_attrs"]) == {"service.name": "svc", "metadata": '{"tier": "eu"}'}
    stored = {
        "project_id": "p", "trace_id": "t", "span_id": "a1", "start_ns": "1796119200123456000", "end_ns": "0",
        "observation_type": "unknown", "status": "OK", "cost_usd": 0.0, "attributes": {"project_id": "p"},
        "attributes_extra": "{}", "metadata": '{"tier": "eu"}', "resource_attrs": '{"service.name": "svc", "metadata": "{\\"tier\\": \\"eu\\"}"}',
        "_version": "5", "tags": [], "events": [],
    }
    assert source_span(raw) == target_span(stored, (), has_end=False)

    # Non-empty metadata column + resource_attrs['metadata'] merge consistently
    merged_raw = {**SPAN, "status": "error", "metadata": {"plan": "pro"}, "resource_attrs": {"service": {"name": "svc"}, "metadata": '{"seat": 4}'}}
    merged_converted = legacy_span_row(merged_raw)
    assert merged_converted["status"] == "ERROR"
    assert json.loads(merged_converted["metadata"]) == {"seat": 4, "plan": "pro"}
    assert json.loads(merged_converted["resource_attrs"]) == {"service.name": "svc"}
    merged_stored = {
        **stored, "status": "ERROR", "metadata": '{"seat": 4, "plan": "pro"}', "resource_attrs": '{"service.name": "svc"}',
    }
    assert source_span(merged_raw) == target_span(merged_stored, (), has_end=False)

    # Status normalization covers ok/error/unset/failed/empty
    assert legacy_span_row({**SPAN, "status": "unset"})["status"] == "UNSET"
    assert legacy_span_row({**SPAN, "status": "failed"})["status"] == "ERROR"
    assert source_span({**SPAN, "status": "ok"})["status"] == "OK"
    assert source_span({**SPAN, "status": "error"})["status"] == "ERROR"
    assert source_span({**SPAN, "status": "unset"})["status"] == "UNSET"


def test_otel_anyvalue_tags_unwrap_consistently_in_rows_and_verify():
    raw_tags = json.dumps({
        "values": [
            {"string_value": "prod"},
            {"stringValue": "eu"},
            {"int_value": 42},
            {"intValue": "7"},
            {"double_value": 1.5},
            {"doubleValue": 2.25},
            {"bool_value": True},
            {"boolValue": False},
            {"name": "vip"},
            {"string_value": ""},
            {"string_value": None},
            {"string_value": "keep_multi", "extra": 1},
        ]
    })
    expected = ["prod", "eu", "42", "7", "1.5", "2.25", "true", "false", "vip", '{"string_value": "keep_multi", "extra": 1}']
    assert tag_list(raw_tags) == expected
    converted = legacy_span_row({**SPAN, "tags": raw_tags})
    assert converted["tags"] == expected
    assert converted["attrs_string"]["fi.tags"] == json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
    assert "fi.legacy" not in json.loads(converted["attributes_extra"])

    stored = {
        "project_id": "p", "trace_id": "t", "span_id": "a1", "start_ns": "1796119200123456000", "end_ns": "0",
        "observation_type": "unknown", "status": "UNSET", "cost_usd": 0.0, "attributes": {"project_id": "p"},
        "attributes_extra": "{}", "metadata": "{}", "resource_attrs": "{}", "_version": "5",
        "tags": expected, "events": [],
    }
    assert source_span({**SPAN, "tags": raw_tags}) == target_span(stored, (), has_end=False)
    assert source_span({**SPAN, "tags": raw_tags}) != target_span({**stored, "tags": ["prod"]}, (), has_end=False)


def test_what_the_two_stores_say_of_one_span_is_the_same_only_if_it_is():
    raw = {**SPAN, "attrs_number": {"n": 1}, "attrs_bool": {"b": 1}, "attributes_extra": '{"x": [1]}', "cost": 0.1}
    stored = {"project_id": "p", "trace_id": "t", "span_id": "a1", "start_ns": "1796119200123456000", "end_ns": "0", "observation_type": "unknown", "status": "UNSET",
              "cost_usd": 0.1, "attributes": {"n": 1, "b": True, "project_id": "p"}, "attributes_extra": '{"x": [1]}', "metadata": "{}", "resource_attrs": "{}", "_version": "5"}
    assert source_span(raw) == target_span(stored, (), has_end=False)
    for change in ({"cost_usd": 0.2}, {"attributes": {"n": 2, "b": True}}, {"attributes": {"n": 1}}, {"attributes": {"n": "1", "b": True}}, {"input": "x"}, {"start_ns": "1796119200123457000"}):
        assert source_span(raw) != target_span({**stored, **change}, (), has_end=False), change


def test_a_number_column_never_gets_text():
    assert coerced("2026-12-01 00:00:00.000001", "UInt64") == 1796083200000001000
    assert coerced("5", "Int64") == 5 and coerced(True, "UInt8") == 1 and coerced(None, "String") == "" and coerced(None, "Nullable(String)") is None
    for value, kind in (("soon", "UInt64"), ("soon", "DateTime64(6, 'UTC')"), ('{"a":1}', "Array(String)")):
        with pytest.raises(ValueError):
            coerced(value, kind)
    assert epoch_ns("2026-12-01T00:00:00Z") == 1796083200000000000 and epoch_ns(None) == 0
    assert tag_list('["a", {"name": "b"}, "", 3]') == ["a", "b", "3"]
    assert event_list('[{"name": "e", "time_unix_nano": "7", "severity": "high"}]') == [{"name": "e", "timestamp_ns": 7, "attributes": {"severity": "high"}}]


def test_credentials_are_never_in_a_url_or_a_text(tmp_path):
    for url in ("http://user:pw@host", "http://host/?password=x", "ftp://host", "host:8123"):
        with pytest.raises(ValueError) as refused:
            base_url(url, "--source-url")
        assert "pw" not in str(refused.value)
    secret = Credentials(source_password="pw-1", target_api_key="key-1")
    assert "pw-1" not in repr(secret) and "key-1" not in repr(secret)
    assert "pw-1" not in repr(vars(ClickHouseSource("http://h", secret)).get("url"))
    path = tmp_path / "credentials.json"
    path.write_text('{"source_password": "a"}')
    path.chmod(0o644)
    with pytest.raises(ValueError):
        Credentials.load(path)
    path.chmod(0o600)
    assert Credentials.load(path).source_password == "a"
    assert sql_text("a'b\\c\n") == "'a\\'b\\\\c\\n'"


def table(name, /, rows=1, engine="ReplacingMergeTree", key=("id",), **columns):
    return Table(name, engine, rows, 0, key, columns or {"id": "String"})


def test_a_plan_names_every_table():
    spans = table("spans", **dict.fromkeys(SPAN_COLUMNS, "String"))
    target = {"spans": spans, "saved_tags": table("saved_tags", project_id="String", tags="String"), "curated_traces": table("curated_traces", engine="View")}
    source = {
        "spans": spans, "saved_tags": table("saved_tags", project_id="UUID", colour="String"), "traces": table("traces"), "unheard_of": table("unheard_of"),
        "empty_and_unheard_of": table("empty_and_unheard_of", rows=0), "end_users": table("end_users"), "tracer_eval_logger": table("tracer_eval_logger"),
        "spans_hourly_rollup": table("spans_hourly_rollup"), "metric_unit_state": table("metric_unit_state", total="AggregateFunction(sum, Int64)"),
    }
    plan = make_plan(source, {**target, "metric_unit_state": table("metric_unit_state")})
    assert [spec.source for spec in plan.copied] == ["spans"]
    *problems, guidance = plan.problems
    assert {p.split(":")[0] for p in problems} == {"saved_tags", "traces", "unheard_of", "end_users", "metric_unit_state"}
    assert guidance.startswith("--skip-rebuildable-derived-metrics") and "metric_unit_state" in guidance
    assert plan.postgres == {"tracer_eval_logger": 1} and set(plan.not_copied) == {"spans_hourly_rollup"}
    assert "no spans table" in make_plan({}, target).problems[0]
    assert "cannot name spans" in str(make_plan(source, target, ["spans"]).problems)
    assert "no source table: typo" in str(make_plan(source, target, ["typo"]).problems)


def test_legacy_dimensions_go_where_the_application_reads():
    assert {name: spec_for(name).target for name in ("traces", "end_users", "trace_sessions")} == {
        "traces": "curated_traces", "end_users": "curated_end_users", "trace_sessions": "curated_trace_sessions",
    }
    for name in ("tracer_eval_logger_v2", "trajectory_items", "spans_per_session", "backfill_checkpoints"):
        assert spec_for(name) is None
