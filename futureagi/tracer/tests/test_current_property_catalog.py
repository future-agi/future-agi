"""Current definition/index contracts. DB cases run only on the isolated test DB."""

import inspect
import pathlib
import random
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.core import signing

from tracer.services import simulation_recordings
from tracer.services.property_catalog.cursor import (
    PROPERTY_CATALOG_CURSOR_SALT,
    PropertyCatalogCursorError,
    _digest,
    decode_property_catalog_cursor,
    encode_property_catalog_cursor,
    normalize_property_catalog_query,
    normalize_property_catalog_scope,
)
from tracer.services.property_catalog.reader import PropertyCatalogReader
from tracer.services.property_catalog.value_cursor import (
    PROPERTY_CATALOG_VALUE_CURSOR_SALT,
    PropertyCatalogValueCursorError,
    decode_property_catalog_value_cursor,
    encode_property_catalog_value_cursor,
    normalize_property_catalog_value_query,
)
from tracer.services.property_catalog.value_reader import (
    PropertyCatalogValueReader,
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


def test_empty_workspace_does_not_open_clickhouse():
    executor = Mock(side_effect=AssertionError("CH must stay lazy"))
    page = PropertyCatalogValueReader(
        executor, catalog_database="test_index"
    ).read_page(scope={**SCOPE, "project_ids": []}, query=VALUE_QUERY, page_size=1)
    assert page.values == () and page.attribute_types == ()
    executor.execute.assert_not_called()


def _walk_system_metrics(query):
    reader = PropertyCatalogReader(catalog_database="unused")
    pages = _read_all(reader, SCOPE, query=query, page_size=20)
    return [metric for page in pages for metric in page.metrics]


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
    from tracer.services.read_deadlines import ReadDeadline
    from tracer.services.property_catalog.source_adapters import (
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
    from tracer.services.read_deadlines import ReadDeadline
    from tracer.services.property_catalog.source_adapters import (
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

    from tracer.services.read_deadlines import ReadDeadline
    from tracer.services.property_catalog.source_adapters import (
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


@pytest.mark.parametrize(
    "output,expected", [("SCORE", ()), ("PASS_FAIL", ("Passed", "Failed"))]
)
def test_current_eval_choices_follow_output_contract(output, expected):
    from tracer.services.property_catalog.models import PropertyKind
    from tracer.services.property_catalog.source_adapters import (
        _eval_definition,
    )

    definition = _eval_definition(
        {"id": uuid4(), "config": {"output": output}, "choices": ["stale-choice"]},
        kind=PropertyKind.EVAL_TEMPLATE,
    )
    assert definition.details.get("choices", ()) == expected


def test_native_fact_dispatch_does_not_resolve_catalog_project_scope():
    from tracer.services.property_catalog.value_reader import (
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


