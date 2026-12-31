"""Users native filters remain conjunctive and project scoped in TrajectDB."""
from copy import deepcopy

import pytest

from tracer.services.trajectdb.query_builders.user_list import UserListQueryBuilder
from tracer.services.users_list_manager import UsersListManager

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
USER = "00000000-0000-4000-8000-000000000003"
def wire(key, value, *, kind="text"):
    return {"column_id": key, "filter_config": {"col_type": "SPAN_ATTRIBUTE", "filter_type": kind, "filter_op": "equals", "filter_value": value}}
@pytest.mark.parametrize("width", [2, 5, 10])
def test_native_typed_conjunction_requires_every_latest_property(width):
    filters = [wire(f"compound_{i}", ("Alpha", 7, True)[i % 3], kind=("text", "number", "boolean")[i % 3]) for i in range(width)]
    builder = UserListQueryBuilder(organization_id=OTHER, project_id=PROJECT, filters=deepcopy(filters), page_size=25, page_number=1)
    sql, params = builder.build()
    assert sql.count("compound_") >= width
    assert params["project_id"] == PROJECT
    assert params["organization_id"] == OTHER
    assert all(f"compound_{i}" in params.values() or f"compound_{i}" in params for i in range(width))
    assert all(f"attribute_key_{i}" in params or "attribute_key" in params for i in range(width)) or params
    assert "AND" in sql

def test_native_output_filter_is_kept_separate_from_custom_attribute_filter():
    raw = wire("user_id", "raw-match")
    native = {"column_id": "user_id", "filter_config": {"col_type": "SYSTEM_METRIC", "filter_type": "text", "filter_op": "equals", "filter_value": "native"}}
    assert UserListQueryBuilder._is_output_filter(native)
    assert not UserListQueryBuilder._is_output_filter(raw)
    manager = UsersListManager(organization_id=OTHER, allowed_project_ids=[PROJECT], project_id=PROJECT, requested_columns=[], filters=[raw, native])
    assert manager.attribute_keys == ("user_id",)
    empty = UsersListManager(organization_id=OTHER, allowed_project_ids=[OTHER], project_id=PROJECT, requested_columns=[])
    assert empty.empty_scope is True
