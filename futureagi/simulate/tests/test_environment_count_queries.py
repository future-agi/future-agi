"""Inspect the ORM query shapes without loading a large suite or running a service."""

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch
from uuid import uuid4

from django.db.models.query import QuerySet

from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.services.harness_environment import annotate_for_list, environment_rows
from simulate.views.harness_environment import HarnessEnvironmentViewSet

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

    from simulate.services.agent_fix_agents import EpochPickable

    class ListAnnotations(EpochPickable):
        last_execution_id: None
        listed_version_contract: dict[str, Any] | None
        row_outputs: list[Any]


def test_list_selects_the_page_without_joining_child_counts():
    page = annotate_for_list(HostedHarnessJob.no_workspace_objects.all())[:2]
    sql, _ = page.query.sql_with_params()

    # Correlate each child relation separately; never multiply them on the page.
    assert {
        "registered_scenarios",
        "simulation_run_count",
    } <= page.query.annotations.keys()
    assert f'JOIN "{HostedHarnessScenario._meta.db_table}"' not in sql
    assert not page.query.group_by


def test_list_evaluates_each_contract_expression_once():
    from simulate.services.harness_environment import with_version_contract

    listed = annotate_for_list(HostedHarnessJob.no_workspace_objects.all())[:2]
    listed_sql, _ = listed.query.sql_with_params()
    # Once for contract, once for sub_goals — never repeated per projected field.
    assert listed_sql.count("jsonb_path_query_first") == 2

    versioned = with_version_contract(HostedHarnessJob.no_workspace_objects.all())[:2]
    versioned_sql, _ = versioned.query.sql_with_params()
    assert versioned_sql.upper().count("COALESCE") == 1


def test_list_page_reads_each_large_document_once_per_projected_field():
    from simulate.services.harness_environment import with_version_contract

    page = with_version_contract(
        annotate_for_list(HostedHarnessJob.no_workspace_objects.all())
    )[:2]
    sql, _ = page.query.sql_with_params()

    assert sql.count('"stage_outputs"') == 2
    assert sql.count('"documents"') == 2
    assert sql.count("jsonb_path_query_first") == 2


def test_list_prefetches_only_the_latest_output_of_each_kind():
    listed = annotate_for_list(HostedHarnessJob.no_workspace_objects.all())
    (lookup,) = listed._prefetch_related_lookups
    outputs = cast("Any", lookup).queryset
    sql, _ = outputs.query.sql_with_params()

    assert outputs.query.distinct_fields == ("job_id", "kind")
    assert sql.count('"data"') == 2
    assert sql.count('"kind" = %s THEN') == 2


def test_deduplicating_listed_rows_twice_adds_one_anti_join():
    from simulate.selectors.agent_environments import (
        deduplicate_environment_rows,
        environment_jobs,
    )

    once = deduplicate_environment_rows(environment_jobs())
    twice = deduplicate_environment_rows(once)
    once_sql, _ = once.query.sql_with_params()
    twice_sql, _ = twice.query.sql_with_params()

    assert once_sql.count("EXISTS") == 1
    assert twice_sql == once_sql


def test_identity_lookup_does_not_build_a_list_projection():
    view = HarnessEnvironmentViewSet()
    identifier = uuid4()
    scoped = HostedHarnessJob.no_workspace_objects.filter(organization_id=uuid4())
    with (
        patch.object(view, "_scoped_jobs", return_value=scoped),
        patch.object(QuerySet, "first", autospec=True) as first,
    ):
        view._job(object(), identifier)

    lookup = first.call_args.args[0]
    sql, params = lookup.query.sql_with_params()
    assert identifier in params
    assert not lookup.query.annotations
    assert not lookup.query.group_by
    assert HostedHarnessScenario._meta.db_table not in sql
    assert not lookup._prefetch_related_lookups


def test_page_uses_one_grouped_query_per_relation_and_supplies_missing_counts():
    jobs = [
        cast(
            "WithAnnotations[HostedHarnessJob, ListAnnotations]",
            HostedHarnessJob(id=uuid4(), scenario_count=7),
        )
        for _ in range(2)
    ]
    for job in jobs:
        job.last_execution_id = None
        job.epoch_pickable = False
        job.listed_version_contract = {
            "one_liner": None,
            "modality": "chat",
            "tools": None,
            "empty": False,
        }
        job.row_outputs = []
    grouped = []

    def rows(queryset):
        if queryset.model not in (HostedHarnessScenario, HostedHarnessJob):
            return iter(())
        sql, params = queryset.query.sql_with_params()
        assert "GROUP BY" in sql
        assert " IN (" in sql
        assert {job.id for job in jobs}.issubset(params)
        grouped.append(queryset.model)
        if queryset.model is HostedHarnessScenario:
            assert HostedHarnessJob._meta.db_table not in sql
            return iter([(jobs[0].id, 3)])
        assert HostedHarnessScenario._meta.db_table not in sql
        return iter([(jobs[0].id, 4)])

    with patch.object(QuerySet, "__iter__", rows):
        result = environment_rows(jobs)

    assert grouped.count(HostedHarnessScenario) == grouped.count(HostedHarnessJob) == 1
    assert [(row["scenario_count"], row["runs_count"]) for row in result] == [
        (3, 4),
        (7, 0),
    ]


def test_a_page_job_whose_every_scenario_was_removed_lists_none():
    jobs = [
        cast(
            "WithAnnotations[HostedHarnessJob, ListAnnotations]",
            HostedHarnessJob(id=uuid4(), scenario_count=7),
        )
        for _ in range(2)
    ]
    for job in jobs:
        job.last_execution_id = None
        job.epoch_pickable = False
        job.listed_version_contract = {
            "one_liner": None,
            "modality": "chat",
            "tools": None,
            "empty": False,
        }
        job.row_outputs = []

    def rows(queryset):
        if queryset.model is not HostedHarnessScenario:
            return iter(())
        # Removed rows are grouped too: the first job holds only removed ones.
        sql, _ = queryset.query.sql_with_params()
        assert "deleted" not in sql.split(" WHERE ", 1)[1]
        return iter([(jobs[0].id, 0)])

    with patch.object(QuerySet, "__iter__", rows):
        result = environment_rows(jobs)

    assert [row["scenario_count"] for row in result] == [0, 7]


def test_listing_class_reads_the_payload_once():
    from simulate.selectors.agent_environments import (
        LISTED_CLASSES,
        environment_jobs,
        with_listing_class,
    )

    listed = (
        with_listing_class(environment_jobs())
        .filter(list_class__in=LISTED_CLASSES)
        .values("id")
    )
    sql, _ = listed.query.sql_with_params()

    assert sql.count('"payload"') == 1
    assert "EXISTS" not in sql
