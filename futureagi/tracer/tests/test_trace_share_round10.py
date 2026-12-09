# ruff: noqa: F811  (pytest fixtures imported from the hardening suite)
"""Trace share links, lens #4307 repairs.

- The public issue sidebar (/tracer/shared/<token>/sidebar/) leaves under the
  issue project's privacy policy, like the same sidebar inside resolve.
- A PATCH never revives an expired trace link while another link to the
  same trace is live: at most one bearer is ever live.
- A legacy trace link the binding backfill could not bind always 404s on
  resolve, so it is never listed as the trace's current link.
- The raw trace bearer is never sent to Postgres as a query parameter.
- The EE agent-key refusal audit never records a share bearer.

Real Django + Postgres fixtures; masking is mocked; every value is synthetic.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from tracer.models.shared_link import SharedLink
from tracer.tests.test_shared_projection_hardening import (  # noqa: F401
    PLAIN,
    RAW_VALUES,
    _mocked_masking,
    _set_privacy,
    _stored_issue_content,
    error_feed_licensed,
    shared_issue,
)

pytestmark = pytest.mark.django_db

URL = "/tracer/shared-links/"


def _create_trace_link(client, trace, access_type="public"):
    response = client.post(
        URL,
        {
            "resource_type": "trace",
            "resource_id": str(trace.id),
            "access_type": access_type,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return response.json()["result"]


def _expire(link_id):
    SharedLink._base_manager.filter(pk=link_id).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )


def _live(trace):
    return [
        link
        for link in SharedLink._base_manager.filter(
            resource_type="trace", resource_id=str(trace.id)
        )
        if link.is_accessible
    ]


# ---------------------------------------------------------------------------
# P2: the public sidebar endpoint follows the privacy policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode,hidden",
    [("hide_io", RAW_VALUES + (PLAIN,)), ("mask_pii", RAW_VALUES)],
)
def test_public_sidebar_follows_the_privacy_policy(
    api_client,
    project,
    shared_issue,
    mode,
    hidden,
):
    token, trace_ids = shared_issue
    _set_privacy(project, mode)

    with _mocked_masking(), _stored_issue_content(trace_ids):
        response = api_client.get(f"/tracer/shared/{token}/sidebar/")

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.content.decode()
    # The raw eval output (evaluations[].value) never leaves unprojected.
    assert [value for value in hidden if value in body] == []
    data = response.json()["result"]
    [evaluation] = data["evaluations"]
    assert evaluation["label"] == "Refund Policy Check"
    assert evaluation["result"] == "failed"
    assert data["ai_metadata"]["model"] == "gpt-4"
    if mode == "mask_pii":
        assert PLAIN in evaluation["value"]
        assert "<EMAIL_ADDRESS>" in evaluation["value"]
    else:
        assert evaluation["value"] == "[hidden]"


def test_public_sidebar_without_privacy_keeps_content_but_not_keys(
    api_client,
    shared_issue,
):
    token, trace_ids = shared_issue
    with _stored_issue_content(trace_ids):
        response = api_client.get(f"/tracer/shared/{token}/sidebar/")
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.content.decode()
    assert PLAIN in body
    assert "sk-live-SyntheticShareKeyDeep0123456789" not in body


# ---------------------------------------------------------------------------
# P2: PATCH never makes a second bearer live
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"expires_at": None},
        {"expires_at": (timezone.now() + timedelta(days=1)).isoformat()},
        {"is_active": True, "expires_at": None},
    ],
)
def test_patch_cannot_revive_an_expired_link_while_another_is_live(
    auth_client, api_client, trace, observation_span, changes
):
    first = _create_trace_link(auth_client, trace)
    _expire(first["id"])
    second = _create_trace_link(auth_client, trace)

    response = auth_client.patch(f"{URL}{first['id']}/", changes, format="json")

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "active_link_exists"
    assert [str(link.pk) for link in _live(trace)] == [second["id"]]
    assert api_client.get(f"/tracer/shared/{first['token']}/").status_code != 200
    assert api_client.get(f"/tracer/shared/{second['token']}/").status_code == 200


def test_patch_can_extend_an_expired_link_when_it_is_the_only_one(
    auth_client, api_client, trace, observation_span
):
    first = _create_trace_link(auth_client, trace)
    _expire(first["id"])

    response = auth_client.patch(
        f"{URL}{first['id']}/", {"expires_at": None}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert [str(link.pk) for link in _live(trace)] == [first["id"]]
    assert api_client.get(f"/tracer/shared/{first['token']}/").status_code == 200


def test_patch_of_the_live_link_is_unchanged(auth_client, trace, observation_span):
    first = _create_trace_link(auth_client, trace)
    _expire(first["id"])
    second = _create_trace_link(auth_client, trace)

    response = auth_client.patch(
        f"{URL}{second['id']}/",
        {"expires_at": (timezone.now() + timedelta(days=2)).isoformat()},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    # Changing an expired link without making it live is still allowed.
    response = auth_client.patch(
        f"{URL}{first['id']}/", {"access_type": "restricted"}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert [str(link.pk) for link in _live(trace)] == [second["id"]]


def test_patch_revival_takes_the_create_lock(auth_client, trace, observation_span):
    first = _create_trace_link(auth_client, trace)
    _expire(first["id"])
    with CaptureQueriesContext(connection) as queries:
        response = auth_client.patch(
            f"{URL}{first['id']}/", {"expires_at": None}, format="json"
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    sql = [query["sql"] for query in queries.captured_queries]
    assert any("pg_advisory_xact_lock" in statement for statement in sql)


# ---------------------------------------------------------------------------
# P2: an unbound legacy trace link is never listed as current
# ---------------------------------------------------------------------------


def test_unbound_legacy_trace_link_is_not_listed(
    auth_client, api_client, trace, observation_span
):
    legacy = _create_trace_link(auth_client, trace)
    # What migration 0145 leaves behind when it cannot bind the project.
    SharedLink._base_manager.filter(pk=legacy["id"]).update(trace_project_id=None)

    listed = auth_client.get(
        URL, {"resource_type": "trace", "resource_id": str(trace.id)}
    )
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert [row["id"] for row in listed.json()["result"]] == []

    # A new link can be made and becomes the listed one.
    fresh = _create_trace_link(auth_client, trace)
    listed = auth_client.get(
        URL, {"resource_type": "trace", "resource_id": str(trace.id)}
    )
    assert [row["id"] for row in listed.json()["result"]] == [fresh["id"]]
    # With a live link in its project the unbound one stays unbound and
    # fails closed instead of coming back beside it.
    assert api_client.get(f"/tracer/shared/{legacy['token']}/").status_code == 404
    listed = auth_client.get(
        URL, {"resource_type": "trace", "resource_id": str(trace.id)}
    )
    assert [row["id"] for row in listed.json()["result"]] == [fresh["id"]]
    # The unbound row can still be revoked by id.
    assert auth_client.delete(f"{URL}{legacy['id']}/").status_code == 200


# ---------------------------------------------------------------------------
# P3: the raw trace bearer is not a query parameter
# ---------------------------------------------------------------------------


def test_trace_bearer_never_reaches_postgres(
    auth_client, api_client, trace, observation_span
):
    link = _create_trace_link(auth_client, trace)
    with CaptureQueriesContext(connection) as queries:
        assert api_client.get(f"/tracer/shared/{link['token']}/").status_code == 200
    statements = " ".join(query["sql"] for query in queries.captured_queries)
    assert link["token"] not in statements


def test_non_trace_links_still_resolve_by_token(auth_client, api_client, project):
    response = auth_client.post(
        URL,
        {
            "resource_type": "project",
            "resource_id": str(project.id),
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    token = response.json()["result"]["token"]
    assert api_client.get(f"/tracer/shared/{token}/").status_code == 200


# ---------------------------------------------------------------------------
# P3: the EE agent-key refusal audit redacts share bearers
# ---------------------------------------------------------------------------


def test_agent_key_refusal_audit_redacts_the_share_bearer():
    from agentcc import middleware_ee_agent_key as middleware

    bearer = "SyntheticShareBearer0123456789abcdef"
    request = RequestFactory().get(f"/tracer/shared/{bearer}/sidebar/")
    binding = SimpleNamespace(
        id="binding-1",
        workspace_id="workspace-1",
        api_key=SimpleNamespace(gateway_key_id="gateway-key-1"),
    )
    with (
        patch.object(middleware.cache, "add", return_value=True),
        patch.object(middleware.policy, "audit_refusal") as audit,
        patch.object(middleware.logger, "warning") as warning,
    ):
        middleware.EEAgentKeyScopeMiddleware._audit(binding, request)

    recorded = [audit.call_args.kwargs["path"], warning.call_args.kwargs["path"]]
    assert all(bearer not in path for path in recorded), recorded
    assert all(path.startswith("/tracer/shared/") for path in recorded), recorded
