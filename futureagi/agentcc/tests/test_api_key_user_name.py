"""The person a gateway key belongs to, as the key answers name them.

``user_name`` is read-only and stands beside ``owner``, the free label the
gateway takes as a request's user. It names people of the key's organization
only, and never by their address.
"""

import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from agentcc.models import AgentccAPIKey

pytestmark = pytest.mark.django_db

API_KEYS_URL = "/agentcc/api-keys/"


def _person(name, organization):
    return User.objects.create_user(
        email=f"key-person-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=name,
        organization=organization,
    )


def _join(person, organization, *, is_active=True):
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=person, organization=organization, defaults={"is_active": is_active}
    )


def _key(name, organization, workspace, **fields):
    return AgentccAPIKey.no_workspace_objects.create(
        gateway_key_id=f"gw-{name}",
        name=name,
        organization=organization,
        workspace=workspace,
        **fields,
    )


def _listed(auth_client):
    response = auth_client.get(API_KEYS_URL)
    assert response.status_code == status.HTTP_200_OK, response.json()
    return {row["name"]: row for row in response.json()["result"]}


def test_a_key_names_its_person_beside_the_empty_label(
    auth_client, organization, workspace
):
    member = _person("Alex Rivera", organization)
    _join(member, organization)
    key = _key("own", organization, workspace, user=member)
    _key("synced", organization, workspace)

    rows = _listed(auth_client)
    assert (rows["own"]["user_name"], rows["own"]["owner"]) == ("Alex Rivera", "")
    assert rows["synced"]["user_name"] == ""

    detail = auth_client.get(f"{API_KEYS_URL}{key.pk}/")
    assert detail.status_code == status.HTTP_200_OK
    assert detail.json()["result"]["user_name"] == "Alex Rivera"
    key.refresh_from_db()
    assert key.owner == ""


def test_nobody_outside_the_organization_is_named(auth_client, organization, workspace):
    elsewhere = Organization.objects.create(name="Elsewhere")
    outsider = _person("Support Person", elsewhere)
    _join(outsider, elsewhere)
    # The account still points at the organization after its membership ended.
    left = _person("Left Person", organization)
    _join(left, organization, is_active=False)
    outside_key = _key("outside", organization, workspace, user=outsider)
    _key("left", organization, workspace, user=left)

    response = auth_client.get(API_KEYS_URL)
    rows = {row["name"]: row for row in response.json()["result"]}
    assert rows["outside"]["user_name"] == ""
    assert rows["left"]["user_name"] == ""
    detail = auth_client.get(f"{API_KEYS_URL}{outside_key.pk}/")
    assert detail.json()["result"]["user_name"] == ""
    for text in ("Support Person", "Left Person", outsider.email, left.email):
        assert text not in response.content.decode()
        assert text not in detail.content.decode()


def test_a_member_without_a_name_is_not_shown_by_address(
    auth_client, organization, workspace
):
    member = _person("", organization)
    _join(member, organization)
    _key("nameless", organization, workspace, user=member)

    response = auth_client.get(API_KEYS_URL)
    assert response.json()["result"][0]["user_name"] == ""
    assert member.email not in response.content.decode()


def test_the_list_reads_the_names_with_its_keys(auth_client, organization, workspace):
    def add_key(number):
        member = _person(f"Person {number}", organization)
        _join(member, organization)
        _key(f"key-{number}", organization, workspace, user=member)

    add_key(1)
    _listed(auth_client)
    with CaptureQueriesContext(connection) as one:
        _listed(auth_client)
    for number in range(2, 6):
        add_key(number)
    with CaptureQueriesContext(connection) as five:
        rows = _listed(auth_client)
    assert len(rows) == 5
    assert rows["key-5"]["user_name"] == "Person 5"
    assert len(five) == len(one)


def test_the_name_cannot_be_written(auth_client, organization, workspace, user):
    key = _key("edited", organization, workspace, user=user)
    with patch("agentcc.views.api_key.auth_bridge.update_key") as update_key:
        response = auth_client.patch(
            f"{API_KEYS_URL}{key.pk}/", {"user_name": "Someone Else"}, format="json"
        )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    update_key.assert_not_called()
    assert _listed(auth_client)["edited"]["user_name"] == user.name


def test_a_new_key_answers_with_the_name_of_who_made_it(auth_client, user):
    with patch("agentcc.services.auth_bridge.get_gateway_client") as gateway:
        gateway.return_value.create_key.return_value = {
            "id": "gw-new",
            "key": "sk-agentcc-test-secret",
        }
        response = auth_client.post(API_KEYS_URL, {"name": "made-here"}, format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.json()
    result = response.json()["result"]
    assert (result["user_name"], result["owner"]) == (user.name, "")
    assert gateway.return_value.create_key.call_args.kwargs["owner"] == ""
