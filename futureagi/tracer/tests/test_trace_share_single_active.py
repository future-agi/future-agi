"""A trace has at most one active share link per issuing project.

Real Django + Postgres fixtures. A second create while one is active is
refused with 409 and no bearer; revoked or expired links do not count, and
other resource types keep allowing several links.
"""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tracer.models.shared_link import SharedLink

pytestmark = pytest.mark.django_db

URL = "/tracer/shared-links/"


def _create(client, resource_type, resource_id, access_type="restricted"):
    return client.post(
        URL,
        {
            "resource_type": resource_type,
            "resource_id": resource_id,
            "access_type": access_type,
        },
        format="json",
    )


def _rows(resource_type, resource_id):
    return SharedLink._base_manager.filter(
        resource_type=resource_type, resource_id=resource_id
    )


def _assert_conflict(response):
    assert response.status_code == 409, response.content
    body = response.json()
    assert body["code"] == "active_link_exists"
    text = response.content.decode()
    assert "token" not in text
    assert "/shared/" not in text


def test_second_create_while_active_is_refused_without_new_row(
    auth_client, trace, observation_span
):
    first = _create(auth_client, "trace", str(trace.id))
    assert first.status_code == 201, first.content
    bearer = first.json()["result"]["token"]

    # Also refused for another spelling of the same trace id or access mode.
    for resource_id, access_type in (
        (str(trace.id), "restricted"),
        (str(trace.id).upper(), "public"),
    ):
        second = _create(auth_client, "trace", resource_id, access_type)
        _assert_conflict(second)
        assert bearer not in second.content.decode()

    assert _rows("trace", str(trace.id)).count() == 1


def test_create_after_revoke_or_expiry_is_allowed(auth_client, trace, observation_span):
    first = _create(auth_client, "trace", str(trace.id)).json()["result"]
    assert auth_client.delete(f"{URL}{first['id']}/").status_code == 200

    second = _create(auth_client, "trace", str(trace.id))
    assert second.status_code == 201, second.content
    second_id = second.json()["result"]["id"]

    SharedLink._base_manager.filter(pk=second_id).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    third = _create(auth_client, "trace", str(trace.id))
    assert third.status_code == 201, third.content

    # A soft-deleted active row does not count either.
    SharedLink._base_manager.filter(pk=third.json()["result"]["id"]).update(
        deleted=True
    )
    fourth = _create(auth_client, "trace", str(trace.id))
    assert fourth.status_code == 201, fourth.content
    _assert_conflict(_create(auth_client, "trace", str(trace.id)))
    assert _rows("trace", str(trace.id)).count() == 4


def test_trace_create_serializes_on_a_transaction_lock(
    auth_client, trace, observation_span
):
    # Concurrent first creates have no row to lock; the create takes a
    # transaction-scoped advisory lock for (organization, trace, project).
    with CaptureQueriesContext(connection) as queries:
        assert _create(auth_client, "trace", str(trace.id)).status_code == 201
    sql = [query["sql"] for query in queries.captured_queries]
    assert any("pg_advisory_xact_lock" in statement for statement in sql)


def test_non_trace_resources_keep_allowing_several_links(auth_client, observe_project):
    for _ in range(2):
        response = _create(auth_client, "project", str(observe_project.id))
        assert response.status_code == 201, response.content
    assert _rows("project", str(observe_project.id)).count() == 2
