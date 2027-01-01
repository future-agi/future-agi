"""Search ranking tests for knowledge base list endpoints."""

import json
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.models.kb import KnowledgeBase

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

LIST_URL = "/model-hub/knowledge-base/list/"
TABLE_URL = "/model-hub/knowledge-base/get/"
KB_VIEWSET_URL = "/model-hub/kb/"


def _create_kb_file(
    organization,
    workspace,
    name,
    *,
    created_at,
    kb_status=StatusType.COMPLETED.value,
    files=(),
):
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        status=kb_status,
    )
    if files:
        kb.files.add(*files)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(
        created_at=created_at
    )
    kb.refresh_from_db()
    return kb


def _create_structured_kb(organization, workspace, name, *, created_at):
    kb = KnowledgeBase.no_workspace_objects.create(
        name=name,
        chunk_size=256,
        organization=organization,
        workspace=workspace,
    )
    KnowledgeBase.no_workspace_objects.filter(pk=kb.pk).update(created_at=created_at)
    kb.refresh_from_db()
    return kb


@pytest.mark.parametrize("exact_created_first", [True, False])
def test_list_search_ranks_exact_match_first_in_both_creation_orders(
    auth_client, organization, workspace, exact_created_first
):
    base = timezone.now() - timedelta(minutes=10)
    older, newer = base, base + timedelta(seconds=30)
    exact_ts = older if exact_created_first else newer
    prefix_ts = newer if exact_created_first else older

    indexed_file_1 = Files.objects.create(
        name="doc-exact.txt",
        status=StatusType.COMPLETED.value,
        uploaded_url="https://example.com/doc-exact.txt",
    )
    indexed_file_2 = Files.objects.create(
        name="doc-prefix.txt",
        status=StatusType.COMPLETED.value,
        uploaded_url="https://example.com/doc-prefix.txt",
    )
    _create_kb_file(
        organization,
        workspace,
        "mkb",
        created_at=exact_ts,
        files=[indexed_file_1],
    )
    _create_kb_file(
        organization,
        workspace,
        "mkb-live",
        created_at=prefix_ts,
        files=[indexed_file_2],
    )

    for extra_params in ({}, {"status": "completed"}, {"status": "indexed"}):
        response = auth_client.get(LIST_URL, {"search": "mkb", **extra_params})
        assert response.status_code == status.HTTP_200_OK
        names = [row["name"] for row in response.json()["result"]["table_data"]]
        assert names == ["mkb", "mkb-live"]


def test_list_search_ranks_exact_case_before_iexact_before_substring(
    auth_client, organization, workspace
):
    base = timezone.now() - timedelta(minutes=10)
    _create_kb_file(organization, workspace, "MKB", created_at=base)
    _create_kb_file(
        organization, workspace, "mkb", created_at=base + timedelta(seconds=10)
    )
    _create_kb_file(
        organization, workspace, "mkb-live", created_at=base + timedelta(seconds=20)
    )
    _create_kb_file(
        organization, workspace, "MKB-prod", created_at=base + timedelta(seconds=30)
    )

    upper_resp = auth_client.get(LIST_URL, {"search": "MKB"})
    assert upper_resp.status_code == status.HTTP_200_OK
    upper_names = [row["name"] for row in upper_resp.json()["result"]["table_data"]]
    assert upper_names == ["MKB", "mkb", "MKB-prod", "mkb-live"]

    lower_resp = auth_client.get(LIST_URL, {"search": "mkb"})
    assert lower_resp.status_code == status.HTTP_200_OK
    lower_names = [row["name"] for row in lower_resp.json()["result"]["table_data"]]
    assert lower_names == ["mkb", "MKB", "MKB-prod", "mkb-live"]


def test_list_search_ranks_case_insensitive_exact_before_newer_substring(
    auth_client, organization, workspace
):
    base = timezone.now() - timedelta(minutes=10)
    _create_kb_file(organization, workspace, "mkb", created_at=base)
    _create_kb_file(
        organization, workspace, "mkb-live", created_at=base + timedelta(seconds=30)
    )

    response = auth_client.get(LIST_URL, {"search": "MKB"})
    assert response.status_code == status.HTTP_200_OK
    names = [row["name"] for row in response.json()["result"]["table_data"]]
    assert names == ["mkb", "mkb-live"]


def test_table_get_search_places_exact_match_first_across_multiple_pages(
    auth_client, organization, workspace
):
    base = timezone.now() - timedelta(minutes=10)
    _create_kb_file(organization, workspace, "returns", created_at=base)
    for idx in range(1, 5):
        _create_kb_file(
            organization,
            workspace,
            f"returns-{idx}",
            created_at=base + timedelta(seconds=idx * 10),
        )

    page_0 = auth_client.get(
        TABLE_URL, {"search": "returns", "page_number": 0, "page_size": 2}
    )
    assert page_0.status_code == status.HTTP_200_OK
    result_0 = page_0.json()["result"]
    assert result_0["total_rows"] == 5
    assert [row["name"] for row in result_0["table_data"]] == ["returns", "returns-4"]

    page_1 = auth_client.get(
        TABLE_URL, {"search": "returns", "page_number": 1, "page_size": 2}
    )
    assert page_1.status_code == status.HTTP_200_OK
    assert [row["name"] for row in page_1.json()["result"]["table_data"]] == [
        "returns-3",
        "returns-2",
    ]

    page_2 = auth_client.get(
        TABLE_URL, {"search": "returns", "page_number": 2, "page_size": 2}
    )
    assert page_2.status_code == status.HTTP_200_OK
    assert [row["name"] for row in page_2.json()["result"]["table_data"]] == [
        "returns-1"
    ]

    explicit_sort = auth_client.get(
        TABLE_URL,
        {
            "search": "returns",
            "page_number": 0,
            "page_size": 2,
            "sort": json.dumps([{"column_id": "name", "type": "descending"}]),
        },
    )
    assert explicit_sort.status_code == status.HTTP_200_OK
    assert [row["name"] for row in explicit_sort.json()["result"]["table_data"]] == [
        "returns-4",
        "returns-3",
    ]


def test_kb_viewset_search_places_exact_match_first_on_page_one(
    auth_client, organization, workspace
):
    base = timezone.now() - timedelta(minutes=10)
    _create_structured_kb(organization, workspace, "returns", created_at=base)
    for idx in range(1, 5):
        _create_structured_kb(
            organization,
            workspace,
            f"returns-{idx}",
            created_at=base + timedelta(seconds=idx * 10),
        )

    response = auth_client.get(
        KB_VIEWSET_URL, {"search": "returns", "page": 1, "limit": 2}
    )
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["count"] == 5
    assert result["current_page"] == 1
    assert result["total_pages"] == 3
    assert [row["name"] for row in result["results"]] == ["returns", "returns-4"]


def test_kb_viewset_search_ranks_exact_case_before_iexact_before_substring(
    auth_client, organization, workspace
):
    base = timezone.now() - timedelta(minutes=10)
    _create_structured_kb(organization, workspace, "MKB", created_at=base)
    _create_structured_kb(
        organization, workspace, "mkb", created_at=base + timedelta(seconds=10)
    )
    _create_structured_kb(
        organization, workspace, "mkb-live", created_at=base + timedelta(seconds=20)
    )

    response = auth_client.get(KB_VIEWSET_URL, {"search": "MKB", "page": 1, "limit": 5})
    assert response.status_code == status.HTTP_200_OK
    names = [row["name"] for row in response.json()["result"]["results"]]
    assert names == ["MKB", "mkb", "mkb-live"]


def test_substring_and_nonexistent_search_keep_secondary_order(
    auth_client, organization, workspace
):
    base = timezone.now() - timedelta(minutes=10)
    _create_kb_file(organization, workspace, "mkb", created_at=base)
    _create_kb_file(
        organization, workspace, "mkb-live", created_at=base + timedelta(seconds=30)
    )
    _create_structured_kb(organization, workspace, "mkb", created_at=base)
    _create_structured_kb(
        organization, workspace, "mkb-live", created_at=base + timedelta(seconds=30)
    )

    list_resp = auth_client.get(LIST_URL, {"search": "mk"})
    assert list_resp.status_code == status.HTTP_200_OK
    assert [row["name"] for row in list_resp.json()["result"]["table_data"]] == [
        "mkb-live",
        "mkb",
    ]

    empty_list = auth_client.get(LIST_URL, {"search": "does-not-exist"})
    assert empty_list.status_code == status.HTTP_200_OK
    assert empty_list.json()["result"]["table_data"] == []

    table_resp = auth_client.get(TABLE_URL, {"search": "mk"})
    assert table_resp.status_code == status.HTTP_200_OK
    assert [row["name"] for row in table_resp.json()["result"]["table_data"]] == [
        "mkb-live",
        "mkb",
    ]

    kb_resp = auth_client.get(KB_VIEWSET_URL, {"search": "mk"})
    assert kb_resp.status_code == status.HTTP_200_OK
    assert [row["name"] for row in kb_resp.json()["result"]["results"]] == [
        "mkb-live",
        "mkb",
    ]


@pytest.mark.parametrize("params", [{}, {"search": ""}])
def test_empty_or_omitted_search_preserves_default_ordering(
    auth_client, organization, workspace, params
):
    base = timezone.now() - timedelta(minutes=10)
    for idx, name in enumerate(("alpha", "beta", "gamma")):
        ts = base + timedelta(seconds=idx * 10)
        _create_kb_file(organization, workspace, name, created_at=ts)
        _create_structured_kb(organization, workspace, name, created_at=ts)

    list_resp = auth_client.get(LIST_URL, params)
    assert list_resp.status_code == status.HTTP_200_OK
    assert [row["name"] for row in list_resp.json()["result"]["table_data"]] == [
        "gamma",
        "beta",
        "alpha",
    ]

    table_resp = auth_client.get(TABLE_URL, params)
    assert table_resp.status_code == status.HTTP_200_OK
    assert [row["name"] for row in table_resp.json()["result"]["table_data"]] == [
        "gamma",
        "beta",
        "alpha",
    ]

    kb_resp = auth_client.get(KB_VIEWSET_URL, params)
    assert kb_resp.status_code == status.HTTP_200_OK
    assert [row["name"] for row in kb_resp.json()["result"]["results"]] == [
        "gamma",
        "beta",
        "alpha",
    ]


def test_exact_name_in_other_org_never_leaks_into_search(
    auth_client, user, organization, workspace
):
    base = timezone.now() - timedelta(minutes=10)
    other_org = Organization.objects.create(name="Other Organization")
    other_ws = Workspace.objects.create(
        name="Other Workspace",
        organization=other_org,
        created_by=user,
        is_default=True,
    )
    _create_kb_file(other_org, other_ws, "returns", created_at=base)
    _create_kb_file(
        organization,
        workspace,
        "returns-local",
        created_at=base + timedelta(seconds=10),
    )

    response = auth_client.get(LIST_URL, {"search": "returns"})
    assert response.status_code == status.HTTP_200_OK
    names = [row["name"] for row in response.json()["result"]["table_data"]]
    assert names == ["returns-local"]
