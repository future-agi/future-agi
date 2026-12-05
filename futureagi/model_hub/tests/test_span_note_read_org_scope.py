"""Span notes show only the reading organization's notes.

A span note has no project or organization column, and the same span id can
exist in several organizations. The queue reads (the annotate detail and the
for-source sidebar), the legacy span-note list of the scores for-source read and
the notes of the trace annotation values read list a span note only if its
author is, or was, a member of the organization reading: a membership row that
is not deleted and is active, or inactive with no pending invite there. An
invite the author never accepted does not count. The notes backfill copies a
note into the organization of the span's relational row only by the same rule.
"""

import json
import uuid
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueStatusChoices,
    QueueItem,
    QueueItemNote,
)
from model_hub.views.annotation_queues import _item_note_payloads
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.span_notes import SpanNotes
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.span_reader import SpanScope

FOR_SOURCE_URL = "/model-hub/annotation-queues/for-source/"
SCORES_FOR_SOURCE_URL = "/model-hub/scores/for-source/"
ANNOTATION_VALUES_URL = "/tracer/trace-annotation/get_annotation_values/"
INVITE_URL = "/accounts/organization/invite/"
MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"


def _member(
    organization, *, is_active=True, deleted=False, role=OrganizationRoles.MEMBER
):
    """A user with a membership row in ``organization``."""
    member = User.objects.create_user(
        email=f"note-author-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Note Author",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={"role": role, "is_active": is_active},
    )
    if deleted:
        OrganizationMembership.all_objects.filter(pk=membership.pk).update(deleted=True)
    return member


def _other_org():
    """A second organization with a workspace and an owner who can sign in."""
    organization = Organization.objects.create(
        name=f"Other Note Org {uuid.uuid4().hex[:8]}"
    )
    owner = _member(organization, role=OrganizationRoles.OWNER)
    workspace = Workspace.no_workspace_objects.create(
        name=f"Other Note Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=owner,
        workspace=workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": OrganizationMembership.no_workspace_objects.get(
                user=owner, organization=organization
            ),
        },
    )
    return SimpleNamespace(organization=organization, workspace=workspace, owner=owner)


def _queue_item(organization, workspace, created_by, span_id):
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Review {uuid.uuid4().hex[:8]}",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        created_by=created_by,
    )
    return QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type="observation_span",
        observation_span_id=span_id,
        organization=organization,
        workspace=workspace,
    )


def _note(span_id, author, text):
    SpanNotes.objects.create(
        span_id=span_id,
        notes=text,
        created_by_user=author,
        created_by_annotator=str(author.id),
    )


@pytest.fixture
def notes_on_one_span_id(db, user, organization):
    """One span id annotated in two organizations: notes by the other org's
    member, by a colleague, by an inactive (not deleted) ex-member and by a
    removed (deleted) ex-member of the reader's organization."""
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    other = _other_org()
    _note(span_id, _member(other.organization), "other org: refund issued")
    _note(span_id, _member(organization), "colleague: escalated")
    _note(span_id, _member(organization, is_active=False), "former: checked")
    _note(span_id, _member(organization, deleted=True), "removed: hidden")
    return SimpleNamespace(span_id=span_id, other=other)


OWN_ORG_NOTES = ["colleague: escalated", "former: checked"]
OTHER_ORG_NOTES = ["other org: refund issued"]


@pytest.mark.django_db
def test_item_detail_notes_are_the_reading_orgs(
    user, organization, workspace, notes_on_one_span_id
):
    span_id = notes_on_one_span_id.span_id
    other = notes_on_one_span_id.other
    own_item = _queue_item(organization, workspace, user, span_id)
    other_item = _queue_item(other.organization, other.workspace, other.owner, span_id)
    target = SimpleNamespace(id=span_id)

    def notes(item):
        return sorted(note["notes"] for note in _item_note_payloads(item, target))

    assert notes(own_item) == OWN_ORG_NOTES
    assert notes(other_item) == OTHER_ORG_NOTES


def _for_source_notes(client, span_id):
    response = client.get(
        FOR_SOURCE_URL,
        {
            "sources": json.dumps(
                [{"source_type": "observation_span", "source_id": span_id}]
            )
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    entries = response.data["result"]
    assert len(entries) == 1, entries
    return sorted(note["notes"] for note in entries[0]["span_notes"])


@pytest.mark.django_db
def test_for_source_notes_are_the_reading_orgs(
    auth_client, user, organization, workspace, notes_on_one_span_id
):
    from conftest import WorkspaceAwareAPIClient

    span_id = notes_on_one_span_id.span_id
    other = notes_on_one_span_id.other
    _queue_item(organization, workspace, user, span_id)
    _queue_item(other.organization, other.workspace, other.owner, span_id)
    other_client = WorkspaceAwareAPIClient()
    other_client.force_authenticate(user=other.owner)
    other_client.set_workspace(other.workspace)
    try:
        assert _for_source_notes(auth_client, span_id) == OWN_ORG_NOTES
        assert _for_source_notes(other_client, span_id) == OTHER_ORG_NOTES
    finally:
        other_client.stop_workspace_injection()


class _SpanCopies:
    """``get_reader()`` stand-in: one span id held by a project in each
    organization. Honours ``scope_by_ids``'s ``project_ids`` scope."""

    def __init__(self, span_id, projects):
        self.span_id = span_id
        self.projects = projects
        self.trace_id = str(uuid.uuid4())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def scope_by_ids(self, span_ids, *, project_ids=None):
        if self.span_id not in {str(span_id) for span_id in span_ids}:
            return {}
        for project in self.projects:
            if project_ids is None or str(project.id) in project_ids:
                scope = SpanScope(project_id=str(project.id), trace_id=self.trace_id)
                return {self.span_id: scope}
        return {}


def _project(organization, workspace):
    return Project.objects.create(
        name=f"Notes {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _scores_span_notes(client, span_id, project):
    """The legacy span-note list of the scores read, pinned to ``project``."""
    response = client.get(
        SCORES_FOR_SOURCE_URL,
        {
            "source_type": "observation_span",
            "source_id": span_id,
            "project_id": str(project.id),
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return sorted(note["notes"] for note in response.data["span_notes"])


@pytest.fixture
def scores_notes_by_org(
    auth_client, organization, workspace, notes_on_one_span_id, monkeypatch
):
    """The scores read's span notes as each organization lists them, each
    reading its own copy of the span id pinned to its own project, so the
    org-scoped span check passes for both. Returns ``(own, other)``."""
    from conftest import WorkspaceAwareAPIClient

    span_id = notes_on_one_span_id.span_id
    other = notes_on_one_span_id.other
    own_project = _project(organization, workspace)
    other_project = _project(other.organization, other.workspace)
    copies = _SpanCopies(span_id, [own_project, other_project])
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: copies)
    other_client = WorkspaceAwareAPIClient()
    other_client.force_authenticate(user=other.owner)
    other_client.set_workspace(other.workspace)
    try:
        own_notes = _scores_span_notes(auth_client, span_id, own_project)
        other_notes = _scores_span_notes(other_client, span_id, other_project)
    finally:
        other_client.stop_workspace_injection()
    return own_notes, other_notes


@pytest.mark.django_db
def test_scores_span_notes_hide_another_orgs_note_on_own_copy(scores_notes_by_org):
    _, other_notes = scores_notes_by_org

    assert "colleague: escalated" not in other_notes
    assert other_notes == OTHER_ORG_NOTES


@pytest.mark.django_db
def test_scores_span_notes_keep_own_orgs_note(scores_notes_by_org):
    own_notes, _ = scores_notes_by_org

    assert "colleague: escalated" in own_notes
    assert "other org: refund issued" not in own_notes


@pytest.mark.django_db
def test_scores_span_notes_keep_inactive_ex_members_note(scores_notes_by_org):
    own_notes, other_notes = scores_notes_by_org

    assert "former: checked" in own_notes
    assert "former: checked" not in other_notes
    assert "removed: hidden" not in own_notes
    assert own_notes == OWN_ORG_NOTES


def _relational_span(project, span_id):
    """The span id's row in the relational span table, held by ``project``."""
    trace = Trace.objects.create(
        project=project,
        name="Notes trace",
        metadata={},
        input={"prompt": "hello"},
        output={"response": "world"},
    )
    return ObservationSpan.objects.create(
        id=span_id,
        project=project,
        trace=trace,
        name="Notes span",
        observation_type="llm",
        start_time=timezone.now(),
        end_time=timezone.now(),
        status="OK",
    )


@pytest.fixture
def no_ch_annotations(monkeypatch):
    """Keep the annotation values read off ClickHouse: no score rows there."""
    monkeypatch.setattr(
        "tracer.views.annotation.TraceAnnotationView._get_annotations_from_clickhouse",
        lambda *args, **kwargs: [],
    )


@pytest.fixture
def other_org_client(notes_on_one_span_id):
    from conftest import WorkspaceAwareAPIClient

    other = notes_on_one_span_id.other
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other.owner)
    client.set_workspace(other.workspace)
    yield client
    client.stop_workspace_injection()


def _annotation_values_notes(client, span_id):
    """The notes of the trace annotation values read for ``span_id``."""
    response = client.get(ANNOTATION_VALUES_URL, {"observation_span_id": span_id})
    assert response.status_code == status.HTTP_200_OK, response.content
    return sorted(note["notes"] for note in response.data["result"]["notes"])


@pytest.mark.django_db
def test_annotation_values_notes_hide_another_orgs_note_on_own_span(
    notes_on_one_span_id, other_org_client, no_ch_annotations
):
    other = notes_on_one_span_id.other
    span_id = notes_on_one_span_id.span_id
    # The other organization holds the span id's relational row.
    _relational_span(_project(other.organization, other.workspace), span_id)

    notes = _annotation_values_notes(other_org_client, span_id)

    assert "colleague: escalated" not in notes
    assert notes == OTHER_ORG_NOTES


@pytest.fixture
def own_span_notes(
    auth_client, organization, workspace, notes_on_one_span_id, no_ch_annotations
):
    """The annotation values read's notes for the reading organization, which
    holds the span id's relational row."""
    span_id = notes_on_one_span_id.span_id
    _relational_span(_project(organization, workspace), span_id)
    return _annotation_values_notes(auth_client, span_id)


@pytest.mark.django_db
def test_annotation_values_notes_keep_own_orgs_note(own_span_notes):
    assert "colleague: escalated" in own_span_notes
    assert "other org: refund issued" not in own_span_notes


@pytest.mark.django_db
def test_annotation_values_notes_keep_inactive_ex_members_note(own_span_notes):
    assert "former: checked" in own_span_notes
    assert "removed: hidden" not in own_span_notes
    assert own_span_notes == OWN_ORG_NOTES


@pytest.mark.django_db
def test_annotation_values_notes_keep_the_span_project_scope(
    organization, workspace, notes_on_one_span_id, other_org_client, no_ch_annotations
):
    span_id = notes_on_one_span_id.span_id
    _relational_span(_project(organization, workspace), span_id)

    # The other organization's member wrote a note on the span id, but the
    # relational row is not in its projects, so it lists no notes.
    assert _annotation_values_notes(other_org_client, span_id) == []


def _invite(client, invitee):
    """Invite ``invitee`` to the client's organization through the invite
    endpoint, as an admin does: the invite is pending and the membership it
    writes stays inactive until the invitee accepts."""
    response = client.post(
        INVITE_URL,
        {"emails": [invitee.email], "org_level": Level.MEMBER},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content


def _membership(member, organization):
    return OrganizationMembership.all_objects.get(
        user=member, organization=organization, deleted=False
    )


def _pending_invite(member, organization):
    return OrganizationInvite.objects.get(
        organization=organization,
        target_email__iexact=member.email,
        status=InviteStatus.PENDING,
    )


@pytest.mark.django_db
def test_invited_author_who_never_accepted_is_not_a_member(
    auth_client, user, organization, workspace
):
    other = _other_org()
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    own_item = _queue_item(organization, workspace, user, span_id)
    invitee = _member(other.organization)
    _note(span_id, invitee, "invitee: refund issued")
    _note(span_id, _member(organization), "colleague: escalated")

    # The reading organization invites the other organization's author.
    _invite(auth_client, invitee)
    assert _membership(invitee, organization).is_active is False
    target = SimpleNamespace(id=span_id)

    def notes():
        return sorted(note["notes"] for note in _item_note_payloads(own_item, target))

    # The inactive membership the invite wrote does not count.
    assert notes() == ["colleague: escalated"]

    # Once the invitee accepts, they are a member and their note counts.
    _pending_invite(invitee, organization).accept(invitee)
    assert notes() == ["colleague: escalated", "invitee: refund issued"]


@pytest.mark.django_db
def test_removed_member_who_had_accepted_still_counts(
    auth_client, user, organization, workspace
):
    other = _other_org()
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    own_item = _queue_item(organization, workspace, user, span_id)
    former = _member(other.organization)
    _note(span_id, former, "former: checked")
    _note(span_id, _member(organization), "colleague: escalated")
    _invite(auth_client, former)
    _pending_invite(former, organization).accept(former)

    response = auth_client.delete(
        MEMBER_REMOVE_URL, {"user_id": str(former.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _membership(former, organization).is_active is False
    assert not OrganizationInvite.objects.filter(
        organization=organization, status=InviteStatus.PENDING
    ).exists()
    notes = sorted(
        note["notes"]
        for note in _item_note_payloads(own_item, SimpleNamespace(id=span_id))
    )
    assert notes == ["colleague: escalated", "former: checked"]


def _backfill_summary_count(output, label):
    lines = [line for line in output.splitlines() if label in line]
    assert len(lines) == 1, output
    return int(lines[0].rsplit(maxsplit=1)[-1])


@pytest.mark.django_db
def test_backfill_copies_only_notes_of_the_span_orgs_members(
    auth_client, user, organization, workspace
):
    other = _other_org()
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    # The span id's relational row is in the reading organization.
    _relational_span(_project(organization, workspace), span_id)
    outsider = _member(other.organization)
    invitee = _member(other.organization)
    _invite(auth_client, invitee)
    _note(span_id, outsider, "outsider: refund issued")
    _note(span_id, invitee, "invitee: refund issued")
    _note(span_id, _member(organization), "colleague: escalated")
    _note(span_id, _member(organization, is_active=False), "former: checked")
    out = StringIO()

    call_command("backfill_span_notes_to_queue_items", stdout=out)

    copied = QueueItemNote.no_workspace_objects.filter(
        queue_item__observation_span_id=span_id, deleted=False
    )
    assert sorted(copied.values_list("notes", flat=True)) == OWN_ORG_NOTES
    assert set(copied.values_list("organization_id", flat=True)) == {organization.id}
    output = out.getvalue()
    assert _backfill_summary_count(output, "author not in span org") == 2
    # Only the count is printed: no ids, addresses or note text.
    for detail in (
        span_id,
        str(outsider.id),
        outsider.email,
        str(invitee.id),
        invitee.email,
        "refund issued",
    ):
        assert detail not in output
