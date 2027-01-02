import pytest
from django.http import QueryDict

from simulate.models import HostedHarnessScenario
from simulate.services.harness_scenarios import (
    ScenarioRows,
    apply_filters,
    index_scenarios,
)
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_hosted_harness_channels import _payload

_NAMES = ["Refund", "Refund declined", "Check refund", "Order"]


def _assert_matches(rows):
    for query, expected in (
        ("name__not_contains=refund", ["Order"]),
        ("name__contains=refund", _NAMES[:3]),
        ("name__starts_with=refund", _NAMES[:2]),
        ("name__starts_with=refund&name__starts_with=ord", [*_NAMES[:2], "Order"]),
        ("name__not_contains=refund&name__not_contains=ord", []),
        ("name=Refund", ["Refund"]),
        ("name_not=Refund", _NAMES[1:]),
        ("name__startswith=ignored", _NAMES),  # unrecognized lookup stays inert
    ):
        matches = apply_filters(rows, QueryDict(query))
        assert sorted(matches.values_list("name", flat=True)) == sorted(expected), query


def test_materialized_name_operators():
    _assert_matches(ScenarioRows(HostedHarnessScenario(name=name) for name in _NAMES))


@pytest.mark.django_db
def test_indexed_name_operators(organization, workspace):
    job, _ = create_hosted_job(
        organization,
        _payload(scenario_count=len(_NAMES)),
        idempotency_key="scenario-name-operators",
        workspace=workspace,
    )
    index_scenarios(job, [{"scenario_key": name, "name": name} for name in _NAMES])
    _assert_matches(HostedHarnessScenario.no_workspace_objects.filter(job=job))


def test_list_query_declares_text_operator_and_tag_keys():
    # The frontend checks every request against this schema, so a key the filter panel sends must be declared here.
    from simulate.serializers.harness_environment import (
        HarnessScenarioListQuerySerializer,
    )

    fields = HarnessScenarioListQuerySerializer().get_fields()
    for key in (
        "name__contains",
        "name__not_contains",
        "instruction__starts_with",
        "tags",
        "tags_not",
    ):
        assert key in fields
    assert "use_case__contains" not in fields
