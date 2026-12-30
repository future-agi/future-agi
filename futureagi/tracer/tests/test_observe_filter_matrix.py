"""Offline filter qualification probes; deliberately NOT production qualification.

The adjacent inventory uses synthetic custom keys and evaluation IDs. Public
system/telemetry spellings remain to exercise alias and type collisions. Values
and witnesses are synthetic. Type-edge profiles supplement the fixture cases;
multi-key combinations are representative, not exhaustive.
SQL cases exercise serialization, binding, and builder composition, not a
ClickHouse interpreter. Users cases execute the real Python collector and
matcher over mocked latest-state responses. Known parity gaps are ordinary
failing assertions, not xfails. No databases, network, or production fixtures.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tracer.serializers.filters import (
    FilterListField,
    ObserveGraphDataRequestSerializer,
)
from tracer.serializers.project import ProjectUsersAggregateGraphDataRequestSerializer
from tracer.serializers.trace import (
    TraceObserveListQuerySerializer,
    UsersQuerySerializer,
)
from tracer.serializers.trace_session import (
    TraceSessionGraphDataRequestSerializer,
    TraceSessionListQuerySerializer,
)
from tracer.services.trajectdb.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilderV2
from tracer.services.filter_attestation import graph_execution_filters

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000002"
ORG = "00000000-0000-4000-8000-000000000003"
USER = "00000000-0000-4000-8000-000000000004"
SESSION = "00000000-0000-4000-8000-000000000005"
END = datetime(2026, 9, 5, 7, 0, 0, 123456)
DAYS = (7, 30, 365)


@dataclass(frozen=True)
class Profile:
    name: str
    kind: str
    operation: str
    expected: object
    matching: tuple
    nonmatching: tuple
    selected_types: tuple | None = None


# Independent witnesses/counterexamples: expected truth is not computed by
# copying the implementation. Each tuple denotes values on separate live spans.
PROFILES = (
    Profile(
        "short_text",
        "text",
        "in",
        ["matrix-company"],
        (("string", "matrix-company"),),
        (("string", "other"),),
        ("string",),
    ),
    Profile(
        "long_text",
        "text",
        "equals",
        "context:" + "x" * 248,
        (("string", "context:" + "x" * 248),),
        (("string", "context:other"),),
    ),
    Profile(
        "over_500_text",
        "text",
        "equals",
        "x" * 600,
        (("string", "x" * 600),),
        (("string", "other"),),
    ),
    Profile(
        "number_range",
        "number",
        "greater_than",
        0.01,
        (("number", 0.02),),
        (("number", 0.01), ("string", "0.02")),
    ),
    Profile(
        "number_zero",
        "number",
        "equals",
        0,
        (("number", 0),),
        (("boolean", False), ("string", "0")),
    ),
    Profile(
        "boolean_true",
        "boolean",
        "equals",
        True,
        (("boolean", True),),
        (("number", 1), ("string", "true")),
    ),
    Profile(
        "boolean_false",
        "boolean",
        "equals",
        False,
        (("boolean", False),),
        (("number", 0), ("string", "false")),
    ),
    Profile(
        "array_mixed",
        "array",
        "contains",
        ["vip", 42, True],
        (("json", [True, "other"]),),
        (("json", ["supervip", "42", 1]),),
    ),
    Profile(
        "json_subset",
        "json",
        "contains",
        {"tier": "vip"},
        (("json", {"tier": "vip", "extra": 2}),),
        (("json", {"tier": "supervip", "extra": 2}),),
    ),
    Profile(
        "json_equals",
        "json",
        "equals",
        {"tier": "vip", "active": True},
        (("json", {"active": True, "tier": "vip"}),),
        (("json", {"active": 1, "tier": "vip"}),),
    ),
    Profile("missing_text", "text", "is_null", None, (), (("string", "present"),)),
    Profile(
        "mixed_storage",
        "text",
        "in",
        ["1", 1, True],
        (("number", 1), ("string", "unrelated")),
        (("json", 1), ("string", "other"), ("boolean", False)),
        ("string", "number", "boolean"),
    ),
    Profile(
        "negative_text",
        "text",
        "not_in",
        ["blocked"],
        (("string", "other"),),
        (("string", "blocked"),),
    ),
    Profile(
        "negative_mixed",
        "text",
        "not_in",
        ["1", 1, True],
        (("number", 2), ("boolean", False)),
        (("number", 1),),
        ("string", "number", "boolean"),
    ),
    Profile(
        "negative_array",
        "array",
        "not_contains",
        ["blocked"],
        (("json", ["vip"]),),
        (("json", ["blocked"]),),
    ),
    Profile(
        "negative_json",
        "json",
        "not_contains",
        {"tier": "vip"},
        (("json", {"tier": "other", "extra": 2}),),
        (("json", {"tier": "vip", "extra": 2}),),
    ),
)
BY_NAME = {profile.name: profile for profile in PROFILES}


@dataclass(frozen=True)
class Case:
    name: str
    leaves: tuple[tuple[str, Profile], ...]


INVENTORY = json.loads(
    Path(__file__).with_name("test_observe_filter_matrix_inventory.json").read_text()
)
TYPE_PROFILES = {
    "string": "short_text",
    "number": "number_range",
    "boolean": "boolean_true",
    "array": "array_mixed",
}
INVENTORY_CASES = tuple(
    Case(
        f"inventory_{attribute['name']}_{kind}",
        ((attribute["name"], BY_NAME[TYPE_PROFILES[kind]]),),
    )
    for attribute in INVENTORY["attributes"]
    for kind in attribute["observed_types"]
)
MIXED_CASES = tuple(
    Case(
        f"inventory_{attribute['name']}_mixed",
        (
            (
                attribute["name"],
                Profile(
                    "inventory_mixed",
                    "text",
                    "in",
                    ["1", 1],
                    (("number", 1), ("string", "other")),
                    (("boolean", True), ("string", "other")),
                    ("string", "number"),
                ),
            ),
        ),
    )
    for attribute in INVENTORY["attributes"]
    if len(attribute["observed_types"]) > 1
)
INVENTORY_COMBINATIONS = tuple(
    Case(
        f"inventory_combo_{index:02d}_and_{count}",
        tuple(
            (item["name"], BY_NAME[TYPE_PROFILES[item["observed_types"][0]]])
            for offset in range(count)
            for item in (INVENTORY["attributes"][(index * 23 + offset * 19) % 242],)
        ),
    )
    for index, count in enumerate((2, 2, 2, 5, 5, 5, 10, 10, 10, 10))
)
# A catalog resolved_type=json can mean multiple scalar storage types. Never
# invent object storage for those keys; object semantics use explicit fixtures.
CASES = (
    INVENTORY_CASES
    + MIXED_CASES
    + INVENTORY_COMBINATIONS
    + tuple(
        Case(
            f"type_edge_{profile.name}",
            ((f"observe_matrix.edge_{index:03d}", profile),),
        )
        for index, profile in enumerate(PROFILES)
    )
    + tuple(
        Case(
            f"{name}_and_{count}",
            tuple(
                (
                    f"observe_matrix.combo_{index:02d}",
                    PROFILES[index % len(PROFILES)]
                    if name == "heterogeneous"
                    else BY_NAME[name],
                )
                for index in range(count)
            ),
        )
        for count in (2, 5, 10)
        for name in (*BY_NAME, "heterogeneous")
    )
)


def test_inventory_preserves_synthetic_name_type_coverage():
    assert len(INVENTORY["attributes"]) == 242
    assert len({item["name"] for item in INVENTORY["attributes"]}) == 242
    assert len(INVENTORY_CASES) == 260
    assert len(MIXED_CASES) == 18
    assert len(INVENTORY_COMBINATIONS) == 10
    assert all(
        len({key for key, _ in case.leaves}) == len(case.leaves)
        for case in INVENTORY_COMBINATIONS
    )
    for item in INVENTORY["attributes"]:
        assert set(item) == {"name", "observed_types", "resolved_type"}
    assert {
        surface: len(items) for surface, items in INVENTORY["system_attributes"].items()
    } == {"traces": 38, "sessions": 14, "users": 22}
    assert len(INVENTORY["eval_configurations"]) == 8
    assert all(
        item["name"].startswith("00000000-0000-4000-8000-")
        for item in INVENTORY["eval_configurations"]
    )
    for item in (
        *INVENTORY["eval_configurations"],
        *(item for items in INVENTORY["system_attributes"].values() for item in items),
    ):
        assert set(item) == {"name", "value_type"}


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    """Override repository integration setup: this suite never touches CH."""
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    """Override repository integration setup: no DDL in offline qualification."""
    yield


def _public_filters(filters, surface):
    """Use the endpoint's real serializer and its actual graph preprocessing.

    Views pass these scalar leaves through (annotation-principal binding is a
    no-op here). No catalog-to-wire alias is inferred from SQL builder maps.
    """
    list_serializers = {
        "trace_list": TraceObserveListQuerySerializer,
        "session_list": TraceSessionListQuerySerializer,
        "user_list": UsersQuerySerializer,
    }
    if surface in list_serializers:
        serializer = list_serializers[surface](
            data={"project_id": PROJECT, "filters": json.dumps(filters)}
        )
    else:
        graph_serializers = {
            "trace_graph_compiler": ObserveGraphDataRequestSerializer,
            "session_graph_source": TraceSessionGraphDataRequestSerializer,
            "user_graph_source": ProjectUsersAggregateGraphDataRequestSerializer,
        }
        serializer = graph_serializers[surface](
            data={
                "project_id": PROJECT,
                "filters": filters,
                "interval": "day",
                "req_data_config": {
                    "type": "SYSTEM_METRIC",
                    "id": "active_users"
                    if surface == "user_graph_source"
                    else "total_tokens",
                },
            }
        )
    serializer.is_valid(raise_exception=True)
    validated = serializer.validated_data["filters"]
    if surface in {"trace_graph_compiler", "session_graph_source"}:
        return graph_execution_filters(validated)
    return validated


def _filters(case, days, surface=None):
    start = END - timedelta(days=days)
    filters = [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start.isoformat(), END.isoformat()],
            },
        }
    ]
    for key, profile in case.leaves:
        config = {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": profile.kind,
            "filter_op": profile.operation,
            "filter_value": profile.expected,
        }
        if profile.selected_types is not None:
            config["attribute_value_types"] = list(profile.selected_types)
        filters.append(
            {
                "column_id": key,
                "property_id": f"custom_attribute:{key}",
                "filter_config": config,
            }
        )
    return (
        _public_filters(filters, surface)
        if surface
        else FilterListField().run_validation(filters)
    )


def _builder(surface, filters):
    cls = (
        TraceListQueryBuilderV2
        if surface == "trace_list"
        else SessionListQueryBuilderV2
    )
    return cls(
        project_id=PROJECT,
        filters=filters,
        page_size=25,
        eval_config_ids=[],
        annotation_label_ids=[],
    )


def _normalized(sql):
    return " ".join(sql.split())


