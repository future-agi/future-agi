"""The experiment list takes the strict ``filter=`` expression.

The same grammar as the results read: an ``and(...)`` of ``op(field, value)``
conditions, a closed set of fields, ``or`` and ``not`` refused. The filter only
narrows the scoped list; it never reaches an experiment the unfiltered list
does not show, and the page total counts the matching experiments.
"""

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.workspace_tags import ExperimentTag, WorkspaceTag

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

LIST_URLS = ["/model-hub/experiments/v2/list/", "/model-hub/experiments/data/"]
V2_URL = LIST_URLS[0]


def make_dataset(organization, workspace, user, name):
    return Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def make_experiment(dataset, user, name, status=StatusType.COMPLETED.value):
    return ExperimentsTable.no_workspace_objects.create(
        name=name, dataset=dataset, prompt_config=[], user=user, status=status
    )


def make_tag(organization, workspace, name):
    return WorkspaceTag.objects.create(
        organization=organization,
        workspace=workspace,
        name=name,
        name_key=name.lower(),
        color="blue",
    )


@pytest.fixture
def world(organization, workspace, user):
    first = make_dataset(organization, workspace, user, "First data")
    second = make_dataset(organization, workspace, user, "Second data")
    support = make_experiment(first, user, "Support bot v1")
    summary = make_experiment(
        first, user, "Summary run", status=StatusType.FAILED.value
    )
    other = make_experiment(second, user, "Support bot v2")
    release = make_tag(organization, workspace, "release")
    draft = make_tag(organization, workspace, "draft")
    ExperimentTag.objects.create(tag=release, experiment=support)
    ExperimentTag.objects.create(tag=release, experiment=other)
    ExperimentTag.objects.create(tag=draft, experiment=summary)
    ExperimentsTable.no_workspace_objects.filter(pk=support.pk).update(
        created_at="2026-01-10T00:00:00Z"
    )
    ExperimentsTable.no_workspace_objects.filter(pk=summary.pk).update(
        created_at="2026-02-10T00:00:00Z"
    )
    ExperimentsTable.no_workspace_objects.filter(pk=other.pk).update(
        created_at="2026-03-10T00:00:00Z"
    )
    return {
        "datasets": {"first": first, "second": second},
        "support": support,
        "summary": summary,
        "other": other,
    }


def names(client, expression, url=V2_URL, **params):
    response = client.get(url, {"filter": expression, "limit": 50, **params})
    assert response.status_code == 200, response.content
    return sorted(row["name"] for row in response.data["results"])


def refused(client, expression, url=V2_URL):
    response = client.get(url, {"filter": expression})
    assert response.status_code == 400, response.content
    return response.content.decode()


def test_no_filter_lists_everything(auth_client, world):
    response = auth_client.get(V2_URL, {"limit": 50})
    assert response.status_code == 200
    assert response.data["count"] == 3


def test_a_blank_filter_lists_everything(auth_client, world):
    assert len(names(auth_client, "")) == 3


@pytest.mark.parametrize("url", LIST_URLS)
def test_name_eq_matches_the_whole_name(auth_client, world, url):
    assert names(auth_client, 'and(eq(name, "Support bot v1"))', url) == [
        "Support bot v1"
    ]


def test_name_in_matches_any_listed_name(auth_client, world):
    expression = 'and(in(name, ["Summary run", "Support bot v2", "Nothing"]))'
    assert names(auth_client, expression) == ["Summary run", "Support bot v2"]


def test_name_has_substring_ignores_case(auth_client, world):
    assert names(auth_client, 'and(has_substring(name, "SUPPORT"))') == [
        "Support bot v1",
        "Support bot v2",
    ]


def test_name_substring_text_must_be_present_and_short(auth_client, world):
    assert "non-empty" in refused(auth_client, 'and(has_substring(name, ""))')
    assert "256" in refused(auth_client, f'and(has_substring(name, "{"x" * 257}"))')


def test_name_refuses_comparisons_it_cannot_answer(auth_client, world):
    assert "name" in refused(auth_client, 'and(gt(name, "a"))')


@pytest.mark.parametrize("url", LIST_URLS)
def test_status_eq_and_in(auth_client, world, url):
    assert names(auth_client, 'and(eq(status, "Failed"))', url) == ["Summary run"]
    both = 'and(in(status, ["Failed", "Completed"]))'
    assert len(names(auth_client, both, url)) == 3


def test_status_refuses_other_comparisons(auth_client, world):
    assert "status" in refused(auth_client, 'and(has_substring(status, "Fail"))')


def test_created_at_bounds_take_iso_times(auth_client, world):
    assert names(auth_client, 'and(gte(created_at, "2026-02-10T00:00:00Z"))') == [
        "Summary run",
        "Support bot v2",
    ]
    assert names(auth_client, 'and(lt(created_at, "2026-02-10T00:00:00Z"))') == [
        "Support bot v1"
    ]
    window = (
        'and(gt(created_at, "2026-01-10T00:00:00Z"), '
        'lte(created_at, "2026-03-10T00:00:00Z"))'
    )
    assert names(auth_client, window) == ["Summary run", "Support bot v2"]


def test_created_at_refuses_text_that_is_not_a_time(auth_client, world):
    assert "created_at" in refused(auth_client, 'and(gt(created_at, "yesterday"))')
    assert "created_at" in refused(auth_client, "and(gt(created_at, 5))")
    assert "created_at" in refused(auth_client, 'and(eq(created_at, "2026-01-10"))')


def test_tag_eq_and_in_read_the_workspace_tags(auth_client, world):
    assert names(auth_client, 'and(eq(tag, "release"))') == [
        "Support bot v1",
        "Support bot v2",
    ]
    assert names(auth_client, 'and(in(tag, ["draft", "missing"]))') == ["Summary run"]


def test_tag_names_compare_as_the_registry_does(auth_client, world):
    assert len(names(auth_client, 'and(eq(tag, "  RELEASE "))')) == 2


def test_tag_of_another_workspace_matches_nothing(
    auth_client, world, organization, user
):
    other_space = Workspace.no_workspace_objects.create(
        name="Elsewhere",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    foreign = make_tag(organization, other_space, "elsewhere")
    ExperimentTag.objects.create(tag=foreign, experiment=world["support"])
    assert names(auth_client, 'and(eq(tag, "elsewhere"))') == []


def test_dataset_id_eq(auth_client, world):
    first = world["datasets"]["first"]
    assert names(auth_client, f'and(eq(dataset_id, "{first.id}"))') == [
        "Summary run",
        "Support bot v1",
    ]


def test_dataset_id_must_be_a_uuid(auth_client, world):
    assert "dataset_id" in refused(auth_client, 'and(eq(dataset_id, "nope"))')
    assert "dataset_id" in refused(auth_client, 'and(in(dataset_id, ["a"]))')


def test_conditions_are_anded(auth_client, world):
    expression = 'and(has_substring(name, "support"), eq(tag, "release"), lt(created_at, "2026-02-01T00:00:00Z"))'
    assert names(auth_client, expression) == ["Support bot v1"]


def test_the_page_total_counts_the_matching_experiments(auth_client, world):
    response = auth_client.get(
        V2_URL, {"filter": 'and(has_substring(name, "support"))', "limit": 1}
    )
    assert response.status_code == 200
    assert response.data["count"] == 2
    assert len(response.data["results"]) == 1


def test_the_filter_combines_with_the_existing_dataset_parameter(auth_client, world):
    first = world["datasets"]["first"]
    assert names(
        auth_client,
        'and(has_substring(name, "support"))',
        dataset_id=str(first.id),
    ) == ["Support bot v1"]


def test_per_metric_score_averages_are_not_a_field(auth_client, world):
    metric = "11111111-2222-3333-4444-555555555555"
    message = refused(auth_client, f"and(gt(eval.{metric}.avg, 0.5))")
    assert f"eval.{metric}.avg" in message


def test_unknown_fields_and_operators_are_refused_by_name(auth_client, world):
    assert "owner" in refused(auth_client, 'and(eq(owner, "me"))')
    assert "regex" in refused(auth_client, 'and(regex(name, "a.*"))')
    assert "contains" in refused(auth_client, 'and(contains(name, "a"))')


def test_or_and_not_are_refused(auth_client, world):
    assert "or(" in refused(auth_client, 'or(eq(status, "Failed"))')
    assert "not(" in refused(auth_client, 'not(eq(status, "Failed"))')


def test_a_malformed_expression_is_a_plain_refusal(auth_client, world):
    assert refused(auth_client, 'and(eq(name, "x"')
    assert refused(auth_client, "eq(name)")
    assert refused(auth_client, "name")


def test_the_expression_caps_apply(auth_client, world):
    too_long = "and(eq(name, " + '"' + "x" * 5000 + '"))'
    assert refused(auth_client, too_long)
    many = "and(" + ", ".join(f'eq(name, "n{i}")' for i in range(40)) + ")"
    assert "at most" in refused(auth_client, many)
    deep = "and(" * 12 + 'eq(name, "x")' + ")" * 12
    assert "depth" in refused(auth_client, deep)


def test_a_huge_integer_is_a_refusal_not_a_server_error(auth_client, world):
    huge = "9" * 400
    assert refused(auth_client, f"and(gt(created_at, {huge}))")
    assert refused(auth_client, f"and(eq(name, {huge}))")


@pytest.mark.parametrize("url", LIST_URLS)
def test_experiments_of_other_workspaces_and_organizations_never_appear(
    auth_client, world, organization, user, url
):
    other_space = Workspace.no_workspace_objects.create(
        name="Another space",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    elsewhere = make_dataset(organization, other_space, user, "Elsewhere data")
    make_experiment(elsewhere, user, "Support bot elsewhere")
    stranger = Organization.objects.create(name="Stranger org")
    stranger_space = Workspace.no_workspace_objects.create(
        name="Stranger space",
        organization=stranger,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    foreign = make_dataset(stranger, stranger_space, user, "Foreign data")
    make_experiment(foreign, user, "Support bot foreign")

    assert names(auth_client, 'and(has_substring(name, "support"))', url) == [
        "Support bot v1",
        "Support bot v2",
    ]
    foreign_id = f'and(eq(dataset_id, "{foreign.id}"))'
    assert names(auth_client, foreign_id, url) == []


def test_deleted_experiments_stay_out(auth_client, world):
    ExperimentsTable.no_workspace_objects.filter(pk=world["summary"].pk).update(
        deleted=True
    )
    assert "Summary run" not in names(auth_client, 'and(has_substring(name, "run"))')


def test_a_filtered_list_never_holds_more_than_the_unfiltered_list(auth_client, world):
    unfiltered = auth_client.get(V2_URL, {"limit": 50})
    allowed = {row["id"] for row in unfiltered.data["results"]}
    filtered = auth_client.get(
        V2_URL, {"filter": 'and(has_substring(name, "s"))', "limit": 50}
    )
    assert {row["id"] for row in filtered.data["results"]} <= allowed


@pytest.mark.parametrize(
    "when",
    ["2026-02-30T00:00:00Z", "2026-13-01T00:00:00", "2026-01-01T00:00:00+99:00"],
)
def test_a_well_shaped_time_that_does_not_exist_is_refused(auth_client, world, when):
    assert "created_at" in refused(auth_client, f'and(gt(created_at, "{when}"))')


@pytest.mark.parametrize("text", ["a\\u0000b", "\\ud800"])
def test_text_the_database_cannot_hold_is_refused(auth_client, world, text):
    assert "name" in refused(auth_client, f'and(eq(name, "{text}"))')
    assert "name" in refused(auth_client, f'and(has_substring(name, "{text}"))')
    assert "status" in refused(auth_client, f'and(in(status, ["{text}"]))')
