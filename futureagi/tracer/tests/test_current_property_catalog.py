"""Current definition/index contracts. DB cases run only on the isolated test DB."""

import inspect
import json
import pathlib
import random
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.core import signing

from tracer.services import simulation_recordings
from tracer.services.clickhouse import read_budget
from tracer.services.clickhouse.v2.attribute_catalog_codec import encode_catalog_scalar
from tracer.services.clickhouse.v2.property_catalog import value_reader
from tracer.services.clickhouse.v2.property_catalog.cursor import (
    PROPERTY_CATALOG_CURSOR_SALT,
    PropertyCatalogCursorError,
    _digest,
    decode_property_catalog_cursor,
    encode_property_catalog_cursor,
    normalize_property_catalog_query,
    normalize_property_catalog_scope,
)
from tracer.services.clickhouse.v2.property_catalog.reader import PropertyCatalogReader
from tracer.services.clickhouse.v2.property_catalog.value_cursor import (
    PROPERTY_CATALOG_VALUE_CURSOR_SALT,
    PropertyCatalogValueCursorError,
    decode_property_catalog_value_cursor,
    encode_property_catalog_value_cursor,
    normalize_property_catalog_value_query,
)
from tracer.services.clickhouse.v2.property_catalog.value_reader import (
    PropertyCatalogValueReader,
    PropertyCatalogValueUnavailable,
)

ORG, WS, PROJECT = (str(uuid4()) for _ in range(3))
# Fixed, not uuid4(): this value is part of the pytest ids. Every CI shard
# collects the tests in its own process, and pytest-split runs each case
# exactly once only when all shards see the same ids.
OTHER_ID = "00000000-0000-4000-8000-000000000001"
SCOPE = {
    "organization_id": ORG,
    "workspace_id": WS,
    "project_ids": [PROJECT],
    "principal_id": "user-1",
    "auth_id": "token-1",
    "auth_type": "api_key",
}
ORDER = (3, 0, "traces", "key", "key", "custom_attribute:key")
QUERY = {"category": "custom_attribute", "source": "traces"}
VALUE_QUERY = {"property_id": "custom_attribute:key", "source": "traces"}
EXACT_ATTRIBUTE_KEYS = ("\tline\n\x00tail \t", "x" * 4096, "ΐ" * 2048)
_random = random.Random(0)
BOUNDARY_STRING_VALUES = (
    "\x00" * 16384,
    "ΐ" * 8192,
    "".join(_random.choices([chr(i) for i in range(32, 127)], k=16384)),
)


class Executor:
    def __init__(self, *results):
        self.results = iter(results)
        self.calls = []

    def execute(self, sql, params, **kwargs):
        self.calls.append((sql, params.copy(), kwargs))
        return SimpleNamespace(data=next(self.results))


def no_rows(sql, params, settings, timeout_ms):
    """A trace store holding no span of the values read."""
    return []


def value_row(value, attribute_type=None):
    encoded = encode_catalog_scalar(value)
    return {
        "attribute_type": attribute_type or encoded.kind,
        "value_fingerprint": encoded.fingerprint,
        "value_json": encoded.value_json,
        "value_search_text_folded": encoded.search_text.casefold(),
        "first_seen": datetime(2026, 1, 1, tzinfo=UTC),
        "last_seen": datetime(2026, 9, 1, tzinfo=UTC),
    }


@pytest.mark.parametrize("value_cursor", [False, True])
@pytest.mark.parametrize(
    "field,changed",
    [
        ("organization_id", OTHER_ID),
        ("workspace_id", OTHER_ID),
        ("project_ids", [OTHER_ID]),
        ("principal_id", "other-user"),
        ("auth_id", "other-token"),
        ("auth_type", "session"),
        ("agent_definition_id", OTHER_ID),
        ("dataset_id", OTHER_ID),
        ("workspace_scope", True),
    ],
)
def test_current_cursor_binds_every_permission_scope(value_cursor, field, changed):
    encode = (
        encode_property_catalog_value_cursor
        if value_cursor
        else encode_property_catalog_cursor
    )
    decode = (
        decode_property_catalog_value_cursor
        if value_cursor
        else decode_property_catalog_cursor
    )
    query = VALUE_QUERY if value_cursor else QUERY
    order = (1, "a" * 64, '"a"') if value_cursor else ORDER
    token = encode(scope=SCOPE, query=query, page_size=1, order=order)
    with pytest.raises(PropertyCatalogCursorError) as error:
        decode(token, scope={**SCOPE, field: changed}, query=query, page_size=1)
    assert error.value.code == "cursor_mismatch"


@pytest.mark.parametrize("value_cursor", [False, True])
def test_verified_v1_restarts_but_tampering_and_scope_changes_fail_closed(value_cursor):
    salt = (
        PROPERTY_CATALOG_VALUE_CURSOR_SALT
        if value_cursor
        else PROPERTY_CATALOG_CURSOR_SALT
    )
    normalize = (
        normalize_property_catalog_value_query
        if value_cursor
        else normalize_property_catalog_query
    )
    decode = (
        decode_property_catalog_value_cursor
        if value_cursor
        else decode_property_catalog_cursor
    )
    query = VALUE_QUERY if value_cursor else QUERY
    payload = {
        "v": 1,
        "scope": _digest(normalize_property_catalog_scope(SCOPE)),
        "query": _digest(normalize(query)),
        "page_size": 1,
        "catalog_epoch": 2,
        "catalog_revision": 5,
        "activation_fingerprint": "f" * 64,
    }
    token = signing.dumps(payload, salt=salt.replace(".v2", ".v1"))
    for candidate, scope, code in [
        (token, SCOPE, "cursor_expired"),
        (token + "bad", SCOPE, "invalid_cursor"),
        (token, {**SCOPE, "project_ids": []}, "cursor_mismatch"),
    ]:
        with pytest.raises(PropertyCatalogCursorError) as error:
            decode(candidate, scope=scope, query=query, page_size=1)
        assert error.value.code == code


@pytest.mark.parametrize(
    "key", EXACT_ATTRIBUTE_KEYS, ids=["controls", "4096-bytes", "casefold-expansion"]
)
def test_exact_custom_key_identity_reader_and_cursor_boundaries(key):
    from tracer.serializers.dashboard import (
        DashboardFilterValuesQuerySerializer,
        DashboardMetricSerializer,
    )

    def row(name):
        return {
            "attribute_key": name,
            "key_folded": name.casefold(),
            "attribute_types": ["string"],
        }

    executor = Executor([row(key), row("\uffff")], [row("\uffff")])
    native = Mock()
    native.read_page.return_value = ()
    reader = PropertyCatalogReader(
        executor, catalog_database="test_index", definition_source=native
    )
    first = reader.read_page(scope=SCOPE, query=QUERY, page_size=1)
    assert first.has_more and first.metrics[0]["name"] == key
    property_id = "custom_attribute:" + key
    assert first.metrics[0]["property_id"] == property_id
    order = decode_property_catalog_cursor(
        first.next_cursor, scope=SCOPE, query=QUERY, page_size=1
    ).order
    assert order[3:] == (key.casefold(), key, property_id)
    reader.read_page(
        scope=SCOPE, query=QUERY, page_size=1, cursor_token=first.next_cursor
    )
    assert executor.calls[1][1]["after_key"] == key
    assert executor.calls[1][1]["after_folded"] == key.casefold()
    serializer = DashboardFilterValuesQuerySerializer(
        data={
            "property_id": property_id,
            "metric_name": key,
            "metric_type": "custom_attribute",
            "page_size": 1,
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["property_id"] == property_id
    assert serializer.validated_data["metric_name"] == key
    metric = DashboardMetricSerializer(
        data={
            "name": key,
            "attribute_key": key,
            "property_id": property_id,
            "type": "custom_attribute",
            "aggregation": "count",
        }
    )
    assert metric.is_valid(), metric.errors
    assert (
        metric.validated_data["name"] == metric.validated_data["attribute_key"] == key
    )
    values_executor = Executor([{"attribute_type": "string"}], [value_row("ok")])
    PropertyCatalogValueReader(
        values_executor, catalog_database="test_index", trace_execute=no_rows
    ).read_page(
        scope=SCOPE,
        query={"property_id": property_id, "source": "traces"},
        page_size=1,
    )
    assert values_executor.calls[0][1]["attribute_key"] == key


@pytest.mark.parametrize(
    "key",
    [
        "fi.skill.files_read",
        "fi.skill.files_read.name",
        "fi.skill.files_read.x",
        "fi.skill",
        "fi",
    ],
)
def test_observed_values_of_skill_file_evidence_keys_are_refused(key):
    from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

    executor = Executor([{"attribute_type": "string"}], [value_row("ok")])
    with pytest.raises(ValueError) as refused:
        PropertyCatalogValueReader(executor, catalog_database="test_index").read_page(
            scope=SCOPE,
            query={"property_id": "custom_attribute:" + key, "source": "traces"},
            page_size=1,
        )
    assert str(refused.value) == RESERVED_KEY_MESSAGE
    assert executor.calls == []
    # A neighbouring name is an ordinary key.
    PropertyCatalogValueReader(
        executor, catalog_database="test_index", trace_execute=no_rows
    ).read_page(
        scope=SCOPE,
        query={
            "property_id": "custom_attribute:fi.skill.files_reader",
            "source": "traces",
        },
        page_size=1,
    )
    assert executor.calls[0][1]["attribute_key"] == "fi.skill.files_reader"


def test_custom_key_cursor_bound_is_derived_but_native_ids_stay_strict():
    assert len(EXACT_ATTRIBUTE_KEYS[2].encode()) == 4096
    assert len(EXACT_ATTRIBUTE_KEYS[2].casefold().encode()) > 4096
    with pytest.raises(PropertyCatalogCursorError):
        encode_property_catalog_cursor(
            scope=SCOPE,
            query=QUERY,
            page_size=1,
            order=(
                3,
                0,
                "traces",
                "x" * 4097,
                "x" * 4097,
                "custom_attribute:" + "x" * 4097,
            ),
        )
    with pytest.raises(PropertyCatalogCursorError):
        encode_property_catalog_cursor(
            scope=SCOPE,
            query=QUERY,
            page_size=1,
            order=(
                0,
                0,
                "traces",
                "bad\nkey",
                "bad\nkey",
                "system_attribute:traces:bad\nkey",
            ),
        )


def test_observed_keys_use_string_scope_grouped_history_not_current_types():
    executor = Executor(
        [
            {
                "attribute_key": "key",
                "key_folded": "key",
                "attribute_types": ["number", "string"],
            }
        ]
    )
    native = Mock()
    native.read_page.return_value = ()
    page = PropertyCatalogReader(
        executor, catalog_database="test_index", definition_source=native
    ).read_page(scope=SCOPE, query=QUERY, page_size=1)
    metric = page.metrics[0]
    assert metric["property_id"] == "custom_attribute:key"
    assert metric["type"] == "json"
    assert metric["role"] == "dimension"
    assert metric["attribute_types_exact"] is False
    assert set(metric["allowed_aggregations"]) == {"count", "count_distinct"}
    sql, params, _ = executor.calls[0]
    assert "observed_attribute_keys" in sql and "FINAL" not in sql
    assert "GROUP BY k.attribute_key" in sql and "min(k.key_folded)" in sql
    assert params["organization_id"] == ORG and params["workspace_id"] == WS
    assert params["project_ids"] == (PROJECT,)
    assert "toUUID" not in sql and "catalog_epoch" not in sql


@pytest.mark.parametrize("read", ["keys", "category_counts", "value_types", "values"])
@pytest.mark.parametrize(
    "field,predicate,expected",
    [
        ("organization_id", "k.organization_id = %(organization_id)s", ORG),
        ("workspace_id", "k.workspace_id = %(workspace_id)s", WS),
        ("project_ids", "k.project_id IN %(project_ids)s", (PROJECT,)),
    ],
    # ORG and WS are random per process; keep them out of the ids.
    ids=["organization", "workspace", "project"],
)
def test_observed_catalog_sql_enforces_each_tenant_boundary(
    read, field, predicate, expected
):
    if read in {"keys", "category_counts"}:
        executor = Executor([], [{"total": 0}])
        native = Mock()
        native.read_page.return_value = ()
        native.category_counts.return_value = {"custom_attribute": 0}
        PropertyCatalogReader(
            executor, catalog_database="test_index", definition_source=native
        ).read_page(scope=SCOPE, query=QUERY, page_size=1, include_counts=True)
    else:
        executor = Executor([{"attribute_type": "string"}], [])
        PropertyCatalogValueReader(executor, catalog_database="test_index").read_page(
            scope=SCOPE, query=VALUE_QUERY, page_size=1
        )
    sql, params, _ = executor.calls[read in {"category_counts", "values"}]
    prewhere = " ".join(sql.split()).split("PREWHERE ", 1)[1]
    prewhere = prewhere.split(" WHERE ", 1)[0].split(" ORDER BY ", 1)[0]
    assert predicate in prewhere.split(" AND ")
    assert params[field] == expected


def test_catalog_counts_cover_search_not_page_or_selected_category():
    row = {
        "attribute_key": "call.key",
        "key_folded": "call.key",
        "attribute_types": ["number"],
    }
    executor = Executor(
        [row, {**row, "attribute_key": "call.next", "key_folded": "call.next"}],
        [{"total": 516}],
        [],
    )
    native = Mock()
    native.read_page.return_value = ()
    native.category_counts.return_value = {
        "system_metric": 2,
        "eval_metric": 3,
        "annotation_metric": 4,
        "custom_attribute": 0,
        "custom_column": 0,
    }
    reader = PropertyCatalogReader(
        executor, catalog_database="test_index", definition_source=native
    )
    query = {**QUERY, "search": "CALL", "role": "metric"}
    first = reader.read_page(scope=SCOPE, query=query, page_size=1, include_counts=True)
    assert len(first.metrics) == 1 and first.has_more
    assert first.category_counts_exact
    assert first.category_counts == {
        "system_metric": 2,
        "eval_metric": 3,
        "annotation_metric": 4,
        "custom_attribute": 516,
        "custom_column": 0,
        "all": 525,
    }
    assert native.category_counts.call_args.kwargs["query"]["category"] == ""
    sql, params, options = executor.calls[1]
    assert "GROUP BY k.attribute_key" in sql and "FINAL" not in sql
    assert "LIMIT" not in sql and "after" not in params
    assert params == {
        "organization_id": ORG,
        "workspace_id": WS,
        "project_ids": (PROJECT,),
        "search": "%call%",
        "role": "metric",
    }
    assert options["settings"]["max_result_rows"] == 1
    second = reader.read_page(
        scope=SCOPE,
        query=query,
        page_size=1,
        cursor_token=first.next_cursor,
        include_counts=True,
    )
    assert second.category_counts is None and not second.category_counts_exact
    native.category_counts.assert_called_once()


@pytest.mark.parametrize("total", [-1, True, "516", None])
def test_unavailable_counts_do_not_fake_loaded_page_totals(total, caplog):
    executor = Executor([], [{"total": total}])
    native = Mock()
    native.read_page.return_value = ()
    native.category_counts.return_value = {"custom_attribute": 0}
    page = PropertyCatalogReader(
        executor, catalog_database="test_index", definition_source=native
    ).read_page(scope=SCOPE, query=QUERY, page_size=20, include_counts=True)
    assert page.metrics == () and page.category_counts is None
    assert not page.category_counts_exact
    assert caplog.records[-1].message == "property_catalog_counts_unavailable"
    assert caplog.records[-1].exc_info is not None


def test_empty_project_scope_counts_native_definitions_without_clickhouse():
    executor, native = Mock(), Mock()
    native.read_page.return_value = ()
    native.category_counts.return_value = {"system_metric": 7, "custom_attribute": 0}
    page = PropertyCatalogReader(
        executor, catalog_database="test_index", definition_source=native
    ).read_page(
        scope={**SCOPE, "project_ids": []},
        query=QUERY,
        page_size=20,
        include_counts=True,
    )
    assert page.category_counts == {"system_metric": 7, "custom_attribute": 0, "all": 7}
    executor.execute.assert_not_called()


@pytest.mark.parametrize(
    "value,kind",
    [
        (True, "boolean"),
        (True, "array"),
        ("TRUE", "array"),
        (3.25, "array"),
        ("x", "string"),
    ],
)
def test_observed_values_derive_scalar_type_and_group_exact_json(value, kind):
    executor = Executor([{"attribute_type": kind}], [value_row(value, kind)])
    page = PropertyCatalogValueReader(
        executor, catalog_database="test_index", trace_execute=no_rows
    ).read_page(scope=SCOPE, query=VALUE_QUERY, page_size=1)
    assert page.values[0].value == value
    assert page.values[0].attribute_type == kind
    assert page.values[0].scalar_kind == encode_catalog_scalar(value).kind
    sql, params, _ = executor.calls[1]
    assert "GROUP BY k.attribute_type, k.value_fingerprint, k.value_json" in sql
    assert "ORDER BY attribute_type_rank, value_fingerprint, value_json" in sql
    assert "scalar_type" not in sql and "FINAL" not in sql
    assert "min(k.first_seen)" in sql and "max(k.last_seen)" in sql
    assert params["source_kind"] == "custom_attribute"


@pytest.mark.parametrize(
    "key,value",
    [
        ("value_json", "[1]"),
        ("value_json", "1.0"),
        ("value_fingerprint", "f" * 64),
        ("value_search_text_folded", "wrong"),
        ("attribute_type", "bool"),
    ],
)
def test_invalid_observed_payload_fails_closed(key, value):
    row = {**value_row(1), key: value}
    executor = Executor([{"attribute_type": "number"}], [row])
    with pytest.raises(PropertyCatalogValueUnavailable):
        PropertyCatalogValueReader(executor, catalog_database="test_index").read_page(
            scope=SCOPE, query=VALUE_QUERY, page_size=1
        )


def test_current_keyset_does_not_pin_a_build_or_time_window():
    encode = encode_property_catalog_value_cursor
    decode = decode_property_catalog_value_cursor
    token = encode(
        scope=SCOPE, query=VALUE_QUERY, page_size=1, order=(1, "f" * 64, '"A"')
    )
    assert decode(token, scope=SCOPE, query=VALUE_QUERY, page_size=1).order[-1] == '"A"'
    payload = signing.loads(token, salt=PROPERTY_CATALOG_VALUE_CURSOR_SALT)
    assert set(payload) == {"v", "scope", "query", "page_size", "order"}
    with pytest.raises(PropertyCatalogValueCursorError):
        decode(
            token,
            scope=SCOPE,
            query={**VALUE_QUERY, "search": "different"},
            page_size=1,
        )


@pytest.mark.parametrize(
    "value", BOUNDARY_STRING_VALUES, ids=["escaped", "folded", "entropy"]
)
def test_eligible_string_expansion_and_value_cursor_roundtrip(value):
    row = value_row(value)
    decoded = PropertyCatalogValueReader._decode_value(row)
    assert decoded.value == value and len(value.encode()) == 16384
    order = (1, row["value_fingerprint"], row["value_json"])
    token = encode_property_catalog_value_cursor(
        scope=SCOPE, query=VALUE_QUERY, page_size=1, order=order
    )
    assert (
        decode_property_catalog_value_cursor(
            token, scope=SCOPE, query=VALUE_QUERY, page_size=1
        ).order
        == order
    )


@pytest.mark.parametrize("kind,limit", [("string", 16384), ("array", 4096)])
def test_string_eligibility_uses_raw_utf8_bytes(kind, limit):
    assert (
        PropertyCatalogValueReader._decode_value(value_row("\x00" * limit, kind)).value
        == "\x00" * limit
    )
    with pytest.raises(PropertyCatalogValueUnavailable):
        PropertyCatalogValueReader._decode_value(value_row("x" * (limit + 1), kind))


def test_empty_workspace_does_not_open_clickhouse():
    executor = Mock(side_effect=AssertionError("CH must stay lazy"))
    page = PropertyCatalogValueReader(
        executor, catalog_database="test_index"
    ).read_page(scope={**SCOPE, "project_ids": []}, query=VALUE_QUERY, page_size=1)
    assert page.values == () and page.attribute_types == ()
    executor.execute.assert_not_called()


def test_system_definitions_have_unique_ids_and_current_native_adapters():
    from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
        canonical_system_definitions,
    )

    definitions = canonical_system_definitions()
    identities = {definition.property_id for definition in definitions}
    assert len(identities) == len(definitions)
    assert {
        "system_attribute:traces:model",
        "system_attribute:datasets:row_count",
        "system_attribute:simulation:call_count",
        "system_attribute:prompts:avg_latency",
    } <= identities
    with patch(
        "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
        side_effect=AssertionError("static native definitions cannot open CH"),
    ):
        page = PropertyCatalogReader(catalog_database="unused").read_page(
            scope=SCOPE,
            query={"category": "system_metric", "source": "datasets"},
            page_size=50,
        )
    assert page.metrics and all(
        m["source"] in {"datasets", "all", "both"} for m in page.metrics
    )


def _walk_system_metrics(query):
    reader = PropertyCatalogReader(catalog_database="unused")
    pages = _read_all(reader, SCOPE, query=query, page_size=20)
    return [metric for page in pages for metric in page.metrics]


def test_dashboard_source_scope_serves_only_dashboard_query_sources():
    from tracer.serializers.dashboard import DASHBOARD_METRIC_SOURCES

    base = {"category": "system_metric", "role": "metric"}
    with patch(
        "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
        side_effect=AssertionError("static native definitions cannot open CH"),
    ):
        unscoped = _walk_system_metrics(base)
        scoped = _walk_system_metrics({**base, "sources": DASHBOARD_METRIC_SOURCES})
    assert "system_attribute:sessions:duration" in {m["property_id"] for m in unscoped}
    assert {"sessions", "users", "spans", "voice_calls"} <= {
        m["source"] for m in unscoped
    }
    assert scoped and all(m["source"] in DASHBOARD_METRIC_SOURCES for m in scoped)
    assert [m for m in unscoped if m["source"] in DASHBOARD_METRIC_SOURCES] == scoped


def test_dashboard_source_scope_is_cursor_bound_and_keeps_old_digests():
    assert "sources" not in normalize_property_catalog_query({**QUERY, "sources": ()})
    normalized = normalize_property_catalog_query(
        {**QUERY, "sources": ("traces", "all", "traces")}
    )
    assert normalized["sources"] == ("all", "traces")
    scoped = {**QUERY, "sources": ("traces",)}
    token = encode_property_catalog_cursor(
        scope=SCOPE, query=scoped, page_size=1, order=ORDER
    )
    with pytest.raises(PropertyCatalogCursorError) as error:
        decode_property_catalog_cursor(token, scope=SCOPE, query=QUERY, page_size=1)
    assert error.value.code == "cursor_mismatch"


@pytest.fixture
def current_tenant(transactional_db):
    from accounts.models import Organization, User
    from accounts.models.workspace import Workspace
    from tracer.models.project import Project

    organization = Organization.objects.create(name="current-catalog-test")
    user = User(
        id=uuid4(),
        email=f"{uuid4()}@example.invalid",
        name="catalog",
        organization=organization,
    )
    User.objects.bulk_create([user])
    workspace = Workspace(name="first", organization=organization, created_by=user)
    other_workspace = Workspace(
        name="second", organization=organization, created_by=user
    )
    Workspace.no_workspace_objects.bulk_create([workspace, other_workspace])
    project = Project(
        name="live",
        trace_type="observe",
        model_type="generative_llm",
        organization=organization,
        workspace=workspace,
    )
    Project.no_workspace_objects.bulk_create([project])
    scope = {
        **SCOPE,
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id),
        "project_ids": [str(project.id)],
        "workspace_scope": True,
    }
    return SimpleNamespace(
        organization=organization,
        user=user,
        workspace=workspace,
        other_workspace=other_workspace,
        project=project,
        scope=scope,
    )


def definitions(tenant, **query):
    return (
        PropertyCatalogReader(catalog_database="unused_for_native")
        .read_page(scope=tenant.scope, query=query, page_size=50)
        .metrics
    )


@pytest.mark.parametrize(
    "search,eval_count,annotation_count",
    [
        ("", 1, 1),
        ("matching", 1, 1),
        ("unmatched", 0, 0),
        ("eval", 1, 0),
        ("annotation", 0, 1),
        ("trace", 0, 0),
    ],
)
def test_native_section_counts_match_full_search_and_exclude_other_tenants(
    current_tenant, search, eval_count, annotation_count
):
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
        CurrentDefinitionSource,
    )

    t = current_tenant
    template = EvalTemplate(
        name="matching evaluation",
        organization=t.organization,
        workspace=t.workspace,
        config={"output": "score"},
    )
    hidden = EvalTemplate(
        name="matching hidden evaluation",
        organization=t.organization,
        workspace=t.other_workspace,
        config={"output": "score"},
    )
    EvalTemplate.no_workspace_objects.bulk_create([template, hidden])
    CustomEvalConfig.no_workspace_objects.bulk_create(
        [
            CustomEvalConfig(
                name="matching config", project=t.project, eval_template=template
            ),
            CustomEvalConfig(
                name="matching hidden config", project=t.project, eval_template=hidden
            ),
        ]
    )
    AnnotationsLabels.no_workspace_objects.bulk_create(
        [
            AnnotationsLabels(
                name="matching annotation label",
                type="categorical",
                organization=t.organization,
                workspace=t.workspace,
                project=t.project,
                settings={"options": ["yes"]},
            ),
            AnnotationsLabels(
                name="matching hidden label",
                type="categorical",
                organization=t.organization,
                workspace=t.other_workspace,
                settings={"options": ["no"]},
            ),
        ]
    )
    source = CurrentDefinitionSource(ReadDeadline.start(10000))
    query = {"source": "traces", "search": search, "per_eval_config": True}
    counts = source.category_counts(scope=t.scope, query=query)
    all_matches = source.read_page(scope=t.scope, query=query, after=None, limit=1000)
    for category, count in counts.items():
        assert count == sum(d.category == category for d in all_matches)
    assert counts["eval_metric"] == eval_count
    assert counts["annotation_metric"] == annotation_count
    assert counts["custom_column"] == counts["custom_attribute"] == 0
    assert (
        source.category_counts(scope=t.scope, query={**query, "role": "dimension"})[
            "eval_metric"
        ]
        == 0
    )


def test_dashboard_source_scope_drops_families_and_keeps_counts_exact(
    current_tenant,
):
    from tracer.serializers.dashboard import DASHBOARD_METRIC_SOURCES
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
        CurrentDefinitionSource,
    )

    t = current_tenant
    source = CurrentDefinitionSource(ReadDeadline.start(10000))
    query = {"role": "metric", "per_eval_config": True}
    scoped = {**query, "sources": DASHBOARD_METRIC_SOURCES}
    unscoped_primaries = {
        prefix[2] for prefix, *_ in source._matching_families(t.scope, query)
    }
    scoped_primaries = {
        prefix[2] for prefix, *_ in source._matching_families(t.scope, scoped)
    }
    assert {"sessions", "spans", "prompts"} <= unscoped_primaries
    assert scoped_primaries and scoped_primaries <= set(DASHBOARD_METRIC_SOURCES)
    counts = source.category_counts(scope=t.scope, query=scoped)
    rows = source.read_page(scope=t.scope, query=scoped, after=None, limit=1000)
    assert all(row.primary_source in DASHBOARD_METRIC_SOURCES for row in rows)
    for category, count in counts.items():
        assert count == sum(row.category == category for row in rows)


def test_native_read_statement_timeout_restores_connection(current_tenant):
    from django.db import OperationalError, connection

    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
        CurrentDefinitionSource,
    )

    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL statement_timeout")
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        prior = cursor.fetchone()[0]
    source = CurrentDefinitionSource(ReadDeadline.start(100))

    def slow_read():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(1)")

    with pytest.raises(OperationalError, match="statement timeout"):
        source._read(slow_read)
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        assert cursor.fetchone()[0] == prior
        cursor.execute("SELECT 1")
        assert cursor.fetchone()[0] == 1


def test_live_native_options_updates_and_soft_deletes_without_clickhouse(
    current_tenant,
):
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig

    t = current_tenant
    template = EvalTemplate(
        name="native",
        organization=t.organization,
        workspace=t.workspace,
        config={"output": "choices"},
        choices=["Old"],
    )
    EvalTemplate.no_workspace_objects.bulk_create([template])
    config = CustomEvalConfig(
        name="configured", project=t.project, eval_template=template
    )
    CustomEvalConfig.no_workspace_objects.bulk_create([config])
    label = AnnotationsLabels(
        name="label",
        type="categorical",
        organization=t.organization,
        workspace=t.workspace,
        project=t.project,
        settings={"options": [{"value": "a", "label": "Alpha"}]},
    )
    AnnotationsLabels.no_workspace_objects.bulk_create([label])
    with patch(
        "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
        side_effect=AssertionError("native definitions must not open CH"),
    ):
        assert definitions(t, category="eval_metric")[0]["choices"] == ("Old",)
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
            choices=["New"], name="renamed"
        )
        assert definitions(t, category="eval_metric")[0]["choices"] == ("New",)
        assert definitions(t, category="eval_metric", per_eval_config=True)[0][
            "name"
        ] == str(config.id)
        assert (
            definitions(t, category="annotation_metric")[0]["choice_options"][0][
                "value"
            ]
            == "a"
        )
        AnnotationsLabels.no_workspace_objects.filter(pk=label.pk).update(
            settings={"options": ["Updated"]}
        )
        assert definitions(t, category="annotation_metric")[0]["choices"] == (
            "Updated",
        )
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(deleted=True)
        assert definitions(t, category="eval_metric") == ()
        assert definitions(t, category="eval_metric", per_eval_config=True) == ()


def test_all_dataset_types_current_roles_parent_deletion_and_workspace_isolation(
    current_tenant,
):
    from model_hub.models.choices import DataTypeChoices
    from model_hub.models.develop_dataset import Column, Dataset

    t = current_tenant
    dataset = Dataset(
        name="all-types", organization=t.organization, workspace=t.workspace
    )
    foreign = Dataset(
        name="foreign", organization=t.organization, workspace=t.other_workspace
    )
    Dataset.no_workspace_objects.bulk_create([dataset, foreign])
    columns = [
        Column(name=kind.value, data_type=kind.value, source="user", dataset=dataset)
        for kind in DataTypeChoices
    ]
    Column.no_workspace_objects.bulk_create(
        columns
        + [Column(name="hidden", data_type="text", source="user", dataset=foreign)]
    )
    metrics = definitions(t, category="custom_column")
    assert {m["name"] for m in metrics} == {str(c.id) for c in columns}
    assert {
        m["data_type"] for m in definitions(t, category="custom_column", role="metric")
    } == {"integer", "float", "boolean"}
    Column.no_workspace_objects.filter(pk=columns[0].pk).update(name="edited")
    assert "edited" in {
        m["display_name"] for m in definitions(t, category="custom_column")
    }
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(deleted=True)
    assert definitions(t, category="custom_column") == ()


def test_current_api_values_and_deleted_project_scope(current_tenant):
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.project import Project
    from tracer.views.dashboard import DashboardViewSet

    t = current_tenant
    template = EvalTemplate(
        name="native_api",
        organization=t.organization,
        workspace=t.workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices"},
        choices=["first"],
    )
    EvalTemplate.no_workspace_objects.bulk_create([template])
    config = CustomEvalConfig(
        name="live_api", project=t.project, eval_template=template
    )
    CustomEvalConfig.no_workspace_objects.bulk_create([config])
    request = SimpleNamespace(
        workspace=t.workspace,
        organization=t.organization,
        user=t.user,
        auth=None,
        query_params={},
        validated_query_data={
            "property_id": f"eval_config:{config.id}",
            "_property_kind": "eval_config",
            "metric_name": str(config.id),
            "metric_type": "eval_metric",
            "source": "traces",
            "project_ids": [str(t.project.id)],
            "page_size": 10,
        },
    )
    endpoint = inspect.unwrap(DashboardViewSet.filter_values)
    with patch(
        "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
        side_effect=AssertionError("configured values must not open CH"),
    ):
        response = endpoint(DashboardViewSet(), request)
        assert response.status_code == 200, response.data
        assert response.data["result"]["values"][0]["value"] == "first"
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
            choices=["second"]
        )
        assert (
            endpoint(DashboardViewSet(), request).data["result"]["values"][0]["value"]
            == "second"
        )
        # A malformed "global" template cannot escape an explicit foreign
        # workspace binding through a locally authorized config.
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
            organization=None, workspace=t.other_workspace
        )
        assert endpoint(DashboardViewSet(), request).data["result"]["values"] == []
        assert definitions(t, category="eval_metric", per_eval_config=True) == ()
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
            organization=t.organization, workspace=t.workspace
        )
        request.workspace = t.other_workspace
        assert endpoint(DashboardViewSet(), request).status_code == 400
        request.workspace = t.workspace
        Project.no_workspace_objects.filter(pk=t.project.pk).update(deleted=True)
        assert endpoint(DashboardViewSet(), request).status_code == 400


@pytest.mark.parametrize(
    "label_type,settings,expected",
    [
        (
            "star",
            {"no_of_stars": 2},
            [
                {"value": "1", "label": "1 star"},
                {"value": "2", "label": "2 stars"},
            ],
        ),
        (
            "thumbs_up_down",
            {},
            [
                {"value": "thumbs_up", "label": "Thumbs Up"},
                {"value": "thumbs_down", "label": "Thumbs Down"},
            ],
        ),
        ("numeric", {"options": ["ignored"]}, []),
        ("text", {}, []),
    ],
)
def test_current_annotation_api_preserves_configured_option_values(
    current_tenant, label_type, settings, expected
):
    from model_hub.models.develop_annotations import AnnotationsLabels
    from tracer.views.dashboard import DashboardViewSet

    t = current_tenant
    label = AnnotationsLabels(
        name="native-options",
        type=label_type,
        settings=settings,
        organization=t.organization,
        workspace=t.workspace,
        project=t.project,
    )
    AnnotationsLabels.no_workspace_objects.bulk_create([label])
    request = SimpleNamespace(
        workspace=t.workspace,
        organization=t.organization,
        user=t.user,
        auth=None,
        query_params={},
        validated_query_data={
            "property_id": f"annotation:{label.id}",
            "_property_kind": "annotation",
            "metric_name": str(label.id),
            "metric_type": "annotation_metric",
            "source": "traces",
            "project_ids": [str(t.project.id)],
            "page_size": 10,
        },
    )
    with patch(
        "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
        side_effect=AssertionError("configured annotation values cannot open CH"),
    ):
        response = inspect.unwrap(DashboardViewSet.filter_values)(
            DashboardViewSet(), request
        )
    assert response.status_code == 200, response.data
    assert response.data["result"]["values"] == expected


@pytest.mark.parametrize("property_identity", ["stable_id", "legacy_metric"])
@pytest.mark.parametrize(
    "source_type,reference,source",
    [
        ("trace", "trace_id", "traces"),
        ("observation_span", "observation_span_id", "spans"),
        ("trace_session", "trace_session_id", "sessions"),
    ],
)
def test_projectless_annotation_follows_scoped_soft_source_reference(
    current_tenant, source_type, reference, source, property_identity
):
    from django.db import DatabaseError

    from accounts.models import Organization
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.score import Score
    from tracer.models.project import Project
    from tracer.serializers.dashboard import DashboardFilterValuesQuerySerializer
    from tracer.views.dashboard import DashboardViewSet

    t = current_tenant
    t.scope = {**t.scope, "workspace_scope": False}
    other_organization = Organization.objects.create(name="foreign-catalog-test")
    sibling = Project(
        name="sibling",
        trace_type="observe",
        model_type="generative_llm",
        organization=t.organization,
        workspace=t.workspace,
    )
    Project.no_workspace_objects.bulk_create([sibling])
    label = AnnotationsLabels(
        name="session-or-span-only",
        type="categorical",
        settings={"options": [{"value": "kept", "label": "Kept"}]},
        organization=t.organization,
        workspace=t.workspace,
    )
    AnnotationsLabels.no_workspace_objects.bulk_create([label])
    # Trace/span/session references may exist only in CH. Discovery must use
    # the score's authenticated project binding, not join legacy PG source rows.
    score = Score(
        source_type=source_type,
        **{reference: uuid4()},
        tracer_project_id=t.project.id,
        organization=t.organization,
        workspace=t.workspace,
        label=label,
        annotator=t.user,
        value={"selected": ["kept"]},
    )

    def visible(project_id, expected, *, unavailable=False):
        scope = {**t.scope, "project_ids": [str(project_id)]}
        page = PropertyCatalogReader(catalog_database="unused_for_native").read_page(
            scope=scope,
            query={"category": "annotation_metric", "source": source},
            page_size=10,
        )
        assert [row["property_id"] for row in page.metrics] == (
            [f"annotation:{label.id}"] if expected else []
        )
        query = DashboardFilterValuesQuerySerializer(
            data={
                **(
                    {"property_id": f"annotation:{label.id}"}
                    if property_identity == "stable_id"
                    else {
                        "metric_name": str(label.id),
                        "metric_type": "annotation_metric",
                    }
                ),
                "source": source,
                "project_ids": str(project_id),
                "page_size": 10,
            }
        )
        assert query.is_valid(), query.errors
        request = SimpleNamespace(
            workspace=t.workspace,
            organization=t.organization,
            user=t.user,
            auth=None,
            query_params={},
            validated_query_data=query.validated_data,
        )
        response = inspect.unwrap(DashboardViewSet.filter_values)(
            DashboardViewSet(), request
        )
        if unavailable:
            assert response.status_code == 503, response.data
            assert response.data["code"] == "service_unavailable"
            assert "private database diagnostics" not in str(response.data)
            return
        assert response.status_code == 200, response.data
        assert response.data["result"]["values"] == (
            [{"value": "kept", "label": "Kept"}] if expected else []
        )

    with patch(
        "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
        side_effect=AssertionError("configured annotations cannot open observed CH"),
    ):
        visible(t.project.id, False)
        Score.no_workspace_objects.bulk_create([score])
        visible(t.project.id, True)
        visible(sibling.id, False)
        Score.no_workspace_objects.filter(pk=score.pk).update(**{reference: None})
        visible(t.project.id, False)
        Score.no_workspace_objects.filter(pk=score.pk).update(
            **{reference: getattr(score, reference)}
        )
        Score.no_workspace_objects.filter(pk=score.pk).update(
            organization=other_organization
        )
        visible(t.project.id, False)
        with patch(
            "tracer.views.dashboard.CurrentDefinitionSource.resolve",
            side_effect=DatabaseError("private database diagnostics"),
        ):
            visible(t.project.id, False, unavailable=True)
        Score.no_workspace_objects.filter(pk=score.pk).update(
            organization=t.organization
        )
        for field, foreign, original in (
            ("workspace", t.other_workspace, t.workspace),
            ("organization", other_organization, t.organization),
        ):
            AnnotationsLabels.no_workspace_objects.filter(pk=label.pk).update(
                **{field: foreign}
            )
            visible(t.project.id, False)
            AnnotationsLabels.no_workspace_objects.filter(pk=label.pk).update(
                **{field: original}
            )
        Score.no_workspace_objects.filter(pk=score.pk).update(
            workspace=t.other_workspace
        )
        visible(t.project.id, False)
        Score.no_workspace_objects.filter(pk=score.pk).update(
            workspace=t.workspace, deleted=True
        )
        visible(t.project.id, False)


@pytest.mark.parametrize(
    "output,expected", [("SCORE", ()), ("PASS_FAIL", ("Passed", "Failed"))]
)
def test_current_eval_choices_follow_output_contract(output, expected):
    from tracer.services.clickhouse.v2.property_catalog.models import PropertyKind
    from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
        _eval_definition,
    )

    definition = _eval_definition(
        {"id": uuid4(), "config": {"output": output}, "choices": ["stale-choice"]},
        kind=PropertyKind.EVAL_TEMPLATE,
    )
    assert definition.details.get("choices", ()) == expected


def test_native_fact_dispatch_does_not_resolve_catalog_project_scope():
    from tracer.services.clickhouse.v2.property_catalog.value_reader import (
        PropertyCatalogValueNotReady,
    )
    from tracer.views.dashboard import _read_property_catalog_value_page

    with (
        patch(
            "tracer.views.dashboard.resolve_property_catalog_project_scope",
            side_effect=AssertionError(
                "native facts retain their bounded authorization"
            ),
        ),
        pytest.raises(PropertyCatalogValueNotReady),
    ):
        _read_property_catalog_value_page(
            SimpleNamespace(),
            {"metric_name": "status", "source": "traces", "page_size": 10},
            deadline=None,
        )


def test_dataset_config_choices_project_linked_labels_and_column_dispatch(
    current_tenant,
):
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.develop_dataset import Column, Dataset
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
    from tracer.models.project import Project
    from tracer.views.dashboard import DashboardViewSet

    t = current_tenant
    dataset = Dataset(
        name="configured-dataset", organization=t.organization, workspace=t.workspace
    )
    Dataset.no_workspace_objects.bulk_create([dataset])
    column = Column(name="text", data_type="text", source="user", dataset=dataset)
    Column.no_workspace_objects.bulk_create([column])
    template = EvalTemplate(
        name="dataset-global", config={"output": "choices"}, choices=["Dataset choice"]
    )
    EvalTemplate.no_workspace_objects.bulk_create([template])
    config = UserEvalMetric(
        name="dataset-specific",
        dataset=dataset,
        template=template,
        organization=t.organization,
        workspace=t.workspace,
    )
    UserEvalMetric.no_workspace_objects.bulk_create([config])
    experiment = Project(
        name="experiment",
        trace_type="experiment",
        model_type="generative_llm",
        organization=t.organization,
        workspace=t.workspace,
    )
    Project.no_workspace_objects.bulk_create([experiment])
    label = AnnotationsLabels(
        name="dataset-label",
        type="categorical",
        organization=t.organization,
        workspace=t.workspace,
        project=experiment,
        settings={"options": ["Dataset label"]},
    )
    AnnotationsLabels.no_workspace_objects.bulk_create([label])
    assert {
        m["name"] for m in definitions(t, category="eval_metric", source="datasets")
    } == {str(template.id)}
    assert {
        m["name"]
        for m in definitions(
            t, category="eval_metric", source="datasets", per_eval_config=True
        )
    } == {str(config.id)}
    assert {
        m["name"]
        for m in definitions(t, category="annotation_metric", source="datasets")
    } == {str(label.id)}
    assert definitions(t, category="annotation_metric", source="traces") == ()
    request = SimpleNamespace(
        workspace=t.workspace,
        organization=t.organization,
        user=t.user,
        auth=None,
        query_params={},
        validated_query_data={},
    )
    endpoint = inspect.unwrap(DashboardViewSet.filter_values)
    for kind, name, metric_type, expected in [
        ("eval_template", template.id, "eval_metric", "Dataset choice"),
        ("eval_config", config.id, "eval_metric", "Dataset choice"),
        ("annotation", label.id, "annotation_metric", "Dataset label"),
    ]:
        request.validated_query_data = {
            "property_id": f"{kind}:{name}",
            "_property_kind": kind,
            "metric_name": str(name),
            "metric_type": metric_type,
            "source": "datasets",
            "dataset_id": str(dataset.id),
            "project_ids": [],
            "page_size": 10,
        }
        with patch(
            "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
            side_effect=AssertionError("native options must not open observed CH"),
        ):
            result = endpoint(DashboardViewSet(), request)
        assert result.status_code == 200, result.data
        assert result.data["result"]["values"][0]["value"] == expected
    request.validated_query_data.update(
        property_id=f"dataset_column:{column.id}",
        _property_kind="dataset_column",
        metric_name=str(column.id),
        metric_type="custom_column",
    )
    with patch.object(
        DashboardViewSet, "_filter_values_dataset_column", return_value="native-column"
    ) as adapter:
        assert endpoint(DashboardViewSet(), request) == "native-column"
    assert adapter.call_args.kwargs["column_id"] == str(column.id)
    # Parent deletion invalidates every configured dataset option immediately.
    Dataset.no_workspace_objects.filter(pk=dataset.id).update(deleted=True)
    request.validated_query_data.update(
        property_id=f"eval_config:{config.id}",
        _property_kind="eval_config",
        metric_name=str(config.id),
        metric_type="eval_metric",
    )
    assert endpoint(DashboardViewSet(), request).status_code == 400


def test_native_search_role_and_uuid_keyset_are_applied_before_limit(current_tenant):
    from model_hub.models.develop_dataset import Column, Dataset

    t = current_tenant
    dataset = Dataset(name="paging", organization=t.organization, workspace=t.workspace)
    Dataset.no_workspace_objects.bulk_create([dataset])
    columns = [
        Column(name=f"match-{i}", data_type="float", source="user", dataset=dataset)
        for i in range(4)
    ]
    Column.no_workspace_objects.bulk_create(
        columns
        + [Column(name="excluded", data_type="text", source="user", dataset=dataset)]
    )
    query = {
        "category": "custom_column",
        "source": "datasets",
        "search": "match",
        "role": "metric",
    }
    reader = PropertyCatalogReader(catalog_database="unused")
    first = reader.read_page(scope=t.scope, query=query, page_size=2)
    assert len(first.metrics) == 2 and first.has_more
    second = reader.read_page(
        scope=t.scope, query=query, page_size=2, cursor_token=first.next_cursor
    )
    assert len(second.metrics) == 2 and not second.has_more
    assert {m["name"] for m in (*first.metrics, *second.metrics)} == {
        str(c.id) for c in columns
    }


def test_simulation_and_prompt_definitions_live_options_and_parent_deletion(
    current_tenant,
):
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.models.run_prompt import PromptEvalConfig, PromptTemplate
    from simulate.models import AgentDefinition, RunTest, SimulateEvalConfig
    from tracer.serializers.dashboard import DashboardFilterValuesQuerySerializer
    from tracer.views.dashboard import DashboardViewSet

    t = current_tenant
    template = EvalTemplate(
        name="native_prompt_sim",
        organization=t.organization,
        workspace=t.workspace,
        config={"output": "choices"},
        choices=["Current"],
    )
    EvalTemplate.no_workspace_objects.bulk_create([template])
    prompt = PromptTemplate(
        name="current-prompt", organization=t.organization, workspace=t.workspace
    )
    PromptTemplate.no_workspace_objects.bulk_create([prompt])
    prompt_config = PromptEvalConfig(
        name="prompt-eval", prompt_template=prompt, eval_template=template
    )
    PromptEvalConfig.no_workspace_objects.bulk_create([prompt_config])
    agent = AgentDefinition(
        agent_name="test-agent",
        inbound=False,
        description="test",
        organization=t.organization,
        workspace=t.workspace,
    )
    AgentDefinition.no_workspace_objects.bulk_create([agent])
    run = RunTest(
        name="test-run",
        agent_definition=agent,
        organization=t.organization,
        workspace=t.workspace,
    )
    RunTest.no_workspace_objects.bulk_create([run])
    sim = SimulateEvalConfig(
        name="test-simulation", run_test=run, eval_template=template
    )
    SimulateEvalConfig.no_workspace_objects.bulk_create([sim])
    t.scope["agent_definition_id"] = str(agent.id)
    assert {
        m["name"]
        for m in definitions(
            t, category="eval_metric", source="simulation", per_eval_config=True
        )
    } == {str(sim.id)}
    assert {
        m["name"]
        for m in definitions(
            t, category="eval_metric", source="prompts", per_eval_config=True
        )
    } == {str(prompt_config.id)}
    serializer = DashboardFilterValuesQuerySerializer(
        data={
            "property_id": f"eval_config:{prompt_config.id}",
            "source": "prompts",
            "page_size": 10,
        }
    )
    assert serializer.is_valid(), serializer.errors
    request = SimpleNamespace(
        workspace=t.workspace,
        organization=t.organization,
        user=t.user,
        auth=None,
        query_params={},
        validated_query_data=serializer.validated_data,
    )
    endpoint = inspect.unwrap(DashboardViewSet.filter_values)
    result = endpoint(DashboardViewSet(), request)
    assert result.status_code == 200, result.data
    assert result.data["result"]["values"][0]["value"] == "Current"
    EvalTemplate.no_workspace_objects.filter(pk=template.id).update(choices=["Edited"])
    assert (
        endpoint(DashboardViewSet(), request).data["result"]["values"][0]["value"]
        == "Edited"
    )
    PromptTemplate.no_workspace_objects.filter(pk=prompt.id).update(deleted=True)
    RunTest.no_workspace_objects.filter(pk=run.id).update(deleted=True)
    assert (
        definitions(
            t, category="eval_metric", source="simulation", per_eval_config=True
        )
        == ()
    )
    assert (
        definitions(t, category="eval_metric", source="prompts", per_eval_config=True)
        == ()
    )


def test_real_clickhouse_grouped_observed_index_and_scoped_keysets():
    import os
    from pathlib import Path

    import clickhouse_connect

    from tracer.services.clickhouse.v2.property_catalog.models import PropertyCategory

    host = os.environ.get("OBSERVED_CATALOG_TEST_CH_HOST")
    if not host:
        pytest.skip("requires an explicitly isolated observed catalog test ClickHouse")
    assert host in {"clickhouse", "127.0.0.1", "localhost"}
    database = "test_observed_api_" + uuid4().hex
    kwargs = {
        "host": host,
        "port": int(os.environ.get("OBSERVED_CATALOG_TEST_CH_PORT", "8123")),
        "username": os.environ.get("OBSERVED_CATALOG_TEST_CH_USER", "test"),
        "password": os.environ.get("OBSERVED_CATALOG_TEST_CH_PASSWORD", "test"),
    }
    admin = clickhouse_connect.get_client(**kwargs)
    admin.command(f"CREATE DATABASE {database}")
    client = clickhouse_connect.get_client(**kwargs, database=database)
    read_user = database + "_reader"
    try:
        ddl = (
            Path(__file__).parents[1]
            / "services/clickhouse/v2/observed_catalog/schema.sql"
        ).read_text()
        for statement in ddl.split(";"):
            if "CREATE TABLE" in statement:
                client.command(statement)

        class HTTPExecutor:
            def execute(self, sql, params, **options):
                result = client.query(
                    sql, parameters=params, settings={"max_threads": 1}
                )
                return SimpleNamespace(data=list(result.named_results()))

        def api_page(action):
            # Real views/readers/ClickHouse indexes, isolated from native PG
            # definitions. No spans table exists in this synthetic database:
            # picker success must depend only on the index page it reads.
            from django.test import override_settings

            from tracer.tests.test_unified_property_catalog_api import _request
            from tracer.views.dashboard import DashboardViewSet

            req = _request(
                project_ids=[PROJECT],
                category="",
                search="",
                page_size=1,
                property_id="custom_attribute:key",
                _property_kind="custom_attribute",
                metric_name="key",
                metric_type="custom_attribute",
            )
            req.workspace.id = req.workspace.pk = WS
            req.organization.id = req.organization.pk = ORG
            definitions = Mock()
            definitions.read_page.return_value = ()
            definitions.category_counts.side_effect = lambda **_: dict.fromkeys(
                PropertyCategory, 0
            )
            with (
                override_settings(PROPERTY_CATALOG_DATABASE=database),
                patch(
                    "tracer.views.dashboard.resolve_property_catalog_project_scope",
                    return_value=[PROJECT],
                ),
                patch(
                    "tracer.views.dashboard.resolve_property_catalog_agent_scope",
                    return_value="",
                ),
                patch(
                    "tracer.views.dashboard.PropertyCatalogReader",
                    side_effect=lambda **kw: PropertyCatalogReader(
                        HTTPExecutor(), definition_source=definitions, **kw
                    ),
                ),
                patch(
                    "tracer.views.dashboard.PropertyCatalogValueReader",
                    side_effect=lambda **kw: PropertyCatalogValueReader(
                        HTTPExecutor(), trace_execute=no_rows, **kw
                    ),
                ),
                patch(
                    "tracer.services.clickhouse.client.ClickHouseClient"
                ) as extra_client,
            ):
                response = inspect.unwrap(getattr(DashboardViewSet, action))(
                    DashboardViewSet(), req
                )
            assert response.status_code == 200, response.data
            result = response.data["result"]
            assert (
                result["query_complete"] is True
                and result["query_status"] == "complete"
            )
            assert result["query_exact"] is False
            assert not {"coverage_reason", "coverage_floor"} & result.keys()
            extra_client.assert_not_called()
            return result

        empty_page = api_page("metrics")
        assert empty_page["metrics"] == []
        assert empty_page["category_counts"]["all"] == 0
        assert empty_page["category_counts_exact"] is True
        assert api_page("filter_values")["values"] == []

        rows = [value_row("a"), value_row("b")]
        keys = [ORG, WS, PROJECT, "custom_attribute", "key", "string", "key"]
        foreign_scopes = {
            "organization": (str(uuid4()), WS, PROJECT),
            "workspace": (ORG, str(uuid4()), PROJECT),
            "project": (ORG, WS, str(uuid4())),
        }
        foreign_key_names = {f"foreign_{boundary}_key" for boundary in foreign_scopes}
        client.insert(
            "observed_attribute_keys",
            [
                keys + [rows[0]["first_seen"], rows[0]["last_seen"]],
                keys + [rows[0]["first_seen"], rows[0]["last_seen"]],
                *[
                    [
                        *scope,
                        "custom_attribute",
                        f"foreign_{boundary}_key",
                        "string",
                        f"foreign_{boundary}_key",
                        rows[0]["first_seen"],
                        rows[0]["last_seen"],
                    ]
                    for boundary, scope in foreign_scopes.items()
                ],
                [
                    ORG,
                    WS,
                    PROJECT,
                    "custom_attribute",
                    "",
                    "string",
                    "",
                    rows[0]["first_seen"],
                    rows[0]["last_seen"],
                ],
            ],
            column_names=[
                "organization_id",
                "workspace_id",
                "project_id",
                "source_kind",
                "attribute_key",
                "attribute_type",
                "key_folded",
                "first_seen",
                "last_seen",
            ],
        )
        value_columns = [
            "organization_id",
            "workspace_id",
            "project_id",
            "source_kind",
            "attribute_key",
            "attribute_type",
            "value_fingerprint",
            "value_json",
            "value_search_text_folded",
            "first_seen",
            "last_seen",
        ]
        values = [
            [ORG, WS, PROJECT, "custom_attribute", "key", "string"]
            + [row[k] for k in value_columns[6:]]
            for row in rows
        ]
        # Foreign values share the queried key, but cannot merge into its values.
        foreign_values = []
        foreign_value_names = {
            f"foreign_{boundary}_value" for boundary in foreign_scopes
        }
        for boundary, scope in foreign_scopes.items():
            row = value_row(f"foreign_{boundary}_value")
            foreign_values.append(
                [*scope, "custom_attribute", "key", "string"]
                + [row[field] for field in value_columns[6:]]
            )
        client.insert(
            "observed_attribute_values",
            values + values + foreign_values,
            column_names=value_columns,
        )
        populated_page = api_page("metrics")
        assert [item["name"] for item in populated_page["metrics"]] == ["key"]
        assert populated_page["category_counts"]["all"] == 1
        assert populated_page["category_counts"]["custom_attribute"] == 1
        value_page = api_page("filter_values")
        assert value_page["values"] == [{"value": "a", "type": "string", "label": "a"}]
        assert value_page["has_more"] and value_page["next_cursor"]
        reader = PropertyCatalogValueReader(
            HTTPExecutor(), catalog_database=database, trace_execute=no_rows
        )
        all_values = reader.read_page(scope=SCOPE, query=VALUE_QUERY, page_size=10)
        visible_values = {item.value for item in all_values.values}
        assert len(all_values.values) == 2 and not all_values.has_more
        assert visible_values == {"a", "b"}
        assert visible_values.isdisjoint(foreign_value_names)
        first = reader.read_page(scope=SCOPE, query=VALUE_QUERY, page_size=1)
        assert len(first.values) == 1 and first.has_more
        second = reader.read_page(
            scope=SCOPE, query=VALUE_QUERY, page_size=1, cursor_token=first.next_cursor
        )
        assert not second.has_more and {
            first.values[0].value,
            second.values[0].value,
        } == {"a", "b"}
        native = Mock()
        native.read_page.return_value = ()
        native.category_counts.side_effect = lambda **_: dict.fromkeys(
            PropertyCategory, 0
        )
        keypage = PropertyCatalogReader(
            HTTPExecutor(), catalog_database=database, definition_source=native
        ).read_page(scope=SCOPE, query=QUERY, page_size=10, include_counts=True)
        visible_keys = {metric["name"] for metric in keypage.metrics}
        assert len(keypage.metrics) == 1 and not keypage.has_more
        assert visible_keys == {"key"}
        assert visible_keys.isdisjoint(foreign_key_names)
        assert keypage.category_counts_exact
        assert keypage.category_counts["custom_attribute"] == 1
        assert keypage.category_counts["all"] == 1
        client.insert(
            "observed_attribute_keys",
            [
                [
                    ORG,
                    WS,
                    PROJECT,
                    "custom_attribute",
                    key,
                    "string",
                    key.casefold(),
                    rows[0]["first_seen"],
                    rows[0]["last_seen"],
                ]
                for key in EXACT_ATTRIBUTE_KEYS
            ],
            column_names=[
                "organization_id",
                "workspace_id",
                "project_id",
                "source_kind",
                "attribute_key",
                "attribute_type",
                "key_folded",
                "first_seen",
                "last_seen",
            ],
        )
        keyreader = PropertyCatalogReader(
            HTTPExecutor(), catalog_database=database, definition_source=native
        )
        names, cursor = [], None
        for _ in range(5):
            page = keyreader.read_page(
                scope=SCOPE, query=QUERY, page_size=1, cursor_token=cursor
            )
            names.extend(metric["name"] for metric in page.metrics)
            if not page.has_more:
                break
            cursor = page.next_cursor
        assert names == sorted(
            ["key", *EXACT_ATTRIBUTE_KEYS], key=lambda key: (key.casefold(), key)
        )
        for search, role, expected in (
            ("", "", 4),
            ("KeY", "", 1),
            ("unmatched", "", 0),
            ("%", "", 0),
            ("", "metric", 0),
            ("", "dimension", 4),
        ):
            page = keyreader.read_page(
                scope=SCOPE,
                query={**QUERY, "search": search, "role": role},
                page_size=1,
                include_counts=True,
            )
            assert page.category_counts_exact
            assert page.category_counts["all"] == expected
            assert len(page.metrics) == min(expected, 1)
        for key in EXACT_ATTRIBUTE_KEYS:
            client.insert(
                "observed_attribute_values",
                [
                    [ORG, WS, PROJECT, "custom_attribute", key, "string"]
                    + [row[field] for field in value_columns[6:]]
                    for row in rows
                ],
                column_names=value_columns,
            )
            query = {"property_id": "custom_attribute:" + key, "source": "traces"}
            first = reader.read_page(scope=SCOPE, query=query, page_size=1)
            second = reader.read_page(
                scope=SCOPE, query=query, page_size=1, cursor_token=first.next_cursor
            )
            assert {first.values[0].value, second.values[0].value} == {"a", "b"}
            assert not second.has_more
        # The actual ClickHouse path must preserve eligible strings after JSON
        # escaping/case folding and continue through them without a size error.
        boundary_rows = [value_row(value) for value in BOUNDARY_STRING_VALUES]
        client.insert(
            "observed_attribute_values",
            [
                [ORG, WS, PROJECT, "custom_attribute", "key", "string"]
                + [row[field] for field in value_columns[6:]]
                for row in boundary_rows
            ],
            column_names=value_columns,
        )
        found, cursor = [], None
        for _ in range(6):
            page = reader.read_page(
                scope=SCOPE, query=VALUE_QUERY, page_size=1, cursor_token=cursor
            )
            found.extend(item.value for item in page.values)
            if not page.has_more:
                break
            cursor = page.next_cursor
        assert set(found) == {"a", "b", *BOUNDARY_STRING_VALUES}
        native_port = os.environ.get("OBSERVED_CATALOG_TEST_NATIVE_PORT")
        if native_port:
            from django.test import override_settings

            from tracer.services.clickhouse.application_read_policy import (
                application_read_context,
            )
            from tracer.services.clickhouse.v2.property_catalog.connection import (
                reset_property_catalog_read_client,
            )

            admin.command(
                f"CREATE USER {read_user} IDENTIFIED WITH sha256_password BY 'fixture' SETTINGS readonly=2"
            )
            admin.command(f"GRANT SELECT ON {database}.* TO {read_user}")
            try:
                with (
                    override_settings(
                        PROPERTY_CATALOG_CH_HOST=host,
                        PROPERTY_CATALOG_CH_PORT=int(native_port),
                        PROPERTY_CATALOG_DATABASE=database,
                        PROPERTY_CATALOG_CH_USER=read_user,
                        PROPERTY_CATALOG_CH_PASSWORD="fixture",
                    ),
                    application_read_context(True),
                ):
                    native_page = PropertyCatalogValueReader(
                        catalog_database=database, trace_execute=no_rows
                    ).read_page(scope=SCOPE, query=VALUE_QUERY, page_size=10)
                assert not native_page.has_more
                assert {item.value for item in native_page.values} == set(found)
            finally:
                reset_property_catalog_read_client()
    finally:
        client.close()
        admin.command(f"DROP USER IF EXISTS {read_user}")
        admin.command(f"DROP DATABASE {database}")
        admin.close()


# --- Values holding a URL are decided by their source traces ----------------------
#
# The real reader reads its page from an observed value index, and the source
# traces of each value holding a URL, with their recording evidence, from a v2
# ``spans`` table (002, then 013, as deployed), both in one owned test
# database. Each value is decided when its page is read.

_SPAN_SCHEMA = pathlib.Path(__file__).parents[1] / "services/clickhouse/v2/schema"
_OBSERVED_SCHEMA = _SPAN_SCHEMA.parent / "observed_catalog" / "schema.sql"
_AT = datetime(2026, 12, 1, 12, tzinfo=UTC)
_URL_KEY = "page.url"
_URL_QUERY = {"property_id": f"custom_attribute:{_URL_KEY}", "source": "traces"}
_MODEL_QUERY = {"property_id": "system_attribute:traces:model", "source": "traces"}
_LINK_KEY = "fi.simulator.call_execution_id"
_SOURCE_MARK = "AS sv_value"
_EVIDENCE_MARK = "groupUniqArrayIf"
_TENANT_COLUMNS = [
    "organization_id",
    "workspace_id",
    "project_id",
    "source_kind",
    "attribute_key",
    "attribute_type",
]
_OBSERVED_KEY_COLUMNS = [*_TENANT_COLUMNS, "key_folded", "first_seen", "last_seen"]
_OBSERVED_VALUE_COLUMNS = [
    *_TENANT_COLUMNS,
    "value_fingerprint",
    "value_json",
    "value_search_text_folded",
    "first_seen",
    "last_seen",
]
_SPAN_INSERT = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
    "name, model, attrs_string, attributes_extra, metadata, resource_attrs) "
    "SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'), "
    "%(trace)s, concat(%(span)s, toString(number)), 'span', %(model)s, "
    "mapFromArrays(CAST(%(keys)s, 'Array(String)'), "
    "CAST(%(values)s, 'Array(String)')), "
    "'{}', CAST('{}', 'JSON'), CAST('{}', 'JSON') "
    "FROM numbers(%(count)s)"
)
_NUMBERED_SPANS_INSERT = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
    "name, attrs_string, attributes_extra, metadata, resource_attrs) "
    "SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'), "
    "%(trace)s, concat(%(span)s, toString(number)), 'span', "
    "map(%(key)s, concat(%(prefix)s, toString(number))), "
    "'{}', CAST('{}', 'JSON'), CAST('{}', 'JSON') "
    "FROM numbers(%(count)s)"
)


class _CatalogExecutor:
    """The observed value index over HTTP, as the reader harness above reads
    it."""

    def __init__(self, client):
        self.client = client

    def execute(self, sql, params, **options):
        result = self.client.query(sql, parameters=params, settings={"max_threads": 1})
        return SimpleNamespace(data=list(result.named_results()))


class _SourceStore:
    """One owned test database holding the observed value index (read over
    HTTP) and the v2 ``spans`` table (read natively, as the trace store is)."""

    def __init__(self, database, catalog, spans):
        self.database = database
        self.catalog = catalog
        self.spans = spans
        self.sent = []

    def execute(self, sql, params, settings, timeout_ms):
        """The trace store as the source and evidence statements reach it:
        each sent with its own settings and the time left, and recorded."""
        self.sent.append((sql, params, settings))
        rows, columns = self.spans.execute(
            sql,
            params,
            with_column_types=True,
            settings={**settings, "max_execution_time": timeout_ms / 1000},
        )
        names = [name for name, _type in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]

    def reader(self, organization=None, *, trace_execute=None, deadline=None):
        return PropertyCatalogValueReader(
            _CatalogExecutor(self.catalog),
            catalog_database=self.database,
            deadline=deadline,
            organization=organization,
            trace_execute=trace_execute or self.execute,
        )

    def view_reader(self, trace_execute=None):
        """The reader the catalog view builds, on this store. It takes the
        view's own arguments, the organization included, and no other."""

        def build(*, catalog_database, deadline, organization):
            return PropertyCatalogValueReader(
                _CatalogExecutor(self.catalog),
                catalog_database=catalog_database,
                deadline=deadline,
                organization=organization,
                trace_execute=trace_execute or self.execute,
            )

        return build

    def span(
        self,
        project,
        trace,
        *,
        at,
        value=None,
        key=_URL_KEY,
        link=None,
        model="",
        count=1,
    ):
        """``count`` spans of a trace starting ``at``, holding ``value`` under
        ``key``, a link to the call ``link``, and ``model``, where given."""
        strings = {}
        if value is not None:
            strings[key] = value
        if link is not None:
            strings[_LINK_KEY] = link
        self.spans.execute(
            _SPAN_INSERT,
            {
                "project": project,
                "start": at.strftime("%Y-%m-%d %H:%M:%S.%f"),
                "trace": trace,
                "span": f"{uuid4().hex}-",
                "model": model,
                "keys": list(strings),
                "values": list(strings.values()),
                "count": count,
            },
        )

    def numbered_spans(self, project, trace, *, at, prefix, count, key=_URL_KEY):
        """``count`` spans of a trace, each holding its own value under
        ``key``: ``prefix`` and its number."""
        self.spans.execute(
            _NUMBERED_SPANS_INSERT,
            {
                "project": project,
                "start": at.strftime("%Y-%m-%d %H:%M:%S.%f"),
                "trace": trace,
                "span": f"{uuid4().hex}-",
                "key": key,
                "prefix": prefix,
                "count": count,
            },
        )

    def delete(self, project, trace):
        """Delete every span of a trace as the application does: a copy of
        each stored row, marked deleted, at a newer version."""
        self.spans.execute(
            "INSERT INTO spans SELECT * REPLACE "
            "(1 AS is_deleted, _version + 1 AS _version) FROM spans "
            "WHERE project_id = toUUID(%(project)s) AND trace_id = %(trace)s",
            {"project": project, "trace": trace},
        )

    def index(self, scope, seen, *, key=_URL_KEY, source_kind="custom_attribute"):
        """Index each value of ``seen`` (value: its first and last sighting)
        under ``key`` in the scope's first project, as the collector does."""
        tenant = [
            scope["organization_id"],
            scope["workspace_id"],
            scope["project_ids"][0],
            source_kind,
            key,
            "string",
        ]
        first = min(first_seen for first_seen, _ in seen.values())
        last = max(last_seen for _, last_seen in seen.values())
        self.catalog.insert(
            "observed_attribute_keys",
            [[*tenant, key.casefold(), first, last]],
            column_names=_OBSERVED_KEY_COLUMNS,
        )
        rows = []
        for value, (first_seen, last_seen) in seen.items():
            row = value_row(value)
            rows.append(
                [
                    *tenant,
                    row["value_fingerprint"],
                    row["value_json"],
                    row["value_search_text_folded"],
                    first_seen,
                    last_seen,
                ]
            )
        self.catalog.insert(
            "observed_attribute_values", rows, column_names=_OBSERVED_VALUE_COLUMNS
        )


@pytest.fixture(scope="module")
def catalog_sources():
    from conftest import (
        _ch_test_native_client,
        _ch_test_owned_database,
        _open_ch_test_http_client,
    )
    from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements

    with (
        _ch_test_owned_database("test_catalog_sources_") as database,
        _ch_test_native_client(database=database) as spans,
    ):
        for name in ("002_spans_v2.sql", "013_attributes_extra_as_string.sql"):
            for sql in split_statements((_SPAN_SCHEMA / name).read_text()):
                spans.execute(sql)
        spans.execute("ALTER TABLE spans REMOVE TTL")
        spans.execute("SYSTEM STOP MERGES spans")
        catalog = _open_ch_test_http_client(database=database)
        try:
            for statement in _OBSERVED_SCHEMA.read_text().split(";"):
                if "CREATE TABLE" in statement:
                    catalog.command(statement)
            yield _SourceStore(database, catalog, spans)
        finally:
            catalog.close()


def _source_scope(organization_id=None, workspace_id=None, projects=1):
    return {
        "organization_id": organization_id or str(uuid4()),
        "workspace_id": workspace_id or str(uuid4()),
        "project_ids": [str(uuid4()) for _ in range(projects)],
        "principal_id": "user-1",
        "auth_id": "token-1",
        "auth_type": "api_key",
    }


def _view_scope(organization, workspace):
    """One new project of the request's organization and workspace, as the
    catalog view binds its scope."""
    return _source_scope(str(organization.pk), str(workspace.pk))


def _withheld_call(organization, workspace):
    """A call of the organization whose run keeps no recordings."""
    from simulate.tests.test_call_recording_read_paths import _own, _voice_run

    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    return str(call.id)


def _kept_call(organization, workspace):
    """A call of the organization whose run keeps its recordings."""
    from simulate.tests.test_call_recording_read_paths import _voice_run

    _, _, (call,) = _voice_run(organization, workspace)
    return str(call.id)


def _read_all(reader, scope, *, query=None, page_size=10, new_reader=None):
    """Every page of the scope's value index, read through its cursor. With
    ``new_reader``, each page is read by a reader of its own, as each request
    builds one: a reader's read budget is one request's."""
    pages = []
    cursor = None
    for _ in range(20):
        if new_reader is not None:
            reader = new_reader()
        page = reader.read_page(
            scope=scope,
            query=query or _URL_QUERY,
            page_size=page_size,
            cursor_token=cursor,
        )
        pages.append(page)
        if not page.has_more:
            return pages
        cursor = page.next_cursor
    raise AssertionError("the cursor never reached the end of the index")


def _served(pages):
    return [value.value for page in pages for value in page.values]


def _fingerprint(value):
    return encode_catalog_scalar(value).fingerprint


def _ordered(first_template, second_template):
    """A value of each template, the first sorting before the second in the
    index, so a page of one value examines the first alone."""
    first = min((first_template.format(i) for i in range(16)), key=_fingerprint)
    second = max((second_template.format(i) for i in range(16)), key=_fingerprint)
    assert _fingerprint(first) < _fingerprint(second)
    return first, second


def _failure(kind):
    """A deadline error, or a ClickHouse error that is no cap overrun."""
    if kind == "deadline":
        return read_budget.ReadDeadlineExceeded("read deadline exceeded")
    return ServerException(
        "DB::Exception: too many simultaneous queries",
        code=ErrorCodes.TOO_MANY_SIMULTANEOUS_QUERIES,
    )


def _evidence_failing(store, error):
    """``store.execute``, with every evidence statement raising ``error``."""

    def execute(sql, params, settings, timeout_ms):
        if _EVIDENCE_MARK in sql:
            raise error
        return store.execute(sql, params, settings, timeout_ms)

    return execute


def _evidence_rows_dropped(store):
    """``store.execute``, with every evidence statement answering no row."""

    def execute(sql, params, settings, timeout_ms):
        rows = store.execute(sql, params, settings, timeout_ms)
        return [] if _EVIDENCE_MARK in sql else rows

    return execute


def _view_page(
    store,
    organization,
    workspace,
    scope,
    *,
    page_size=10,
    cursor=None,
    trace_execute=None,
):
    """The catalog page ``filter_values`` serves a request of ``organization``
    over the scope's projects, its reader on ``store``."""
    from django.test import override_settings

    from tracer.tests.test_unified_property_catalog_api import _request
    from tracer.views.dashboard import DashboardViewSet

    projects = list(scope["project_ids"])
    request = _request(
        project_ids=projects,
        category="",
        search="",
        page_size=page_size,
        cursor=cursor,
        property_id=_URL_QUERY["property_id"],
        _property_kind="custom_attribute",
        metric_name=_URL_KEY,
        metric_type="custom_attribute",
    )
    request.organization = request.user.organization = organization
    request.workspace.id = request.workspace.pk = workspace.pk
    with (
        override_settings(PROPERTY_CATALOG_DATABASE=store.database),
        patch(
            "tracer.views.dashboard.resolve_property_catalog_project_scope",
            return_value=projects,
        ),
        patch(
            "tracer.views.dashboard.PropertyCatalogValueReader",
            side_effect=store.view_reader(trace_execute),
        ),
    ):
        response = inspect.unwrap(DashboardViewSet.filter_values)(
            DashboardViewSet(), request
        )
    assert response.status_code == 200, response.data
    return response.data["result"]


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_serves_an_allowed_url_outside_the_value_sample(
    catalog_sources, organization, workspace
):
    # The organization has a call elsewhere, so every source trace is read.
    _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = "https://files.example.test/outside-the-sample.pdf"
    oldest = _AT - timedelta(days=3)
    # 199 recent spans of the key with distinct ordinary values, and the URL on
    # one old span of a trace of its own: a reader that sampled the newest
    # spans of the key would not reach it.
    catalog_sources.numbered_spans(
        project, uuid4().hex, at=_AT, prefix="plain-", count=199
    )
    catalog_sources.span(project, uuid4().hex, at=oldest, value=url)
    seen = {f"plain-{index}": (_AT, _AT) for index in range(199)}
    seen[url] = (oldest, oldest)
    catalog_sources.index(scope, seen)

    def new_reader():
        return catalog_sources.reader(organization)

    pages = _read_all(new_reader(), scope, page_size=50, new_reader=new_reader)

    served = _served(pages)
    assert url in served and len(set(served)) == len(served) == 200
    assert all(page.complete for page in pages)
    # Each page's cursor moves past the last value of the page before it.
    orders = [
        decode_property_catalog_value_cursor(
            page.next_cursor, scope=scope, query=_URL_QUERY, page_size=50
        ).order
        for page in pages[:-1]
    ]
    assert len(pages) == 4 and orders == sorted(set(orders))


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_withholds_a_url_whose_sources_are_all_withheld(
    catalog_sources, organization, workspace
):
    withheld = _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = "https://files.example.test/withheld-recording.wav"
    for minutes in (0, 5):
        trace = uuid4().hex
        at = _AT - timedelta(minutes=minutes)
        catalog_sources.span(project, trace, at=at, value=url)
        # Another span of the trace links a call whose run keeps no recordings.
        catalog_sources.span(project, trace, at=at, link=withheld)
    catalog_sources.index(
        scope, {url: (_AT - timedelta(minutes=5), _AT), "plain": (_AT, _AT)}
    )
    catalog_sources.sent.clear()

    (page,) = _read_all(catalog_sources.reader(organization), scope)

    assert _served([page]) == ["plain"]
    # Withheld by its verdict: the page is complete and carries no mark of it.
    assert page.complete and page.next_cursor is None
    assert any(_EVIDENCE_MARK in sql for sql, _, _ in catalog_sources.sent)


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize(
    "older,statements",
    [(timedelta(minutes=10), 1), (timedelta(hours=3), 2)],
    ids=["within-the-first-window", "hours-older"],
)
def test_catalog_serves_a_url_of_an_allowed_trace_beside_a_withheld_trace_on_many_spans(
    catalog_sources, organization, workspace, older, statements
):
    withheld = _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = "https://files.example.test/shared-recording.wav"
    withheld_trace = uuid4().hex
    # The withheld trace holds the URL on 20 spans, every one newer than the
    # one span of the allowed trace that holds it.
    catalog_sources.span(project, withheld_trace, at=_AT, value=url, count=20)
    catalog_sources.span(project, withheld_trace, at=_AT, link=withheld)
    catalog_sources.span(project, uuid4().hex, at=_AT - older, value=url)
    catalog_sources.index(scope, {url: (_AT - older, _AT)})
    catalog_sources.sent.clear()

    (page,) = _read_all(catalog_sources.reader(organization), scope)

    assert _served([page]) == [url] and page.complete
    # Within an hour of the value's last sighting the first statement finds
    # both traces; hours older, the second, over its whole range, does.
    sent = catalog_sources.sent
    assert len([sql for sql, _, _ in sent if _SOURCE_MARK in sql]) == statements


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_omits_a_url_with_no_current_source(
    catalog_sources, organization, workspace
):
    _withheld_call(organization, workspace)
    scope = _source_scope()
    url = "https://files.example.test/no-longer-held.wav"
    # Indexed, but no span of the scope holds it.
    catalog_sources.index(scope, {url: (_AT, _AT), "plain": (_AT, _AT)})
    catalog_sources.sent.clear()

    (page,) = _read_all(catalog_sources.reader(organization), scope)

    assert _served([page]) == ["plain"]
    assert page.complete is False
    assert any(_SOURCE_MARK in sql for sql, _, _ in catalog_sources.sent)


def _hold_urls(store, project, urls, *, link=None):
    """Each URL on a trace of its own in ``project``; with ``link``, another
    span of the trace links that call, so a call whose run keeps no recordings
    decides the trace."""
    for url in urls:
        trace = uuid4().hex
        store.span(project, trace, at=_AT, value=url)
        if link is not None:
            store.span(project, trace, at=_AT, link=link)


def _cursor_payload(token):
    return signing.loads(token, salt=PROPERTY_CATALOG_VALUE_CURSOR_SALT)


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_cursor_after_a_withheld_value_reads_as_after_a_served_one(
    catalog_sources, organization, workspace
):
    withheld = _withheld_call(organization, workspace)
    # One scope whose first value is withheld, one whose first value is served.
    withheld_scope = _source_scope()
    (withheld_project,) = withheld_scope["project_ids"]
    url, plain = _ordered("https://files.example.test/withheld-{}.wav", "plain-{}")
    _hold_urls(catalog_sources, withheld_project, [url], link=withheld)
    catalog_sources.index(withheld_scope, {url: (_AT, _AT), plain: (_AT, _AT)})
    served_scope = _source_scope()
    (served_project,) = served_scope["project_ids"]
    first_kept, second_kept = sorted(
        (f"https://files.example.test/kept-{index}.wav" for index in range(2)),
        key=_fingerprint,
    )
    _hold_urls(catalog_sources, served_project, [first_kept, second_kept])
    catalog_sources.index(
        served_scope, {first_kept: (_AT, _AT), second_kept: (_AT, _AT)}
    )
    after_withheld = catalog_sources.reader(organization).read_page(
        scope=withheld_scope, query=_URL_QUERY, page_size=1
    )
    after_served = catalog_sources.reader(organization).read_page(
        scope=served_scope, query=_URL_QUERY, page_size=1
    )

    assert after_withheld.values == () and after_withheld.has_more
    assert [value.value for value in after_served.values] == [first_kept]
    assert after_served.has_more
    withheld_payload = _cursor_payload(after_withheld.next_cursor)
    served_payload = _cursor_payload(after_served.next_cursor)
    # Both cursors are one form: the same keys and the same kind of position,
    # a fingerprint and no text of the value.
    assert set(withheld_payload) == set(served_payload)
    for payload, value in ((withheld_payload, url), (served_payload, first_kept)):
        rank, fingerprint, text = payload["order"]
        assert (rank, fingerprint, text) == (1, _fingerprint(value), "~")
        assert value not in json.dumps(payload)


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_returns_an_empty_page_with_a_cursor_after_a_full_cap_of_withheld_values(
    catalog_sources, organization, workspace, monkeypatch
):
    withheld = _withheld_call(organization, workspace)
    monkeypatch.setattr(value_reader, "PROPERTY_CATALOG_URL_VALUES_PER_READ", 2)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    urls = sorted(
        (f"https://files.example.test/cap-{index}.pdf" for index in range(5)),
        key=_fingerprint,
    )
    # The first two in the index are withheld, the other three kept.
    _hold_urls(catalog_sources, project, urls[:2], link=withheld)
    _hold_urls(catalog_sources, project, urls[2:])
    catalog_sources.index(scope, dict.fromkeys(urls, (_AT, _AT)))

    def reader():
        # One reader, one read budget, for each request.
        return catalog_sources.reader(organization)

    first = reader().read_page(scope=scope, query=_URL_QUERY, page_size=10)

    assert first.values == () and first.has_more and first.complete
    order = decode_property_catalog_value_cursor(
        first.next_cursor, scope=scope, query=_URL_QUERY, page_size=10
    ).order
    # The normal position of a URL value: its fingerprint, no text.
    assert order == (1, _fingerprint(urls[1]), "~")
    cursor_text = json.dumps(_cursor_payload(first.next_cursor))
    assert all(url not in cursor_text for url in urls)
    second = reader().read_page(
        scope=scope, query=_URL_QUERY, page_size=10, cursor_token=first.next_cursor
    )
    # The next read advances past the withheld values.
    assert [value.value for value in second.values] == urls[2:4]
    assert second.has_more
    third = reader().read_page(
        scope=scope, query=_URL_QUERY, page_size=10, cursor_token=second.next_cursor
    )
    assert [value.value for value in third.values] == urls[4:]
    assert not third.has_more and third.next_cursor is None


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_examines_withheld_values_again_and_never_serves_them(
    catalog_sources, organization, workspace, monkeypatch
):
    withheld = _withheld_call(organization, workspace)
    monkeypatch.setattr(value_reader, "PROPERTY_CATALOG_URL_VALUES_PER_READ", 2)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    urls = sorted(
        (f"https://files.example.test/again-{index}.pdf" for index in range(4)),
        key=_fingerprint,
    )
    kept_first, withheld_a, withheld_b, kept_last = urls
    _hold_urls(catalog_sources, project, [kept_first, kept_last])
    _hold_urls(catalog_sources, project, [withheld_a, withheld_b], link=withheld)
    catalog_sources.index(scope, dict.fromkeys(urls, (_AT, _AT)))

    def read(cursor):
        catalog_sources.sent.clear()
        # One reader, one read budget, for each request.
        page = catalog_sources.reader(organization).read_page(
            scope=scope, query=_URL_QUERY, page_size=10, cursor_token=cursor
        )
        examined = {
            value
            for sql, params, _ in catalog_sources.sent
            if _SOURCE_MARK in sql
            for value in params["sv_values"]
        }
        return page, examined

    first, first_examined = read(None)
    # The read examined the first value and one withheld value, served the
    # first, and its cursor resumes after the value it served.
    assert [value.value for value in first.values] == [kept_first]
    assert first_examined == {kept_first, withheld_a}
    first_order = decode_property_catalog_value_cursor(
        first.next_cursor, scope=scope, query=_URL_QUERY, page_size=10
    ).order
    assert first_order == (1, _fingerprint(kept_first), "~")

    second, second_examined = read(first.next_cursor)
    # The withheld value is examined again, and not served.
    assert withheld_a in second_examined
    assert second.values == () and second.has_more

    third, third_examined = read(second.next_cursor)
    assert [value.value for value in third.values] == [kept_last]
    assert not third.has_more
    assert withheld_a not in third_examined and withheld_b not in third_examined


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_reaches_the_end_past_more_withheld_values_than_the_cap(
    catalog_sources, organization, workspace, monkeypatch
):
    withheld = _withheld_call(organization, workspace)
    monkeypatch.setattr(value_reader, "PROPERTY_CATALOG_URL_VALUES_PER_READ", 2)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    urls = [f"https://files.example.test/run-{index}.pdf" for index in range(7)]
    _hold_urls(catalog_sources, project, urls, link=withheld)
    catalog_sources.index(scope, dict.fromkeys(urls, (_AT, _AT)))

    def new_reader():
        return catalog_sources.reader(organization)

    # _read_all fails where the cursor never reaches the end of the index.
    pages = _read_all(new_reader(), scope, new_reader=new_reader)

    assert _served(pages) == []
    assert all(page.complete for page in pages)
    # Seven withheld values at two a read: four reads, each cursor further on
    # than the one before it, and the last page has none.
    assert len(pages) == 4 and not pages[-1].has_more
    assert pages[-1].next_cursor is None
    orders = [
        decode_property_catalog_value_cursor(
            page.next_cursor, scope=scope, query=_URL_QUERY, page_size=10
        ).order
        for page in pages[:-1]
    ]
    assert orders == sorted(set(orders))


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize(
    "verdict,complete",
    [
        ("over_the_evidence_bound", True),
        ("unknown_organization", True),
        ("missing_row", False),
        ("store_error", False),
        ("deadline", False),
    ],
)
def test_catalog_never_serves_a_url_on_a_strict_missing_or_unknown_verdict(
    catalog_sources, organization, workspace, monkeypatch, verdict, complete
):
    _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = f"https://files.example.test/{verdict}.wav"
    trace = uuid4().hex
    # Two spans and no link: within the bounds, kept by the absence of any.
    catalog_sources.span(project, trace, at=_AT, value=url, count=2)
    catalog_sources.index(scope, {url: (_AT, _AT), "plain": (_AT, _AT)})
    reader_organization = organization
    execute = catalog_sources.execute
    if verdict == "over_the_evidence_bound":
        monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 1)
    elif verdict == "unknown_organization":
        catalog_sources.span(project, trace, at=_AT, link=str(uuid4()))
        reader_organization = None
    elif verdict == "missing_row":
        execute = _evidence_rows_dropped(catalog_sources)
    else:
        execute = _evidence_failing(catalog_sources, _failure(verdict))
    catalog_sources.sent.clear()
    reader = catalog_sources.reader(reader_organization, trace_execute=execute)

    (page,) = _read_all(reader, scope)

    # Strict, withheld and unknown verdicts never allow the value; only a
    # verdict not reached marks the page incomplete.
    assert _served([page]) == ["plain"]
    assert page.complete is complete
    assert any("AS ev_rows" in sql for sql, _, _ in catalog_sources.sent)


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_reads_no_evidence_in_an_organization_without_calls(
    catalog_sources, organization
):
    # A known organization with no simulation call, where no value names a
    # call or a mark: the evidence read does not run, as on every trace-wide
    # surface, and a value is still served only by a source trace it has.
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = "https://files.example.test/no-calls.wav"
    gone = "https://files.example.test/no-calls-gone.wav"
    catalog_sources.span(project, uuid4().hex, at=_AT, value=url)
    catalog_sources.index(scope, {url: (_AT, _AT), gone: (_AT, _AT)})
    catalog_sources.sent.clear()

    (page,) = _read_all(catalog_sources.reader(organization), scope)

    assert _served([page]) == [url]
    # The value with no source is left out without a verdict.
    assert page.complete is False
    sent = [sql for sql, _, _ in catalog_sources.sent]
    assert len(sent) == 1 and _SOURCE_MARK in sent[0]


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_page_of_urls_only_is_unavailable_once_its_deadline_runs_out(
    catalog_sources, organization, workspace
):
    _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = "https://files.example.test/late.wav"
    catalog_sources.span(project, uuid4().hex, at=_AT, value=url)
    catalog_sources.index(scope, {url: (_AT, _AT)})
    deadline = read_budget.ReadDeadline.start(3_000)
    asked = []

    def late(sql, params, settings, timeout_ms):
        asked.append(sql)
        time.sleep(deadline.total_ms / 1000)
        raise read_budget.ReadDeadlineExceeded("read deadline exceeded")

    reader = catalog_sources.reader(organization, trace_execute=late, deadline=deadline)

    with pytest.raises(PropertyCatalogValueUnavailable):
        reader.read_page(scope=scope, query=_URL_QUERY, page_size=10)
    # The deadline ran out in the source statement, before any value was
    # decided.
    assert len(asked) == 1 and _SOURCE_MARK in asked[0]


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_decides_each_url_again_on_every_read(
    catalog_sources, organization, workspace
):
    withheld = _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = "https://files.example.test/decided-when-read.wav"
    trace = uuid4().hex
    catalog_sources.span(project, trace, at=_AT, value=url)
    catalog_sources.index(scope, {url: (_AT, _AT)})
    # One reader for both reads, on purpose: its read budget is given room for
    # two reads, as each request's reader has room for one.
    reader = catalog_sources.reader(
        organization, deadline=read_budget.ReadDeadline.start(20_000)
    )
    assert _served(_read_all(reader, scope)) == [url]

    # Another span of the same trace now links a call whose run keeps no
    # recordings.
    catalog_sources.span(project, trace, at=_AT, link=withheld)

    # The same reader, and a new one, decide the value again: no allow is kept.
    assert _served(_read_all(reader, scope)) == []
    assert _served(_read_all(catalog_sources.reader(organization), scope)) == []


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_verifies_a_fixed_number_of_urls_per_read_and_continues_by_cursor(
    catalog_sources, organization, workspace, monkeypatch
):
    _withheld_call(organization, workspace)
    monkeypatch.setattr(value_reader, "PROPERTY_CATALOG_URL_VALUES_PER_READ", 2)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    urls = [f"https://files.example.test/kept-{index}.pdf" for index in range(5)]
    for url in urls:
        catalog_sources.span(project, uuid4().hex, at=_AT, value=url)
    catalog_sources.index(scope, dict.fromkeys([*urls, "plain"], (_AT, _AT)))

    pages = []
    cursor = None
    for _ in range(10):
        catalog_sources.sent.clear()
        # Each page is read by a reader of its own, as each request builds one:
        # a reader's read budget is one request's.
        reader = catalog_sources.reader(organization)
        page = reader.read_page(
            scope=scope, query=_URL_QUERY, page_size=10, cursor_token=cursor
        )
        verified = {
            value
            for sql, params, _ in catalog_sources.sent
            if _SOURCE_MARK in sql
            for value in params["sv_values"]
        }
        # No read verifies more values than the cap.
        assert len(verified) <= 2
        pages.append(page)
        if not page.has_more:
            break
        cursor = page.next_cursor

    # Five values at two a read: three pages, each continuing by its cursor.
    assert len(pages) == 3 and not pages[-1].has_more
    assert sorted(_served(pages)) == sorted([*urls, "plain"])
    assert all(page.complete for page in pages)


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_page_carries_no_count_or_mark_of_a_withheld_value(
    catalog_sources, organization, workspace
):
    withheld = _withheld_call(organization, workspace)
    url = "https://files.example.test/unmarked.wav"
    results = []
    for holds_url in (True, False):
        scope = _view_scope(organization, workspace)
        (project,) = scope["project_ids"]
        seen = {"plain-a": (_AT, _AT), "plain-b": (_AT, _AT)}
        if holds_url:
            trace = uuid4().hex
            catalog_sources.span(project, trace, at=_AT, value=url)
            catalog_sources.span(project, trace, at=_AT, link=withheld)
            seen[url] = (_AT, _AT)
        catalog_sources.index(scope, seen)
        results.append(
            _view_page(catalog_sources, organization, workspace, scope, page_size=3)
        )

    withheld_page, never_held = results
    # A page that withheld a value reads exactly as one that never held it.
    assert withheld_page == never_held
    assert withheld_page["query_complete"] is True
    assert withheld_page["query_status"] == "complete"
    assert "query_error_code" not in withheld_page
    assert url not in json.dumps(withheld_page, default=str)


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_reads_source_traces_only_in_the_page_scope(
    catalog_sources, organization, workspace
):
    withheld = _withheld_call(organization, workspace)
    scope = _source_scope(projects=2)
    inside, outside = scope["project_ids"]
    url = "https://files.example.test/scoped.wav"
    trace = uuid4().hex
    catalog_sources.span(inside, trace, at=_AT, value=url)
    catalog_sources.span(inside, trace, at=_AT, link=withheld)
    # The same URL, on a kept trace of a project outside the narrow scope.
    catalog_sources.span(outside, uuid4().hex, at=_AT, value=url)
    narrow = {**scope, "project_ids": [inside]}
    catalog_sources.index(narrow, {url: (_AT, _AT)})
    reader = catalog_sources.reader(organization)
    catalog_sources.sent.clear()

    (page,) = _read_all(reader, narrow)

    assert _served([page]) == []
    sent = catalog_sources.sent
    sources = [params for sql, params, _ in sent if _SOURCE_MARK in sql]
    evidence = [params for sql, params, _ in sent if _EVIDENCE_MARK in sql]
    assert sources and all(params["sv_projects"] == (inside,) for params in sources)
    assert evidence
    assert all(set(params["ev_projects"]) == {inside} for params in evidence)
    # With both projects in the page's scope, the kept trace allows the URL.
    (page,) = _read_all(reader, scope)
    assert _served([page]) == [url]


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_leaves_out_a_url_only_deleted_spans_hold(
    catalog_sources, organization, workspace
):
    _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    gone = "https://files.example.test/deleted.pdf"
    kept = "https://files.example.test/still-live.pdf"
    deleted, live = uuid4().hex, uuid4().hex
    earlier = _AT - timedelta(days=2)
    catalog_sources.span(project, deleted, at=_AT, value=gone)
    catalog_sources.span(project, deleted, at=_AT, value=kept)
    # Another trace holds the second URL, long before its last sighting.
    catalog_sources.span(project, live, at=earlier, value=kept)
    catalog_sources.index(scope, {gone: (_AT, _AT), kept: (earlier, _AT)})
    (before,) = _read_all(catalog_sources.reader(organization), scope)
    assert set(_served([before])) == {gone, kept} and before.complete

    catalog_sources.delete(project, deleted)

    # The deletion is a verdict, not a failed check: the page is complete.
    (page,) = _read_all(catalog_sources.reader(organization), scope)
    assert _served([page]) == [kept] and page.complete


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_does_not_serve_a_withheld_url_for_a_deleted_trace(
    catalog_sources, organization, workspace
):
    withheld = _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    url = "https://files.example.test/withheld-and-deleted.wav"
    linked, deleted = uuid4().hex, uuid4().hex
    catalog_sources.span(project, linked, at=_AT, value=url)
    catalog_sources.span(project, linked, at=_AT, link=withheld)
    # A trace that keeps its recordings holds the URL too, until it is deleted.
    catalog_sources.span(project, deleted, at=_AT, value=url)
    catalog_sources.index(scope, {url: (_AT, _AT)})
    (before,) = _read_all(catalog_sources.reader(organization), scope)
    assert _served([before]) == [url]

    catalog_sources.delete(project, deleted)

    (page,) = _read_all(catalog_sources.reader(organization), scope)
    assert _served([page]) == [] and page.complete


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_reads_a_system_model_url_from_its_own_column(
    catalog_sources, organization, workspace
):
    _withheld_call(organization, workspace)
    scope = _source_scope()
    (project,) = scope["project_ids"]
    endpoint = "https://models.example.test/v1/served-model"
    # The span's model column holds it; none of its attributes does.
    catalog_sources.span(project, uuid4().hex, at=_AT, model=endpoint)
    catalog_sources.index(
        scope, {endpoint: (_AT, _AT)}, key="model", source_kind="system_attribute"
    )
    reader = catalog_sources.reader(organization)
    catalog_sources.sent.clear()

    (page,) = _read_all(reader, scope, query=_MODEL_QUERY)

    assert _served([page]) == [endpoint] and page.complete
    (source,) = [sql for sql, _, _ in catalog_sources.sent if _SOURCE_MARK in sql]
    assert "toString(model) AS sv_value" in source


@pytest.mark.integration
@pytest.mark.django_db
def test_catalog_view_decides_urls_in_the_request_organization(
    catalog_sources, organization, workspace
):
    kept = _kept_call(organization, workspace)
    scope = _view_scope(organization, workspace)
    (project,) = scope["project_ids"]
    url = "https://files.example.test/kept-call.wav"
    trace = uuid4().hex
    catalog_sources.span(project, trace, at=_AT, value=url)
    catalog_sources.span(project, trace, at=_AT, link=kept)
    catalog_sources.index(scope, {url: (_AT, _AT)})

    result = _view_page(catalog_sources, organization, workspace, scope)

    # The link names a call of the request's organization whose run keeps its
    # recordings, so the value is served.
    assert [item["value"] for item in result["values"]] == [url]
    assert result["query_complete"] is True
    # Read with no organization, the same link cannot be checked: withheld.
    (unknown,) = _read_all(catalog_sources.reader(None), scope)
    assert unknown.values == () and unknown.complete


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["store_error", "deadline"])
def test_catalog_view_serves_a_page_with_an_unverified_url_as_degraded(
    catalog_sources, organization, workspace, failure
):
    _withheld_call(organization, workspace)
    scope = _view_scope(organization, workspace)
    (project,) = scope["project_ids"]
    url, plain = _ordered("https://files.example.test/unverified-{}.wav", "plain-{}")
    catalog_sources.span(project, uuid4().hex, at=_AT, value=url)
    catalog_sources.index(scope, {url: (_AT, _AT), plain: (_AT, _AT)})
    execute = _evidence_failing(catalog_sources, _failure(failure))

    first = _view_page(
        catalog_sources,
        organization,
        workspace,
        scope,
        page_size=1,
        trace_execute=execute,
    )

    # The value whose verdict was not reached is left out, the page reads as
    # degraded, and its cursor moves past the value.
    assert first["values"] == []
    assert first["query_complete"] is False
    assert first["query_status"] == "degraded"
    assert first["query_error_code"] == "query_failed"
    assert first["has_more"] is True and first["next_cursor"]
    second = _view_page(
        catalog_sources,
        organization,
        workspace,
        scope,
        page_size=1,
        cursor=first["next_cursor"],
        trace_execute=execute,
    )
    assert [item["value"] for item in second["values"]] == [plain]
    assert second["query_complete"] is True and second["has_more"] is False


def test_catalog_omits_a_url_of_a_type_its_source_statement_cannot_address():
    url = "https://files.example.test/in-an-array.wav"
    executor = Executor([{"attribute_type": "array"}], [value_row(url, "array")])

    def unexpected(sql, params, settings, timeout_ms):
        raise AssertionError("no source statement reads an array member")

    page = PropertyCatalogValueReader(
        executor, catalog_database="test_index", trace_execute=unexpected
    ).read_page(scope=SCOPE, query=VALUE_QUERY, page_size=10)

    # An array member is never matched to a source trace, so it is left out
    # and the page reads as incomplete.
    assert page.values == () and page.complete is False


@pytest.mark.parametrize("found", [True, False], ids=["deleted", "no_source"])
def test_catalog_page_is_complete_only_where_the_missing_url_was_deleted(found):
    url = "https://files.example.test/deleted.pdf"
    # A single-instant seen range: the first source pass decides the verdict.
    row = value_row(url)
    row["first_seen"] = row["last_seen"]

    def execute(sql, params, settings, timeout_ms):
        assert _SOURCE_MARK in sql, "a deleted trace starts no evidence read"
        if not found:
            return []
        return [
            {
                "sv_value": url,
                "sv_project_id": SCOPE["project_ids"][0],
                "sv_trace_id": uuid4().hex,
                "sv_last": _AT,
                "sv_resource_mark": 1,
                "sv_live": 0,
            }
        ]

    page = PropertyCatalogValueReader(
        Executor([{"attribute_type": "string"}], [row]),
        catalog_database="test_index",
        trace_execute=execute,
    ).read_page(scope=SCOPE, query=VALUE_QUERY, page_size=10)

    assert page.values == () and page.complete is found


class _SourceDriver:
    """The native driver behind the trace store's client: records each
    statement as sent, answers the source statement with one trace holding
    ``value``, and the probe and evidence statements of that trace with no
    evidence."""

    def __init__(self, value, project, trace):
        self.value = value
        self.project = project
        self.trace = trace
        self.sent = []

    def execute(self, query, params, *, with_column_types, settings):
        self.sent.append((query, params, settings))
        keys = [("ev_project_id", "String"), ("ev_trace_id", "String")]
        if _SOURCE_MARK in query:
            columns = [
                ("sv_value", "String"),
                ("sv_project_id", "String"),
                ("sv_trace_id", "String"),
                ("sv_last", "DateTime64(6, 'UTC')"),
            ]
            return [(self.value, self.project, self.trace, _AT)], columns
        setting_values = (
            *("throw" for _ in simulation_recordings.PROBE_OVERFLOW_SETTINGS),
            0,
            "{}",
            0,
            0,
            "",
        )
        setting_columns = [
            (name, "String")
            for name, _ in (
                *simulation_recordings.PROBE_OVERFLOW_SETTINGS,
                *simulation_recordings.PROBE_ROW_SETTINGS,
            )
        ]
        if "AS ev_rows" in query:
            return (
                [(self.project, self.trace, 1, *setting_values)],
                [*keys, ("ev_rows", "UInt64"), *setting_columns],
            )
        columns = [
            *keys,
            ("evidence_rows", "UInt64"),
            ("evidence", "Array(String)"),
            *setting_columns,
        ]
        return [(self.project, self.trace, 0, [], *setting_values)], columns


def _settings_named(clause):
    """The settings a statement's own ``SETTINGS`` clause names, as sent."""
    named = {}
    for part in clause.split(", "):
        name, value = part.split(" = ")
        named[name] = value.strip("'") if value.startswith("'") else int(value)
    return named


@pytest.mark.django_db
def test_catalog_source_statement_reaches_the_store_with_its_own_settings(
    monkeypatch,
):
    from django.conf import settings as django_settings

    from tracer.services.clickhouse.client import ClickHouseClient

    project, trace = str(uuid4()), uuid4().hex
    url = "https://files.example.test/production-path.pdf"
    driver = _SourceDriver(url, project, trace)
    ceiling_ms = django_settings.CLICKHOUSE_REVIEWED_READ_TIMEOUT_CEILING_MS
    client = ClickHouseClient(
        host="trace-store.test",
        port=9000,
        user="reader",
        password="",
        database="tracer",
        server_enforced_readonly=False,
        read_timeout_ceiling_ms=ceiling_ms,
    )
    monkeypatch.setattr(client, "_get_client", lambda: driver)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: client,
    )
    reader = PropertyCatalogValueReader(
        Executor([{"attribute_type": "string"}], [value_row(url)]),
        catalog_database="test_index",
        deadline=read_budget.ReadDeadline.start(60_000),
    )
    scope = {**SCOPE, "project_ids": [project]}

    page = reader.read_page(scope=scope, query=VALUE_QUERY, page_size=10)

    assert [value.value for value in page.values] == [url] and page.complete
    # The source statement, then the probe and the evidence statement.
    assert len(driver.sent) == 3
    query, params, sent_settings = driver.sent[0]
    text, clause = query.rsplit("\nSETTINGS ", 1)
    limit = value_reader.PROPERTY_CATALOG_URL_SOURCE_TRACES
    assert text == value_reader._SOURCE_TRACES_SQL.format(
        value="attrs_string[%(sv_key)s]",
        held="mapContains(attrs_string, %(sv_key)s)",
        traces=limit,
        resource_mark=simulation_recordings.recording_resource_path_sql(),
    )
    # Its own settings, sent verbatim, as the evidence statements send theirs.
    expected = simulation_recordings.evidence_statement_settings(limit)
    assert _settings_named(clause) == expected
    # The value, the key and the projects stay bound parameters.
    assert "%(sv_values)s" in text and params["sv_values"] == [url]
    assert params["sv_key"] == "key" and params["sv_projects"] == (project,)
    # The guarded read's own protections still reach the server.
    assert sent_settings["readonly"] == 2
    assert 0 < sent_settings["max_execution_time"] <= 60


# --- Values that only deleted spans hold ------------------------------------------

_LIVE_KEY = "user.contact"
_LIVE_QUERY = {"property_id": f"custom_attribute:{_LIVE_KEY}", "source": "traces"}
# Attribute type: the page's query, and a value only the deleted trace holds, one
# an older live trace holds too, and one of a live trace.
_LIVE_CASES = {
    "text": (_LIVE_QUERY, ("Gone@example.test", "shared@example.test", "kept")),
    "number": (_LIVE_QUERY, (15550001.5, 7.0, 0.25)),
    "model": (_MODEL_QUERY, ("model-gone", "model-shared", "model-kept")),
}
_COPIED_COLUMNS = (
    "project_id, observation_type, start_time, trace_id, id, name, model, "
    "attrs_string, attrs_number, attributes_extra, metadata, resource_attrs"
)


def _hold(store, kind, project, trace, at, value):
    """One span of a trace holding ``value`` as an attribute type of the case."""
    if kind == "text":
        store.span(project, trace, at=at, value=value, key=_LIVE_KEY)
    elif kind == "model":
        store.span(project, trace, at=at, model=value)
    else:
        store.spans.execute(
            "INSERT INTO spans (project_id, observation_type, start_time, trace_id,"
            " id, name, attrs_number, attributes_extra, metadata, resource_attrs)"
            " SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'),"
            " %(trace)s, %(span)s, 'span', map(%(key)s, toFloat64(%(value)s)),"
            " '{}', CAST('{}', 'JSON'), CAST('{}', 'JSON')",
            {
                "project": project,
                "start": at.strftime("%Y-%m-%d %H:%M:%S.%f"),
                "trace": trace,
                "span": uuid4().hex,
                "key": _LIVE_KEY,
                "value": value,
            },
        )


def _index_case(store, kind, scope, seen):
    if kind == "text":
        store.index(scope, seen, key=_LIVE_KEY)
        return
    if kind == "model":
        store.index(scope, seen, key="model", source_kind="system_attribute")
        return
    tenant = [
        scope["organization_id"],
        scope["workspace_id"],
        scope["project_ids"][0],
        "custom_attribute",
        _LIVE_KEY,
        "number",
    ]
    first = min(first_seen for first_seen, _ in seen.values())
    last = max(last_seen for _, last_seen in seen.values())
    store.catalog.insert(
        "observed_attribute_keys",
        [[*tenant, _LIVE_KEY, first, last]],
        column_names=_OBSERVED_KEY_COLUMNS,
    )
    fields = ("value_fingerprint", "value_json", "value_search_text_folded")
    store.catalog.insert(
        "observed_attribute_values",
        [
            [*tenant, *(value_row(value)[field] for field in fields), *bounds]
            for value, bounds in seen.items()
        ],
        column_names=_OBSERVED_VALUE_COLUMNS,
    )


def _store_again(store, project, trace, *, deleted):
    """Store a newer copy of a trace's spans: marked deleted, as the application
    deletes a span, or live again."""
    store.spans.execute(
        f"INSERT INTO spans ({_COPIED_COLUMNS}, is_deleted, _version)"
        f" SELECT {_COPIED_COLUMNS}, toUInt8(%(deleted)s), _version + 1 FROM spans"
        " WHERE project_id = toUUID(%(project)s) AND trace_id = %(trace)s"
        " AND is_deleted != %(deleted)s",
        {"deleted": int(deleted), "project": project, "trace": trace},
    )


@pytest.mark.integration
@pytest.mark.parametrize("kind", sorted(_LIVE_CASES))
def test_catalog_leaves_out_values_only_deleted_spans_hold(catalog_sources, kind):
    query, (gone, shared, kept) = _LIVE_CASES[kind]
    scope = _source_scope()
    (project,) = scope["project_ids"]
    trace = uuid4().hex
    earlier = _AT - timedelta(days=2)
    _hold(catalog_sources, kind, project, trace, _AT, gone)
    _hold(catalog_sources, kind, project, trace, _AT, shared)
    _hold(catalog_sources, kind, project, uuid4().hex, earlier, shared)
    _hold(catalog_sources, kind, project, uuid4().hex, _AT, kept)
    _index_case(
        catalog_sources,
        kind,
        scope,
        {gone: (_AT, _AT), shared: (earlier, _AT), kept: (_AT, _AT)},
    )

    def read():
        catalog_sources.sent.clear()
        (page,) = _read_all(catalog_sources.reader(), scope, query=query)
        assert page.complete
        return set(_served([page])), [sql for sql, _, _ in catalog_sources.sent]

    served, statements = read()
    assert served == {gone, shared, kept}
    # With no deleted span, one look at the deleted rows and nothing more.
    assert len(statements) == 1 and "is_deleted = 1" in statements[0]

    # The older live rows of the deleted trace are still stored (merges are off).
    _store_again(catalog_sources, project, trace, deleted=True)
    served, _statements = read()
    assert served == {shared, kept}

    # Its spans written again, newer than their deletion, hold the value again.
    _store_again(catalog_sources, project, trace, deleted=False)
    served, _statements = read()
    assert served == {gone, shared, kept}


class _HeldValues:
    """The trace store as the live-value reads reach it: ``deleted`` and ``live``
    are the values such spans hold, and ``fail(live_read, asked)`` may raise."""

    def __init__(self, *, deleted=(), live=(), fail=None):
        self.deleted = set(deleted)
        self.live = set(live)
        self.fail = fail
        self.sent = []

    def __call__(self, sql, params, settings, timeout_ms):
        live_read = "is_deleted = 0" in sql
        asked = params["dv_values"]
        self.sent.append((live_read, set(asked), params))
        # Bounded by the page's projects and a window, whatever is asked.
        assert sql.count("project_id IN %(dv_projects)s") == (3 if live_read else 1)
        assert sql.count("start_time >= ") == (3 if live_read else 1)
        assert params["dv_projects"] == (PROJECT,)
        assert params["dv_lowered"] == [value.lower() for value in asked]
        assert settings["max_result_rows"] == len(asked)
        if self.fail:
            self.fail(live_read, asked)
        held = self.live if live_read else self.deleted
        return [{"dv_value": value} for value in asked if value in held]


def _live_page(store, *values, page_size=10):
    rows = sorted(map(value_row, values), key=lambda row: row["value_fingerprint"])
    return PropertyCatalogValueReader(
        Executor([{"attribute_type": "string"}], rows),
        catalog_database="test_index",
        trace_execute=store,
    ).read_page(scope=SCOPE, query=VALUE_QUERY, page_size=page_size)


def test_catalog_asks_about_live_spans_only_for_values_deleted_spans_hold():
    store = _HeldValues(deleted={"Gone", "both"}, live={"both"})

    page = _live_page(store, "Gone", "both", "kept")

    assert set(_served([page])) == {"both", "kept"} and page.complete
    looks = [(live_read, asked) for live_read, asked, _params in store.sent]
    assert looks == [
        (False, {"Gone", "both", "kept"}),
        (True, {"Gone", "both"}),
        (True, {"Gone"}),
    ]
    # First at the instant each was last seen, then over the whole seen range.
    row = value_row("Gone")
    first = value_reader._micros(row["first_seen"])
    last = value_reader._micros(row["last_seen"])
    _look, instant, whole = (params for _live_read, _asked, params in store.sent)
    assert (instant["dv_from_0"], instant["dv_to_0"]) == (last, last)
    assert whole["dv_from_0"] < first and whole["dv_to_0"] > last


def test_catalog_serves_its_values_where_deleted_spans_cannot_be_read():
    def fail(live_read, asked):
        raise _failure("store_error")

    store = _HeldValues(deleted={"gone"}, fail=fail)

    page = _live_page(store, "gone", "kept")

    assert set(_served([page])) == {"gone", "kept"} and page.complete
    assert len(store.sent) == 1


@pytest.mark.parametrize("kind", ["store_error", "deadline"])
def test_catalog_page_is_incomplete_where_live_spans_cannot_be_read(kind):
    def fail(live_read, asked):
        if live_read:
            raise _failure(kind)

    store = _HeldValues(deleted={"gone"}, live={"gone"}, fail=fail)

    page = _live_page(store, "gone", "kept")

    # A deleted span holds it and no live one was found: left out, unproven.
    assert _served([page]) == ["kept"] and page.complete is False


def test_catalog_asks_again_in_halves_where_a_statement_is_over_its_cap():
    def fail(live_read, asked):
        if len(asked) > 1:
            raise ServerException("too many bytes", code=ErrorCodes.TOO_MANY_BYTES)

    store = _HeldValues(deleted={"a", "b", "c"}, live={"b"}, fail=fail)

    page = _live_page(store, "a", "b", "c", "d")

    assert set(_served([page])) == {"b", "d"} and page.complete


def test_catalog_cursor_past_a_deleted_value_carries_none_of_its_text():
    first, second = _ordered("gone-{}", "kept-{}")
    store = _HeldValues(deleted={first})

    page = _live_page(store, first, second, page_size=1)

    assert page.values == () and page.has_more and page.complete
    payload = signing.loads(page.next_cursor, salt=PROPERTY_CATALOG_VALUE_CURSOR_SALT)
    assert payload["order"] == [1, _fingerprint(first), "~"]
    assert first not in json.dumps(payload)
