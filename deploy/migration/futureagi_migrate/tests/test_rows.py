import json

import pytest

from futureagi_migrate.routing import route_for, route_rows
from futureagi_migrate.rows import RESERVED_SPAN_ATTRIBUTES, protect_span_row
from futureagi_migrate.vector_etl import normalize_vector

SPAN = {"project_id": "mine", "trace_id": "t", "span_id": "s", "_version": 7, "is_deleted": 0}
NAMES = ("project_id", "org_id", "ingested_at_ns", "is_deleted", "_version", "PROJECT_ID", "id")


@pytest.mark.parametrize("column", ["attributes", "attrs_string", "attributes_extra", "resource_attrs"])
@pytest.mark.parametrize("as_text", [False, True])
def test_a_reserved_name_is_kept_under_another(column, as_text):
    sent = {name: "evil" for name in NAMES} | {"region": "eu"}
    if as_text and column in ("attributes", "attrs_string"):
        pytest.skip("a map, never a text")
    row = protect_span_row({**SPAN, column: json.dumps(sent) if as_text else sent})
    stored = json.loads(row[column]) if as_text else row[column]
    assert stored["region"] == "eu"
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
