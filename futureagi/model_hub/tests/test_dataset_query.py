"""Tenant-scoped filtering and grouping on GET /model-hub/datasets/query/."""

import json
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.workspace import Workspace
from agent_playground.models.graph import Graph
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.dataset_folders import DatasetFolder
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.dataset_stars import DatasetStar
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.tests.test_dataset_stars import _login_client, _workspace_actor
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _client, _tenant
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

QUERY_URL = "/model-hub/datasets/query/"


def _cond(column_id, filter_type, filter_op, filter_value=None):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


def _query(client, **params):
    return client.get(QUERY_URL, params)


def _ids(response):
    return [row["id"] for row in response.data["result"]["datasets"]]


@pytest.fixture
def tenants(db):
    a = _tenant("query-a")
    b = _tenant("query-b")
    clients = {"a": _client(a), "b": _client(b)}
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


@pytest.mark.django_db
def test_query_filters_by_tag_and_returns_only_matching_datasets(tenants):
    a, b, clients = tenants
    golden = Dataset.no_workspace_objects.create(
        name="Golden refunds",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        source=DatasetSourceChoices.BUILD.value,
        tags=["golden", "support"],
    )
    staging = Dataset.no_workspace_objects.create(
        name="Staging triage",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        source=DatasetSourceChoices.BUILD.value,
        tags=["staging"],
    )
    Dataset.no_workspace_objects.create(
        name="Foreign golden",
        organization=b["org"],
        workspace=b["workspace"],
        user=b["user"],
        source=DatasetSourceChoices.BUILD.value,
        tags=["golden"],
    )

    response = _query(
        clients["a"],
        filters=json.dumps([_cond("tag", "categorical", "in", ["golden"])]),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.data["result"]
    assert _ids(response) == [str(golden.id)]
    assert str(staging.id) not in _ids(response)
    assert result["total_count"] == 1
    assert result["total_pages"] == 1
    assert result["groups"] is None
    assert result["left_out"] == {}
    assert any(
        entry["value"] == "golden" and entry["count"] == 1
        for entry in result["facets"]["tag"]
    )


@pytest.mark.django_db
def test_query_filters_by_source_folder_rows_starred_agent_and_metadata(tenants):
    a, _b, clients = tenants
    client = clients["a"]
    support = DatasetFolder.objects.create(
        organization=a["org"], workspace=a["workspace"], path="support"
    )
    returns = DatasetFolder.objects.create(
        organization=a["org"], workspace=a["workspace"], path="support/returns"
    )
    sibling_prefix = DatasetFolder.objects.create(
        organization=a["org"], workspace=a["workspace"], path="support-other"
    )
    graph = Graph.no_workspace_objects.create(
        name="Returns agent",
        organization=a["org"],
        workspace=a["workspace"],
        created_by=a["user"],
    )

    primary = Dataset.no_workspace_objects.create(
        name="Returns quality set",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        source=DatasetSourceChoices.OBSERVE.value,
        folder=returns,
        tags=["prod"],
        metadata={"kind": "task_suite", "region": "eu", "tier": 3, "pii": True},
        dataset_config={"agent_ids": [str(graph.id)]},
    )
    for order in range(4):
        Row.no_workspace_objects.create(dataset=primary, order=order)
    DatasetStar.objects.create(dataset=primary, user=a["user"])

    secondary = Dataset.no_workspace_objects.create(
        name="Support root set",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        source=DatasetSourceChoices.DEMO.value,
        folder=support,
        metadata={"region": "us", "tier": 1, "pii": False},
    )
    decoy = Dataset.no_workspace_objects.create(
        name="Support prefix decoy",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        source=DatasetSourceChoices.BUILD.value,
        folder=sibling_prefix,
        metadata={"region": "eu"},
    )

    # Folder subtree ("is under") includes support and support/returns, never support-other.
    under_support = _query(
        client,
        filters=json.dumps([_cond("folder", "text", "starts_with", "support")]),
    )
    assert under_support.status_code == 200, under_support.content
    assert set(_ids(under_support)) == {str(primary.id), str(secondary.id)}
    assert str(decoy.id) not in _ids(under_support)

    # Exact folder equals matches only direct children of support.
    exact_support = _query(
        client,
        filters=json.dumps([_cond("folder", "text", "equals", "support")]),
    )
    assert exact_support.status_code == 200
    assert _ids(exact_support) == [str(secondary.id)]

    # Folder is_null matches only datasets without a folder.
    no_folder = _query(
        client,
        filters=json.dumps([_cond("folder", "text", "is_null", None)]),
    )
    assert no_folder.status_code == 200
    assert _ids(no_folder) == [str(a["dataset"].id)]

    # Source, kind, starred, rows, agent and typed metadata filters.
    combined = _query(
        client,
        filters=json.dumps(
            [
                _cond("source", "categorical", "in", [DatasetSourceChoices.OBSERVE.value]),
                _cond("kind", "categorical", "in", ["task_suite"]),
                _cond("starred", "boolean", "equals", True),
                _cond("rows", "number", "greater_than", 3),
                _cond("agent", "categorical", "in", [str(graph.id)]),
                _cond("metadata.region", "categorical", "in", ["eu"]),
                _cond("metadata.pii", "boolean", "equals", True),
            ]
        ),
    )
    assert combined.status_code == 200, combined.content
    assert _ids(combined) == [str(primary.id)]

    # Numeric metadata filter records datasets lacking that key in left_out.
    high_tier = _query(
        client,
        filters=json.dumps([_cond("metadata.tier", "number", "greater_than", 2)]),
    )
    assert high_tier.status_code == 200, high_tier.content
    assert _ids(high_tier) == [str(primary.id)]
    assert high_tier.data["result"]["left_out"] == {"metadata.tier": 2}


@pytest.mark.django_db
def test_query_metadata_types_stays_stable_under_search(tenants):
    a, _b, clients = tenants
    Dataset.no_workspace_objects.create(
        name="Alpha typed",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        metadata={"tier": 2, "pii": False, "region": "eu", "mixed": 1},
    )
    Dataset.no_workspace_objects.create(
        name="Beta plain",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        metadata={"mixed": "one"},
    )

    response = _query(clients["a"], search_text="Beta plain")
    assert response.status_code == 200, response.content
    result = response.data["result"]
    assert [row["name"] for row in result["datasets"]] == ["Beta plain"]
    assert result["metadata_types"] == {
        "mixed": "categorical",
        "pii": "boolean",
        "region": "categorical",
        "tier": "number",
    }


@pytest.mark.django_db
def test_query_groups_by_folder_tag_agent_and_metadata(tenants):
    a, _b, clients = tenants
    client = clients["a"]
    folder = DatasetFolder.objects.create(
        organization=a["org"], workspace=a["workspace"], path="evals"
    )
    graph = Graph.no_workspace_objects.create(
        name="Triage bot",
        organization=a["org"],
        workspace=a["workspace"],
        created_by=a["user"],
    )
    first = Dataset.no_workspace_objects.create(
        name="Tagged multi",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        folder=folder,
        tags=["golden", "nightly"],
        metadata={"team": "support"},
        dataset_config={"agent_ids": [str(graph.id)]},
    )
    second = Dataset.no_workspace_objects.create(
        name="Second in evals",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        folder=folder,
        tags=["golden"],
        metadata={"team": "support"},
    )

    # Group by folder keeps empty group last and caps datasets per group at page_size.
    by_folder = _query(client, group_by="folder", page_size=1)
    assert by_folder.status_code == 200, by_folder.content
    groups = by_folder.data["result"]["groups"]
    assert [(g["key"], g["label"], g["count"]) for g in groups] == [
        ("evals", "evals", 2),
        ("", "No folder", 1),
    ]
    assert len(groups[0]["datasets"]) == 1
    assert groups[0]["below_baseline"] == 0

    # Group by tag places multi-tag datasets under each tag and untagged last.
    by_tag = _query(client, group_by="tag")
    assert by_tag.status_code == 200, by_tag.content
    tag_map = {g["key"]: g for g in by_tag.data["result"]["groups"]}
    assert tag_map["golden"]["count"] == 2
    assert tag_map["nightly"]["count"] == 1
    assert tag_map[""]["label"] == "No tag"
    assert [row["id"] for row in tag_map["nightly"]["datasets"]] == [str(first.id)]
    assert by_tag.data["result"]["groups"][-1]["key"] == ""

    # Group by agent uses the human-readable graph name, never a raw id as label.
    by_agent = _query(client, group_by="agent")
    assert by_agent.status_code == 200, by_agent.content
    agent_groups = by_agent.data["result"]["groups"]
    attached = next(g for g in agent_groups if g["key"] == str(graph.id))
    assert attached["label"] == "Triage bot"
    assert [row["id"] for row in attached["datasets"]] == [str(first.id)]
    assert agent_groups[-1]["key"] == ""
    assert agent_groups[-1]["label"] == "No agent"

    # Group by metadata.<key> combined with a filter keeps only matching rows.
    by_team = _query(
        client,
        group_by="metadata.team",
        filters=json.dumps([_cond("name", "text", "contains", "Second")]),
    )
    assert by_team.status_code == 200, by_team.content
    assert [(g["key"], g["label"], g["count"]) for g in by_team.data["result"]["groups"]] == [
        ("support", "support", 1)
    ]
    assert [row["id"] for row in by_team.data["result"]["groups"][0]["datasets"]] == [
        str(second.id)
    ]


@pytest.mark.django_db
def test_query_sorts_paginates_and_orders_starred_first(tenants):
    a, _b, clients = tenants
    client = clients["a"]
    now = timezone.now()
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
        name="Bravo", created_at=now - timedelta(days=2)
    )
    alpha = Dataset.no_workspace_objects.create(
        name="Alpha",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
    )
    charlie = Dataset.no_workspace_objects.create(
        name="Charlie",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
    )
    DatasetStar.objects.create(dataset=charlie, user=a["user"])

    sort_name_asc = json.dumps([{"column_id": "name", "type": "ascending"}])

    starred_first = _query(client, sort=sort_name_asc)
    assert starred_first.status_code == 200, starred_first.content
    assert [row["name"] for row in starred_first.data["result"]["datasets"]] == [
        "Charlie",
        "Alpha",
        "Bravo",
    ]

    unstarred_order = _query(client, sort=sort_name_asc, starred_first="false")
    assert unstarred_order.status_code == 200, unstarred_order.content
    assert [row["name"] for row in unstarred_order.data["result"]["datasets"]] == [
        "Alpha",
        "Bravo",
        "Charlie",
    ]

    page_one = _query(
        client, sort=sort_name_asc, starred_first="false", page=1, page_size=2
    )
    assert page_one.status_code == 200
    assert [row["name"] for row in page_one.data["result"]["datasets"]] == ["Charlie"]
    assert page_one.data["result"]["total_count"] == 3
    assert page_one.data["result"]["total_pages"] == 2
    assert str(alpha.id) not in _ids(page_one)


@pytest.mark.django_db
def test_query_isolates_tenants_workspaces_deleted_and_denied_datasets(tenants):
    a, b, clients = tenants
    folder_b = DatasetFolder.objects.create(
        organization=b["org"], workspace=b["workspace"], path="secret-b"
    )
    Dataset.no_workspace_objects.filter(pk=b["dataset"].pk).update(
        folder=folder_b, metadata={"foreign_only": "leak"}
    )
    clear_workspace_context()
    sibling = Workspace.objects.create(
        name="Sibling query scope",
        organization=a["org"],
        created_by=a["user"],
        is_active=True,
        is_default=False,
    )
    Dataset.no_workspace_objects.create(
        name="Sibling dataset",
        organization=a["org"],
        workspace=sibling,
        user=a["user"],
        metadata={"sibling_only": True},
    )
    deleted_ds = Dataset.no_workspace_objects.create(
        name="Deleted dataset",
        organization=a["org"],
        workspace=a["workspace"],
        user=a["user"],
        metadata={"deleted_only": True},
    )
    Dataset.no_workspace_objects.filter(pk=deleted_ds.pk).update(deleted=True)

    response = _query(clients["a"])
    assert response.status_code == 200, response.content
    result = response.data["result"]
    assert [row["id"] for row in result["datasets"]] == [str(a["dataset"].id)]
    assert result["folders"] == []
    assert "foreign_only" not in result["metadata_types"]
    assert "sibling_only" not in result["metadata_types"]
    assert "deleted_only" not in result["metadata_types"]

    # A dataset ACL denial hides that dataset from a viewer in the same workspace.
    for forced_client in clients.values():
        forced_client.stop_workspace_injection()
    viewer = _workspace_actor(a, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)
    DatasetAccessRecord.objects.create(
        dataset=a["dataset"],
        workspace_level="none",
        grants=[],
    )
    viewer_client = _login_client(viewer)
    try:
        denied_view = _query(viewer_client)
        assert denied_view.status_code == 200, denied_view.content
        assert denied_view.data["result"]["datasets"] == []
        assert denied_view.data["result"]["total_count"] == 0
    finally:
        clear_workspace_context()


@pytest.mark.django_db
def test_query_refuses_invalid_filters_unsupported_fields_and_unknown_params(tenants):
    _a, _b, clients = tenants
    client = clients["a"]

    unknown = _query(
        client,
        filters=json.dumps([_cond("bogus", "text", "equals", "x")]),
    )
    assert unknown.status_code == 400
    assert unknown.data["status"] is False
    assert isinstance(unknown.data["result"], str)
    assert "Unknown field “bogus”." in unknown.data["result"]

    quality = _query(
        client,
        filters=json.dumps([_cond("last_pass", "number", "less_than", 0.8)]),
    )
    assert quality.status_code == 400
    assert quality.data["result"] == "Filtering by Last pass isn't supported by this list."

    bad_op = _query(
        client,
        filters=json.dumps([_cond("name", "text", "greater_than", "a")]),
    )
    assert bad_op.status_code == 400
    assert isinstance(bad_op.data["result"], str)

    bad_json = _query(client, filters="{not-json")
    assert bad_json.status_code == 400
    assert isinstance(bad_json.data["result"], str)

    bad_group = _query(client, group_by="rows")
    assert bad_group.status_code == 400
    assert isinstance(bad_group.data["result"], str)

    unknown_param = _query(client, unexpected="1")
    assert unknown_param.status_code == 400

    oversized = _query(client, page_size=101)
    assert oversized.status_code == 400

    anon = APIClient().get(QUERY_URL)
    assert anon.status_code in (401, 403)
