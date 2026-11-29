"""Positive reachability probe for the cloud URLconf used by Extended overlay."""

from django.test import Client


ROUTE = "/usage/admin/pricing/"


def test_cloud_route_is_reachable():
    response = Client().get(ROUTE)
    print(f"Cloud route {ROUTE}: HTTP {response.status_code}")
    assert response.status_code != 404
