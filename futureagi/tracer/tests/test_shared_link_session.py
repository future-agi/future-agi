"""End-to-end tests for session shared links (create, list, resolve, member trace)."""

# ruff: noqa: F811

import hashlib
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.user import User
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan
from tracer.models.shared_link import AccessType, ResourceType, SharedLink
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession, TraceSessionOverlay
from tracer.services import simulation_recordings
from tracer.tests._ch_seed import seed_ch_trace_sessions
from tracer.tests.test_shared_link_resolve import _client_for
from tracer.tests.test_shared_link_rotate import _make_viewer
from tracer.tests.test_shared_link_workspace_scope import (  # noqa: F401
    LINKS_URL,
    _jwt_client,
    _make_project,
    _make_user,
    org_setup,
)

_SAMPLE_SECRET = "sk-proj-" + ("A" * 44)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _seed_session_trace(
    ch_seed,
    project,
    session,
    *,
    name: str,
    user_input: str,
    assistant_output: str,
    start_offset_seconds: int,
):
    trace = Trace.objects.create(
        project=project,
        session=session,
        name=name,
        input={"question": user_input},
        output={"answer": assistant_output},
    )
    start_time = timezone.now() - timedelta(seconds=start_offset_seconds)
    span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name=name,
        observation_type="llm",
        start_time=start_time,
        end_time=start_time + timedelta(seconds=1),
        input=user_input,
        output=assistant_output,
        status="OK",
        latency_ms=1000,
    )
    ch_seed(span)
    return trace, span


@pytest.mark.django_db
def test_session_shared_link_full_lifecycle(
    api_client,
    auth_client,
    observe_project,
    trace_session,
    ch_seed,
    user,
):
    turn_one, span_one = _seed_session_trace(
        ch_seed,
        observe_project,
        trace_session,
        name="Turn One",
        user_input="What is the return policy?",
        assistant_output="Returns are accepted within 30 days.",
        start_offset_seconds=20,
    )
    turn_two, _span_two = _seed_session_trace(
        ch_seed,
        observe_project,
        trace_session,
        name="Turn Two",
        user_input="Can I exchange SKU-1042?",
        assistant_output="Yes, exchanges are free.",
        start_offset_seconds=10,
    )
    unrelated_trace = Trace.objects.create(
        project=observe_project,
        name="Unrelated Trace",
        input={"question": "unrelated"},
        output={"answer": "secret"},
    )
    unrelated_span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=observe_project,
        trace=unrelated_trace,
        name="Unrelated Trace",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now() - timedelta(seconds=4),
        input="unrelated",
        output="secret",
        status="OK",
        latency_ms=100,
    )
    ch_seed(unrelated_span)

    create_resp = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(trace_session.id),
            "access_type": AccessType.PUBLIC,
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
    created = create_resp.json()["result"]
    token = created["token"]
    assert created["resource_type"] == ResourceType.SESSION.value
    assert created["resource_id"] == str(trace_session.id)
    assert created["access_type"] == AccessType.PUBLIC
    assert created["token_revision"] == 1
    assert token
    assert created["share_url"].endswith(f"/shared/{token}")

    db_link = SharedLink.no_workspace_objects.get(id=created["id"])
    assert db_link.token is None
    assert db_link.token_hash == _digest(token)
    assert db_link.trace_project_id == observe_project.id

    detail_resp = auth_client.get(f"{LINKS_URL}{created['id']}/")
    assert detail_resp.status_code == status.HTTP_200_OK
    assert detail_resp.json()["result"]["token"] is None
    assert detail_resp.json()["result"]["share_url"] is None

    list_resp = auth_client.get(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(trace_session.id),
            "project_id": str(observe_project.id),
        },
    )
    assert list_resp.status_code == status.HTTP_200_OK
    listed = list_resp.json()["result"]
    assert [row["id"] for row in listed] == [created["id"]]
    assert listed[0]["token"] is None
    assert listed[0]["share_url"] is None

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    payload = resolved.json()
    assert payload["resource_type"] == ResourceType.SESSION.value
    assert payload["resource_id"] == str(trace_session.id)
    assert payload["access_type"] == AccessType.PUBLIC
    data = payload["data"]
    assert data["session_id"] == str(trace_session.id)
    assert data["name"] == trace_session.name
    assert data["project"] == {
        "id": str(observe_project.id),
        "name": observe_project.name,
    }
    assert [row["trace_id"] for row in data["traces"]] == [
        str(turn_one.id),
        str(turn_two.id),
    ]
    assert data["traces"][0]["name"] == "Turn One"
    assert data["traces"][0]["input"] == "What is the return policy?"
    assert data["traces"][0]["output"] == "Returns are accepted within 30 days."
    assert data["traces"][0]["start_time"] is not None

    member_trace_resp = api_client.get(f"/tracer/shared/{token}/traces/{turn_one.id}/")
    assert member_trace_resp.status_code == status.HTTP_200_OK, member_trace_resp.json()
    member_detail = member_trace_resp.json()["result"]
    assert member_detail["trace"]["id"] == str(turn_one.id)
    assert [
        entry["observation_span"]["id"] for entry in member_detail["observation_spans"]
    ] == [span_one.id]
    assert "issues" not in member_detail

    non_member_resp = api_client.get(
        f"/tracer/shared/{token}/traces/{unrelated_trace.id}/"
    )
    assert non_member_resp.status_code == status.HTTP_404_NOT_FOUND

    invalid_trace_resp = api_client.get(f"/tracer/shared/{token}/traces/not-a-uuid/")
    assert invalid_trace_resp.status_code == status.HTTP_404_NOT_FOUND

    revoke_resp = auth_client.delete(f"{LINKS_URL}{created['id']}/")
    assert revoke_resp.status_code == status.HTTP_200_OK
    assert (
        api_client.get(f"/tracer/shared/{token}/").status_code == status.HTTP_410_GONE
    )
    assert (
        api_client.get(f"/tracer/shared/{token}/traces/{turn_one.id}/").status_code
        == status.HTTP_410_GONE
    )

    expired_link = SharedLink.objects.create(
        resource_type=ResourceType.SESSION.value,
        resource_id=str(trace_session.id),
        trace_project_id=observe_project.id,
        access_type=AccessType.PUBLIC,
        created_by=user,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    expired_resp = api_client.get(f"/tracer/shared/{expired_link.token}/")
    assert expired_resp.status_code == status.HTTP_410_GONE


@pytest.mark.django_db
def test_restricted_session_shared_link_enforces_acl_on_session_and_member_trace(
    api_client,
    auth_client,
    organization,
    observe_project,
    trace_session,
    ch_seed,
):
    turn_one, _span = _seed_session_trace(
        ch_seed,
        observe_project,
        trace_session,
        name="Restricted Turn",
        user_input="private question",
        assistant_output="private answer",
        start_offset_seconds=10,
    )
    create_resp = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(trace_session.id),
            "access_type": AccessType.RESTRICTED,
            "emails": ["session-viewer@example.com"],
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
    token = create_resp.json()["result"]["token"]

    session_url = f"/tracer/shared/{token}/"
    trace_url = f"/tracer/shared/{token}/traces/{turn_one.id}/"

    assert api_client.get(session_url).status_code == status.HTTP_401_UNAUTHORIZED
    assert api_client.get(trace_url).status_code == status.HTTP_401_UNAUTHORIZED

    outsider = User.objects.create_user(
        email="session-outsider@example.com",
        password="testpassword123",
        name="Outsider",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=outsider)
    assert api_client.get(session_url).status_code == status.HTTP_403_FORBIDDEN
    assert api_client.get(trace_url).status_code == status.HTTP_403_FORBIDDEN

    invited = User.objects.create_user(
        email="session-viewer@example.com",
        password="testpassword123",
        name="Invited Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=invited)
    assert api_client.get(session_url).status_code == status.HTTP_200_OK
    assert api_client.get(trace_url).status_code == status.HTTP_200_OK

    assert auth_client.get(session_url).status_code == status.HTTP_200_OK
    assert auth_client.get(trace_url).status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_collector_ch_only_session_can_be_shared_and_resolved(
    api_client,
    auth_client,
    observe_project,
    ch_seed,
):
    ch_session_id = uuid.uuid4()
    ch_trace_id = str(uuid.uuid4())
    now = timezone.now()

    seed_ch_trace_sessions(
        [
            SimpleNamespace(
                id=ch_session_id,
                project_id=observe_project.id,
                name="sess-collector-1",
                created_at=now - timedelta(seconds=30),
            )
        ]
    )
    ch_seed(
        [
            {
                "id": f"span_{uuid.uuid4().hex[:16]}",
                "trace_id": ch_trace_id,
                "project_id": str(observe_project.id),
                "org_id": str(observe_project.organization_id),
                "parent_span_id": None,
                "name": "collector-root",
                "observation_type": "llm",
                "status": "OK",
                "start_time": now - timedelta(seconds=15),
                "end_time": now - timedelta(seconds=14),
                "latency_ms": 1000,
                "input": "hello from collector",
                "output": "reply from collector",
                "trace_session_id": str(ch_session_id),
                "span_attributes": {},
                "resource_attributes": {},
                "metadata": {},
                "tags": [],
                "span_events": [],
            }
        ]
    )

    create_resp = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(ch_session_id),
            "access_type": AccessType.PUBLIC,
            "project_id": str(observe_project.id),
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
    token = create_resp.json()["result"]["token"]

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    data = resolved.json()["data"]
    assert data["session_id"] == str(ch_session_id)
    assert data["name"] == "sess-collector-1"
    assert data["project"] == {
        "id": str(observe_project.id),
        "name": observe_project.name,
    }
    assert len(data["traces"]) == 1
    assert data["traces"][0]["trace_id"] == ch_trace_id
    assert data["traces"][0]["name"] == "collector-root"
    assert data["traces"][0]["input"] == "hello from collector"
    assert data["traces"][0]["output"] == "reply from collector"

    trace_resp = api_client.get(f"/tracer/shared/{token}/traces/{ch_trace_id}/")
    assert trace_resp.status_code == status.HTTP_200_OK, trace_resp.json()
    assert trace_resp.json()["result"]["trace"]["id"] == ch_trace_id


@pytest.mark.django_db
def test_deleted_pg_and_ch_sessions_fail_closed_on_create_and_resolve(
    api_client,
    auth_client,
    observe_project,
    trace_session,
    ch_seed,
):
    turn_one, _span = _seed_session_trace(
        ch_seed,
        observe_project,
        trace_session,
        name="Soon Deleted",
        user_input="hi",
        assistant_output="bye",
        start_offset_seconds=10,
    )
    pg_resp = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(trace_session.id),
            "access_type": AccessType.PUBLIC,
        },
        format="json",
    )
    assert pg_resp.status_code == status.HTTP_201_CREATED
    pg_token = pg_resp.json()["result"]["token"]

    trace_session.deleted = True
    trace_session.save(update_fields=["deleted"])

    assert (
        api_client.get(f"/tracer/shared/{pg_token}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        api_client.get(f"/tracer/shared/{pg_token}/traces/{turn_one.id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    recreate_pg = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(trace_session.id),
            "access_type": AccessType.RESTRICTED,
        },
        format="json",
    )
    assert recreate_pg.status_code == status.HTTP_404_NOT_FOUND

    ch_session_id = uuid.uuid4()
    ch_trace_id = str(uuid.uuid4())
    now = timezone.now()
    seed_ch_trace_sessions(
        [
            SimpleNamespace(
                id=ch_session_id,
                project_id=observe_project.id,
                name="sess-ch-deleted",
                created_at=now - timedelta(seconds=20),
            )
        ]
    )
    ch_seed(
        [
            {
                "id": f"span_{uuid.uuid4().hex[:16]}",
                "trace_id": ch_trace_id,
                "project_id": str(observe_project.id),
                "org_id": str(observe_project.organization_id),
                "parent_span_id": None,
                "name": "ch-deleted-root",
                "observation_type": "llm",
                "status": "OK",
                "start_time": now - timedelta(seconds=10),
                "end_time": now - timedelta(seconds=9),
                "latency_ms": 500,
                "input": "hello",
                "output": "world",
                "trace_session_id": str(ch_session_id),
                "span_attributes": {},
                "resource_attributes": {},
                "metadata": {},
                "tags": [],
                "span_events": [],
            }
        ]
    )
    ch_resp = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(ch_session_id),
            "access_type": AccessType.PUBLIC,
        },
        format="json",
    )
    assert ch_resp.status_code == status.HTTP_201_CREATED
    ch_token = ch_resp.json()["result"]["token"]

    TraceSessionOverlay._base_manager.create(
        trace_session_id=ch_session_id,
        project_id=observe_project.id,
        deleted=True,
    )

    assert (
        api_client.get(f"/tracer/shared/{ch_token}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        api_client.get(f"/tracer/shared/{ch_token}/traces/{ch_trace_id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    recreate_ch = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(ch_session_id),
            "access_type": AccessType.RESTRICTED,
        },
        format="json",
    )
    assert recreate_ch.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_session_shared_link_project_binding_workspace_isolation_and_permissions(
    org_setup,
):
    s = org_setup
    project_a = _make_project(s.org, s.ws_a, "sess-proj-a")
    project_a_sibling = _make_project(s.org, s.ws_a, "sess-proj-a-sibling")
    session_a = TraceSession.no_workspace_objects.create(
        project=project_a,
        name="Workspace A Session",
    )

    writer_a = _make_user(s.org, workspaces=[s.ws_a], prefix="sess-writer-a")
    member_b = _make_user(s.org, workspaces=[s.ws_b], prefix="sess-member-b")
    viewer_a = _make_viewer(s.org, s.ws_a)

    writer_client = _jwt_client(writer_a, s.org, s.ws_a)
    wrong_project = writer_client.post(
        LINKS_URL,
        {
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(session_a.id),
            "project_id": str(project_a_sibling.id),
        },
        format="json",
    )
    assert wrong_project.status_code == status.HTTP_404_NOT_FOUND

    invalid_id = writer_client.post(
        LINKS_URL,
        {
            "resource_type": ResourceType.SESSION.value,
            "resource_id": "not-a-uuid",
        },
        format="json",
    )
    assert invalid_id.status_code == status.HTTP_404_NOT_FOUND

    unsupported = writer_client.post(
        LINKS_URL,
        {
            "resource_type": ResourceType.EVAL_RUN.value,
            "resource_id": str(uuid.uuid4()),
        },
        format="json",
    )
    assert unsupported.status_code == status.HTTP_400_BAD_REQUEST

    bad_list_uuid = writer_client.get(
        LINKS_URL,
        {
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(session_a.id),
            "project_id": "not-a-uuid",
        },
    )
    assert bad_list_uuid.status_code == status.HTTP_400_BAD_REQUEST

    created = writer_client.post(
        LINKS_URL,
        {
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(session_a.id),
            "access_type": AccessType.PUBLIC,
            "project_id": str(project_a.id),
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    link_id = created.json()["result"]["id"]

    other_proj_list = writer_client.get(
        LINKS_URL,
        {
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(session_a.id),
            "project_id": str(project_a_sibling.id),
        },
    )
    assert other_proj_list.status_code == status.HTTP_200_OK
    assert other_proj_list.json()["result"] == []

    member_b_client = _jwt_client(member_b, s.org, s.ws_b)
    assert (
        member_b_client.post(
            LINKS_URL,
            {
                "resource_type": ResourceType.SESSION.value,
                "resource_id": str(session_a.id),
            },
            format="json",
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        member_b_client.get(f"{LINKS_URL}{link_id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )

    viewer_client = _client_for(s.ws_a, viewer_a)
    try:
        viewer_public = viewer_client.post(
            LINKS_URL,
            {
                "resource_type": ResourceType.SESSION.value,
                "resource_id": str(session_a.id),
                "access_type": AccessType.PUBLIC,
            },
            format="json",
        )
        viewer_restricted = viewer_client.post(
            LINKS_URL,
            {
                "resource_type": ResourceType.SESSION.value,
                "resource_id": str(session_a.id),
                "access_type": AccessType.RESTRICTED,
            },
            format="json",
        )
    finally:
        viewer_client.stop_workspace_injection()

    assert viewer_public.status_code == status.HTTP_403_FORBIDDEN
    assert viewer_restricted.status_code == status.HTTP_201_CREATED


@pytest.mark.django_db
def test_session_shared_link_privacy_projection_credential_scrub_and_evidence_fail_closed(
    api_client,
    auth_client,
    observe_project,
    trace_session,
    ch_seed,
):
    turn_one, _span = _seed_session_trace(
        ch_seed,
        observe_project,
        trace_session,
        name="Sensitive Turn",
        user_input=f"token {_SAMPLE_SECRET}",
        assistant_output="plain reply",
        start_offset_seconds=10,
    )
    create_resp = auth_client.post(
        LINKS_URL,
        data={
            "resource_type": ResourceType.SESSION.value,
            "resource_id": str(trace_session.id),
            "access_type": AccessType.PUBLIC,
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["result"]["token"]

    scrubbed = api_client.get(f"/tracer/shared/{token}/")
    assert scrubbed.status_code == status.HTTP_200_OK
    assert _SAMPLE_SECRET not in json.dumps(scrubbed.json())

    observe_project.metadata = {
        "pii_redaction_enabled": True,
        "pii_redaction_mode": "hide_io",
    }
    observe_project.save(update_fields=["metadata"])

    hidden = api_client.get(f"/tracer/shared/{token}/")
    assert hidden.status_code == status.HTTP_200_OK
    hidden_data = hidden.json()["data"]
    assert hidden_data["session_id"] == str(trace_session.id)
    assert hidden_data["project"]["name"] == observe_project.name
    assert hidden_data["traces"][0]["trace_id"] == str(turn_one.id)
    assert hidden_data["traces"][0]["input"] == "[hidden: io]"
    assert hidden_data["traces"][0]["output"] == "[hidden: io]"

    with patch.object(
        simulation_recordings,
        "read_trace_evidence",
        side_effect=simulation_recordings.TraceEvidenceUnavailable("ch down"),
    ):
        failed_closed = api_client.get(f"/tracer/shared/{token}/")
    assert failed_closed.status_code == status.HTTP_404_NOT_FOUND
