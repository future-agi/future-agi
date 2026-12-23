"""The org config version list: its pages (limit, before_version) and its queries."""

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.serializers.org_config import ORG_CONFIG_LIST_MAX_PAGE_SIZE

URL = "/agentcc/org-configs/"

pytestmark = [pytest.mark.integration, pytest.mark.api]


def _add_versions(organization, first, last, active=None, **fields):
    AgentccOrgConfig.no_workspace_objects.bulk_create(
        AgentccOrgConfig(
            organization=organization,
            version=version,
            is_active=version == active,
            **fields,
        )
        for version in range(first, last + 1)
    )


def _get(client, **params):
    response = client.get(URL, params)
    assert response.status_code == 200, response.content
    return response.json()


def _versions(body):
    return [row["version"] for row in body["result"]]


def _walk(client, limit):
    """Every page, from the newest version to the oldest."""
    pages = [_get(client, limit=limit)]
    while (cursor := pages[-1].get("next_before_version")) is not None:
        assert len(pages) < 50, "the pages did not end"
        pages.append(_get(client, limit=limit, before_version=cursor))
    return pages


@pytest.mark.parametrize(
    ("limit", "sizes"), [(3, [3, 3, 1]), (7, [7]), (6, [6, 1]), (100, [7])]
)
def test_the_pages_joined_are_the_whole_list(auth_client, organization, limit, sizes):
    # Version 2 is active, as after a rollback.
    _add_versions(organization, 1, 7, active=2, routing={"strategy": "round-robin"})

    whole = _get(auth_client)
    pages = _walk(auth_client, limit)

    assert _versions(whole) == [7, 6, 5, 4, 3, 2, 1]
    assert [len(page["result"]) for page in pages] == sizes
    assert [row for page in pages for row in page["result"]] == whole["result"]


def test_without_limit_the_answer_is_every_version_in_the_old_shape(
    auth_client, organization
):
    newest = ORG_CONFIG_LIST_MAX_PAGE_SIZE + 5
    _add_versions(organization, 1, newest, active=newest)

    body = _get(auth_client)

    assert set(body) == {"status", "result"}
    assert body["status"] is True
    assert _versions(body) == list(range(newest, 0, -1))


def test_a_page_names_the_next_one_only_while_older_versions_remain(
    auth_client, organization
):
    _add_versions(organization, 1, 4, active=4)

    first = _get(auth_client, limit=2)
    last = _get(auth_client, limit=2, before_version=first["next_before_version"])

    assert first["next_before_version"] == 3
    assert _versions(last) == [2, 1]
    assert set(last) == {"status", "result"}


def test_a_version_saved_between_two_pages_repeats_and_skips_nothing(
    auth_client, organization
):
    _add_versions(organization, 1, 5, active=5)

    first = _get(auth_client, limit=2)
    _add_versions(organization, 6, 7)
    second = _get(auth_client, limit=2, before_version=first["next_before_version"])
    third = _get(auth_client, limit=2, before_version=second["next_before_version"])

    assert [_versions(page) for page in (first, second, third)] == [[5, 4], [3, 2], [1]]


def test_a_deleted_version_is_left_out_and_still_works_as_the_cursor(
    auth_client, organization
):
    _add_versions(organization, 1, 5, active=5)

    first = _get(auth_client, limit=2)
    AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, version__in=[4, 2]
    ).update(deleted=True)
    second = _get(auth_client, limit=2, before_version=first["next_before_version"])

    assert first["next_before_version"] == 4
    assert _versions(second) == [3, 1]
    assert "next_before_version" not in second


@pytest.mark.parametrize("params", [{"limit": 5}, {"limit": 5, "before_version": 3}])
def test_no_version_to_show_is_an_empty_page(auth_client, organization, params):
    if "before_version" in params:
        _add_versions(organization, 3, 4, active=4)

    assert _get(auth_client, **params) == {"status": True, "result": []}


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"limit": 0}, "greater than or equal to 1"),
        ({"limit": -1}, "greater than or equal to 1"),
        ({"limit": ORG_CONFIG_LIST_MAX_PAGE_SIZE + 1}, "less than or equal to 100"),
        ({"limit": "ten"}, "valid integer"),
        ({"limit": 5, "before_version": 0}, "greater than or equal to 1"),
        ({"limit": 5, "before_version": "v3"}, "valid integer"),
        ({"before_version": 3}, "limit is required with before_version."),
    ],
)
def test_an_unusable_value_is_refused_by_name(
    auth_client, organization, params, message
):
    _add_versions(organization, 1, 4, active=4)

    response = auth_client.get(URL, params)

    assert response.status_code == 400
    assert message in response.json()["message"]


def test_a_cursor_above_every_version_starts_at_the_newest(auth_client, organization):
    _add_versions(organization, 1, 3, active=3)

    body = _get(auth_client, limit=2, before_version=10**12)

    assert _versions(body) == [3, 2]


def test_another_organizations_versions_never_appear(auth_client, organization):
    other = Organization.objects.create(name="Other organization")
    _add_versions(organization, 1, 3, active=3)
    _add_versions(other, 1, 9, active=9)

    rows = [row for page in _walk(auth_client, 2) for row in page["result"]]
    rows += _get(auth_client, limit=5, before_version=9)["result"]
    rows += _get(auth_client)["result"]

    assert len(rows) == 9
    assert {row["organization"] for row in rows} == {str(organization.id)}


@pytest.mark.parametrize("params", [{}, {"limit": 100}])
def test_the_number_of_queries_does_not_grow_with_the_versions(
    auth_client, organization, user, params
):
    # A budget for a key makes each version look up the organization's keys.
    key = AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gw-{uuid.uuid4().hex[:8]}",
        name="Budget key",
        status="active",
    )
    fields = {
        "budgets": {"keys": {key.gateway_key_id: {"limit": 5}}},
        "created_by": user,
    }
    _get(auth_client, **params)  # Warm what the first request of a client reads.
    counts = []
    for first, last in ((1, 3), (4, 30)):
        _add_versions(organization, first, last, **fields)
        with CaptureQueriesContext(connection) as queries:
            rows = _get(auth_client, **params)["result"]
        assert len(rows) == last
        assert all(
            row["budget_key_matches"][key.gateway_key_id]["key_id"] == str(key.id)
            for row in rows
        )
        counts.append(len(queries))

    assert counts[0] == counts[1]
