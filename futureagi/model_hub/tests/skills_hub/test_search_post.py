"""Tests for POST /model-hub/skills/search/ parity, safety, and permissions."""

from __future__ import annotations

import json
import uuid

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.services.skills_hub.versions import publish_by_name
from model_hub.tests.skills_hub import test_api_contracts as contracts
from model_hub.tests.skills_hub import test_api_endpoints as fixtures
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

BASE = fixtures.BASE
SEARCH = BASE + "search/"
client = fixtures.client
credentials = fixtures.credentials


def _result(response, expected=200):
    assert response.status_code == expected, response.data
    return response.json()["result"]


def test_post_search_matches_get_list_for_name_and_content_search(
    client, make_skill_files
):
    publish_resp = client.post(
        BASE + "publish/",
        {
            "files": make_skill_files(
                name="escalation-guide",
                body="Follow the refund handoff checklist before closing.",
            ),
            "tags": ["billing", "support"],
            "labels": ["production"],
            "expected_release_revision": 0,
        },
        format="json",
    )
    assert publish_resp.status_code == 201, publish_resp.data

    for query in (
        {"search": "escalation"},
        {"content_search": "handoff checklist"},
        {"tag": ["billing"], "label": ["production"], "page": 1, "page_size": 10},
    ):
        get_page = _result(client.get(BASE, query))
        post_resp = client.post(SEARCH, query, format="json")
        post_page = _result(post_resp)
        assert post_page == get_page
        assert len(post_page["results"]) == 1
        assert post_page["results"][0]["name"] == "escalation-guide"
        contracts.assert_contract(post_resp)


def test_post_search_rejects_query_string_and_non_json(client):
    secret = "private-url-phrase-123"
    with_qs = client.post(f"{SEARCH}?search={secret}", {}, format="json")
    assert with_qs.status_code == 400
    assert with_qs.data["code"] == "invalid_selector"
    assert secret not in with_qs.content.decode()

    non_json = client.post(
        SEARCH,
        data="search=hello",
        content_type="application/x-www-form-urlencoded",
    )
    assert non_json.status_code == 415


@pytest.mark.parametrize(
    "body",
    [
        {"sort": "secret-invalid-sort-value"},
        {"order": "secret-invalid-order-value"},
        {"page": "secret-invalid-page"},
        {"page_size": 999},
        {"content_search": ""},
        {"content_search": "a"},
        {"content_search": "secret\x00control"},
        {"used_by_agent_id": "secret-not-a-uuid"},
        {"no_runtime_load_days": 0},
        {"frontmatter_op": "secret-invalid-op"},
        {"secret_unknown_field_name": "secret-unknown-value"},
    ],
)
def test_post_search_validation_errors_never_echo_submitted_text(client, body):
    response = client.post(SEARCH, body, format="json")
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_selector"
    raw = response.content.decode()
    for key, value in body.items():
        if "secret" in key:
            assert key not in raw
        if isinstance(value, str) and "secret" in value:
            assert value not in raw


def test_post_search_allows_read_only_viewer_and_blocks_cross_tenant_leak(
    organization,
    workspace,
    hub_actor,
    hub_other_organization,
    hub_other_org_workspace,
    actor_for_workspace,
    make_skill_files,
    settings,
):
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]
    publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        files=make_skill_files(
            name="own-workspace-skill",
            body="Unique workspace marker alpha-one.",
        ),
        note="",
        labels=[],
        acknowledge_warnings=True,
        source={"type": "api"},
    )
    publish_by_name(
        organization=hub_other_organization,
        workspace=hub_other_org_workspace,
        actor=actor_for_workspace(hub_other_org_workspace),
        files=make_skill_files(
            name="foreign-secret-skill",
            body="Unique foreign marker beta-two.",
        ),
        note="",
        labels=[],
        acknowledge_warnings=True,
        source={"type": "api"},
    )

    viewer = User.objects.create_user(
        email=f"viewer-{uuid.uuid4().hex[:8]}@example.test",
        name="Skills Viewer",
        organization=organization,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=viewer,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=viewer,
        workspace=workspace,
        defaults={
            "role": "workspace_viewer",
            "level": Level.WORKSPACE_VIEWER,
            "is_active": True,
        },
    )
    token = AuthToken.objects.create(
        user=viewer, auth_type="access", last_used_at=timezone.now()
    )
    bearer = generate_encrypted_message(
        {"user_id": str(viewer.pk), "id": str(token.pk)}
    )
    viewer_client = APIClient()
    viewer_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {bearer}",
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )

    own = _result(
        viewer_client.post(SEARCH, {"content_search": "alpha-one"}, format="json")
    )
    assert [row["name"] for row in own["results"]] == ["own-workspace-skill"]

    foreign = _result(
        viewer_client.post(SEARCH, {"content_search": "beta-two"}, format="json")
    )
    assert foreign["count"] == 0
    assert foreign["results"] == []

    # Confirm the viewer still cannot write through POST /model-hub/skills/.
    create_refused = viewer_client.post(
        BASE,
        {"name": "viewer-cannot-create", "description": "Should be forbidden."},
        format="json",
    )
    assert create_refused.status_code == 403


def test_post_search_returns_503_contract_on_content_overflow(
    client, make_skill_files, monkeypatch
):
    from model_hub.services.skills_hub import limits

    client.post(
        BASE + "publish/",
        {"files": make_skill_files(name="overflow-check", body="request text")},
        format="json",
    )
    monkeypatch.setattr(limits, "MAX_CONTENT_FILES", 0)
    response = client.post(SEARCH, {"content_search": "request"}, format="json")
    assert response.status_code == 503
    assert response.data["code"] == "content_search_too_large"
    contracts.assert_contract(response)


def test_post_search_accepts_empty_json_body(client):
    response = client.post(SEARCH, data=json.dumps({}), content_type="application/json")
    page = _result(response)
    assert page["count"] == 0
    assert page["results"] == []
