"""An attachment reference held in a span names an attachment; it never
authorizes one.

A span of one organization whose attachment references, as attribute and as
message content, name another organization's attachment and occurrence,
under the very same trace and span ids, resolves to nothing for its own
readers: no metadata, no manifest, no playback grant and no bytes. Every
attachment read is keyed by the reader's own organization, workspace and
project and by the parent span, never by a reference. The other
organization's own read is unchanged.

Also here: the occurrence list of a trace whose occurrences the recording
gate withholds is an empty page, however many occurrences the trace holds.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from accounts.models import User
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.utils.recording_visibility import without_attachment_attributes
from tfc.constants.roles import OrganizationRoles
from tracer.models.attachment import AttachmentPlaybackGrant, AttachmentScope
from tracer.models.project import Project
from tracer.services.attachments import manifests, occurrences, playback
from tracer.services.attachments.contract import AttachmentError
from tracer.services.attachments.recording_gate import RecordingGatedAuthority
from tracer.tests import test_attachment_core as core
from tracer.tests import test_attachment_playback as playback_tests
from tracer.tests.test_attachment_api import member

setup = core.setup
recording = playback_tests.recording

pytestmark = [pytest.mark.django_db, pytest.mark.unit]


def _references_to(row):
    """The attributes an ingested span would carry to name ``row``."""
    reference = {
        "attachment_id": str(row.attachment.client_id),
        "occurrence_id": str(row.client_id),
        "direction": row.direction,
        "modality": row.attachment.modality,
        "mime_type": row.attachment.mime_type,
    }
    return {
        "fi.attachment.schema_version": 1,
        "fi.attachment.refs": json.dumps([reference]),
        "llm.output_messages.0.message.contents.0.message_content.audio": (
            f"fi-attachment:{row.client_id}"
        ),
    }


@pytest.fixture
def other_organization(recording):
    """A readable project of another organization, whose span has the same
    trace and span ids as the recording's parent and references to it."""
    organization = Organization.objects.create(name="Other organization")
    owner = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace = Workspace.objects.create(
        name="Other",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    member(owner, organization, workspace)
    tenant = SimpleNamespace(user=owner, organization=organization, workspace=workspace)
    project = Project.no_workspace_objects.create(
        name="other-organization-project",
        trace_type="experiment",
        organization=tenant.organization,
        workspace=tenant.workspace,
        model_type=recording.scope.project.model_type,
    )
    scope = AttachmentScope.objects.create(
        project=project,
        workspace=tenant.workspace,
        organization=tenant.organization,
        enabled=True,
        require_media_redaction=False,
    )
    state = occurrences.SourceState(
        scope.id,
        recording.parent,
        3,
        timezone.now() - timedelta(hours=1),
        timezone.now() + timedelta(hours=1),
        True,
        True,
    )
    viewer = occurrences.Viewer(
        tenant.user.id,
        uuid.uuid4(),
        scope.organization_id,
        scope.workspace_id,
        scope.project_id,
    )
    authority = playback_tests.AuthorityDouble(viewer, state)
    session, cookie = playback.exchange(viewer, authority)
    return SimpleNamespace(
        scope=scope,
        viewer=viewer,
        authority=authority,
        session=session,
        cookie=cookie,
        span_attributes=_references_to(recording.row),
    )


def _parent(r):
    return {"trace_id": str(r.parent.trace_id), "span_id": r.parent.span_id}


def test_a_reference_to_another_organization_reads_no_metadata(
    recording, other_organization
):
    r, other = recording, other_organization
    # The other organization's own parent is readable: the scope, session and
    # source all pass, so only the reference could name the occurrence.
    assert occurrences.scope_for(other.viewer, other.authority) == other.scope
    occurrences.source_for(other.viewer, other.authority, other.scope, r.parent)

    for occurrence_id in (r.row.client_id, r.row.attachment.client_id):
        with pytest.raises(AttachmentError, match="not_found"):
            occurrences.get_occurrence(
                other.viewer, other.authority, occurrence_id, r.parent
            )
    assert occurrences.list_occurrences(
        other.viewer,
        other.authority,
        trace_id=str(r.parent.trace_id),
        parent_span_id=r.parent.span_id,
    ) == {"items": [], "next_cursor": None}
    # The reference itself is not served by any generic attribute read.
    assert without_attachment_attributes(other.span_attributes) == {}
    # The organization that owns it still reads it.
    row, _, _ = occurrences.get_occurrence(
        r.viewer, r.authority, r.row.client_id, r.parent
    )
    assert row.pk == r.row.pk


def test_a_reference_to_another_organization_reads_no_manifest(
    recording, other_organization
):
    r, other = recording, other_organization
    named = (r.row.client_id, r.row.attachment.client_id, r.row.recording_id)

    for recording_id in (value for value in named if value is not None):
        with pytest.raises(AttachmentError, match="not_found"):
            manifests.read_manifest(
                other.viewer,
                other.authority,
                recording_id=recording_id,
                parent=_parent(r),
            )


def test_a_reference_to_another_organization_gets_no_grant(
    recording, other_organization
):
    r, other = recording, other_organization

    items = playback.resolve(
        other.viewer,
        other.authority,
        [
            {
                "occurrence_id": str(r.row.client_id),
                "parent": _parent(r),
                "representation": representation,
            }
            for representation in ("original", "peaks")
        ],
        media_session_id=str(other.session.id),
    )

    denied = {"occurrence_id": str(r.row.client_id), "status": "not_found"}
    assert items == [denied, denied]
    assert not AttachmentPlaybackGrant.objects.filter(
        media_session=other.session
    ).exists()
    assert not AttachmentPlaybackGrant.objects.filter(scope=other.scope).exists()


def test_a_reference_to_another_organization_gets_no_bytes(
    recording, other_organization
):
    r, other = recording, other_organization
    playback_tests.assert_readable(r)

    # The other organization's cookie, on the owner's session or its own,
    # with the owner's grant: nothing is served.
    assert playback_tests.response(r, cookie=other.cookie).status_code == 404
    as_other = SimpleNamespace(
        **{
            **vars(r),
            "session": other.session,
            "cookie": other.cookie,
            "authority": other.authority,
        }
    )
    assert playback_tests.response(as_other).status_code == 404
    # The owner's read is unchanged.
    playback_tests.assert_readable(r)


# --- The occurrence list of a withheld trace -------------------------------------


class _Candidates:
    """``metadata_rows`` of a query, as ``list_occurrences`` reads it."""

    def __init__(self, rows):
        self.rows = rows

    def order_by(self, *fields):
        return self.rows


def _candidates(r, count, *, span_id):
    return [
        SimpleNamespace(
            id=uuid.uuid4(),
            attachment_id=uuid.uuid4(),
            trace_id=r.parent.trace_id,
            span_id=span_id,
        )
        for _ in range(count)
    ]


@pytest.mark.parametrize("count", [3, 501, 640])
def test_a_withheld_trace_lists_as_empty_however_many_occurrences_it_holds(
    recording, monkeypatch, count
):
    r = recording
    rows = _candidates(r, count, span_id=r.parent.span_id)
    monkeypatch.setattr(occurrences, "metadata_rows", lambda query: _Candidates(rows))
    monkeypatch.setattr(
        RecordingGatedAuthority, "_withholds", lambda self, scope, traces: True
    )
    monkeypatch.setattr(
        RecordingGatedAuthority,
        "withheld_attachments",
        lambda self, scope, batch: {row.attachment_id for row in batch},
    )

    page = occurrences.list_occurrences(
        r.viewer,
        RecordingGatedAuthority(r.authority),
        trace_id=str(r.parent.trace_id),
    )

    assert page == {"items": [], "next_cursor": None}


def test_a_bounded_scan_of_denied_occurrences_is_still_reported_incomplete(
    recording, monkeypatch
):
    # Occurrences denied for any other reason do not prove the collection
    # ends: the bounded scan stops, and says so.
    r = recording
    rows = _candidates(r, 501, span_id="ffffffffffffffff")
    monkeypatch.setattr(occurrences, "metadata_rows", lambda query: _Candidates(rows))
    monkeypatch.setattr(
        RecordingGatedAuthority, "_withholds", lambda self, scope, traces: False
    )
    monkeypatch.setattr(
        RecordingGatedAuthority,
        "withheld_attachments",
        lambda self, scope, batch: set(),
    )

    with pytest.raises(AttachmentError, match="metadata_unavailable"):
        occurrences.list_occurrences(
            r.viewer,
            RecordingGatedAuthority(r.authority),
            trace_id=str(r.parent.trace_id),
        )
