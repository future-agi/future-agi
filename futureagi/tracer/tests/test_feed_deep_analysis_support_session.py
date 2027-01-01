"""Deep-analysis writes refuse support sessions while read tabs stay open."""

from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.services.sos_service import start_sos_session
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.views.feed import tab_views

pytestmark = pytest.mark.django_db

DEEP_ANALYSIS_URL = "/tracer/feed/issues/cluster-1/deep-analysis/"
RCA_TRACE_URL = "/tracer/feed/issues/cluster-1/rca-trace/"
DISPATCH_RESULT = {"status": "running", "trace_id": "trace-1"}


@pytest.fixture(autouse=True)
def feed_view_dependencies(monkeypatch):
    monkeypatch.setattr(
        "tfc.ee_gating.check_ee_feature", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        tab_views,
        "_accessible_project_ids_or_response",
        lambda _request, _gm: (["project-1"], None),
    )


def support_client(user, workspace):
    access = start_sos_session(user, source="feed-deep-analysis-test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def assert_support_session_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


@pytest.mark.parametrize("force", [False, True])
def test_support_session_cannot_dispatch_deep_analysis(
    user, workspace, monkeypatch, force
):
    dispatch = MagicMock(return_value=DISPATCH_RESULT)
    monkeypatch.setattr(tab_views.feed_service, "dispatch_deep_analysis", dispatch)

    response = support_client(user, workspace).post(
        DEEP_ANALYSIS_URL,
        {"trace_id": "trace-1", "force": force},
        format="json",
    )

    assert_support_session_refused(response)
    dispatch.assert_not_called()


def test_workspace_writer_can_dispatch_and_force_rerun(user, workspace, monkeypatch):
    dispatch = MagicMock(return_value=DISPATCH_RESULT)
    monkeypatch.setattr(tab_views.feed_service, "dispatch_deep_analysis", dispatch)
    client = sign_in(user, workspace=workspace)

    for force in (False, True):
        response = client.post(
            DEEP_ANALYSIS_URL,
            {"trace_id": "trace-1", "force": force},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    assert dispatch.call_args_list[0].kwargs == {
        "trace_id": "trace-1",
        "force": False,
    }
    assert dispatch.call_args_list[1].kwargs == {
        "trace_id": "trace-1",
        "force": True,
    }


def test_full_scope_user_api_key_can_dispatch(
    user, organization, workspace, monkeypatch
):
    key = OrgApiKey.objects.create(
        name="Feed deep-analysis test key",
        type="user",
        user=user,
        api_key=f"feed-test-{uuid4()}",
        secret_key=f"feed-test-secret-{uuid4()}",
        organization=organization,
        scope="full",
    )
    dispatch = MagicMock(return_value=DISPATCH_RESULT)
    monkeypatch.setattr(tab_views.feed_service, "dispatch_deep_analysis", dispatch)
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    response = client.post(
        DEEP_ANALYSIS_URL,
        {"trace_id": "trace-1", "force": True},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    dispatch.assert_called_once_with(
        "cluster-1", ["project-1"], trace_id="trace-1", force=True
    )


def test_unauthenticated_post_remains_unauthorized():
    response = APIClient().post(
        DEEP_ANALYSIS_URL,
        {"trace_id": "trace-1"},
        format="json",
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_support_session_can_read_rca_trace(user, workspace, monkeypatch):
    monkeypatch.setattr(tab_views.feed_service, "get_rca_trace", lambda *_args: [])

    response = support_client(user, workspace).get(RCA_TRACE_URL)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["trace"] == []
