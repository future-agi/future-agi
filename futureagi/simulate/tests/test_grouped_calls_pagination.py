"""Grouped run-calls pagination keeps every group's calls on one page."""

import pytest
from rest_framework import status

from simulate.models import CallExecution, Scenarios, TestExecution
from simulate.models.run_test import RunTest
from simulate.services.run_results_v3_page import page_groups, run_calls_page
from simulate.services.run_results_v3_queries import run_calls_queryset


@pytest.fixture
def grouped_pagination_execution(organization, workspace):
    run = RunTest.objects.create(
        name="Grouped pagination run", organization=organization, workspace=workspace
    )
    return TestExecution.objects.create(
        run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
    )


def _seed_group(execution, organization, workspace, name: str, count: int) -> list[str]:
    scenario = Scenarios.objects.create(
        name=name,
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    ids = []
    for index in range(count):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            phone_number=f"+910000{len(name):02d}{index:02d}",
            status="completed",
            duration_seconds=30,
        )
        ids.append(str(call.id))
    return ids


@pytest.mark.django_db
def test_grouped_pagination_never_splits_a_group_across_pages(
    grouped_pagination_execution, organization, workspace
):
    alpha_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Alpha", 3
    )
    beta_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Beta", 2
    )
    gamma_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Gamma", 2
    )
    queryset = run_calls_queryset(grouped_pagination_execution)

    # page_size=4: Alpha (3) goes on page 1; Beta (2) + Gamma (2) fit together on page 2.
    page1 = run_calls_page(
        grouped_pagination_execution,
        {"page": 1, "page_size": 4, "group_by": "goal"},
        [],
        lambda: queryset,
    )
    groups1 = page_groups(
        grouped_pagination_execution,
        page1,
        {"page": 1, "page_size": 4, "group_by": "goal"},
        [],
        lambda: queryset,
    )
    page2 = run_calls_page(
        grouped_pagination_execution,
        {"page": 2, "page_size": 4, "group_by": "goal"},
        [],
        lambda: queryset,
    )
    groups2 = page_groups(
        grouped_pagination_execution,
        page2,
        {"page": 2, "page_size": 4, "group_by": "goal"},
        [],
        lambda: queryset,
    )

    assert page1["total_pages"] == 2
    assert page2["total_pages"] == 2
    assert set(page1["page_ids"]) == set(alpha_ids)
    assert set(page2["page_ids"]) == set(beta_ids + gamma_ids)
    assert [g["label"] for g in groups1] == ["Alpha"]
    assert [g["label"] for g in groups2] == ["Beta", "Gamma"]
    for group in groups1 + groups2:
        assert group["total"] == len(group["result_ids"])


@pytest.mark.django_db
def test_oversized_group_stays_intact_on_its_own_page(
    grouped_pagination_execution, organization, workspace
):
    large_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Large", 6
    )
    small_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Small", 2
    )
    queryset = run_calls_queryset(grouped_pagination_execution)

    page1 = run_calls_page(
        grouped_pagination_execution,
        {"page": 1, "page_size": 4, "group_by": "goal"},
        [],
        lambda: queryset,
    )
    page2 = run_calls_page(
        grouped_pagination_execution,
        {"page": 2, "page_size": 4, "group_by": "goal"},
        [],
        lambda: queryset,
    )
    page3 = run_calls_page(
        grouped_pagination_execution,
        {"page": 3, "page_size": 4, "group_by": "goal"},
        [],
        lambda: queryset,
    )

    assert page1["total_pages"] == 2
    assert set(page1["page_ids"]) == set(large_ids)
    assert set(page2["page_ids"]) == set(small_ids)
    assert page3["page_ids"] == []


@pytest.mark.django_db
def test_grouped_calls_api_keeps_use_cases_whole_and_counts_matching(
    auth_client, grouped_pagination_execution, organization, workspace
):
    alpha_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Use case A", 3
    )
    beta_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Use case B", 2
    )
    gamma_ids = _seed_group(
        grouped_pagination_execution, organization, workspace, "Use case C", 2
    )
    url = f"/simulate/v3/test-executions/{grouped_pagination_execution.id}/calls/"

    seen_ids: list[str] = []
    seen_groups: list[str] = []
    for page_num in (1, 2):
        resp = auth_client.get(
            url, {"group_by": "goal", "page": page_num, "page_size": 4}
        )
        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert body["count"] == 7
        assert body["total_pages"] == 2
        row_ids = [row["id"] for row in body["results"]]
        seen_ids.extend(row_ids)
        for group in body["groups"]:
            seen_groups.append(group["key"])
            assert group["total"] == len(group["result_ids"])
            assert set(group["result_ids"]) <= set(row_ids)

    assert len(seen_groups) == len(set(seen_groups)) == 3
    assert set(seen_ids) == set(alpha_ids + beta_ids + gamma_ids)
    assert len(seen_ids) == 7

    # Ungrouped calls still paginate by call count.
    ungrouped = auth_client.get(url, {"page": 1, "page_size": 4})
    assert ungrouped.status_code == status.HTTP_200_OK
    assert len(ungrouped.json()["results"]) == 4
    assert ungrouped.json()["total_pages"] == 2
