import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemNote,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    QueueItemSourceType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.models.span_notes import SpanNotes
from tracer.services.trajectdb.span_reader import SpanScope
from tracer.services.trajectdb.span_reader import TrajectDbSpan as CHSpan

_PASSWORD = "testpassword123"
_SHARED_SPAN_ID = "a1b2c3d4e5f60718"
_WS_BETA_ONLY_SPAN_ID = "f0e1d2c3b4a59687"
_ORG_B_SECRET_NOTE = "ORG_B_CONFIDENTIAL_SPAN_NOTE"
_MULTI_ORG_AMBIGUOUS_NOTE = "MULTI_ORG_AMBIGUOUS_SPAN_NOTE"
_PENDING_INVITE_NOTE = "PENDING_INVITE_UNACCEPTED_NOTE"
_WS_BETA_PRIVATE_NOTE = "WS_BETA_PRIVATE_SPAN_NOTE"
_DUAL_WS_AMBIGUOUS_NOTE = "DUAL_WS_AMBIGUOUS_SPAN_NOTE"
_PROJECT_A2_MIRROR_NOTE = "PROJECT_A2_MIRRORED_QUEUE_NOTE"


def _make_ch_span(project, *, trace_id, span_id, second=1):
    label = project.name
    return CHSpan(
        id=span_id,
        project_id=str(project.id),
        trace_id=trace_id,
        parent_span_id="",
        name=f"{label} span",
        observation_type="conversation",
        operation_name="",
        start_time=datetime(2026, 12, 11, 10, 0, second, tzinfo=UTC),
        end_time=None,
        latency_ms=250,
        model="",
        provider="",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=0.0,
        status="OK",
        status_message="",
        org_id=str(project.organization_id),
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input=f'"{label} input"',
        output=f'"{label} output"',
        tags="[]",
        span_events="[]",
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
    )


class _SharedSpanReader:
    """In-memory ClickHouse reader stub holding identical span IDs across projects."""

    def __init__(self, copies):
        self.copies = copies  # list[(version, CHSpan)]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _scoped(self, project_id=None, project_ids=None):
        pids = None if project_ids is None else {str(pid) for pid in project_ids}
        rows = [
            (version, span)
            for version, span in self.copies
            if (not project_id or span.project_id == str(project_id))
            and (pids is None or span.project_id in pids)
        ]
        return [span for _, span in sorted(rows, key=lambda row: -row[0])]

    def get(self, span_id, *, project_id=None, project_ids=None):
        rows = [
            s for s in self._scoped(project_id, project_ids) if s.id == str(span_id)
        ]
        return rows[0] if rows else None

    def scope_by_ids(self, span_ids, *, project_ids=None):
        wanted = {str(span_id) for span_id in span_ids}
        scopes = {}
        for span in self._scoped(project_ids=project_ids):
            if span.id in wanted:
                scopes.setdefault(
                    span.id,
                    SpanScope(project_id=span.project_id, trace_id=span.trace_id),
                )
        return scopes

    def newest_trace_project(self, trace_id, project_ids):
        return self.newest_trace_projects([str(trace_id)], project_ids).get(
            str(trace_id)
        )

    def newest_trace_projects(self, trace_ids, project_ids):
        wanted = {str(tid) for tid in trace_ids}
        newest = {}
        for span in self._scoped(project_ids=project_ids):
            if span.trace_id in wanted:
                newest.setdefault(span.trace_id, span.project_id)
        return newest

    def newest_span_projects(self, span_ids, project_ids):
        wanted = {str(sid) for sid in span_ids}
        newest = {}
        for span in self._scoped(project_ids=project_ids):
            if span.id in wanted:
                newest.setdefault(span.id, span.project_id)
        return newest

    def roots_by_trace_ids(self, trace_ids, *, project_id=None, **_):
        wanted = {str(tid) for tid in trace_ids}
        rows = [s for s in self._scoped(project_id) if s.trace_id in wanted]
        return sorted(rows, key=lambda s: (s.trace_id, s.start_time, s.id))

    def root_ids_by_trace_ids(self, trace_ids, project_ids=None):
        wanted = {str(tid) for tid in trace_ids}
        roots = {}
        for span in self._scoped(project_ids=project_ids or None):
            if span.trace_id in wanted:
                roots.setdefault(span.trace_id, (span.id, span.project_id))
        return roots

    def list_by_ids(self, span_ids, *, project_id=None, **_):
        wanted = {str(sid) for sid in span_ids}
        rows = [s for s in self._scoped(project_id) if s.id in wanted]
        return list(reversed(rows))

    def list_by_trace(self, trace_id, *, project_id=None, **_):
        return [s for s in self._scoped(project_id) if s.trace_id == str(trace_id)]


def _create_user(
    organization,
    *,
    email_prefix,
    name,
    org_role=OrganizationRoles.MEMBER,
    org_level=Level.MEMBER,
    workspace=None,
    workspace_role=OrganizationRoles.WORKSPACE_MEMBER,
    workspace_level=Level.WORKSPACE_MEMBER,
    is_active_membership=True,
):
    clear_workspace_context()
    user = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=_PASSWORD,
        name=name,
        organization=organization,
        organization_role=org_role,
    )
    if organization is not None:
        org_membership = OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=organization,
            role=org_role,
            level=org_level,
            is_active=is_active_membership,
        )
        if workspace is not None:
            WorkspaceMembership.no_workspace_objects.create(
                user=user,
                workspace=workspace,
                role=workspace_role,
                level=workspace_level,
                organization_membership=org_membership,
                is_active=True,
            )
    return user


def _add_org_membership(
    user,
    organization,
    *,
    role=OrganizationRoles.MEMBER,
    level=Level.MEMBER,
    is_active=True,
    workspace=None,
    workspace_role=OrganizationRoles.WORKSPACE_MEMBER,
    workspace_level=Level.WORKSPACE_MEMBER,
):
    clear_workspace_context()
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=role,
        level=level,
        is_active=is_active,
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            role=workspace_role,
            level=workspace_level,
            organization_membership=org_membership,
            is_active=True,
        )
    return org_membership


def _jwt_client(user, organization, workspace):
    clear_workspace_context()
    client = APIClient()
    login_resp = client.post(
        "/accounts/token/",
        {"email": user.email, "password": _PASSWORD},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK, login_resp.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login_resp.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _create_project(organization, workspace, name):
    clear_workspace_context()
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _create_queue(
    organization,
    workspace,
    project,
    created_by,
    name,
    *,
    label,
    is_default=False,
    annotators=(),
):
    clear_workspace_context()
    queue = AnnotationQueue.no_workspace_objects.create(
        name=name,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        project=project,
        is_default=is_default,
        created_by=created_by,
    )
    AnnotationQueueLabel.no_workspace_objects.create(queue=queue, label=label)
    for member in annotators:
        AnnotationQueueAnnotator.no_workspace_objects.get_or_create(
            queue=queue,
            user=member,
            defaults={
                "role": AnnotatorRole.MANAGER.value,
                "roles": [AnnotatorRole.ANNOTATOR.value, AnnotatorRole.MANAGER.value],
            },
        )
    return queue


@pytest.fixture
def two_org_span_env(db, monkeypatch):
    clear_workspace_context()
    org_a = Organization.objects.create(name="Span Notes Org Alpha")
    org_b = Organization.objects.create(name="Span Notes Org Beta")

    owner_a = _create_user(
        org_a,
        email_prefix="owner-a",
        name="Owner Alpha",
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
    )
    ws_a_default = Workspace.no_workspace_objects.create(
        name="Alpha Default WS",
        organization=org_a,
        is_default=True,
        is_active=True,
        created_by=owner_a,
    )
    owner_a_org_m = OrganizationMembership.no_workspace_objects.get(
        user=owner_a, organization=org_a
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner_a,
        workspace=ws_a_default,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        organization_membership=owner_a_org_m,
        is_active=True,
    )

    owner_b = _create_user(
        org_b,
        email_prefix="owner-b",
        name="Owner Beta",
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
    )
    ws_b_default = Workspace.no_workspace_objects.create(
        name="Beta Default WS",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=owner_b,
    )
    owner_b_org_m = OrganizationMembership.no_workspace_objects.get(
        user=owner_b, organization=org_b
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner_b,
        workspace=ws_b_default,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        organization_membership=owner_b_org_m,
        is_active=True,
    )

    org_a_colleague = _create_user(
        org_a,
        email_prefix="colleague-a",
        name="Colleague Alpha",
        workspace=ws_a_default,
    )
    org_b_member = _create_user(
        org_b,
        email_prefix="member-b",
        name="Member Beta Secret",
        workspace=ws_b_default,
    )
    multi_org_user = _create_user(
        org_a,
        email_prefix="multi-org",
        name="Shared Consultant",
        workspace=ws_a_default,
    )
    _add_org_membership(multi_org_user, org_b, workspace=ws_b_default)

    # Pending invite to Org A with no acceptance (never joined Org A).
    pending_invite_user = _create_user(
        None,
        email_prefix="pending-invite",
        name="Pending Invitee",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=pending_invite_user,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    OrganizationInvite.no_workspace_objects.create(
        organization=org_a,
        target_email=pending_invite_user.email,
        level=Level.MEMBER,
        invited_by=owner_a,
        status=InviteStatus.PENDING,
    )

    project_a1 = _create_project(org_a, ws_a_default, "Alpha Project 1")
    project_a2 = _create_project(org_a, ws_a_default, "Alpha Project 2")
    project_b = _create_project(org_b, ws_b_default, "Beta Project")

    trace_a_id = str(uuid.uuid4())
    trace_b_id = str(uuid.uuid4())
    copies = [
        (
            30,
            _make_ch_span(
                project_a1, trace_id=trace_a_id, span_id=_SHARED_SPAN_ID, second=3
            ),
        ),
        (
            20,
            _make_ch_span(
                project_a2, trace_id=trace_a_id, span_id=_SHARED_SPAN_ID, second=2
            ),
        ),
        (
            10,
            _make_ch_span(
                project_b, trace_id=trace_b_id, span_id=_SHARED_SPAN_ID, second=1
            ),
        ),
    ]
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader",
        lambda: _SharedSpanReader(copies),
    )

    label_a = AnnotationsLabels.no_workspace_objects.create(
        name="Alpha Quality",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=org_a,
        workspace=ws_a_default,
        project=project_a1,
    )
    label_b = AnnotationsLabels.no_workspace_objects.create(
        name="Beta Quality",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=org_b,
        workspace=ws_b_default,
        project=project_b,
    )

    queue_a1 = _create_queue(
        org_a,
        ws_a_default,
        project_a1,
        owner_a,
        "Alpha Queue 1",
        label=label_a,
        annotators=(owner_a, org_a_colleague, multi_org_user),
    )
    queue_a2 = _create_queue(
        org_a,
        ws_a_default,
        project_a2,
        owner_a,
        "Alpha Queue 2",
        label=label_a,
        annotators=(owner_a, org_a_colleague, multi_org_user),
    )
    queue_b = _create_queue(
        org_b,
        ws_b_default,
        project_b,
        owner_b,
        "Beta Queue",
        label=label_b,
        annotators=(owner_b, org_b_member, multi_org_user),
    )

    item_a1 = QueueItem.no_workspace_objects.create(
        queue=queue_a1,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=_SHARED_SPAN_ID,
        organization=org_a,
        workspace=ws_a_default,
        project=project_a1,
        order=1,
    )
    item_a2 = QueueItem.no_workspace_objects.create(
        queue=queue_a2,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=_SHARED_SPAN_ID,
        organization=org_a,
        workspace=ws_a_default,
        project=project_a2,
        order=1,
    )
    item_b = QueueItem.no_workspace_objects.create(
        queue=queue_b,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=_SHARED_SPAN_ID,
        organization=org_b,
        workspace=ws_b_default,
        project=project_b,
        order=1,
    )

    clear_workspace_context()
    return SimpleNamespace(
        org_a=org_a,
        org_b=org_b,
        owner_a=owner_a,
        owner_b=owner_b,
        ws_a_default=ws_a_default,
        ws_b_default=ws_b_default,
        org_a_colleague=org_a_colleague,
        org_b_member=org_b_member,
        multi_org_user=multi_org_user,
        pending_invite_user=pending_invite_user,
        project_a1=project_a1,
        project_a2=project_a2,
        project_b=project_b,
        trace_a_id=trace_a_id,
        trace_b_id=trace_b_id,
        copies=copies,
        label_a=label_a,
        label_b=label_b,
        queue_a1=queue_a1,
        queue_a2=queue_a2,
        queue_b=queue_b,
        item_a1=item_a1,
        item_a2=item_a2,
        item_b=item_b,
    )


def _seed_cross_tenant_span_notes(env):
    clear_workspace_context()
    SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes=_ORG_B_SECRET_NOTE,
        created_by_user=env.org_b_member,
        created_by_annotator=env.org_b_member.email,
    )
    SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes=_MULTI_ORG_AMBIGUOUS_NOTE,
        created_by_user=env.multi_org_user,
        created_by_annotator=env.multi_org_user.email,
    )
    SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes=_PENDING_INVITE_NOTE,
        created_by_user=env.pending_invite_user,
        created_by_annotator=env.pending_invite_user.email,
    )
    SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes="ORG_A_PROVEN_LEGACY_NOTE",
        created_by_user=env.org_a_colleague,
        created_by_annotator=env.org_a_colleague.email,
    )
    QueueItemNote.no_workspace_objects.create(
        queue_item=env.item_a1,
        annotator=env.owner_a,
        notes="ORG_A_QUEUE_ITEM_NOTE",
        organization=env.org_a,
        workspace=env.ws_a_default,
    )
    QueueItemNote.no_workspace_objects.create(
        queue_item=env.item_b,
        annotator=env.org_b_member,
        notes="ORG_B_QUEUE_ITEM_NOTE",
        organization=env.org_b,
        workspace=env.ws_b_default,
    )


@pytest.mark.django_db
def test_scores_for_source_hides_other_org_and_multi_org_span_notes(two_org_span_env):
    env = two_org_span_env
    _seed_cross_tenant_span_notes(env)

    client_a = _jwt_client(env.owner_a, env.org_a, env.ws_a_default)
    for extra in ({}, {"project_id": str(env.project_a1.id)}):
        resp = client_a.get(
            "/model-hub/scores/for-source/",
            {
                "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
                "source_id": _SHARED_SPAN_ID,
                **extra,
            },
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        returned = {row["notes"] for row in resp.data["span_notes"]}
        assert returned == {"ORG_A_QUEUE_ITEM_NOTE", "ORG_A_PROVEN_LEGACY_NOTE"}
        wire = resp.content.decode()
        assert _ORG_B_SECRET_NOTE not in wire
        assert _MULTI_ORG_AMBIGUOUS_NOTE not in wire
        assert _PENDING_INVITE_NOTE not in wire
        assert "ORG_B_QUEUE_ITEM_NOTE" not in wire
        assert env.org_b_member.email not in wire


@pytest.mark.django_db
def test_annotation_queues_for_source_hides_other_org_and_multi_org_span_notes(
    two_org_span_env,
):
    env = two_org_span_env
    _seed_cross_tenant_span_notes(env)

    # Also add a default queue with no item to cover the missing-default path.
    default_q_a1 = _create_queue(
        env.org_a,
        env.ws_a_default,
        env.project_a1,
        env.owner_a,
        "Alpha Default Queue 1",
        label=env.label_a,
        is_default=True,
        annotators=(env.owner_a,),
    )

    client_a = _jwt_client(env.owner_a, env.org_a, env.ws_a_default)

    span_resp = client_a.get(
        "/model-hub/annotation-queues/for-source/",
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "source_id": _SHARED_SPAN_ID,
            "project_id": str(env.project_a1.id),
        },
    )
    assert span_resp.status_code == status.HTTP_200_OK, span_resp.content
    by_queue = {row["queue"]["id"]: row for row in span_resp.data["result"]}
    assert str(env.queue_a1.id) in by_queue
    assert str(default_q_a1.id) in by_queue
    q1_notes = {row["notes"] for row in by_queue[str(env.queue_a1.id)]["span_notes"]}
    assert q1_notes == {"ORG_A_QUEUE_ITEM_NOTE", "ORG_A_PROVEN_LEGACY_NOTE"}
    dq_notes = {row["notes"] for row in by_queue[str(default_q_a1.id)]["span_notes"]}
    assert dq_notes == {"ORG_A_PROVEN_LEGACY_NOTE"}
    wire = span_resp.content.decode()
    assert _ORG_B_SECRET_NOTE not in wire
    assert _MULTI_ORG_AMBIGUOUS_NOTE not in wire
    assert _PENDING_INVITE_NOTE not in wire
    assert env.org_b_member.email not in wire

    trace_resp = client_a.get(
        "/model-hub/annotation-queues/for-source/",
        {
            "sources": json.dumps(
                [
                    {
                        "source_type": QueueItemSourceType.TRACE.value,
                        "source_id": env.trace_a_id,
                        "span_notes_source_id": _SHARED_SPAN_ID,
                    }
                ]
            ),
            "project_id": str(env.project_a1.id),
        },
    )
    assert trace_resp.status_code == status.HTTP_200_OK, trace_resp.content
    trace_by_queue = {row["queue"]["id"]: row for row in trace_resp.data["result"]}
    assert str(default_q_a1.id) in trace_by_queue
    trace_entry = trace_by_queue[str(default_q_a1.id)]
    trace_notes = {row["notes"] for row in trace_entry["span_notes"]}
    assert trace_notes == {"ORG_A_PROVEN_LEGACY_NOTE"}
    trace_wire = trace_resp.content.decode()
    assert _ORG_B_SECRET_NOTE not in trace_wire
    assert _MULTI_ORG_AMBIGUOUS_NOTE not in trace_wire
    assert _PENDING_INVITE_NOTE not in trace_wire


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
def test_annotate_detail_hides_other_org_and_multi_org_span_notes_keeps_queue_notes(
    two_org_span_env,
):
    env = two_org_span_env
    _seed_cross_tenant_span_notes(env)

    client_a = _jwt_client(env.owner_a, env.org_a, env.ws_a_default)
    detail_resp = client_a.get(
        f"/model-hub/annotation-queues/{env.queue_a1.id}/items/{env.item_a1.id}/"
        "annotate-detail/"
    )

    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
    detail = detail_resp.data["result"]
    returned = {row["notes"] for row in detail["span_notes"]}
    assert returned == {"ORG_A_QUEUE_ITEM_NOTE", "ORG_A_PROVEN_LEGACY_NOTE"}
    wire = detail_resp.content.decode()
    assert _ORG_B_SECRET_NOTE not in wire
    assert _MULTI_ORG_AMBIGUOUS_NOTE not in wire
    assert _PENDING_INVITE_NOTE not in wire
    assert env.org_b_member.email not in wire


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
def test_submit_and_bulk_preserve_queue_notes_for_multi_org_user(two_org_span_env):
    env = two_org_span_env
    original_note = SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes=_MULTI_ORG_AMBIGUOUS_NOTE,
        created_by_user=env.multi_org_user,
        created_by_annotator=env.multi_org_user.email,
    )

    multi_client_a = _jwt_client(env.multi_org_user, env.org_a, env.ws_a_default)
    submit_url = (
        f"/model-hub/annotation-queues/{env.queue_a1.id}/items/{env.item_a1.id}/"
        "annotations/submit/"
    )
    submit_resp = multi_client_a.post(
        submit_url,
        {
            "annotations": [
                {"label_id": str(env.label_a.id), "value": {"rating": 5}},
            ],
            "item_notes": "ORG_A_QUEUE_SUBMIT_NOTE",
        },
        format="json",
    )
    assert submit_resp.status_code == status.HTTP_200_OK, submit_resp.content

    queue_note = QueueItemNote.no_workspace_objects.get(
        queue_item=env.item_a1,
        annotator=env.multi_org_user,
        deleted=False,
    )
    assert queue_note.notes == "ORG_A_QUEUE_SUBMIT_NOTE"
    original_note.refresh_from_db()
    assert original_note.notes == _MULTI_ORG_AMBIGUOUS_NOTE

    owner_a_client = _jwt_client(env.owner_a, env.org_a, env.ws_a_default)
    detail_resp = owner_a_client.get(
        f"/model-hub/annotation-queues/{env.queue_a1.id}/items/{env.item_a1.id}/"
        "annotate-detail/"
    )
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
    detail_notes = [row["notes"] for row in detail_resp.data["result"]["span_notes"]]
    assert detail_notes == ["ORG_A_QUEUE_SUBMIT_NOTE"]

    clear_resp = multi_client_a.post(
        submit_url,
        {
            "annotations": [
                {"label_id": str(env.label_a.id), "value": {"rating": 5}},
            ],
            "item_notes": "",
        },
        format="json",
    )
    assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.content
    assert not QueueItemNote.no_workspace_objects.filter(
        queue_item=env.item_a1,
        annotator=env.multi_org_user,
        deleted=False,
    ).exists()
    assert SpanNotes.objects.filter(pk=original_note.pk).exists()

    bulk_resp = multi_client_a.post(
        "/model-hub/scores/bulk/",
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "source_id": _SHARED_SPAN_ID,
            "project_id": str(env.project_a1.id),
            "queue_item_id": str(env.item_a1.id),
            "scores": [{"label_id": str(env.label_a.id), "value": {"rating": 4}}],
            "span_notes": "ORG_A_BULK_NOTE",
        },
        format="json",
    )
    assert bulk_resp.status_code == status.HTTP_200_OK, bulk_resp.content
    bulk_note = QueueItemNote.no_workspace_objects.get(
        queue_item=env.item_a1,
        annotator=env.multi_org_user,
        deleted=False,
    )
    assert bulk_note.notes == "ORG_A_BULK_NOTE"
    original_note.refresh_from_db()
    assert original_note.notes == _MULTI_ORG_AMBIGUOUS_NOTE

    bulk_clear_resp = multi_client_a.post(
        "/model-hub/scores/bulk/",
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "source_id": _SHARED_SPAN_ID,
            "project_id": str(env.project_a1.id),
            "queue_item_id": str(env.item_a1.id),
            "scores": [{"label_id": str(env.label_a.id), "value": {"rating": 4}}],
            "span_notes": "",
        },
        format="json",
    )
    assert bulk_clear_resp.status_code == status.HTTP_200_OK, bulk_clear_resp.content
    assert SpanNotes.objects.filter(pk=original_note.pk).exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
def test_same_org_sibling_workspace_non_admin_legacy_span_notes_are_isolated(
    two_org_span_env,
):
    env = two_org_span_env
    clear_workspace_context()
    ws_alpha = Workspace.no_workspace_objects.create(
        name="Alpha Non-Default WS",
        organization=env.org_a,
        is_default=False,
        is_active=True,
        created_by=env.owner_a,
    )
    ws_beta = Workspace.no_workspace_objects.create(
        name="Beta Non-Default WS",
        organization=env.org_a,
        is_default=False,
        is_active=True,
        created_by=env.owner_a,
    )
    ws_alpha_member = _create_user(
        env.org_a,
        email_prefix="ws-alpha-member",
        name="Alpha WS Member",
        workspace=ws_alpha,
    )
    ws_alpha_colleague = _create_user(
        env.org_a,
        email_prefix="ws-alpha-colleague",
        name="Alpha WS Colleague",
        workspace=ws_alpha,
    )
    ws_beta_member = _create_user(
        env.org_a,
        email_prefix="ws-beta-member",
        name="Beta WS Member",
        workspace=ws_beta,
    )
    dual_ws_member = _create_user(
        env.org_a,
        email_prefix="dual-ws-member",
        name="Dual WS Member",
        workspace=ws_alpha,
    )
    dual_org_m = OrganizationMembership.no_workspace_objects.get(
        user=dual_ws_member, organization=env.org_a
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=dual_ws_member,
        workspace=ws_beta,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=dual_org_m,
        is_active=True,
    )

    proj_alpha = _create_project(env.org_a, ws_alpha, "WS Alpha Project")
    proj_beta = _create_project(env.org_a, ws_beta, "WS Beta Project")
    trace_ws_id = str(uuid.uuid4())
    env.copies.extend(
        [
            (
                40,
                _make_ch_span(
                    proj_alpha, trace_id=trace_ws_id, span_id=_SHARED_SPAN_ID, second=4
                ),
            ),
            (
                41,
                _make_ch_span(
                    proj_beta,
                    trace_id=trace_ws_id,
                    span_id=_WS_BETA_ONLY_SPAN_ID,
                    second=5,
                ),
            ),
        ]
    )

    label_alpha = AnnotationsLabels.no_workspace_objects.create(
        name="WS Alpha Label",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=env.org_a,
        workspace=ws_alpha,
        project=proj_alpha,
    )
    queue_alpha = _create_queue(
        env.org_a,
        ws_alpha,
        proj_alpha,
        ws_alpha_member,
        "WS Alpha Queue",
        label=label_alpha,
        annotators=(ws_alpha_member, ws_alpha_colleague),
    )
    item_alpha = QueueItem.no_workspace_objects.create(
        queue=queue_alpha,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=_SHARED_SPAN_ID,
        organization=env.org_a,
        workspace=ws_alpha,
        project=proj_alpha,
        order=1,
    )

    SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes=_WS_BETA_PRIVATE_NOTE,
        created_by_user=ws_beta_member,
        created_by_annotator=ws_beta_member.email,
    )
    SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes=_DUAL_WS_AMBIGUOUS_NOTE,
        created_by_user=dual_ws_member,
        created_by_annotator=dual_ws_member.email,
    )
    SpanNotes.objects.create(
        span_id=_SHARED_SPAN_ID,
        notes="WS_ALPHA_PROVEN_NOTE",
        created_by_user=ws_alpha_colleague,
        created_by_annotator=ws_alpha_colleague.email,
    )

    alpha_client = _jwt_client(ws_alpha_member, env.org_a, ws_alpha)

    scores_resp = alpha_client.get(
        "/model-hub/scores/for-source/",
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "source_id": _SHARED_SPAN_ID,
            "project_id": str(proj_alpha.id),
        },
    )
    assert scores_resp.status_code == status.HTTP_200_OK, scores_resp.content
    scores_notes = [row["notes"] for row in scores_resp.data["span_notes"]]
    assert scores_notes == ["WS_ALPHA_PROVEN_NOTE"]

    q_resp = alpha_client.get(
        "/model-hub/annotation-queues/for-source/",
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "source_id": _SHARED_SPAN_ID,
            "project_id": str(proj_alpha.id),
        },
    )
    assert q_resp.status_code == status.HTTP_200_OK, q_resp.content
    queue_notes = [row["notes"] for row in q_resp.data["result"][0]["span_notes"]]
    assert queue_notes == ["WS_ALPHA_PROVEN_NOTE"]

    detail_resp = alpha_client.get(
        f"/model-hub/annotation-queues/{queue_alpha.id}/items/{item_alpha.id}/"
        "annotate-detail/"
    )
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
    detail_notes = [row["notes"] for row in detail_resp.data["result"]["span_notes"]]
    assert detail_notes == ["WS_ALPHA_PROVEN_NOTE"]

    # Sibling-workspace-only span_notes_source_id must be rejected on for-source.
    cross_resp = alpha_client.get(
        "/model-hub/annotation-queues/for-source/",
        {
            "sources": json.dumps(
                [
                    {
                        "source_type": QueueItemSourceType.TRACE.value,
                        "source_id": trace_ws_id,
                        "span_notes_source_id": _WS_BETA_ONLY_SPAN_ID,
                    }
                ]
            ),
        },
    )
    assert cross_resp.status_code == status.HTTP_404_NOT_FOUND, cross_resp.content


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
def test_same_org_other_project_queue_note_mirror_hidden_in_annotation_queues(
    two_org_span_env,
):
    env = two_org_span_env
    colleague_client = _jwt_client(env.org_a_colleague, env.org_a, env.ws_a_default)
    submit_a2 = colleague_client.post(
        f"/model-hub/annotation-queues/{env.queue_a2.id}/items/{env.item_a2.id}/"
        "annotations/submit/",
        {
            "annotations": [
                {"label_id": str(env.label_a.id), "value": {"rating": 3}},
            ],
            "item_notes": _PROJECT_A2_MIRROR_NOTE,
        },
        format="json",
    )
    assert submit_a2.status_code == status.HTTP_200_OK, submit_a2.content
    assert SpanNotes.objects.filter(
        span_id=_SHARED_SPAN_ID,
        created_by_user=env.org_a_colleague,
    ).exists()

    owner_a_client = _jwt_client(env.owner_a, env.org_a, env.ws_a_default)

    for_source_a1 = owner_a_client.get(
        "/model-hub/annotation-queues/for-source/",
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "source_id": _SHARED_SPAN_ID,
            "project_id": str(env.project_a1.id),
        },
    )
    assert for_source_a1.status_code == status.HTTP_200_OK, for_source_a1.content
    assert _PROJECT_A2_MIRROR_NOTE not in for_source_a1.content.decode()

    detail_a1 = owner_a_client.get(
        f"/model-hub/annotation-queues/{env.queue_a1.id}/items/{env.item_a1.id}/"
        "annotate-detail/"
    )
    assert detail_a1.status_code == status.HTTP_200_OK, detail_a1.content
    assert _PROJECT_A2_MIRROR_NOTE not in detail_a1.content.decode()

    detail_a2 = owner_a_client.get(
        f"/model-hub/annotation-queues/{env.queue_a2.id}/items/{env.item_a2.id}/"
        "annotate-detail/"
    )
    assert detail_a2.status_code == status.HTTP_200_OK, detail_a2.content
    detail_a2_notes = [row["notes"] for row in detail_a2.data["result"]["span_notes"]]
    assert detail_a2_notes == [_PROJECT_A2_MIRROR_NOTE]
