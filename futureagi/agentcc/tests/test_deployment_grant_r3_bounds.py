"""FA-1 repair r3 (lens #6788 F3): a mint's numbers are bounded before any
gateway call. Out of range is 400 ``invalid`` naming the attribute; nothing
500s, and no gateway key is made first."""

import pytest

from agentcc.tests.test_deployment_grants import (  # noqa: F401
    GATEWAY_TARGETS,
    MetadataGateway,
    _env,
    _grant_model,
    _mint,
    gateway,
    world,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.mark.parametrize(
    "field,value",
    [
        ("ttl_seconds", 10**15),
        ("ttl_seconds", 10**30),
        ("revision", 2**31),
        ("revision", 10**30),
        ("spend_cap_micros", 2**63),
        ("spend_cap_micros", 10**30),
    ],
)
def test_an_out_of_range_number_is_400_before_any_gateway_call(
    world, gateway, field, value
):
    org, owner, workspace, ee, parent = world
    response = _mint(ee, parent, **{field: value})
    assert response.status_code == 400, response.content[:300]
    body = response.json()
    assert body["code"] == "invalid"
    assert field in body["details"]
    assert gateway.created == []
    assert not _grant_model().objects.exists()


@pytest.mark.parametrize(
    "field,value",
    [("revision", 2**31 - 1), ("spend_cap_micros", 2**63 - 1), ("ttl_seconds", 90 * 86400)],
)
def test_the_largest_accepted_values_still_mint(world, gateway, field, value):
    org, owner, workspace, ee, parent = world
    response = _mint(ee, parent, **{field: value})
    assert response.status_code == 201, response.content[:300]
