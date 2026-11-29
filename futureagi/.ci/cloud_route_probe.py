"""Positive reachability probe for the cloud URLconf used by Extended overlay."""

from django.test import Client
from django.urls import resolve

ROUTE = "/usage/admin/pricing/"


def test_cloud_route_is_reachable(db, capsys):
    status = Client().get(ROUTE).status_code
    with capsys.disabled():
        print(f"Cloud route {ROUTE}: HTTP {status}", flush=True)  # noqa: T201 - CI receipt
    assert status in (200, 401, 403), f"Unexpected cloud route status: {status}"
    resolve(ROUTE)
