"""The paged form of the org config bulk sync: limit, after_id, next_after_id."""

import uuid
from unittest.mock import patch

import pytest
from django.db import OperationalError
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.serializers.contracts import OrgConfigBulkResponseSerializer
from agentcc.services.config_push import (
    BULK_BUDGET_GROWTH_ERROR,
    BULK_RESULT_MAX_BYTES,
    GATEWAY_BULK_READ_LIMIT,
    ORG_PAYLOAD_MAX_BYTES,
    bulk_budget_error,
    clear_last_bulk_sync,
    last_bulk_served_sizes,
    org_in_last_bulk,
    remember_last_bulk_sync,
)

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"
BULK_URL = "/agentcc/org-configs/bulk/"
BUILD = "agentcc.views.org_config_bulk._build_payload"
PAYLOAD = {"routing": {}}

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _admin_token_and_no_record():
    clear_last_bulk_sync()
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        yield
    clear_last_bulk_sync()


@pytest.fixture
def get_page():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return lambda **params: client.get(BULK_URL, params)


def _orgs(count):
    """``count`` orgs with an active config; their ids in the order of the pages."""
    orgs = [Organization.objects.create(name=f"Page Org {i}") for i in range(count)]
    for org in orgs:
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org, version=1, is_active=True
        )
    return sorted(str(org.id) for org in orgs)


def _walk(get_page, limit):
    """Every page of one load, in order."""
    pages, params = [], {"limit": limit}
    while len(pages) < 50:
        response = get_page(**params)
        assert response.status_code == status.HTTP_200_OK, response.content
        pages.append(response)
        cursor = response.json().get("next_after_id")
        if cursor is None:
            return [page.json() for page in pages], pages
        params["after_id"] = cursor
    raise AssertionError("the load did not end")


@pytest.mark.parametrize(
    ("limit", "sizes"), [(2, [2, 2, 1]), (5, [5]), (4, [4, 1]), (500, [5])]
)
def test_the_pages_hold_every_org_once_in_id_order(get_page, limit, sizes):
    ids = _orgs(5)

    with patch(BUILD, return_value=PAYLOAD):
        pages, _ = _walk(get_page, limit)

    assert [len(page["result"]) for page in pages] == sizes
    assert [org_id for page in pages for org_id in page["result"]] == ids
    assert [page["unbuilt_org_ids"] for page in pages] == [[]] * len(sizes)
    for page in pages[:-1]:
        assert page["next_after_id"] == list(page["result"])[-1]
        assert set(page) == {"status", "result", "unbuilt_org_ids", "next_after_id"}


def test_a_page_carries_the_same_payload_as_the_full_answer(get_page):
    ids = _orgs(3)

    full = get_page().json()
    pages, _ = _walk(get_page, 2)

    assert sorted(full["result"]) == ids
    assert {k: v for page in pages for k, v in page["result"].items()} == full["result"]


def test_a_page_ends_on_bytes_when_the_orgs_are_large(get_page):
    # Ten orgs just under the per-org limit do not fit in one answer. The full
    # answer leaves one out. The pages hold them all, each page under what the
    # gateway reads.
    ids = _orgs(10)
    large = {"model_map": {"m": "p" * (ORG_PAYLOAD_MAX_BYTES - 100)}}

    with patch(BUILD, return_value=large):
        full = get_page().json()
        pages, responses = _walk(get_page, 100)

    assert len(full["result"]) < 10
    assert full["unbuilt_org_ids"]
    assert [org_id for page in pages for org_id in page["result"]] == ids
    assert all(page["unbuilt_org_ids"] == [] for page in pages)
    assert len(pages) == 2
    assert BULK_RESULT_MAX_BYTES - ORG_PAYLOAD_MAX_BYTES < len(responses[0].content)
    assert all(len(r.content) < GATEWAY_BULK_READ_LIMIT for r in responses)


@pytest.mark.parametrize("broken", [0, 1, 2, 3])
def test_an_org_that_cannot_be_built_is_named_and_the_load_goes_on(get_page, broken):
    # Also as the last org of a page (1, 3), where it is the cursor itself.
    ids = _orgs(4)

    def _payload(org_id, _cfg):
        if org_id == ids[broken]:
            raise KeyError("section")
        return PAYLOAD

    with patch(BUILD, side_effect=_payload):
        pages, _ = _walk(get_page, 2)

    assert [org_id for page in pages for org_id in page["result"]] == [
        org_id for org_id in ids if org_id != ids[broken]
    ]
    assert [page["unbuilt_org_ids"] for page in pages] == [
        [ids[broken]] if broken // 2 == number else [] for number in range(2)
    ]


def test_a_page_of_orgs_that_cannot_be_built_still_moves_the_cursor(get_page):
    ids = _orgs(3)

    with patch(BUILD, side_effect=KeyError("section")):
        pages, _ = _walk(get_page, 1)

    assert [page["unbuilt_org_ids"] for page in pages] == [[org_id] for org_id in ids]
    assert all(page["result"] == {} for page in pages)


def test_a_database_error_fails_the_page(get_page):
    _orgs(2)

    with patch(BUILD, side_effect=OperationalError("lost")):
        response = get_page(limit=1)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "next_after_id" not in response.json()


def test_an_org_added_or_removed_between_pages_does_not_disturb_the_rest(get_page):
    ids = _orgs(4)

    with patch(BUILD, return_value=PAYLOAD):
        first = get_page(limit=2).json()
        # The org the cursor names loses its config; the next page starts after it.
        AgentccOrgConfig.no_workspace_objects.filter(organization_id=ids[1]).update(
            is_active=False
        )
        second = get_page(limit=2, after_id=first["next_after_id"]).json()

    assert list(first["result"]) == ids[:2]
    assert list(second["result"]) == ids[2:]
    assert "next_after_id" not in second


def test_no_orgs_is_one_empty_page(get_page):
    body = get_page(limit=10).json()

    assert body["result"] == {}
    assert body["unbuilt_org_ids"] == []
    assert "next_after_id" not in body


def test_only_the_full_answer_is_recorded_as_the_last_sync(get_page):
    # The record limits what all orgs may take in one answer. A page must not
    # replace it with a part of the orgs while an older gateway still loads
    # everything at once, and must not start one when none does.
    ids = _orgs(3)
    writer = str(uuid.uuid4())

    with patch(BUILD, return_value=PAYLOAD):
        _walk(get_page, 1)
        assert org_in_last_bulk(ids[0]) is None
        assert bulk_budget_error(writer, BULK_RESULT_MAX_BYTES) is None

        get_page()
        recorded = last_bulk_served_sizes()
        assert recorded[0] == frozenset(ids)
        assert bulk_budget_error(writer, BULK_RESULT_MAX_BYTES) == (
            BULK_BUDGET_GROWTH_ERROR
        )

        _walk(get_page, 1)
        assert last_bulk_served_sizes() == recorded


def test_a_page_does_not_leave_an_org_out_for_the_recorded_sizes(get_page):
    ids = _orgs(2)
    remember_last_bulk_sync([ids[0]], [ids[1]], org_sizes={ids[0]: 10})

    with patch(BUILD, return_value=PAYLOAD):
        pages, _ = _walk(get_page, 10)

    assert list(pages[0]["result"]) == ids
    assert pages[0]["unbuilt_org_ids"] == []


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"limit": "0"}, "limit"),
        ({"limit": "501"}, "limit"),
        ({"limit": "many"}, "limit"),
        ({"limit": "2", "after_id": "org-1"}, "after_id"),
        # A full answer that started in the middle would read as every org.
        ({"after_id": str(uuid.uuid4())}, "limit"),
    ],
)
def test_a_wrong_page_is_refused(get_page, params, field):
    response = get_page(**params)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert field in response.content.decode()


def test_the_page_matches_its_contract(get_page):
    _orgs(2)

    body = get_page(limit=1).json()

    serializer = OrgConfigBulkResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    assert str(serializer.validated_data["next_after_id"]) == body["next_after_id"]
