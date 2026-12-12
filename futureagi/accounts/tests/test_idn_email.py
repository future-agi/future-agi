import pytest

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.serializers.rbac import (
    InviteCreateResponseSerializer,
    InviteCreateSerializer,
)
from tfc.constants.levels import Level


@pytest.mark.parametrize(
    "address", ["User@𠀀.Example.Test", "User@xn--j50i.Example.Test"]
)
def test_invite_email_spelling(address):
    serializer = InviteCreateSerializer(
        data={"emails": [address], "org_level": Level.MEMBER}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["emails"] == [address]


@pytest.mark.parametrize("address", ["user@-bad-.example", "user@𠀀..test"])
def test_invite_rejects_invalid_domain(address):
    serializer = InviteCreateSerializer(
        data={"emails": [address], "org_level": Level.MEMBER}
    )
    assert not serializer.is_valid()
    assert "emails" in serializer.errors


@pytest.mark.django_db
@pytest.mark.parametrize(
    "address", ["User@𠀀.Example.Test", "User@xn--j50i.Example.Test"]
)
def test_invite_stores_and_returns_existing_spelling(
    auth_client, organization, user, address
):
    OrganizationMembership.objects.get_or_create(
        user=user,
        organization=organization,
        defaults={"role": "Owner", "level": Level.OWNER, "is_active": True},
    )
    response = auth_client.post(
        "/accounts/organization/invite/",
        {"emails": [address], "org_level": Level.MEMBER},
        format="json",
    )
    assert response.status_code == 200
    body = response.json()
    contract = InviteCreateResponseSerializer(data=body)
    assert contract.is_valid(), contract.errors
    assert body["result"]["invited"] == [address.lower()]
    assert (
        OrganizationInvite.objects.get(
            organization=organization, target_email=address.lower()
        ).target_email
        == address.lower()
    )
