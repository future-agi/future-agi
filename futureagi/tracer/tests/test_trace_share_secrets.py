"""Trace-only bearer storage and scoped lifecycle regressions (real Django fixtures)."""

import hashlib
from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from tracer.models.shared_link import SharedLink
from tracer.views.shared_link import _get_shared_link_by_token

pytestmark = pytest.mark.django_db


def create_trace_link(auth_client, trace):
    response = auth_client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "trace",
            "resource_id": str(trace.id),
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == 201
    return response.json()["result"]


def test_trace_raw_token_cannot_be_persisted_by_queryset_update(
    auth_client, trace, observation_span
):
    issued = create_trace_link(auth_client, trace)
    with pytest.raises(IntegrityError), transaction.atomic():
        SharedLink._base_manager.filter(pk=issued["id"]).update(token="synthetic-raw")


def test_trace_secret_is_one_time_and_digest_is_not_a_bearer(
    auth_client, api_client, trace, observation_span
):
    issued = create_trace_link(auth_client, trace)
    stored = SharedLink._base_manager.get(pk=issued["id"])
    assert not stored.token
    assert stored.token_hash == hashlib.sha256(issued["token"].encode()).hexdigest()
    assert _get_shared_link_by_token(issued["token"]).pk == stored.pk
    assert api_client.get(f"/tracer/shared/{stored.token_hash}/").status_code == 404
    for response in (
        auth_client.get(f"/tracer/shared-links/{stored.pk}/"),
        auth_client.get(
            "/tracer/shared-links/",
            {"resource_type": "trace", "resource_id": str(trace.id)},
        ),
    ):
        result = response.json()["result"]
        for row in result if isinstance(result, list) else [result]:
            assert row["token"] is None
            assert row["share_url"] is None
            assert "token_hash" not in row


def test_rotate_preserves_acl_and_reader_payload_then_revoke_is_irreversible(
    auth_client, api_client, trace, observation_span
):
    issued = create_trace_link(auth_client, trace)
    url = f"/tracer/shared-links/{issued['id']}/"
    before = api_client.get(f"/tracer/shared/{issued['token']}/")
    assert before.status_code == 200
    auth_client.post(
        f"{url}access/", {"emails": ["fixture@example.com"]}, format="json"
    )
    rotated = auth_client.post(f"{url}rotate/", {}, format="json")
    assert rotated.status_code == 200
    fresh = rotated.json()["result"]
    assert fresh["token"] != issued["token"]
    assert len(fresh["access_list"]) == 1
    assert api_client.get(f"/tracer/shared/{issued['token']}/").status_code == 404
    after = api_client.get(f"/tracer/shared/{fresh['token']}/")
    assert after.status_code == 200
    assert after.json() == before.json()
    assert auth_client.delete(url).status_code == 200
    stored = SharedLink._base_manager.get(pk=issued["id"])
    assert stored.revoked_at is not None
    assert api_client.get(f"/tracer/shared/{fresh['token']}/").status_code == 410
    assert auth_client.patch(url, {"is_active": True}, format="json").status_code == 400
    assert auth_client.post(f"{url}rotate/", {}, format="json").status_code == 400
    stored.refresh_from_db()
    assert not stored.is_accessible


@pytest.mark.parametrize("inactive", [True, False])
def test_rotate_rejects_inactive_or_expired(
    auth_client, trace, observation_span, inactive
):
    issued = create_trace_link(auth_client, trace)
    changes = (
        {"is_active": False}
        if inactive
        else {"expires_at": timezone.now() - timedelta(seconds=1)}
    )
    SharedLink._base_manager.filter(pk=issued["id"]).update(**changes)
    assert (
        auth_client.post(
            f"/tracer/shared-links/{issued['id']}/rotate/", {}, format="json"
        ).status_code
        == 400
    )


def test_rotate_cannot_cross_workspace(
    auth_client, trace, observation_span, workspace, user, organization
):
    issued = create_trace_link(auth_client, trace)
    other = Workspace.objects.create(
        name="Other workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    SharedLink._base_manager.filter(pk=issued["id"]).update(workspace=other)
    url = f"/tracer/shared-links/{issued['id']}/"
    assert auth_client.post(f"{url}rotate/", {}, format="json").status_code == 404
    assert auth_client.delete(url).status_code == 404
    assert auth_client.get(url).status_code == 404


def test_rotate_requires_authentication_and_current_organization(
    auth_client, api_client, trace, observation_span
):
    issued = create_trace_link(auth_client, trace)
    url = f"/tracer/shared-links/{issued['id']}/"
    assert api_client.post(f"{url}rotate/", {}, format="json").status_code in (401, 403)
    other = Organization.objects.create(name="Other trace sharing organization")
    SharedLink._base_manager.filter(pk=issued["id"]).update(organization=other)
    assert auth_client.post(f"{url}rotate/", {}, format="json").status_code == 404
    assert auth_client.delete(url).status_code == 404


def test_nontrace_token_contract_unchanged(user, organization, workspace):
    link = SharedLink.objects.create(
        resource_type="project",
        resource_id="fixture",
        created_by=user,
        organization=organization,
        workspace=workspace,
    )
    link.refresh_from_db()
    assert link.token
    assert not link.token_hash
    assert _get_shared_link_by_token(link.token).pk == link.pk
