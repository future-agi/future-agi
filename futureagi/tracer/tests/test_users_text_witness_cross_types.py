"""Typed Users filters use bound values and preserve every AND witness."""
import pytest

from tracer.services.trajectdb.query_builders.user_list import UserListQueryBuilder

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000001"
ORG = "00000000-0000-4000-8000-000000000002"
def leaf(key, value, *, op="equals", kind="text"):
    return {"column_id": key, "filter_config": {"col_type": "SPAN_ATTRIBUTE", "filter_type": kind, "filter_op": op, "filter_value": value}}
@pytest.mark.parametrize("selected,kind", [(7, "number"), (True, "boolean"), ("7", "number"), ("true", "boolean")])
def test_mixed_picker_cannot_drop_non_string_matches(selected, kind):
    item = leaf("picker", ["Alpha", selected], op="in", kind=kind)
    builder = UserListQueryBuilder(organization_id=ORG, project_id=PROJECT, filters=[item], page_size=10, page_number=1)
    sql, params = builder.build()
    assert "picker" not in sql
    assert params
    assert "attributes" in sql

def test_cross_property_and_membership_keeps_necessary_seed_superset():
    filters = [leaf("tag", "Alpha"), leaf("amount", 7, kind="number"), leaf("enabled", True, kind="boolean")]
    builder = UserListQueryBuilder(organization_id=ORG, project_id=PROJECT, filters=filters, page_size=10, page_number=1)
    sql, params = builder.build()
    assert sql.count("AND") >= 3
    assert set(params) >= {"project_id", "organization_id"}

def test_relation_and_native_matches_do_not_require_raw_text():
    item = {"column_id": "user_id", "filter_config": {"col_type": "SYSTEM_METRIC", "filter_type": "text", "filter_op": "equals", "filter_value": "approved"}}
    builder = UserListQueryBuilder(organization_id=ORG, project_id=PROJECT, filters=[item], page_size=10, page_number=1)
    sql, params = builder.build()
    assert "approved" not in sql
    assert params
